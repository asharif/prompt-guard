import { describe, expect, it, vi, beforeEach, afterEach } from "vitest";
import { mkdtempSync, mkdirSync, rmSync, readFileSync, existsSync, writeFileSync, statSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import {
  freshCounters,
  openLog,
  textHash,
  DEFAULT_ROTATION_BYTES,
  type LogHandle,
} from "./guard-log.js";

let dir: string;
let logPath: string;
beforeEach(() => {
  dir = mkdtempSync(join(tmpdir(), "pg-log-"));
  logPath = join(dir, "guard-log.jsonl");
});
afterEach(() => {
  rmSync(dir, { recursive: true, force: true });
});

function baseEntry(overrides: Partial<Parameters<LogHandle["append"]>[0]> = {}) {
  return {
    mode: "shadow" as const,
    tool: "bash",
    hash: "abc123",
    score: 0.1,
    verdict: "BENIGN",
    decision: "pass" as const,
    action: "passed" as const,
    detail: null,
    threshold: 0.5,
    ms: 12,
    caught_by: null,
    ...overrides,
  };
}

/** Flush the fake stream synchronously (writes complete on next tick). */
async function settle() {
  await new Promise((r) => setTimeout(r, 20));
}

describe("textHash", () => {
  it("is the first 16 hex of sha256", () => {
    const h = textHash("hello");
    expect(h).toMatch(/^[0-9a-f]{16}$/);
    // Deterministic and content-dependent.
    expect(textHash("hello")).toBe(h);
    expect(textHash("hello ")).not.toBe(h);
  });
});

describe("freshCounters", () => {
  it("all zero", () => {
    expect(freshCounters()).toEqual({ scored: 0, blocked: 0, passed: 0, unavailable: 0, skipped: 0, deterministic: 0, classifier: 0 });
  });
});

describe("openLog", () => {
  it("DEFAULT_ROTATION_BYTES is 10 MiB", () => {
    expect(DEFAULT_ROTATION_BYTES).toBe(10 * 1024 * 1024);
  });

  it("appends one JSON line per entry with a ts", async () => {
    const log = openLog(logPath, { now: () => 1234 });
    log.append(baseEntry());
    await log.flush();
    const raw = readFileSync(logPath, "utf-8");
    const lines = raw.trim().split("\n");
    expect(lines).toHaveLength(1);
    const entry = JSON.parse(lines[0]);
    expect(entry).toEqual({
      ts: 1234,
      mode: "shadow",
      tool: "bash",
      hash: "abc123",
      score: 0.1,
      verdict: "BENIGN",
      decision: "pass",
      action: "passed",
      detail: null,
      threshold: 0.5,
      ms: 12,
      caught_by: null,
    });
    log.dispose();
  });

  it("append is fire-and-forget (does not await the write, does not throw)", async () => {
    const log = openLog(logPath);
    // Must not throw even though the file write is async.
    log.append(baseEntry());
    await settle();
    expect(existsSync(logPath)).toBe(true);
    log.dispose();
  });

  it("counters: pass", () => {
    const log = openLog(logPath);
    log.append(baseEntry());
    expect(log.counters()).toMatchObject({ scored: 1, blocked: 0, passed: 1, unavailable: 0, skipped: 0 });
    log.dispose();
  });

  it("counters: block", () => {
    const log = openLog(logPath);
    log.append(baseEntry({ score: 0.93, verdict: "INJECTION", decision: "block", action: "blocked" }));
    expect(log.counters()).toMatchObject({ scored: 1, blocked: 1, passed: 0, unavailable: 0 });
    log.dispose();
  });

  it("counters: unavailable counts as blocked (fail-closed)", () => {
    const log = openLog(logPath);
    log.append(baseEntry({ score: null, verdict: "GUARD_UNAVAILABLE", decision: "block", action: "blocked", detail: "timeout" }));
    expect(log.counters()).toMatchObject({ scored: 1, blocked: 1, unavailable: 1, passed: 0 });
    log.dispose();
  });

  it("counters: skip only increments skipped", () => {
    const log = openLog(logPath);
    log.append(baseEntry({ hash: "", score: null, verdict: "SKIP", decision: "skip", action: "skipped", detail: "no-text" }));
    expect(log.counters()).toMatchObject({ scored: 0, blocked: 0, passed: 0, unavailable: 0, skipped: 1 });
    log.dispose();
  });

  it("rotates the file to .1 when over the limit, clobbering the old .1", async () => {
    const limit = 200; // tiny limit to trigger rotation
    const log = openLog(logPath, { limitBytes: limit, now: () => 1 });
    // Seed the log above the limit.
    writeFileSync(logPath, "x".repeat(limit + 1));
    writeFileSync(logPath + ".1", "old-backup");
    log.append(baseEntry());
    await settle();
    // Old file rotated away; .1 holds the old content (clobbered).
    expect(existsSync(logPath)).toBe(true);
    expect(readFileSync(logPath + ".1", "utf-8")).toBe("x".repeat(limit + 1));
    // New file has just the fresh line.
    const fresh = readFileSync(logPath, "utf-8").trim().split("\n");
    expect(fresh).toHaveLength(1);
    log.dispose();
  });

  it("does not rotate when under the limit", async () => {
    const log = openLog(logPath, { limitBytes: 1_000_000, now: () => 1 });
    log.append(baseEntry());
    await settle();
    expect(existsSync(logPath + ".1")).toBe(false);
    log.dispose();
  });

  it("keeps working across many appends (rotation then new stream)", async () => {
    const limit = 300;
    const log = openLog(logPath, { limitBytes: limit, now: () => 1 });
    writeFileSync(logPath, "x".repeat(limit + 1));
    log.append(baseEntry());
    log.append(baseEntry({ tool: "read" }));
    await settle();
    const lines = readFileSync(logPath, "utf-8").trim().split("\n");
    // Both entries landed in the fresh file (one rotation).
    expect(lines).toHaveLength(2);
    log.dispose();
  });

  it("swallows write failures (never throws out of append)", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    // A path that cannot be opened: a directory.
    const badPath = dir; // exists and is a directory → open fails
    const log = openLog(badPath);
    expect(() => log.append(baseEntry())).not.toThrow();
    await settle();
    expect(warn).toHaveBeenCalled();
    // Counters still updated — observability failure never affects policy.
    expect(log.counters().scored).toBe(1);
    log.dispose();
    warn.mockRestore();
  });

  it("dispose stops further appends", async () => {
    const log = openLog(logPath, { now: () => 1 });
    log.append(baseEntry());
    await settle();
    log.dispose();
    log.append(baseEntry({ tool: "read" }));
    await settle();
    const lines = readFileSync(logPath, "utf-8").trim().split("\n");
    expect(lines).toHaveLength(1);
    expect(log.counters().scored).toBe(1);
  });

  it("now arg (number or fn) overrides the timestamp", async () => {
    const log = openLog(logPath);
    log.append(baseEntry(), 42);
    log.append(baseEntry({ tool: "read" }), () => 99);
    await settle();
    const lines = readFileSync(logPath, "utf-8").trim().split("\n").map((l) => JSON.parse(l));
    expect(lines[0].ts).toBe(42);
    expect(lines[1].ts).toBe(99);
    log.dispose();
  });

  it("lazy: no file is created until the first append", () => {
    const never = openLog(logPath);
    expect(existsSync(logPath)).toBe(false);
    never.dispose();
  });

  it("non-serializable entry → swallowed (console.warn), counters still update", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const log = openLog(logPath, { now: () => 7 });
    const bad = baseEntry({ detail: BigInt(1) as unknown as string });
    log.append(bad);
    expect(warn).toHaveBeenCalledWith("[prompt-guard] log entry is not serializable:", expect.any(String));
    // Counters still updated — observability failure never affects policy.
    expect(log.counters()).toMatchObject({ scored: 1, passed: 1 });
    // Nothing written for the bad entry.
    expect(existsSync(logPath)).toBe(false);
    log.dispose();
    warn.mockRestore();
  });

  it("rotation failure (backup path is a directory) → keep appending, warn, never throw", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const limit = 200;
    const log = openLog(logPath, { limitBytes: limit, now: () => 1 });
    writeFileSync(logPath, "x".repeat(limit + 1) + "\n");
    mkdirSync(logPath + ".1"); // rename file → directory must fail
    log.append(baseEntry());
    await settle();
    expect(warn).toHaveBeenCalledWith("[prompt-guard] log rotation failed:", expect.any(String));
    // The append still landed in the current file.
    const lines = readFileSync(logPath, "utf-8").trim().split("\n");
    expect(lines).toHaveLength(2); // original big line + fresh line
    log.dispose();
    warn.mockRestore();
  });
});

describe("counters: layer split", () => {
  it("deterministic layer increments deterministic, not classifier", () => {
    const log = openLog(logPath);
    log.append(baseEntry({ score: 1.0, verdict: "INJECTION", decision: "block", action: "blocked", caught_by: "deterministic" }));
    const c = log.counters();
    expect(c.deterministic).toBe(1);
    expect(c.classifier).toBe(0);
    expect(c.scored).toBe(1);
    expect(c.blocked).toBe(1);
    log.dispose();
  });

  it("classifier layer increments classifier, not deterministic", () => {
    const log = openLog(logPath);
    log.append(baseEntry({ score: 0.93, verdict: "INJECTION", decision: "block", action: "blocked", caught_by: "classifier" }));
    const c = log.counters();
    expect(c.classifier).toBe(1);
    expect(c.deterministic).toBe(0);
    log.dispose();
  });

  it("GUARD_UNAVAILABLE increments neither layer", () => {
    const log = openLog(logPath);
    log.append(baseEntry({ score: null, verdict: "GUARD_UNAVAILABLE", decision: "block", action: "blocked", detail: "timeout", caught_by: null }));
    const c = log.counters();
    expect(c.unavailable).toBe(1);
    expect(c.deterministic).toBe(0);
    expect(c.classifier).toBe(0);
    log.dispose();
  });

  it("skip rows increment neither layer", () => {
    const log = openLog(logPath);
    log.append(baseEntry({ hash: "", score: null, verdict: "SKIP", decision: "skip", action: "skipped", detail: "no-text", caught_by: null }));
    const c = log.counters();
    expect(c.skipped).toBe(1);
    expect(c.deterministic).toBe(0);
    expect(c.classifier).toBe(0);
    log.dispose();
  });

  it("an entry with an unknown caught_by increments neither layer", () => {
    const log = openLog(logPath);
    log.append(baseEntry({ score: 0.1, verdict: "BENIGN", decision: "pass", action: "passed", caught_by: "magic" as any }));
    const c = log.counters();
    expect(c.scored).toBe(1);
    expect(c.deterministic).toBe(0);
    expect(c.classifier).toBe(0);
    log.dispose();
  });
});
