# AGENTS.md — prompt-guard

Instructions for AI agents working in this repository.

## Project knowledge: SCOUT.md

`SCOUT.md` in this directory is the repo-scout cache — a deep analysis of
the codebase (architecture, data flow, invariants, run/test recipes).

- **Refer to it as needed**, not dogmatically: read the relevant section
  before non-trivial work — e.g. the invariants before touching `src/prompt_guard/guard.py`,
  the data flow before changing an endpoint, the run recipes before testing.
  One-off trivia (a constant's value, a file's existence) is a `grep` away;
  don't pay the cache's token cost for that.
- It is cached analysis, not the source of truth — if it disagrees with the
  code, the code wins, and you update `SCOUT.md` in the same change.
- If it goes stale (big structural change, it's missing, or looks wrong),
  refresh it with the **repo-scout skill** (it defines its own
  targeted-refresh vs full-regeneration protocol), keeping the same
  structure and sections.

## The one-paragraph version

A local, **fail-closed** prompt-injection guard for pi: a `uv`-localized
Python 3.12 sidecar (`src/prompt_guard/`) that scores untrusted text with Patronus
Wolf Defender Small (ModernBert, 141M) and serves `POST /score` +
`GET /health` on 127.0.0.1:8090. The package is split by layer:
`classifier.py` (the pluggable `Classifier` backend — `WolfDefenderClassifier`),
`guard.py` (the fail-closed scoring orchestration + self-test), `app.py`
(Config + App + build_app + main), `deterministic.py` (the model-independent
pre-filter). Phase 2 (the pi extension, in `pi/`) consumes
this API. See `SCOUT.md` for the full picture, `README.md` for the API
contract (server), `pi/README.md` for the extension.

## Hard rules (the invariants — do not "fix" or simplify these)

1. **Fail-closed:** never fabricate `BENIGN`. Model error → `500
   GUARD_ERROR`; errors are never cached. `GUARD_UNAVAILABLE` is the
   Phase-2 caller's synthesis, not this server's.
2. **Never truncate** — inputs beyond `max_tokens` are fully scored and
   warning-logged (an attack may be buried deep in a long file).
3. **`AutoModelForSequenceClassification` + forced `num_labels=2` +
   `(2,384)` head assert + `model_max_length=10**12` + eager attention.**
   Any of these is load-bearing (wrong-head / silent-cap bugs) — they live
   in `classifier.py` (`WolfDefenderClassifier`); a new backend re-states
   them, it does not edit the Guard.
4. **Self-test uses `use_cache=False`** — canaries must not pre-seed the
   LRU (real callers must not see `cached:true` on canary text after a
   restart).
5. **Keep the 422 vs 500 `status` discriminator** on `GUARD_ERROR`
   responses — it's how a fail-closed mapper tells a caller bug from a
   model failure.
6. **127.0.0.1 binding only.** No LAN exposure.
7. **`README.md` is the contract of record** for the Phase-2 consumer —
   update it in the same change that alters the API or config.
8. **Dep floors, not pins** — `uv.lock` is the real pin; the floors only
   bound a fresh re-lock. `huggingface-hub`'s floor must track
   transformers' own requirement.

## Run / test

```bash
uv sync                    # reproduce the venv from uv.lock
uv run guard               # the server (foreground, Ctrl+C)
uv run python -m unittest discover -s tests   # 133 unit tests, no model weights
uv run coverage run -m unittest discover -s tests && uv run coverage report
                                              # coverage gate: ≥90% (fail_under = 90)
uv run prompt-guard-selftest  # canaries + latency (Metal-vs-CPU tool)
cd pi && npm test          # 128 vitest tests for the pi extension
```

Before committing: unit tests green; if model-affecting code changed,
`prompt-guard-selftest` 5/5 canaries; if the API/config changed, `README.md` +
`SCOUT.md` updated in the same commit.
