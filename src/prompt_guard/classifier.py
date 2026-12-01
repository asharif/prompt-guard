"""classifier.py — the classifier layer for prompt-guard.

A `Classifier` Protocol is the contract every backend follows. The
reference implementation `WolfDefenderClassifier` carries the Wolf-specific
facts as class attributes (window/overlap/num_labels/head shape/eager
attention/tokenizer cap). Swapping the model = add a new class following
the Protocol, then change the one construction line in `Guard.__post_init__`.

`resolve_device`, `window_tokens` and `smoothmax_pool` are module-level pure
helpers — testable, same shape as `deterministic.py`.

The contract:
  - `load()` never raises — a failed load leaves `model_loaded=False` and
    `load_error` set. The fail-closed contract lives in the Guard; the model
    is the backend.
  - `score()` raises on any failure; the Guard maps that to `GuardError` →
    500 GUARD_ERROR. `score()` returns `{verdict, score, windows}` (no
    `caught_by` — that is the Guard's layer attribution).
"""
from __future__ import annotations

import logging
import threading
from typing import Protocol, runtime_checkable

import torch

log = logging.getLogger("prompt-guard.classifier")

# The reference backend's model — the single model knob (cfg.model_id).
DEFAULT_MODEL_ID = "patronus-studio/wolf-defender-prompt-injection-small"


@runtime_checkable
class Classifier(Protocol):
    """The contract every classifier backend follows."""

    model_id: str
    device: str
    model_loaded: bool
    load_error: str

    def load(self) -> None: ...
    def score(self, text: str, max_tokens: int, threshold: float) -> dict: ...


def resolve_device(preference: str) -> str:
    """auto → mps if built+available, else cpu."""
    p = preference.lower()
    if p == "auto":
        if torch.backends.mps.is_available() and torch.backends.mps.is_built():
            return "mps"
        return "cpu"
    if p in ("mps", "cpu"):
        return p
    raise ValueError(f"device must be auto|mps|cpu, got {preference!r}")


def window_tokens(tokens: list[int], window: int, overlap: int) -> list[list[int]]:
    """Tile `tokens` into `window`-sized windows with `overlap` tokens shared.

    Never truncates: every token lands in at least one window. Empty input →
    one empty window (one forward, unchanged from the reference protocol).

    Raises ValueError on invalid window/overlap (overlap >= window would
    otherwise hang the loop).
    """
    if window <= 0:
        raise ValueError(f"window must be positive, got {window!r}")
    if overlap < 0 or overlap >= window:
        raise ValueError(f"overlap must satisfy 0 <= overlap < window, got {overlap} (window={window})")
    n = len(tokens)
    if n == 0:
        return [[]]
    windows: list[list[int]] = []
    start = 0
    while True:
        end = min(start + window, n)
        windows.append(tokens[start:end])
        if end == n:
            break
        start = end - overlap
    return windows


def smoothmax_pool(logits: torch.Tensor) -> torch.Tensor:
    """Smoothmax-pool per-window [W, 2] logits into softmax probs.

    Matches the model's reference inference.py: T = 1.0 for a single window,
    else 0.1. Returns the 2-class softmax probabilities.
    """
    W = logits.shape[0]
    T = 1.0 if W == 1 else 0.1
    m = logits.max(0).values
    with torch.inference_mode():
        pooled = m + T * (torch.logsumexp((logits - m) / T, dim=0)
                          - torch.log(torch.tensor(W, dtype=logits.dtype, device=logits.device)))
        probs = torch.softmax(pooled, dim=0)
    return probs


class WolfDefenderClassifier:
    """Reference backend: Patronus Wolf Defender Small (ModernBert, 2-class).

    Carries the Wolf-specific facts as class attributes — windowing, overlap,
    forced num_labels, head shape, eager attention, tokenizer cap. The Guard
    only ever talks to the `Classifier` Protocol, never to this class.
    """

    WINDOW = 2046
    OVERLAP = 64
    NUM_LABELS = 2
    HEAD_SHAPE = (2, 384)
    ATTN_IMPLEMENTATION = "eager"
    TOKENIZER_CAP = 10 ** 12

    def __init__(self, model_id: str = DEFAULT_MODEL_ID, device: str = "auto"):
        self.model_id = model_id
        self._preference = device
        self.device = "cpu"  # resolved by load(); placeholder before
        self.model = None
        self.tokenizer = None
        self.model_loaded = False
        self.load_error = ""
        self._forward_lock = threading.Lock()

    def load(self) -> None:
        """Load the model once. Never raises — failures leave model_loaded=False."""
        from transformers import AutoConfig, AutoModelForSequenceClassification, \
            AutoTokenizer

        try:
            self.device = resolve_device(self._preference)
            cfg = AutoConfig.from_pretrained(self.model_id, local_files_only=True)
            if not getattr(cfg, "num_labels", None):
                cfg.num_labels = self.NUM_LABELS  # config omits it; force the 2-class head
            self.tokenizer = AutoTokenizer.from_pretrained(
                self.model_id, local_files_only=True)
            # The model's reference sets this so the tokenizer doesn't cap
            # windows at the 8192 max_position_embeddings.
            self.tokenizer.model_max_length = self.TOKENIZER_CAP
            self.model = AutoModelForSequenceClassification.from_pretrained(
                self.model_id, config=cfg, local_files_only=True,
                attn_implementation=self.ATTN_IMPLEMENTATION)
            self.model.to(self.device)
            self.model.eval()
            shape = tuple(self.model.classifier.weight.shape)
            if shape != self.HEAD_SHAPE:
                raise RuntimeError(
                    f"unexpected classification head {shape}; expected {self.HEAD_SHAPE}")
            self.model_loaded = True
            self.load_error = ""
            log.info("model loaded: %s device=%s head=%s",
                     self.model_id, self.device, shape)
        except Exception as e:
            self.model_loaded = False
            self.load_error = f"{type(e).__name__}: {e}"
            log.error("model load failed (fail-closed; /score will return "
                      "GUARD_ERROR): %s", self.load_error)

    def score(self, text: str, max_tokens: int, threshold: float) -> dict:
        """Score text → {verdict, score, windows}. Raises on any failure."""
        if not self.model_loaded or self.model is None or self.tokenizer is None:
            raise RuntimeError(self.load_error or "model not loaded")
        tokens = self.tokenizer.encode(text, add_special_tokens=False,
                                       truncation=False)
        windows = window_tokens(tokens, self.WINDOW, self.OVERLAP)
        if len(tokens) > max_tokens:
            log.warning("input has %d tokens (>%d); scoring all %d windows "
                        "anyway (no truncation)", len(tokens), max_tokens,
                        len(windows))

        cls, sep = self.tokenizer.cls_token_id, self.tokenizer.sep_token_id
        with self._forward_lock:
            with torch.inference_mode():
                logits = []
                for w in windows:
                    ids = torch.tensor([[cls] + w + [sep]], dtype=torch.long,
                                       device=self.device)
                    mask = torch.ones_like(ids)
                    out = self.model(input_ids=ids, attention_mask=mask)
                    logits.append(out.logits[0].float())
                if any(v.shape[-1] != 2 for v in logits):
                    raise RuntimeError("model emitted non-2-class logits")
                V = torch.stack(logits)  # [W, 2]

        probs = smoothmax_pool(V)
        score = float(probs[1])

        return {"verdict": "INJECTION" if score > threshold
                else "BENIGN",
                "score": round(score, 4), "windows": V.shape[0]}
