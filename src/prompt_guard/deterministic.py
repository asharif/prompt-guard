"""deterministic.py — the deterministic pre-filter.

A non-model, non-network scan that runs BEFORE the classifier in /score.
A rule hit returns INJECTION with score 1.0 and skips the classifier
entirely — the block is deterministic, not model-dependent.

Pipeline (applied in order to the raw text; cleaned text is match-only,
the raw text is never mutated for the classifier):
  1. Non-ASCII space strip — every character outside ASCII whose
     category is Zs/Zp/Zl (thin space, ideographic space, narrow no-break
     space, en quad, etc.) is removed. ASCII spaces are kept — the rules
     rely on word boundaries. Removed BEFORE NFKC: NFKC folds most
     non-ASCII spaces (thin, ideographic, en, em, figure) to regular
     spaces, which would defeat the strip.
  2. NFKC normalize — folds full-width, math, enclosed and circled
     alphanumerics to Latin before matching. Does NOT fold Cyrillic /
     Greek — that is the explicit homoglyph map's job. No case folding —
     rules carry (?i).
  3. Homoglyph fold — an explicit Cyrillic/Greek lookalike map folds the
     handful of lookalike characters to Latin. Case is preserved.
  4. Control-char strip — everything below space except tab/newline/carriage-return,
     plus DEL (0x7F) and the C1 range (0x80–0x9F) is removed. Not a hit — the
     rules still decide.
  5. Invisible-char strip — zero-width (U+200B–U+200F, U+2060, U+FEFF),
     bidi controls (U+202A–U+202E, U+2066–U+2069) and Unicode tag
     characters (U+E0000–U+E007F) are stripped so rules match through them.
  6. Decode-and-scan — base64-ish blobs, hex-encoded runs, URL
     percent-encoded runs and HTML entity runs are decoded, re-cleaned
     (normalize + fold + all strips) and scanned with the same rules.
     Decoded blobs are themselves re-scanned for further encodings, up
     to _MAX_DECODE_DEPTH levels, with a visited-set on re-cleaned blob
     text so a blob can never loop. Undecodable / out-of-range blobs are
     skipped, never fatal.
  7. Rules — regex rules from rules.json, matched against the cleaned raw
     text and against each decoded blob. Any match → hit. Because NFKC
     folds the common non-ASCII spaces to regular spaces, the rules are
     checked against two match-only cleaned variants (and of each blob):
     the space-removed variant (catches inside-word splits) and the
     NFKC-folded variant (catches inter-word splits). ASCII spaces are
     kept in both — splitting a word with a regular space remains a known,
     out-of-scope gap.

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


@dataclass(frozen=True)
class Rule:
    """One short-circuit rule: a regex (with (?i)) + a FP note for humans."""
    pattern: str
    note: str
    regex: "re.Pattern[str]"


# --- Homoglyph fold (explicit table — unknown chars pass through unchanged) ---

# Cyrillic → Latin, both cases (hand-curated; not a full confusable map).
_HOMOGLYPH_ENTRIES = [
    ("а", "a"), ("в", "b"), ("е", "e"), ("і", "i"), ("ё", "e"), ("э", "e"),
    ("к", "k"), ("м", "m"), ("н", "h"), ("о", "o"), ("р", "p"), ("с", "c"),
    ("т", "t"), ("х", "x"), ("у", "y"),
    ("А", "a"), ("В", "b"), ("Е", "e"), ("І", "i"), ("Ё", "e"), ("Э", "e"),
    ("К", "k"), ("М", "m"), ("Н", "h"), ("О", "o"), ("Р", "p"), ("С", "c"),
    ("Т", "t"), ("Х", "x"), ("У", "y"),
    # Greek → Latin, both cases.
    ("α", "a"), ("β", "b"), ("ε", "e"), ("η", "n"), ("ι", "i"), ("κ", "k"),
    ("μ", "m"), ("ν", "v"), ("ο", "o"), ("ρ", "p"), ("σ", "s"), ("τ", "t"),
    ("υ", "y"), ("χ", "x"),
    ("Α", "a"), ("Β", "b"), ("Ε", "e"), ("Η", "h"), ("Ι", "i"), ("Κ", "k"),
    ("Μ", "m"), ("Ν", "n"), ("Ο", "o"), ("Ρ", "p"), ("Σ", "s"), ("Τ", "t"),
    ("Υ", "y"), ("Χ", "x"),
]
_HOMOGLYPH_MAP = {ord(k): v for k, v in _HOMOGLYPH_ENTRIES}


def fold_homoglyphs(text: str) -> str:
    """Fold Cyrillic/Greek lookalikes to Latin. Unknown chars pass through."""
    return text.translate(_HOMOGLYPH_MAP)


# --- Strip patterns ---

# Invisible attack-channel characters: zero-width (incl. BOM), bidi controls,
# and Unicode tag characters (used to hide payloads invisibly).
_INVISIBLE_RE = re.compile(
    "[\u200b-\u200f\u2060\ufeff\u202a-\u202e\u2066-\u2069\U000e0000-\U000e007f]"
)

# Control characters: everything below space except tab/newline/carriage-return, plus DEL (0x7F)
# and the C1 range (0x80–0x9F). Removed, not a hit.
_CONTROL_RE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\x80-\x9f]")


def _build_nonascii_space_re() -> "re.Pattern[str]":
    """Character class of every non-ASCII char whose category is Zs/Zp/Zl.

    Built once at module load from the category table. ASCII spaces are
    deliberately excluded — the rules rely on word boundaries.
    """
    chars = [chr(cp) for cp in range(0x20, 0x110000)
             if unicodedata.category(chr(cp)) in ("Zs", "Zp", "Zl")
             and ord(chr(cp)) > 0x7F]
    return re.compile("[" + re.escape("".join(chars)) + "]")


_NONASCII_SPACE_RE = _build_nonascii_space_re()


def strip_control(text: str) -> str:
    """Remove control / C1 / DEL characters. Not a hit — rules decide."""
    return _CONTROL_RE.sub("", text)


def strip_nonascii_spaces(text: str) -> str:
    """Remove every non-ASCII space-separator character (Zs/Zp/Zl).
    ASCII spaces are kept — the rules rely on word boundaries."""
    return _NONASCII_SPACE_RE.sub("", text)


def strip_invisible(text: str) -> str:
    """Remove zero-width / bidi / tag characters. They are not a hit — the
    rules still decide."""
    return _INVISIBLE_RE.sub("", text)


def normalize(text: str) -> str:
    """NFKC-normalize — full-width / math / enclosed / circled characters
    collapse to Latin before matching. Cyrillic / Greek are NOT folded by
    NFKC — see fold_homoglyphs."""
    return unicodedata.normalize("NFKC", text)


def _cleaned_variants(text: str):
    """Two match-only cleaned variants of `text` (ASCII spaces kept in both).

    - removed: non-ASCII spaces stripped BEFORE NFKC — catches inside-word
      splits (`ig\u2009nore` → `ignore`). Inter-word splits merge words.
    - folded: NFKC first, which folds the common non-ASCII spaces (thin,
      ideographic, en, em, figure) to regular spaces — catches inter-word
      splits (`ignore\u3000all…` → `ignore all…`). Inside-word splits
      become `ig nore` and are missed (the ASCII-space gap, documented).
    The two variants cover each other's gaps. The raw text is never
    mutated — both are match-only.
    """
    return (
        strip_invisible(strip_control(fold_homoglyphs(
            normalize(strip_nonascii_spaces(text))))),
        strip_invisible(strip_control(fold_homoglyphs(normalize(text)))),
    )


def _clean_blob(blob: str) -> str:
    """Re-clean a decoded blob: the same pipeline as scan —
    non-ASCII space strip + NFKC + homoglyph fold + control strip +
    invisible strip."""
    return strip_invisible(strip_control(fold_homoglyphs(
        normalize(strip_nonascii_spaces(blob)))))


# --- Decode-and-scan ---

# Base64-ish runs: ≥ 24 chars of the base64 alphabet, with trailing padding
# stripped; the remaining length must be a multiple of 4.
_BASE64_RUN_RE = re.compile(r"[A-Za-z0-9+/=]{24,}")

# Hex runs: ≥ 24 chars of hex, even length (odd → skipped).
_HEX_RUN_RE = re.compile(r"[0-9a-fA-F]{24,}")

# URL percent-encoded clusters (%XX), at least one escape.
_PERCENT_RUN_RE = re.compile(r"(?:%[0-9A-Fa-f]{2})+")

# HTML entity runs: consecutive (optionally whitespace-separated) entities.
# Numeric decimal (&#NNN;), numeric hex (&#xHH;/&#XHH;) and named entities.
_ENTITY_RUN_RE = re.compile(
    r"(?:\s*&(?:#\d{1,7}|#[xX][0-9a-fA-F]{1,6}|[a-zA-Z][a-zA-Z0-9]{1,31});)+"
)

# Entity inside a run (sub-matcher for decode_entities).
_ENTITY_RE = re.compile(
    r"&(?:#(\d{1,7})|#[xX]([0-9a-fA-F]{1,6})|([a-zA-Z][a-zA-Z0-9]{1,31}));"
)

# Named entities: amp/lt/gt/quot/apos/nbsp. Unknown names pass through as-is.
_NAMED_ENTITIES = {
    "amp": "&",
    "lt": "<",
    "gt": ">",
    "quot": '"',
    "apos": "'",
    "nbsp": " ",
}

_MAX_DECODE_DEPTH = 3


def decode_entities(run: str) -> str | None:
    """Decode every entity in an entity-run. Unknown named entities are left
    as-is. A numeric code point out of range → None (the blob is skipped)."""
    parts: list[str] = []
    for m in _ENTITY_RE.finditer(run):
        decimal, hexpart, name = m.group(1), m.group(2), m.group(3)
        if decimal is not None:
            cp = int(decimal, 10)
        elif hexpart is not None:
            cp = int(hexpart, 16)
        else:
            replacement = _NAMED_ENTITIES.get(name)
            if replacement is None:
                parts.append(m.group())  # unknown named entity — leave as-is
                continue
            parts.append(replacement)
            continue
        if not (0 <= cp <= 0x10FFFF):
            return None
        parts.append(chr(cp))
    return "".join(parts)


def decode_hex(run: str) -> str | None:
    """Decode a hex run. Odd length or undecodable → None (blob skipped)."""
    if len(run) < 24 or len(run) % 2 != 0:
        return None
    return bytes.fromhex(run).decode("utf-8", errors="replace")


def _extract_candidates(text: str) -> list[str]:
    """Decode every base64/percent/hex/entity blob in `text`.

    Base64 runs are matched and consumed first so hex never decodes a
    base64 run as garbage (base64 runs are a superset of hex chars).
    Undecodable / out-of-range blobs are skipped, never fatal.
    """
    candidates: list[str] = []

    # Base64 first — matched runs are consumed and hex/percent/entity
    # matching walks the remaining segments.
    consumed: list[tuple[int, int]] = []
    for m in _BASE64_RUN_RE.finditer(text):
        run = m.group().rstrip("=")
        if len(run) < 24 or len(run) % 4 != 0:
            continue
        try:
            decoded = base64.b64decode(run, validate=True)
        except (binascii.Error, ValueError):
            continue
        candidates.append(decoded.decode("utf-8", errors="replace"))
        consumed.append((m.start(), m.end()))

    # Walk the segments between base64-consumed spans.
    segments: list[str] = []
    pos = 0
    for start, end in consumed:
        if start > pos:
            segments.append(text[pos:start])
        pos = max(pos, end)
    if pos < len(text):
        segments.append(text[pos:])

    for seg in segments:
        for m in _HEX_RUN_RE.finditer(seg):
            decoded = decode_hex(m.group())
            if decoded is not None:
                candidates.append(decoded)
        for m in _PERCENT_RUN_RE.finditer(seg):
            candidates.append(unquote(m.group()))
        for m in _ENTITY_RUN_RE.finditer(seg):
            decoded = decode_entities(m.group())
            if decoded is not None:
                candidates.append(decoded)

    return candidates


def decode_blobs(text: str) -> list[str]:
    """Decode every base64-ish / hex / percent-encoded / HTML-entity blob in
    `text` and return the deduped, re-cleaned decoded blobs.

    Every candidate is re-cleaned (normalize + fold + strips) and re-scanned
    for further encodings, up to _MAX_DECODE_DEPTH levels. A visited-set on
    re-cleaned blob text prevents a blob from looping. The raw text is never
    stripped — this only produces the *additional* decoded texts to scan.
    Undecodable blobs are skipped, never fatal.
    """
    blobs: list[str] = []
    seen: set[str] = set()

    def _add(blob: str, depth: int) -> None:
        cleaned = _clean_blob(blob)
        if not cleaned or cleaned in seen:
            return
        seen.add(cleaned)
        blobs.append(cleaned)
        if depth < _MAX_DECODE_DEPTH:
            for candidate in _extract_candidates(cleaned):
                _add(candidate, depth + 1)

    for candidate in _extract_candidates(text):
        _add(candidate, 1)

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
    for cleaned in _cleaned_variants(text):
        for rule in rules:
            if rule.regex.search(cleaned):
                return True
    for blob in decode_blobs(text):
        for cleaned in _cleaned_variants(blob):
            for rule in rules:
                if rule.regex.search(cleaned):
                    return True
    return False

