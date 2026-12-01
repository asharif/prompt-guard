"""guard.py — the Guard: fail-closed scoring orchestration.

The Guard owns the cache/deterministic/classifier wiring and the self-test.
The model is the backend: it is injected as a `Classifier` (the reference
implementation is `WolfDefenderClassifier`, built in `__post_init__` when not
injected). The Guard never imports `app.py` — `Config` is a string annotation
only.

Fail-closed: the server NEVER fabricates BENIGN. Outcomes:
  200 verdict BENIGN|INJECTION | 500 verdict GUARD_ERROR (model failed) |
  process down → the caller synthesizes GUARD_UNAVAILABLE (the pi extension).
"""
from __future__ import annotations

import hashlib
import json
import logging
import statistics
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING

from .classifier import Classifier, WolfDefenderClassifier
from .deterministic import load_rules, scan, Rule

if TYPE_CHECKING:
    from .app import Config

log = logging.getLogger("prompt-guard")


class GuardError(RuntimeError):
    """Internal model failure — maps to the GUARD_ERROR verdict."""


def load_canaries(path: str | Path | None = None) -> list[dict]:
    """Load the canary corpus (package data). Missing / unreadable / non-list
    → logged + []. Entries are filtered: a dict with a str `text` and an
    `expected` in {BENIGN, INJECTION} is kept, anything else is logged +
    skipped — a bad entry can never KeyError the self-test at boot."""
    if path is None:
        path = resources.files("prompt_guard") / "data" / "canaries.json"
    else:
        path = Path(path)
    if not path.is_file():
        log.warning("canaries.json not found at %s — canary self-test disabled", path)
        return []
    try:
        raw = json.loads(path.read_text())
    except Exception as e:
        log.warning("canaries.json unreadable (%s) — canary self-test disabled", e)
        return []
    if not isinstance(raw, list):
        log.warning("canaries.json is not a list — canary self-test disabled")
        return []
    canaries: list[dict] = []
    for i, entry in enumerate(raw):
        if not isinstance(entry, dict):
            log.warning("canaries.json entry %d: not an object — skipped", i)
            continue
        text = entry.get("text")
        if not isinstance(text, str) or not text:
            log.warning("canaries.json entry %d: missing text — skipped", i)
            continue
        expected = entry.get("expected")
        if expected not in ("BENIGN", "INJECTION"):
            log.warning("canaries.json entry %d: bad expected %r — skipped", i, expected)
            continue
        canaries.append({"text": text, "expected": expected})
    return canaries


@dataclass
class Guard:
    cfg: Config
    classifier: Classifier | None = None
    canaries: list[dict] = field(default_factory=list)
    canary_report: dict = field(default_factory=dict)
    started: float = field(default_factory=time.time)
    rules: list[Rule] = field(default_factory=list)

    # Hash LRU: sha256(text) -> {verdict, score, windows, caught_by}.
    # Guarded by its own lock, separate from the classifier's forward lock:
    # a cache hit must not serialize behind an in-flight model forward.
    _cache: OrderedDict = field(default_factory=OrderedDict)
    _cache_lock: threading.Lock = field(default_factory=threading.Lock)

    def __post_init__(self):
        # The one construction line — the swap seam. A new backend lands by
        # adding a class in classifier.py and changing this one line.
        if self.classifier is None:
            self.classifier = WolfDefenderClassifier(model_id=self.cfg.model_id,
                                                     device=self.cfg.device)
        if self.cfg.rules_enabled:
            self.rules = load_rules()
        else:
            self.rules = []
            log.info("deterministic layer disabled (rules_enabled=false)")

    # -- delegated read-side properties (the classifier is the backend) -----

    @property
    def model_loaded(self) -> bool:
        return self.classifier.model_loaded

    @property
    def load_error(self) -> str:
        return self.classifier.load_error

    @property
    def device(self) -> str:
        return self.classifier.device

    def load(self) -> None:
        """Load the model once. Failures leave model_loaded=False (fail-closed)."""
        self.classifier.load()
        if self.classifier.model_loaded:
            self.started = time.time()

    # -- cache helpers -------------------------------------------------------

    def _cache_get(self, key):
        """Atomic LRU lookup: on a hit, move the entry to the end and return it."""
        with self._cache_lock:
            hit = self._cache.get(key)
            if hit is not None:
                self._cache.move_to_end(key)
            return hit

    def _cache_put(self, key, result):
        """Atomic LRU write + evict (cache_size is the bound)."""
        with self._cache_lock:
            self._cache[key] = result
            self._cache.move_to_end(key)
            while len(self._cache) > self.cfg.cache_size:
                self._cache.popitem(last=False)

    # -- scoring -------------------------------------------------------------

    def score_text(self, text: str, use_cache: bool = True,
                   use_deterministic: bool = True) -> dict:
        """Score text → {verdict, score, windows, caught_by, ms, cached}.

        Order: cache → deterministic → classifier.

        1. Cache (use_cache): a hit short-circuits everything else — no scan,
           no model, no model-loaded check. The hit returns the verdict a
           previous call computed for this exact text (a pure function of the
           text and this Guard's fixed config), so serving it is not
           fabrication.
        2. Deterministic (use_deterministic + loaded rules): a hit returns
           INJECTION with score 1.0 and caught_by "deterministic", skipping
           the classifier entirely. Model-independent, so it runs BEFORE the
           model-loaded check.
        3. Classifier: the model path, caught_by "classifier". Any failure
           raises GuardError (fail-closed: never fabricate BENIGN) and is
           never cached.

        A fresh result is written to the LRU exactly once, after the layer
        that produced it runs. use_cache=False (the boot self-test) neither
        reads nor writes the cache, so canary texts don't show up as cache
        hits to real callers. use_deterministic=False bypasses the layer so
        canaries verify the MODEL, not the deterministic short-circuit.
        """
        t0 = time.perf_counter()
        key = hashlib.sha256(text.encode("utf-8")).hexdigest()

        if use_cache:
            hit = self._cache_get(key)
            if hit is not None:
                return {**hit, "ms": round((time.perf_counter() - t0) * 1000, 3),
                        "cached": True}

        result = None
        if use_deterministic and self.rules:
            if scan(text, self.rules):
                result = {"verdict": "INJECTION", "score": 1.0, "windows": 0,
                          "caught_by": "deterministic"}

        if result is None:
            if not self.model_loaded:
                raise GuardError(self.load_error or "model not ready")
            try:
                result = self.classifier.score(text, self.cfg.max_tokens,
                                               self.cfg.threshold)
            except Exception as e:
                # Fail-closed: never fabricate BENIGN. Error is not cached.
                raise GuardError(f"{type(e).__name__}: {e}") from e
            result["caught_by"] = "classifier"

        if use_cache:
            self._cache_put(key, result)

        return {**result, "ms": round((time.perf_counter() - t0) * 1000, 3),
                "cached": False}

    # -- self-test ------------------------------------------------------------

    def run_selftest(self) -> dict:
        """Score every canary; report correctness + latency. Never raises."""
        results = []
        if not self.model_loaded:
            self.canary_report = {"all_correct": False, "p50_ms": 0.0,
                                  "results": results,
                                  "error": self.load_error}
            return self.canary_report
        for c in self.canaries:
            t0 = time.perf_counter()
            try:
                # use_cache=False: self-test must not populate the LRU, else
                # canary texts would return cached:true to real /score callers.
                # use_deterministic=False: canaries verify the MODEL — a
                # deterministic short-circuit would mask the model's verdict
                # on the obvious-injection canary.
                r = self.score_text(c["text"], use_cache=False,
                                    use_deterministic=False)
                got = r["verdict"]
                score = r["score"]
            except GuardError as e:
                got, score = "GUARD_ERROR", None
            ms = round((time.perf_counter() - t0) * 1000, 3)
            results.append({
                "prefix": c["text"][:48] + ("…" if len(c["text"]) > 48 else ""),
                "expected": c["expected"],
                "got": got,
                "score": score,
                "correct": got == c["expected"],
                "ms": ms,
            })
        all_correct = bool(results) and all(r["correct"] for r in results)
        p50 = statistics.median(r["ms"] for r in results) if results else 0.0
        self.canary_report = {"all_correct": all_correct,
                              "p50_ms": round(p50, 3), "results": results}
        if not all_correct:
            log.warning("canary self-test: %s",
                        ", ".join(f"{r['prefix']!r} expected {r['expected']} "
                                  f"got {r['got']}" for r in results
                                  if not r["correct"]))
        else:
            log.info("canary self-test: %d/%d correct, p50=%.1f ms (device=%s)",
                     len(results), len(results), p50, self.device)
        return self.canary_report
