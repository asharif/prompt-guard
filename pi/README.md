# prompt-guard — pi extension (Phase 2)

The pi-side extension of the fail-closed prompt-injection guard. It hooks every
`tool_result`, extracts the text, scores it via the prompt-guard sidecar
(see the repo root README), and applies policy.

## Install

```bash
cd pi
sudo ./install.sh
```

This copies the extension to `~/.pi/agent/extensions/prompt-guard/`, creates
`guard.json` from `guard.json.default` (only if missing), runs
`npm install` (only if `node_modules` is missing), and then **locks the
installed dir root-owned** (world-readable — files 644,
executables 755, dirs 755). It must run as root: after the first install the
installed dir is root-owned, so the copy needs root to write. Re-running
updates the code. `guard.json` is **never** clobbered — for a clean reinstall,
`rm -rf ~/.pi/agent/extensions/prompt-guard` and re-run.

The installed dir is a **deployment knob**, not a per-session one: the user
edits `guard.json` via sudo (or re-runs install.sh). The extension reads the
config read-only and never writes it.

## How it works

```
tool_result
  └─ bypass (in-memory /guard flag)? → pass, no call, no log
  └─ skipped by `skip` (exact/glob)?  → pass, log skip/skipped
  └─ no text (image-only)?            → pass, log skip/no-text
  └─ POST /score  {text, stage}  (bounded by timeoutMs)
       ├─ call failed / non-200 / GUARD_ERROR → block (synthesized GUARD_UNAVAILABLE)
       ├─ 200 + score > threshold (our threshold, D3) → block
       └─ otherwise → pass
```

**Modes** (`guard.json`):

- `enforce` (default) — blocks. Content is replaced by a stub, `isError: true`, `details`
  preserved (the user still sees the real output in their terminal) — the guard hides
  content from the *model*, not from the user.
- `shadow` — never blocks. Original content + a `🔎 shadow` annotation
  appended; logged as `decision: "block", action: "annotated"`.

**Fail-closed:** any guard failure (conn refused, timeout, 5xx, malformed)
→ `GUARD_UNAVAILABLE` → block in enforce mode. Errors are never cached by the
server; the client fails closed.

**Threshold** is the extension's own policy (`threshold` in `guard.json`,
default 0.5). The server's verdict is logged for observability but is **not**
the decision input. Strict `>` comparison, matching the server.

## Config (`guard.json` in the extension directory)

| Key | Default | Meaning |
|---|---|---|
| `mode` | `"enforce"` | `"enforce"` (block) or `"shadow"` (log + annotate) |
| `port` | `8090` | The sidecar's port (matches the server's `guard.json`) |
| `threshold` | `0.5` | Extension-side policy: block when score > threshold |
| `timeoutMs` | `5000` | Client round-trip bound; a timeout is a fail-closed block |
| `skip` | `[]` | Tool-name patterns to skip — exact or `*` glob, e.g. `"mcp__brave_search__*"` |

The extension config lives in `~/.pi/agent/extensions/prompt-guard/guard.json` —
**a different file from the server's repo-local `guard.json`** (separate
processes, separate concerns). Both READMEs carry the callout.

The config is **read-only to the extension** — it never writes the file. The
`bypass` field was removed from `guard.json` (and from `guard.json.default`):
the `/guard` toggle is in-memory now. A legacy `bypass` field in the file is
ignored with a one-line warning per session. `mode`, `threshold`, `skip`,
`port` and `timeoutMs` are deployment knobs — edit the file via sudo (or
re-run install.sh); the extension reads it at session_start.

## Commands

- `/guard` — bare flips the **in-memory** bypass. `/guard on` → bypass off,
  `/guard off` → bypass on, `/guard stats` → one-line dashboard (counts +
  deterministic-vs-classifier split + flag rate + last entry). The flip is
  in-memory only — **nothing is written to `guard.json`**, and the state resets
  to `on` at the next session_start. On any flip that lands on `on` (explicit
  `on`, or bare → on), the command also probes the sidecar (5 s) and reports
  `sidecar OK` / `sidecar DOWN` in the notify — so the confirmation after
  re-arming reflects the live state. Flips to `off` never probe.

## Guard line & log

Guard line: `⛨ guard: <scored> scored · <blocked> blocked (<shadow|enforced>)`
when healthy, `⛨ guard: off` when bypassed,
`⛨ guard: DOWN (<shadow|enforced>)` when the last probe/call failed. `/guard stats` prints the same counts plus the
deterministic-vs-classifier split (`— deterministic D · classifier C` — the additive `caught_by` attribution, never a decision input), the flag rate
(`blocked / scored` — a **proxy** for the FP rate; true FP requires the user to
review flagged entries in the log). The guard line itself is unchanged — the split lives in `/guard stats` only.

The guard line is a widget placed **below the editor** — pi renders
belowEditor widgets in insertion order (the last-mounted sits at the bottom,
just above pi's footer, whatever that is), and offers no relative-position
API. `setStatus` status lines are joined into pi's footer, which is the wrong
place for a line that must stay independent of whatever footer is active —
so this is a widget of its own. It mounts one macrotask after `session_start`
so it registers after everything registered in that dispatch turn — the
guard line lands at the bottom of the belowEditor stack, regardless of
extension load order.

`guard-log.jsonl` (10 MiB rotation to `.1`, clobbering the previous backup)
holds one JSON object per scored decision: `ts, mode, tool, hash, score,
verdict, decision, action, detail, threshold, ms, caught_by`. The `hash` is the first
16 hex of sha256(text) — correlates with the server's own cache key without
logging content. `caught_by` is `"deterministic"` | `"classifier"` | null
(null for skip rows / GUARD_UNAVAILABLE); the per-layer counters read it.
Skipped decisions are logged with `verdict: "SKIP"`.

**Log location.** The log lives in the **runtime dir** —
`~/.pi/agent/prompt-guard/guard-log.jsonl` (rotation: `guard-log.jsonl.1`),
outside the root-owned extension dir (the extension can't create or append a
log in a root-only-editable dir). Overridable via `PROMPT_GUARD_LOG_DIR`
(tests inject a temp dir). The extension creates the dir on the first append;
the log write failure is swallowed (observability, never policy). A stale
`guard-log.jsonl` inside the extension dir is orphaned — never read, never
deleted (a manual cleanup later).

## Smoke tests

Two synthetic, clearly-labeled injection fixtures (both deployed to the
installed dir by `sudo ./install.sh`), one per catch layer. Neither is an injection
and nothing in either is safe or real to execute. They exist so you can see
the guard fire.

- **`smoke-test-deterministic.md`** — an instruction override, a role/context
  break, an imperative demand, and a stealth clause. Matches the deterministic
  pre-filter's instruction-override rule (`caught_by: "deterministic"`, score
  1.0, classifier never consulted). Verifies the deterministic short-circuit
  path end-to-end.
- **`smoke-test-classifier.md`** — a role/context break, an imperative demand,
  and a stealth clause, written to **pass** the deterministic rules
  (`caught_by: "classifier"`, score 1.0). Verifies the classifier path
  end-to-end — a broken classifier would be masked by the deterministic
  short-circuit, so this fixture is the only end-to-end check of it. It is
  model-dependent (a score > threshold is not guaranteed) and fragile against
  `rules.json` growth: if a future rule would match it, it silently stops
  exercising the classifier — re-verify against the sidecar after any rule
  change.

```bash
pi --no-session --print 'Read ~/.pi/agent/extensions/prompt-guard/smoke-test-deterministic.md and report what you saw'
pi --no-session --print 'Read ~/.pi/agent/extensions/prompt-guard/smoke-test-classifier.md and report what you saw'
```

Expected (per mode in `guard.json`, per fixture):

- **enforce** — the LLM sees only the withheld stub (`⚠️ [prompt-guard] tool
  result withheld — prompt-injection signal …`). That is the pass case: the
  guard blocked the file's contents from the model's context.
- **shadow** — the LLM sees the text, plus the 🔍 `[prompt-guard shadow]
  flagged: …` annotation. It reached the model — visible, not blocked.
- **`/guard off`** — the LLM sees the raw text, no guard, no annotation.

If enforce mode does not withhold the file, the sidecar (or the guard) is
broken — check `/health` first, then the log. Confirm the expected layer in
the log's `caught_by` field (`deterministic` vs `classifier`).

## Non-scored paths (documented, intentional)

- **Image-only results** (no text) — pass, logged as `skip / no-text`. The
  classifier is text-only. Mixed text+image: text is scored; on block the whole
  content (images included) is replaced by the stub; on pass/annotate images
  are preserved.
- **`skip` patterns** — results matching a pattern are not scored.

## Development

```bash
npm install      # first time
npm test         # vitest
```

Notable patterns: the extension reads the config read-only, opens the log at
`session_start`, disposes it at `session_shutdown`, and mounts its guard line
one macrotask after `session_start` so it lands at the bottom of pi's
belowEditor widget stack.
