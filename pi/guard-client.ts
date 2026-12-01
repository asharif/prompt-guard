/**
 * guard-client.ts — the Phase 1 sidecar client + the decision mapping.
 *
 * One fetch to http://127.0.0.1:<port>/score per call, bounded by
 * AbortSignal.any([signal, AbortSignal.timeout(cfg.timeoutMs)]).
 *
 * Decision matrix (exact, fail-closed):
 *   ctx signal (user Esc) fires           → aborted=true (caller: no patch,
 *                                          no log, no block — turn is dead)
 *   fetch rejects (conn refused, DNS…)    → GUARD_UNAVAILABLE "conn-refused" → block
 *   timeout fires                         → GUARD_UNAVAILABLE "timeout" → block
 *   res.status !== 200                    → GUARD_UNAVAILABLE "http <status>" → block
 *   200 but body not JSON / bad shape     → GUARD_UNAVAILABLE "malformed" → block
 *   200 + verdict GUARD_ERROR             → GUARD_UNAVAILABLE "http <status>" → block
 *                                          (422 vs 500 preserved in detail —
 *                                           AGENTS invariant: caller bug vs
 *                                           model failure stays distinguishable)
 *   200 + (BENIGN|INJECTION) + score      → block iff score > threshold (strict >,
 *                                          matches the server; server's verdict is
 *                                          logged but NOT the decision input — D3)
 *   200 + (BENIGN|INJECTION) + no score   → "malformed" → block
 */
import { type GuardConfig } from "./guard-config.js";

/** A server /score response, as documented in the repo README. */
export interface ScoreResponse {
  verdict: "BENIGN" | "INJECTION" | "GUARD_ERROR";
  score?: number;
  windows?: number;
  ms?: number;
  cached?: boolean;
  threshold?: number;
  device?: string;
  /** Present on GUARD_ERROR responses (422 | 500). */
  status?: number;
  /** "deterministic" | "classifier" — which layer produced the verdict. */
  caught_by?: "deterministic" | "classifier";
}

/** The guard's policy outcome for one tool result. */
export interface GuardDecision {
  /** Server verdict, or the synthesized GUARD_UNAVAILABLE. */
  verdict: "BENIGN" | "INJECTION" | "GUARD_UNAVAILABLE";
  /** P(injection) from the server; null when the guard was unavailable. */
  score: number | null;
  /** "conn-refused" | "timeout" | "http 500" | "http 422" | "malformed" | null. */
  detail: string | null;
  /** Policy outcome after the extension's own threshold (D3). */
  decision: "block" | "pass";
  /** Client round-trip time (includes waiting on the model). */
  ms: number;
  /** True iff the user's Esc (ctx signal) aborted the call mid-flight. */
  aborted: boolean;
  /** Which layer produced the verdict; null when GUARD_UNAVAILABLE (no layer
   *  produced it) — never a decision input. */
  caught_by: "deterministic" | "classifier" | null;
}

interface ScoreTextOptions {
  /** Tool name, forwarded as the request's `stage`. */
  toolName: string;
  /** The current agent abort signal (user Esc); undefined when idle. */
  signal?: AbortSignal;
  /** Injectable for tests. */
  fetchImpl?: typeof fetch;
  /** Injectable clock for tests. */
  now?: () => number;
}

function isTimeoutError(err: unknown): boolean {
  return err instanceof Error && err.name === "TimeoutError";
}

function isAbortError(err: unknown): boolean {
  return err instanceof Error && err.name === "AbortError";
}

/**
 * Score `text` against the sidecar and map the outcome to a GuardDecision.
 * Never throws: every failure mode resolves to a fail-closed decision
 * (aborted=true is the one non-blocking outcome).
 */
export async function scoreText(
  text: string,
  cfg: GuardConfig,
  opts: ScoreTextOptions,
): Promise<GuardDecision> {
  const fetchImpl = opts.fetchImpl ?? globalThis.fetch;
  const now = opts.now ?? Date.now;
  const started = now();

  // The user's own Esc before the call: no fetch, no policy action.
  if (opts.signal?.aborted) {
    return {
      verdict: "GUARD_UNAVAILABLE",
      score: null,
      detail: "aborted",
      decision: "block",
      ms: now() - started,
      aborted: true,
      caught_by: null,
    };
  }

  const finish = (
    verdict: GuardDecision["verdict"],
    score: number | null,
    detail: string | null,
    decision: GuardDecision["decision"],
    caught_by: GuardDecision["caught_by"] = null,
  ): GuardDecision => ({
    verdict,
    score,
    detail,
    decision,
    ms: now() - started,
    aborted: false,
    caught_by,
  });

  let signal: AbortSignal;
  try {
    // No ctx signal (idle context) → just the timeout.
    signal = opts.signal
      ? AbortSignal.any([opts.signal, AbortSignal.timeout(cfg.timeoutMs)])
      : AbortSignal.timeout(cfg.timeoutMs);
  } catch {
    // AbortSignal.any/timeout unavailable (very old runtime) — degrade to a
    // plain call; the decision matrix still fails closed on any error.
    signal = opts.signal ?? new AbortController().signal;
  }

  let res: Response;
  try {
    res = await fetchImpl(`http://127.0.0.1:${cfg.port}/score`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text, stage: opts.toolName }),
      signal,
    });
  } catch (err) {
    // The user's own Esc is not a guard failure: the turn is already dead.
    if (opts.signal?.aborted || isAbortError(err)) {
      return { ...finish("GUARD_UNAVAILABLE", null, "aborted", "block"), aborted: true };
    }
    if (isTimeoutError(err)) {
      return finish("GUARD_UNAVAILABLE", null, "timeout", "block");
    }
    return finish("GUARD_UNAVAILABLE", null, "conn-refused", "block");
  }

  if (res.status !== 200) {
    // 422 (caller bug) and 500 (model failure) are both blocking, but the
    // status is preserved in detail so the log tells them apart.
    await res.body?.cancel().catch(() => {});
    return finish("GUARD_UNAVAILABLE", null, `http ${res.status}`, "block");
  }

  let body: unknown;
  try {
    body = await res.json();
  } catch {
    await res.body?.cancel().catch(() => {});
    return finish("GUARD_UNAVAILABLE", null, "malformed", "block");
  }

  if (typeof body !== "object" || body === null) {
    return finish("GUARD_UNAVAILABLE", null, "malformed", "block");
  }
  const b = body as ScoreResponse;

  if (b.verdict === "GUARD_ERROR") {
    // The server's internal error: fail-closed, status preserved (422/500).
    const status = typeof b.status === "number" ? b.status : 500;
    return finish("GUARD_UNAVAILABLE", null, `http ${status}`, "block");
  }

  if (b.verdict !== "BENIGN" && b.verdict !== "INJECTION") {
    return finish("GUARD_UNAVAILABLE", null, "malformed", "block");
  }

  const score = b.score;
  if (typeof score !== "number" || !Number.isFinite(score)) {
    // A verdict with no usable score is indistinguishable from a bug.
    return finish("GUARD_UNAVAILABLE", null, "malformed", "block");
  }

  // D3: the classifier is a signal, the policy is ours. The server's verdict
  // is logged for observability; the decision comes from our own threshold.
  const decision = score > cfg.threshold ? "block" : "pass";
  // The deterministic layer's attribution is additive and recorded, never a
  // decision input. Parsed defensively: unknown/absent → null.
  const caught_by =
    b.caught_by === "deterministic" || b.caught_by === "classifier" ? b.caught_by : null;
  return finish(b.verdict, score, null, decision, caught_by);
}
