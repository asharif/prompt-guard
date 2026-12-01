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
├── deterministic.py    # the deterministic pre-filter (NFKC → invisible strip → decode-and-scan → rules)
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

## Scoring protocol

Ported from the model's reference `inference.py`: the text is tokenized
(no truncation — `model_max_length` is set high and our own 2046-token
window loop bounds work), tiled into **2046-token windows with 64-token
overlap**, each window forwarded under `torch.inference_mode()` behind a
serialization lock, then pooled with **smoothmax** (T = 1.0 for one window,
0.1 for many — identical to the reference) into `P(injection)`.
`verdict = INJECTION` iff `score > threshold`.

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
