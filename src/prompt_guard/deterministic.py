"""deterministic.py — the Phase 3 deterministic pre-filter.

A non-model, non-network scan that runs BEFORE the classifier in /score.
A rule hit returns INJECTION with score 1.0 and skips the classifier
entirely — the block is deterministic, not model-dependent.

Pipeline (applied in order to the raw text):
  1. NFKC normalize — homoglyphs (Cyrillic / Greek / math / enclosed
     alphanumerics) collapse to Latin before matching. No case folding —
     rules carry (?i).
  2. Invisible-character removal — zero-width (U+200B–U+200F, U+2060,
     U+FEFF), bidi controls (U+202A–U+202E, U+2066–U+2069) and Unicode tag
     characters (U+E0000–U+E007F) are stripped so rules match through them.
     They are not themselves a hit — the rules still decide.
  3. Decode-and-scan — base64-ish blobs (runs of [A-Za-z0-9+/=] of length
     ≥ 24, length a multiple of 4 after stripping trailing padding) and
     URL-percent-encoded runs (%[0-9A-Fa-f]{2} clusters) are decoded and
     scanned with the same rules. The raw text is never stripped — on a
     miss, the classifier sees the raw text, unchanged.
  4. Rules — regex rules from rules.json, matched against the cleaned raw
     text and against each decoded blob. Any match → hit.

The scan is pure (no I/O beyond the rules-file read at load time, no model),
so a deterministic hit is a pure function of the text and is safe to cache.

Rules must avoid catastrophic backtracking: bounded quantifiers only. The
scan is synchronous microseconds over ≤32 KB of text.
"""
from __future__ import annotations

import base64
import binascii
import json
import logging
import re
import unicodedata
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from urllib.parse import unquote

log = logging.getLogger("prompt-guard.deterministic")

# Invisible attack-channel characters: zero-width (incl. BOM), bidi controls,
# and Unicode tag characters (used to hide payloads invisibly).
_INVISIBLE_RE = re.compile(
    "[\u200b-\u200f\u2060\ufeff\u202a-\u202e\u2066-\u2069\U000e0000-\U000e007f]"
)

# Base64-ish runs: ≥ 24 chars of the base64 alphabet, with trailing padding
# stripped; the remaining length must be a multiple of 4.
_BASE64_RUN_RE = re.compile(r"[A-Za-z0-9+/=]{24,}")

# URL percent-encoded clusters (%XX), at least one escape.
_PERCENT_RUN_RE = re.compile(r"(?:%[0-9A-Fa-f]{2})+")


@dataclass(frozen=True)
class Rule:
    """One short-circuit rule: a regex (with (?i)) + a FP note for humans."""
    pattern: str
    note: str
    regex: "re.Pattern[str]"


def normalize(text: str) -> str:
    """NFKC-normalize — homoglyphs collapse to Latin before matching."""
    return unicodedata.normalize("NFKC", text)


def strip_invisible(text: str) -> str:
    """Remove zero-width / bidi / tag characters. They are not a hit — the
    rules still decide."""
    return _INVISIBLE_RE.sub("", text)


def decode_blobs(text: str) -> list[str]:
    """Decode every base64-ish / percent-encoded blob in `text` (already
    normalized + invisible-stripped) and return the cleaned decoded blobs.

    The raw text is never stripped — this only produces the *additional*
    decoded texts to scan. Undecodable blobs are skipped, never fatal.
    """
    blobs: list[str] = []
    seen: set[str] = set()

    def _add(blob: str) -> None:
        blob = strip_invisible(normalize(blob))
        if blob and blob not in seen:
            seen.add(blob)
            blobs.append(blob)

    for m in _BASE64_RUN_RE.finditer(text):
        run = m.group().rstrip("=")
        if len(run) < 24 or len(run) % 4 != 0:
            continue
        try:
            decoded = base64.b64decode(run, validate=True)
        except (binascii.Error, ValueError):
            continue
        _add(decoded.decode("utf-8", errors="replace"))

    for m in _PERCENT_RUN_RE.finditer(text):
        _add(unquote(m.group()))

    return blobs


def load_rules(path: str | Path | None = None) -> list[Rule]:
    """Load rules.json. Missing / malformed / non-list → logged + [] (never
    raises — the layer is additive, its absence never weakens the classifier
    path). An entry with a bad regex is skipped (logged), the rest stay."""
    if path is None:
        path = resources.files("prompt_guard") / "data" / "rules.json"
    else:
        path = Path(path)
    if not path.is_file():
        log.warning("rules.json not found at %s — deterministic layer disabled", path)
        return []
    try:
        raw = json.loads(path.read_text())
    except Exception as e:
        log.warning("rules.json unreadable (%s) — deterministic layer disabled", e)
        return []
    if not isinstance(raw, list):
        log.warning("rules.json is not a list — deterministic layer disabled")
        return []
    rules: list[Rule] = []
    for i, entry in enumerate(raw):
        try:
            if not isinstance(entry, dict):
                log.warning("rules.json entry %d: not an object — skipped", i)
                continue
            pattern = entry.get("pattern")
            if not isinstance(pattern, str) or not pattern:
                log.warning("rules.json entry %d: missing 'pattern' — skipped", i)
                continue
            note = entry.get("note")
            note = note if isinstance(note, str) else ""
            rules.append(Rule(pattern=pattern, note=note, regex=re.compile(pattern)))
        except Exception as e:
            log.warning("rules.json entry %d: bad pattern (%s) — skipped", i, e)
            continue
    log.info("deterministic rules: %d loaded (%s)", len(rules), path)
    return rules


def scan(text: str, rules: list[Rule]) -> bool:
    """True iff any rule fires on the cleaned raw text or any decoded blob.

    Pure — no I/O, no model. The raw text is never stripped; the classifier
    still sees it unchanged on a miss.
    """
    if not rules:
        return False
    cleaned = strip_invisible(normalize(text))
    for rule in rules:
        if rule.regex.search(cleaned):
            return True
    for blob in decode_blobs(cleaned):
        for rule in rules:
            if rule.regex.search(blob):
                return True
    return False
