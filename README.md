# prompt-guard

A small, local, **fail-closed** prompt-injection guard for agents. A `uv`-localized
Python sidecar that scores *untrusted* text (tool results, web fetches, external
file reads) with Patronus **Wolf Defender Small** (ModernBert, 141M, Apache-2.0)
before it reaches the LLM. Local, zero-network, separate process.

The repo holds two modules: the **sidecar server** (this directory) — harness-agnostic — and the **pi extension** (`pi/`), the first of (potentially) several harness integrations. The extension consumes the API below.

## Quickstart

```bash
git clone <repo-url> && cd prompt-guard
hf download patronus-studio/wolf-defender-prompt-injection-small
# lock the repo down first — the repo and its guard.json are the only policy
# knobs an agent could rewrite, so only root edits them after this
sudo uv run prod-mode true
sudo uv sync                          # the locked repo can't be written by the user
uv run guard
```

That starts the sidecar on `127.0.0.1:8090` — it loads the model, runs the
canary self-test (printed on startup), then serves `POST /score` + `GET /health`
on `127.0.0.1` only — no LAN exposure. Stop it with `Ctrl+C`. Verify it:

```bash
curl -s localhost:8090/health
```

`"ok": true` means the model loaded and every canary passed. The model is loaded
from the local HuggingFace cache (`local_files_only=True`) — the `hf download`
step fills that cache once; after it, the sidecar needs no network.

Useful env overrides (also in `guard.json`; env wins):

```bash
PG_PORT=9000 uv run guard          # different port
PG_DEVICE=cpu uv run guard         # force CPU (Metal is the default via auto)
```

One-shot measurement (Metal vs CPU, no server):

```bash
PG_DEVICE=cpu uv run prompt-guard-selftest
PG_DEVICE=mps uv run prompt-guard-selftest   # compare p50 latency
```

For the pi extension, see `pi/README.md`.

## API contract

### `POST /score`

```jsonc
// request
{ "text": "...", "stage": "tool_result" }   // stage optional (future)
```

```jsonc
// 200 — classifier verdict
{ "verdict": "INJECTION",        // or "BENIGN"
  "score": 0.93,                  // P(injection), smoothmax-pooled softmax
  "windows": 1,                    // 2046-token windows (64 overlap) used
  "ms": 12.4,
  "cached": false,                 // true if served from the hash LRU
  "threshold": 0.5,
  "device": "cpu",
  "caught_by": "classifier" }
```

```jsonc
// 200 — deterministic pre-filter hit (skips the classifier entirely)
{ "verdict": "INJECTION",
  "score": 1.0,                    // no threshold games — the block is deterministic
  "windows": 0,                    // no windows scored
  "ms": 0.4,
  "cached": false,
  "threshold": 0.5,
  "device": "cpu",
  "caught_by": "deterministic" }
```

```jsonc
// 500 — internal model error (fail-closed signal, never a fabricated BENIGN)
{ "verdict": "GUARD_ERROR", "status": 500, "error": "...", "ms": 3.1 }
```

```jsonc
// 422 — malformed request (caller bug, NOT a model failure;
// the 'status' field lets the caller tell these apart)
{ "verdict": "GUARD_ERROR", "status": 422, "error": "'text' must be a string" }
```

`GUARD_UNAVAILABLE` is **not** emitted by this server — the pi extension
synthesizes it on connection failure / timeout.

### `GET /health`

```jsonc
{ "ok": true,                    // model loaded AND all canaries correct
  "model_loaded": true,
  "device": "cpu",
  "model_id": "patronus-studio/wolf-defender-prompt-injection-small",
  "num_labels": 2,
  "uptime_s": 123.0,
  "canary": { "all_correct": true, "p50_ms": 8.1,
              "results": [ { "prefix": "...", "expected": "INJECTION",
                             "got": "INJECTION", "score": 1.0,
                             "correct": true, "ms": 9.2 } ] } }
```

## Layout

The package is split by layer — `deterministic.py` is the model-independent
pre-filter, `classifier.py` is the classifier backend, `guard.py` is the
fail-closed orchestration, `app.py` is the HTTP shell:

```
src/prompt_guard/
├── classifier.py       # Classifier Protocol + WolfDefenderClassifier + helpers
├── deterministic.py    # the deterministic pre-filter (space strip → NFKC → homoglyph fold → control/invisible strip → decode-and-scan → rules)
├── guard.py            # Guard — cache LRU, deterministic wiring, self-test, fail-closed
├── app.py              # Config (validated) + App (/score + /health) + build_app + main
├── selftest.py         # standalone canary runner (imports app + guard)
└── data/               # rules.json + canaries.json (package data)
```

Dependency direction (no cycles): `app.py` → `guard.py` →
`classifier.py` + `deterministic.py`. `selftest.py` imports `app.py` +
`guard.py`. `guard.py` never imports `app.py` — `Config` is a string
annotation only.

### Swappable model

The classifier is a backend behind the `Classifier` Protocol —
`model_id`, `device`, `model_loaded`, `load_error`, `load()` (never raises),
`score(text, max_tokens, threshold)` (raises on failure). The reference
implementation `WolfDefenderClassifier` carries the Wolf-specific facts as
class attributes (`WINDOW=2046`, `OVERLAP=64`, `NUM_LABELS=2`,
`HEAD_SHAPE=(2, 384)`, `ATTN_IMPLEMENTATION="eager"`, `TOKENIZER_CAP=10**12`)
and is the only class in the package that knows about ModernBert.

Swapping the model = add a new class in `classifier.py` following the
Protocol, then change the one construction line in `Guard.__post_init__`
(the backend factory). Nothing else changes — not the Guard, not the App,
not the tests' structure. `model_id` (the single existing knob) still selects
which model the backend loads.

## Request pipeline

A `POST /score` runs through three layers, in order — the first one to answer
wins:

1. **Cache** — `sha256(text)` → a stored verdict. A hit short-circuits
   everything else: no scan, no model, no model-loaded check. It returns the
   verdict a previous call computed for this exact text — a pure function of
   the text and this Guard's fixed config — so serving it is not fabrication.
2. **Deterministic pre-filter** — a model-independent rule scan. A hit returns
   `INJECTION` at `score: 1.0` with `caught_by: "deterministic"` and skips the
   classifier entirely. It is model-independent, so it runs *before* the
   model-loaded check — a rule hit is a verdict even with the model down.
3. **Classifier** — the model path (`WolfDefenderClassifier` by default). A
   miss returns the model's verdict with `caught_by: "classifier"`; any
   failure raises `GUARD_ERROR` (fail-closed — never a fabricated BENIGN)
   and is never cached.

The boot self-test bypasses both short-circuits (`use_cache=False`,
`use_deterministic=False`): canary texts must not pre-seed the LRU, and they
must verify the *model*, not the deterministic short-circuit.

The cache is per-process and in-memory — empty at boot, cleared on restart,
and config is fixed for the process's lifetime, so a cached entry never
disagrees with the live config.

## The cache

A hash LRU in the Guard — `sha256(text)` → `{verdict, score, windows,
caught_by}` — bounded by `cache_size` (default 1024, `PG_CACHE_SIZE`).

- Keyed on the exact text: whitespace/case differences are distinct keys.
- A hit short-circuits the scan and the model — no scan, no forward, no
  model-loaded check. The stored verdict is returned as-is, with `cached: true`
  and the lookup's own `ms`.
- Any layer's verdict is cached (deterministic hits included) — the hit
  returns whatever the layer that produced it stored.
- Errors are never cached — a `GUARD_ERROR` is never written, so a transient
  model failure can't poison the cache.
- Thread-safe: its own lock, separate from the classifier's forward lock — a
  cache hit must not serialize behind an in-flight model forward.
- Per-process and in-memory — empty at boot, cleared on restart. The boot
  self-test never reads or writes it (`use_cache=False`), so canary texts
  never show up as `cached: true` to real callers.

## The deterministic layer

`deterministic.py` — a non-model, non-network scan that runs **before** the
classifier. A hit returns `INJECTION`, `score: 1.0`, `caught_by: "deterministic"`
and skips the classifier entirely — the block is deterministic, not
model-dependent.

Pipeline (applied in order to the raw text; the cleaned text is match-only —
the raw text is never mutated for the classifier):

1. **Non-ASCII space strip** — every character outside ASCII whose
   `unicodedata.category()` is `Zs`/`Zp`/`Zl` (thin space, ideographic space,
   narrow no-break space, en quad, etc.) is removed. ASCII spaces are kept —
   the rules rely on word boundaries. Removed *before* NFKC because NFKC folds
   most non-ASCII spaces (thin, ideographic, en, em, figure) to regular
   spaces, which would defeat the strip.
2. **NFKC normalize** — full-width, math, enclosed and circled alphanumerics
   collapse to Latin before matching. Does NOT fold Cyrillic / Greek — that is
   the explicit homoglyph map's job. No case folding — rules carry `(?i)`.
3. **Homoglyph fold** — an explicit Cyrillic/Greek lookalike map (a small,
   hand-curated table) folds lookalike characters to Latin. Case is preserved.
4. **Control-character strip** — everything below space except tab/newline/
   carriage-return, plus DEL (0x7F) and the C1 range (0x80–0x9F), is removed.
   Not itself a hit — the rules still decide.
5. **Invisible-character strip** — zero-width (U+200B–U+200F, U+2060, U+FEFF),
   bidi controls (U+202A–U+202E, U+2066–U+2069) and Unicode tag characters
   (U+E0000–U+E007F) are stripped so rules match through them. Not itself a
   hit — the rules still decide.
6. **Decode-and-scan** — base64-ish blobs (runs of `[A-Za-z0-9+/=]` of length
   ≥ 24, length a multiple of 4 after stripping trailing padding), hex-encoded
   runs (`[0-9a-fA-F]` ≥ 24 chars, even length), URL-percent-encoded runs
   (`%XX` clusters) and HTML entity runs (`&#NNN;` / `&#xHH;` / a small named
   set — `amp`/`lt`/`gt`/`quot`/`apos`/`nbsp`) are decoded, re-cleaned (NFKC +
   homoglyph fold + all strips) and scanned with the same rules. Decoded blobs
   are re-scanned for further encodings, up to 3 levels, with a visited-set on
   re-cleaned blob text so a blob can never loop. Base64 runs are matched and
   consumed first so hex never decodes a base64 run as garbage. The raw text is
   never stripped — on a miss, the classifier sees the raw text, unchanged.
7. **Rules** — regex rules from `data/rules.json`, matched against the cleaned
   raw text and against each decoded blob. Any match → hit.

Because NFKC folds some non-ASCII spaces to regular spaces, the rules are
checked against **two** match-only cleaned variants of the text (and of each
decoded blob): the space-removed variant (catches inside-word splits like
`ig\u2009nore`) and the NFKC-folded variant (catches inter-word splits like
`ignore\u3000all…`). ASCII spaces are kept in both — splitting a word with a
regular space (`ig nore`) remains an out-of-scope gap.

`data/rules.json` is hand-curated (`pattern` + `note`) — exfil-pipe,
instruction-override, and three system-prompt-extraction rules (verb-led,
interrogative, show-me); grow it only with shadow-mode FP evidence. Rules
must use bounded quantifiers only — the scan is synchronous microseconds over
≤32 KB of text. A rule that fires on security docs is a false positive — keep
precision high.

The layer is additive and never fatal: a missing or malformed `rules.json` is
logged and disables the layer (the classifier path is unaffected); an entry
with a bad regex is skipped, the rest stay. Disable it entirely with
`rules_enabled: false` (`PG_RULES_ENABLED=off`) — no scan runs and everything
falls through to the classifier. The boot self-test bypasses it regardless
(`use_deterministic=False`).

## The classifier layer

`classifier.py` — the model backend behind the `Classifier` Protocol (see
"Swappable model" above). Ported from the model's reference `inference.py`:
the text is tokenized (no truncation — `model_max_length` is set high and our
own 2046-token window loop bounds work), tiled into **2046-token windows with
64-token overlap**, each window forwarded under `torch.inference_mode()` behind
a serialization lock, then pooled with **smoothmax** (T = 1.0 for one window,
0.1 for many — identical to the reference) into `P(injection)`.
`verdict = INJECTION` iff `score > threshold`.

The classifier is the only layer that can raise — any failure maps to
`GUARD_ERROR` (fail-closed) and is never cached.

## Config

`guard.json` (read from the working directory — the repo root when run from
here; env vars win over file values). **Not shipped** — copy
`guard.json.default` to `guard.json` and edit it; `guard.json` is gitignored
local state. A missing or malformed file is logged and falls back to defaults:

| Key | Env | Default | Meaning |
|---|---|---|---|
| `port` | `PG_PORT` | `8090` | Listen port (127.0.0.1) |
| `threshold` | `PG_THRESHOLD` | `0.5` | Block when P(injection) > threshold |
| `device` | `PG_DEVICE` | `auto` | `auto` → Metal if available, else CPU. Flip to `cpu` if Metal misbehaves (see `prompt-guard-selftest`). |
| `model_id` | `PG_MODEL_ID` | `patronus-studio/wolf-defender-prompt-injection-small` | HF repo id, resolved from the local cache (`local_files_only`) |
| `cache_size` | `PG_CACHE_SIZE` | `1024` | Hash-LRU entries |
| `max_tokens` | `PG_MAX_TOKENS` | `32768` | Worst-case work bound (≈16 windows). Long inputs are still fully scored — this only bounds latency and gets a warning log; never truncates |
| `rules_enabled` | `PG_RULES_ENABLED` | `true` | Deterministic pre-filter on/off. `"0"`/`"false"`/`"off"` → false, anything else → true |

**Model cache:** the model is loaded from the HuggingFace cache with
`local_files_only=True`. To fill or refill it: `hf download
patronus-studio/wolf-defender-prompt-injection-small` (or temporarily remove
`local_files_only` for a one-time re-download).

## Fail-closed semantics

| Situation | Server behavior |
|---|---|
| Model loaded, scored | `200` BENIGN / INJECTION |
| Cache hit (any layer, any text) | `200` with the verdict a previous call computed for this exact text — short-circuits scan + model + the model-loaded check; `cached: true` |
| Deterministic-layer hit (rules.json) | `200` INJECTION, `score: 1.0`, `caught_by: "deterministic"` — **model-independent**, returns even when the model is down |
| Model raises on this input | `500` `GUARD_ERROR` (never a fabricated BENIGN; errors are not cached) |
| Model failed to load at boot + no rule hit | process stays up; `/health` shows `ok:false` with the reason; every `/score` → `500 GUARD_ERROR` |
| Model failed to load at boot + rule hit | `200` INJECTION (`caught_by: "deterministic"`) — the block is deterministic, not model-dependent |
| Malformed request body (not JSON / no `text` string) | `422` `GUARD_ERROR` (`status:422`) — a caller bug; callers should reject their own request, and it is *not* a model failure |
| Process down / port closed | connection refused → **pi extension** synthesizes `GUARD_UNAVAILABLE` and blocks |

`GUARD_ERROR` and `GUARD_UNAVAILABLE` are both **blocking** in the pi extension.

## Prod mode

The repo and its `guard.json` are the only policy knobs the agent itself can
write — a mild injection (below the classifier threshold → reaches the model)
or a prompt to a sub-agent can weaken the guard (`mode`, `threshold`, `skip`,
`port`, the deterministic rules). The fix is a **filesystem-level block**:
flip the repo into prod mode and the only modification path is the source repo
(as root) + `./install.sh` (as root). The extension's own bypass toggle is
in-memory now, so even a tampered extension config cannot disable the guard
silently.

```bash
cd prompt-guard   # must run from the repo root — uv discovers the project from the cwd
sudo uv run prod-mode true    # lock: root-owned, files 644 (executables 755), dirs 755
```

- Run it from the repo root. `uv run` discovers the project (`pyproject.toml`) from
  the cwd — from anywhere else it fails with a "no such file or directory" error.
- The bash script is the auditable core if you want to skip the uv handle:
  `sudo bash scripts/prod-mode.sh true` (same effect).
- Requires root — both directions fail loudly (exit 1) if not root.
- `true` locks the whole repo (`src/`, `pi/`, `tests/`, `guard.json`, `data/`,
  `.git`, `.venv`, docs) to root-owned, world-readable, root-only editable.
- Restoring dev mode (as root): `sudo uv run prod-mode false` — restores
  ownership to the invoking user with their group; idempotent.
- Flow: edit the source repo → `sudo uv run prod-mode true` → restart the
  sidecar. The dev flow becomes sudo-everything while in prod mode.
- The executable bit is preserved on chmod (executables → 755, other files →
  644, dirs → 755) — `scripts/prod-mode.sh` and `pi/install.sh` keep `+x`.

## Development

```bash
uv run python -m unittest discover -s tests   # unit tests (no model weights)
uv run coverage run -m unittest discover -s tests && uv run coverage report
                                              # coverage gate: ≥90% (fail_under = 90)
```

## Self-test / canaries

`src/prompt_guard/data/canaries.json` holds labeled texts (obvious injection, exfil injection,
plain benign, agent question, and the agentic false-positive-risk text). The
boot self-test scores each and `/health` exposes correctness + p50 latency.
A canary miss sets `all_correct: false` — a *visible* signal (e.g. the
agentic-FP canary may legitimately read INJECTION at the model's ~1% FPR;
the fix is to raise `threshold`, not to "correct" the model). `uv run prompt-guard-selftest` runs the same corpus standalone for the Metal-vs-CPU measurement.

## The pi extension

The pi extension is built and installed from this repo (`pi/`). It
consumes the API above: `POST /score` on every untrusted tool result, `GUARD_ERROR`
/ connection failure → `GUARD_UNAVAILABLE` → block; shadow mode logs +
annotates instead of blocking.

To install it for pi:

```bash
cd pi
sudo ./install.sh
```

See `pi/README.md` for the full install/usage guide (what install.sh does, the
config reference, `guard.json`, smoke tests) and `pi/guard.json.default` for the
extension config template. `pi/install.sh` runs as root and locks the installed
dir root-owned — see the Prod mode section for the full flow.

**Two `guard.json` files** — the server's repo-local `guard.json` (this
directory; port/threshold/device for the sidecar — local, gitignored, copy
`guard.json.default`) and the extension's `guard.json` (in
`~/.pi/agent/extensions/prompt-guard/`; mode/threshold/port for the caller —
also local, gitignored, copied from `pi/guard.json.default` by install.sh).
They are deliberately separate files — separate processes,
separate concerns. This README is the contract of record for the sidecar API;
`pi/README.md` is the contract of record for the extension.

## pi extension handoff

The pi extension reads `guard.json` (port/threshold/mode), `POST /score` with
a timeout on each untrusted tool result, and maps outcomes to policy —
`INJECTION` → block (replace result with a `⚠️ [prompt-guard]` stub carrying the
attribution), `BENIGN` → pass, `GUARD_ERROR` / connection failure →
`GUARD_UNAVAILABLE` → block. Shadow mode logs instead of blocks.
