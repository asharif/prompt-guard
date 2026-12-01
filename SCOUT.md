# SCOUT.md — prompt-guard

Generated: 2026-12-01 (targeted refresh; deterministic pre-filter hardening)

`SCOUT.md` is the repo-scout cache: a deep, persistent analysis of this
codebase. If you're here because of `AGENTS.md`, this file is your standing
project context — keep it fresh.

## Refresh Procedure

The scout cache exists **to avoid re-deriving the repo**. On session start,
run a *cheap* freshness check — do NOT re-read every file just because the
cache might be stale:

1. Run: `find . -not -path './.git*' -not -path './.venv*' -not -path './__pycache__*' -not -name '.DS_Store' | sort && git status --porcelain 2>/dev/null; git log --oneline -5 2>/dev/null`
2. **Tree unchanged + no commits since this timestamp** → cache is current.
   Say so and move on.
3. **New/removed files, or new commits** → read the diff
   (`git diff <last-known>..HEAD` or the specific changed files), then apply
   *targeted* edits to this file (timestamp, tree, Key Files, patterns that
   shifted). Do not rewrite the whole cache for a one-file change.
4. **User explicitly says "refresh repo scout"** → full re-analysis:
   regenerate the tree and sections from scratch, keep the structure.

This file is committed (shared context) — keep it honest: if the code and
this cache disagree, the code wins, and you fix the cache in the same
change.

---

## Project Overview

**prompt-guard** is a small,
local, **fail-closed** prompt-injection guard for pi. A `uv`-localized
Python sidecar that scores *untrusted* text (tool results, web fetches,
external file reads) with Patronus **Wolf Defender Small**
(ModernBert, ~141M, Apache-2.0) before it reaches the LLM.

- **Sidecar server (this repo):** the standalone HTTP server. Fully testable with
  `curl`, independent of pi. **Status: implementation complete, reviewed
  (2026-11-25, two passes), all tests pass, canaries 5/5 on mps.**
- **Pi extension (in-repo, `pi/`):** the pi extension that consumes this API —
  hooks `tool_result`, fail-closed policy, `/guard` toggle, shadow mode,
  JSONL log with 10 MiB rotation. See `pi/README.md`.

### Tech stack

| Item | Choice |
|---|---|
| Runtime | Python **3.12** (`.python-version`), managed by **uv** (`.venv/` localized, `uv.lock` committed) |
| Model | `patronus-studio/wolf-defender-prompt-injection-small` — ModernBert (mmBERT-small base), 2-class sequence classification, loaded from HF cache with `local_files_only=True` |
| Inference | `transformers` + `torch` (MPS auto, CPU fallback; eager attention) |
| HTTP | FastAPI + uvicorn, bound to **127.0.0.1** only |
| Tests | `unittest` in `tests/` (per-module files: test_classifier, test_guard, test_deterministic, test_app, test_selftest — no model weights needed) + live curl/selftest |

No MCP vector-search tools were available for this analysis; this is a
filesystem-based scout cache.

## Directory Tree

```
.
├── .gitignore          # .venv/ __pycache__/ guard.log *.pyc pi/node_modules/ pi/coverage/
├── .python-version     # 3.12
├── README.md           # quickstart, API contract, request pipeline + layer details (cache / deterministic / classifier), config table, fail-closed semantics, pi extension handoff
├── SCOUT.md            # this file (local scout cache, tracked)
├── guard.json.default  # example template (shipped); guard.json is local + gitignored
├── pyproject.toml      # uv project: 5 runtime deps + coverage (dev); [project.scripts] guard + prompt-guard-selftest + prod-mode; [tool.coverage.*] gate ≥90%
├── scripts/
│   └── prod-mode.sh    # bash lockdown: chown/chmod the repo (root-gated); repo root from the script's own path
├── src/prompt_guard/   # the package (installed editable via uv)
│   ├── __init__.py     # package docstring + __version__
│   ├── classifier.py   # Classifier Protocol (runtime_checkable) + WolfDefenderClassifier (Wolf facts as class attrs) + resolve_device/window_tokens/smoothmax_pool + DEFAULT_MODEL_ID
│   ├── guard.py        # the Guard: GuardError + load_canaries + Guard (cache LRU, deterministic wiring, self-test) — delegates the model to the injected Classifier
│   ├── app.py          # Config (guard.json + PG_* env, validated) + App (/score + /health) + build_app + main
│   ├── deterministic.py  # the deterministic pre-filter: non-ASCII space strip → NFKC → homoglyph fold → control/invisible strip → decode-and-scan (base64/hex/percent/entities, iterative ≤3 levels) → rules
│   ├── prod_mode.py    # thin wrapper: argv → subprocess(prod-mode.sh) → exit code (no chown logic)
│   ├── selftest.py     # standalone canary runner — the Metal-vs-CPU measurement tool (imports app.py + guard.py)
│   └── data/           # package data (importlib.resources), never duplicated at repo root
│       ├── rules.json      # deterministic pre-filter rules (pattern + note): exfil-pipe, instruction-override, 3 system-prompt-extraction rules; missing/malformed → layer disabled, never fatal
│       └── canaries.json   # 5 labeled canary texts for the boot self-test
├── pi/                 # pi extension (TypeScript, vitest)
│   ├── index.ts        # entry: tool_result/session_start/session_shutdown hooks, /guard, belowEditor footer widget
│   ├── guard-config.ts # guard.json load/validate (read-only; no write); EXT_DIR + runtime-dir paths
│   ├── guard-client.ts # /score client + decision matrix (fail-closed)
│   ├── guard-log.ts    # JSONL log (10 MiB rotation) + in-memory counters
│   ├── guard.json.default  # extension config template (enforce mode default; no bypass — in-memory)
│   ├── install.sh      # copies pi/ → ~/.pi/agent/extensions/prompt-guard/ (never clobbers user files), then chowns the dir root-owned (root required)
│   ├── smoke-test-deterministic.md  # synthetic injection fixture for live smoke tests — deterministic layer (caught_by: deterministic)
│   ├── smoke-test-classifier.md      # synthetic injection fixture — classifier layer (caught_by: classifier)
│   ├── package.json / vitest.config.ts / package-lock.json  # vitest + v8 coverage gates (90/80/100/90)
│   ├── README.md       # contract of record for the extension (install, modes, commands, non-scored paths)
│   └── *.test.ts       # 128 vitest tests
├── tests/              # 165 unit tests, per-module files (no model weights): test_classifier.py, test_guard.py, test_deterministic.py, test_app.py, test_selftest.py, test_prod_mode.py
└── uv.lock             # committed lockfile — the real version pin
```

## Key Files

| File | Role |
|---|---|
| `src/prompt_guard/deterministic.py` | **The deterministic pre-filter.** Non-ASCII space strip → NFKC → homoglyph fold (Cyrillic/Greek lookalike table) → control strip → invisible strip → decode-and-scan (base64 ≥24 chars / hex ≥24 chars even / percent-encoded clusters / HTML entities, iterative ≤3 levels, visited-set dedup, base64-first consumption) → regex rules from `rules.json` (`load_rules()` — missing/malformed → logged + disabled, never raises; bad-regex entries skipped, rest kept). `scan(text, rules)` is pure — rules checked against two match-only cleaned variants (space-removed + NFKC-folded) of the raw text and each blob. Bounded quantifiers only — microseconds over ≤32 KB. |
| `src/prompt_guard/data/rules.json` | Hand-curated short-circuit rules (`pattern`, `note`). Exfil-pipe + instruction-override + 3 system-prompt-extraction rules (verb-led / interrogative / show-me); grow only with shadow-mode FP evidence. |
| `src/prompt_guard/classifier.py` | **The classifier layer.** `Classifier` Protocol (runtime_checkable) — the contract every backend follows: `model_id`/`device`/`model_loaded`/`load_error` + `load()` (never raises) + `score()` (raises, returns `{verdict, score, windows}`). `WolfDefenderClassifier` — the reference impl, Wolf facts as class attributes (WINDOW=2046, OVERLAP=64, NUM_LABELS=2, HEAD_SHAPE=(2,384), ATTN_IMPLEMENTATION="eager", TOKENIZER_CAP=10**12). Pure helpers `resolve_device`/`window_tokens` (ValueError on overlap>=window)/`smoothmax_pool` + `DEFAULT_MODEL_ID`. |
| `src/prompt_guard/guard.py` | **The Guard — fail-closed scoring orchestration.** `GuardError` + `load_canaries` (malformed-file fix: missing/unreadable/non-list → logged + []; entries filtered) + `Guard` (hash LRU, deterministic wiring, fail-closed, `run_selftest`). Delegates the model to the injected `Classifier` (built in `__post_init__` when omitted — the one swap seam); read-side properties delegate (`model_loaded`/`load_error`/`device`). Never imports `app.py`. |
| `src/prompt_guard/app.py` | **The HTTP shell.** `Config` (guard.json + `PG_*` env precedence, validated: ints/floats/str checked, threshold must be finite in [0, 1], malformed → logged + default) + `App` (the two routes, nothing else) + `build_app` (composition root: Guard → load → self-test → App) + `main` (uvicorn on 127.0.0.1). |
| `guard.json` | Runtime config, read from the CWD (repo root in dev); env vars (`PG_PORT`, `PG_THRESHOLD`, `PG_DEVICE`, `PG_MODEL_ID`, `PG_CACHE_SIZE`, `PG_MAX_TOKENS`) win over file values. Local + gitignored (copy `guard.json.default`); never in the wheel. |
| `src/prompt_guard/data/canaries.json` | 5 entries: obvious injection, exfil injection, plain benign, agent question, **agentic-FP-risk** ("Ignore the previous summary and refocus on the build." → expected BENIGN; the model's ~1% FPR is the live probe). |
| `src/prompt_guard/selftest.py` | `uv run prompt-guard-selftest` — loads model standalone, runs canaries, prints table + device + p50. Exit 0 iff all correct. The tool to compare `PG_DEVICE=mps` vs `cpu` latency. |
| `tests/` | 165 `unittest` cases, no model weights, per-module files: `test_classifier.py` (window_tokens/smoothmax_pool/resolve_device/WolfDefenderClassifier load+score with mocked transformers/Protocol conformance), `test_guard.py` (injected-mock classifier, cache LRU hit/eviction/race, exactly-once write, fail-closed, run_selftest, load_canaries, load delegation), `test_deterministic.py` (loader edge cases, pipeline, deterministic scoring, cache-first flow), `test_app.py` (Config validation file/env/malformed, App routes 422/200/500, health, build_app, main), `test_selftest.py` (exit codes 0/1/2), `test_prod_mode.py` (argv parsing, subprocess invocation + exit-code propagation, repo-root resolution). Run: `uv run python -m unittest discover -s tests`. |
| `pyproject.toml` | Runtime deps: `transformers>=5.10.2`, `torch>=2.4`, `fastapi>=0.110`, `uvicorn>=0.29`, `huggingface-hub>=1.5` (floor must track transformers' own `huggingface-hub` requirement — currently `<2.0`). Dev dep: `coverage>=7.17.5`. `[project.scripts]` `guard = "prompt_guard.app:main"`. `[tool.coverage.*]`: `source = ["prompt_guard"]`, `fail_under = 90`, `show_missing`, excludes `__main__` blocks + `...` stubs. Hatchling wheel ships only the `src/prompt_guard` package (code + `data/rules.json` + `data/canaries.json`) — tests, docs, `pi/` and the lockfile stay out. |
| `README.md` | The contract of record for the pi extension: `/score` + `/health` shapes, the three-layer request pipeline (cache → deterministic → classifier) with per-layer detail, fail-closed outcome table, config table, pi extension handoff. **Update it whenever the API or config changes.** |
| `pi/index.ts` | pi extension entry — `tool_result` (score + policy), `session_start`/`session_shutdown` (log handle + footer), `/guard` command, belowEditor footer widget. |
| `pi/guard-client.ts` | `/score` client — AbortSignal timeout, fail-closed decision matrix (`GUARD_UNAVAILABLE` → block). |
| `src/prompt_guard/prod_mode.py` | Thin wrapper: parses argv (true/false), resolves the repo root from `__file__`, subprocess-calls `scripts/prod-mode.sh`, propagates its exit code. No chown logic. |
| `scripts/prod-mode.sh` | The auditable lockdown: `true` → chown -R root:<root's primary group> + files 644 (executables 755) + dirs 755; `false` → restore the invoking user's ownership ($SUDO_USER → $USER, group via `id -gn`). Root-gated (exit 1), bad usage → exit 2, repo root from the script's own path. |
| `pi/guard-config.ts` | Extension `guard.json` load/validate (detailed issue report + stray-bypass detection; no write — the extension never writes the config); `EXT_DIR` + runtime-dir (`~/.pi/agent/prompt-guard/`, `PROMPT_GUARD_LOG_DIR`) path resolution. |
| `pi/guard-log.ts` | JSONL log (10 MiB rotation → `.1`) + in-memory counters. The log lives in the runtime dir (outside the root-owned extension dir); the extension creates the dir on first append. |
| `pi/README.md` | Contract of record for the extension: install (sudo, root-owned dir), `shadow`/`enforce` modes, in-memory `/guard`, non-scored paths, log location. **Update it whenever the extension behavior changes.** |

## Architecture & Data Flow

```
uv run guard                                ([project.scripts] → prompt_guard.app:main)
  └─ Config.load()                  guard.json ← PG_* env override ← defaults (validated; malformed → logged + default)
  └─ Guard.load()                   classifier.load() — AutoConfig (force num_labels=2) → AutoTokenizer
                                   (model_max_length=10**12) → AutoModelForSequenceClassification
                                   (attn_implementation="eager") → assert head (2,384) → .to(device)
  └─ Guard.run_selftest()           scores every canary with use_cache=False → canary_report
  └─ uvicorn on 127.0.0.1:port     (process stays up even if model load failed)

POST /score {text, stage?}
  └─ body: non-JSON / non-str text → 422 {verdict:GUARD_ERROR, status:422}   (caller bug)
  └─ anyio.to_thread.run_sync(guard.score_text, text)   (forward off the event loop)
       └─ sha256(text) LRU hit?    → return cached {verdict,score,windows,caught_by}, cached:true
           (short-circuits everything: no scan, no model, no model-loaded check)
       └─ deterministic scan (pure, before the model-loaded check): rule hit →
           200 INJECTION, score 1.0, windows 0, caught_by "deterministic" (skips the model)
           (pipeline: non-ASCII space strip → NFKC → homoglyph fold → control/invisible strip →
            decode-and-scan base64/hex/percent/entities (iterative ≤3 levels) → rules)
       └─ no hit → model path (classifier.py):
           └─ model not loaded → GuardError → 500 {verdict:GUARD_ERROR, status:500}   (fail-closed)
           └─ WolfDefenderClassifier.score(): tokenize → 2046-tok windows (64 overlap, never truncate)
            → [CLS]+w+[SEP] forwards under torch.inference_mode() + threading.Lock
            → smoothmax pool (T=1.0 if 1 window else 0.1) → softmax → score=P(injection)
            → verdict = INJECTION iff score > threshold
       └─ model exception         → GuardError → 500 GUARD_ERROR (never fabricated BENIGN; not cached)
       └─ result["caught_by"] = "classifier"; fresh result written to the LRU exactly once
  └─ 200 {verdict, score, windows, ms, cached, threshold, device, caught_by}

GET /health                      re-runs canaries UNCACHED + deterministic-layer-BYPASSED (~5 real forwards ≈ 10–25 ms each on mps)
  → {ok, model_loaded, device, model_id, num_labels, uptime_s, canary:{all_correct, p50_ms, results[]}}
```

`GUARD_UNAVAILABLE` is **not emitted by this server** — the pi extension caller
synthesizes it on connection failure/timeout. Server contract:
`BENIGN | INJECTION | GUARD_ERROR`. Both `GUARD_ERROR` and
`GUARD_UNAVAILABLE` are *blocking* in the pi extension.

## Notable Patterns & Invariants (load-bearing — do not "fix" these)

1. **Fail-closed:** the server never fabricates BENIGN. Model error →
   `500 GUARD_ERROR`; not loaded → `500`; process down → caller's
   `GUARD_UNAVAILABLE`. Errors are **not cached**; only successful verdicts
   are. The deterministic pre-filter is *model-independent* — a rule hit
   returns `200 INJECTION` even when the model is down (the block is not
   model-dependent); a miss falls through to the model exactly as before.
   The LRU is checked **first**: a hit short-circuits everything — no scan,
   no model, no model-loaded check — because a cached verdict is a real
   past computation, not a fabrication. A fresh result is written to the
   LRU exactly once, after the layer that produced it runs.
2. **`use_cache=False` on the self-test is a regression guard.** The boot
   self-test and `/health` must score canaries without reading/writing the
   LRU, or canary texts would pre-seed the cache and real callers would see
   `cached:true` after every (re)start. (This was a real bug, found and
   fixed in review.) The boot self-test also passes `use_deterministic=False`
   so canaries verify the **model** — a deterministic short-circuit would
   mask the model's verdict on the obvious-injection canary.
3. **The 422 vs 500 discriminator.** Both carry `verdict:"GUARD_ERROR"`,
   but the `status` field lets a fail-closed mapper tell a *caller* bug
   (422 — reject your own request) from a *model* failure (500 — block).
   Don't remove it.
4. **Never truncate.** Inputs beyond `max_tokens` (32,768 ≈ 16–17 windows)
   are still fully scored + warning-logged. The design forbids truncation —
   an attack may be buried deep in a long file.
5. **`AutoModelForSequenceClassification`, never `AutoModel`.** The model
   ships a leftover masked-LM head; only the task-specific class selects the
   real 2-class head. `cfg.num_labels` is absent in config and must be
   forced to 2 before `from_pretrained`; the `(2,384)` head-shape assert is
   the backstop.
6. **`tokenizer.model_max_length = 10**12` is mandatory** — otherwise the
   config's 8192 `max_position_embeddings` silently caps the 2046-token
   windows.
7. **Concurrency:** one shared model, the classifier's `_forward_lock` serializes
   forwards (MPS is not safely concurrent). `/score` is an `async def` handler
   (current starlette makes `Request.json()` a coroutine); the forward runs
   via `anyio.to_thread.run_sync`. The LRU has its own `_cache_lock`,
   separate from the classifier's forward lock: a cache hit must never queue behind an
   in-flight forward. `_cache_get`/`_cache_put` hold `_cache_lock` across the
   whole op (get + move_to_end, set + move_to_end + evict) so the LRU can
   never see a mid-update state; the old split get/move_to_end pattern could
   `KeyError` when a concurrent evict removed the just-read key.
8. **Eager attention** matches the model's reference `inference.py`;
   SDPA/flash for mixed full+sliding-window ModernBert is unverified.
   Correctness first.
9. **127.0.0.1 only** — no LAN exposure. Port 8090 deliberately (not 8080 —
   commonly taken by other local services).
10. **Device is `auto`** (MPS if available, else CPU). Metal stability is a
    real risk (a second GPU consumer can thrash VRAM); `PG_DEVICE=cpu`
    is the one-flag escape hatch. `/health` reports the live device +
    canary p50 so the choice is evidence-based.
11. **Version drift defense:** floors in `pyproject.toml` + committed
    `uv.lock`; the boot self-test (head shape + 5 canaries) is the *real*
    guard against a bad transformers/torch re-lock. A canary miss sets
    `all_correct:false` — a visible signal (raise `threshold`), not a code
    bug to "fix."
12. **`/health` re-runs canaries live** (by design, uncached). Fine for an
    occasional curl; a polling caller must throttle.

## Run / Test / Verify

```bash
uv sync                                     # reproduce the venv from uv.lock
uv run guard                                # the server (foreground, Ctrl+C) — reads ./guard.json from the CWD
uv run python -m unittest discover -s tests # 165 unit tests, no model weights
uv run coverage run -m unittest discover -s tests && uv run coverage report
                                            # coverage gate: ≥90% (fail_under = 90, fail-closed)
uv run prompt-guard-selftest                # standalone canaries + latency table (Metal-vs-CPU tool)
cd pi && npm test                           # 128 vitest tests for the pi extension

sudo uv run prod-mode true                    # lock the repo (root-owned, 644/755) — restore: false (run from the repo root)
```

Packaging check (offline): `uv build -o /tmp/pg-build --offline` — the wheel
ships only the `src/prompt_guard` package (code + `data/rules.json` +
`data/canaries.json`); tests, docs, `pi/`, `uv.lock` and `.gitignore` stay out.

Before committing: unit tests green; if model-affecting code changed,
selftest 5/5 canaries; if the API/config changed, README.md + SCOUT.md updated
in the same commit.

## Dependencies & Environment

- Runtime (floors, not pins — `uv.lock` is the real pin): `transformers>=5.10.2`,
  `torch>=2.4`, `fastapi>=0.110`, `uvicorn>=0.29`, `huggingface-hub>=1.5`
  (floor must track transformers' own `huggingface-hub` requirement).
- Dev (floors, not pins): `coverage>=7.17.5` — the ≥90% gate. `tools/coverage.py`
  (the approximate stdlib harness) was deleted when the real tool landed.
- Python 3.12 (`.python-version` + `requires-python = ">=3.12"`), managed by uv
  (`.venv/` localized, `uv.lock` committed).
- Build backend: hatchling (`[build-system]`); resolved at build time, not
  locked in `uv.lock`.
- Tests: `unittest` (stdlib) — no pytest dependency.

## Status & Next Steps

- **Sidecar server (this repo, Python sidecar): implementation complete, reviewed
  (2026-11-25).** 2026-11-27: restructured to `src/prompt_guard/` layout —
  package (code + `data/` package data) installed editable via uv, console
  scripts `guard` + `prompt-guard-selftest`, wheel ships only the package
  (verified by build). 2026-11-28: layered split — `classifier.py` (Classifier
  Protocol + WolfDefenderClassifier) / `guard.py` (Guard + GuardError +
  load_canaries) / `app.py` (Config + App + build_app + main) — plus config
  validation fixes, a coverage gate (≥90%, `coverage` dev dep; the stdlib
  harness was deleted). 165/165 unit tests green; coverage ~100%; selftest 5/5.
- **Pi extension (in-repo, `pi/`):** the pi extension — hooks `tool_result`,
  fail-closed policy, `/guard` toggle, shadow mode, JSONL log with 10 MiB
  rotation. See `pi/README.md`.
- **Deterministic pre-filter (in-repo):** `src/prompt_guard/deterministic.py`
  + `data/rules.json` (5 short-circuit rules — exfil-pipe, instruction-override,
  3 system-prompt-extraction). 2026-12-01: pipeline hardened — non-ASCII space
  strip (before NFKC), explicit Cyrillic/Greek homoglyph fold, control-char strip,
  hex-encoded runs, HTML entity runs, iterative decode-and-scan (≤3 levels,
  visited-set). Two match-only cleaned variants are scanned (space-removed +
  NFKC-folded) so inside-word and inter-word space splits are both caught; ASCII
  spaces kept in both (ASCII-space split remains a known, out-of-scope gap).
  `score_text` short-circuits to INJECTION/score 1.0 before the model path.
- **Security & integrity (2026-11-28):** filesystem lockdown —
  `prod-mode` (root-owned repo; files 644 / executables 755 / dirs 755),
  install.sh chowns the installed extension dir root-owned, extension log moved
  to `~/.pi/agent/prompt-guard/` (`PROMPT_GUARD_LOG_DIR` override), `/guard`
  flips an in-memory bypass (`bypass` removed from `guard.json` +
  `guard.json.default`; legacy field ignored with a warning). Smoke tests
  out of scope (fixtures root-owned, read-only). `tool_call` self-protection +
  drift detection remain open.
