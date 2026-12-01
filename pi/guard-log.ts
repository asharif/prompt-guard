/**
 * guard-log.ts — the local JSONL decision log + in-memory counters.
 *
 * One entry per *scored* decision (both shadow and enforce) plus skip rows.
 * Append-only; write failures are swallowed (the log is observability, never
 * policy). Rotation: before appending, if the file is over the rotation
 * limit, rename it to .1 (clobbering any previous .1) and start fresh.
 *
 * The entry's `hash` is the first 16 hex of sha256(text) — the same key the
 * server's own cache uses, minus its 64-hex prefix — so a flagged entry can be
 * correlated with the server cache without logging content.
 */
import { createHash } from "node:crypto";
import { appendFileSync, renameSync, statSync } from "node:fs";

export interface LogEntry {
  /** Date.now() ms. */
  ts: number;
  mode: "shadow" | "enforce";
  /** The tool that produced the result (event.toolName). */
  tool: string;
  /** First 16 hex of sha256(text) — correlates with the server's cache key. */
  hash: string;
  score: number | null;
  /** Server verdict, or "GUARD_UNAVAILABLE" (synthesized). */
  verdict: string;
  /** Policy outcome: in shadow, "block" means *would* block. */
  decision: "block" | "pass" | "skip";
  /** What actually happened: blocked | annotated | passed | skipped. */
  action: "blocked" | "annotated" | "passed" | "skipped";
  /** unavailable reason | skip reason | null. */
  detail: string | null;
  threshold: number;
  /** Client round-trip ms. */
  ms: number;
  /** Which layer produced the verdict; null for skip rows / GUARD_UNAVAILABLE. */
  caught_by: "deterministic" | "classifier" | null;
}

/** Per-session (since (re)load) counters; the guard line + /guard stats read these. */
export interface GuardCounters {
  /** Every scored decision (blocked + passed + unavailable). */
  scored: number;
  /** Policy blocks — *would* blocks in shadow. */
  blocked: number;
  passed: number;
  /** GUARD_UNAVAILABLE outcomes (guard down / error / timeout). */
  unavailable: number;
  skipped: number;
  /** Scored decisions caught by the deterministic layer. */
  deterministic: number;
  /** Scored decisions caught by the classifier. */
  classifier: number;
}

export function freshCounters(): GuardCounters {
  return { scored: 0, blocked: 0, passed: 0, unavailable: 0, skipped: 0,
           deterministic: 0, classifier: 0 };
}

/** 10 MiB, per the spec. Injectable in tests via openLog's limitBytes. */
export const DEFAULT_ROTATION_BYTES = 10 * 1024 * 1024;

/** First 16 hex of sha256(text). */
export function textHash(text: string): string {
  return createHash("sha256").update(text, "utf-8").digest("hex").slice(0, 16);
}

export interface LogHandle {
  /**
   * Append one entry (fire-and-forget). Rotates if needed, updates the
   * counters. Never throws: every failure is swallowed (console.warn) — the
   * log is observability, never policy.
   */
  append(entry: Omit<LogEntry, "ts">, now?: number | (() => number)): void;
  counters(): GuardCounters;
  /** Kept for API compatibility — writes are synchronous, so this is a no-op. */
  flush(): Promise<void>;
  dispose(): void;
}

interface LogOptions {
  /** Injectable clock. */
  now?: () => number;
  /** Rotation limit override (tests use a small value). */
  limitBytes?: number;
}

/**
 * Open the JSONL log at `path`. The file is created on the first append, so a
 * session that never logs never touches the filesystem.
 */
export function openLog(path: string, options: LogOptions = {}): LogHandle {
  const now = options.now ?? Date.now;
  const limitBytes = options.limitBytes ?? DEFAULT_ROTATION_BYTES;
  const backupPath = path + ".1";

  const counters = freshCounters();
  let disposed = false;

  return {
    append(entry, nowArg) {
      if (disposed) return;
      const ts = typeof nowArg === "function" ? nowArg() : (nowArg ?? now());

      // Counters update synchronously — guard-line reads are always current —
      // even when the write fails (observability failure never affects policy).
      if (entry.decision === "skip") {
        counters.skipped += 1;
      } else {
        counters.scored += 1;
        if (entry.decision === "block") counters.blocked += 1;
        if (entry.decision === "pass") counters.passed += 1;
        if (entry.verdict === "GUARD_UNAVAILABLE") counters.unavailable += 1;
        // Exactly one layer per scored decision — skip rows and unavailable
        // rows (caught_by null) increment neither.
        if (entry.caught_by === "deterministic") counters.deterministic += 1;
        else if (entry.caught_by === "classifier") counters.classifier += 1;
      }

      let line: string;
      try {
        line = JSON.stringify({ ts, ...entry }) + "\n";
      } catch (err) {
        console.warn(
          "[prompt-guard] log entry is not serializable:",
          err instanceof Error ? err.message : String(err),
        );
        return;
      }

      try {
        let size = 0;
        try {
          size = statSync(path).size;
        } catch {
          size = 0; // no file yet
        }
        if (size > limitBytes) {
          try {
            // One-generation rotation; clobbers any previous .1.
            renameSync(path, backupPath);
          } catch (err) {
            // Rotation failed — keep appending to the current file; the next
            // append retries. Never throw.
            console.warn(
              "[prompt-guard] log rotation failed:",
              err instanceof Error ? err.message : String(err),
            );
          }
        }
        appendFileSync(path, line, "utf-8");
      } catch (err) {
        console.warn(
          `[prompt-guard] log write failed (${path}):`,
          err instanceof Error ? err.message : String(err),
        );
      }
    },

    counters() {
      return { ...counters };
    },

    async flush() {
      // Synchronous writes — nothing to flush.
    },

    dispose() {
      disposed = true;
    },
  };
}
