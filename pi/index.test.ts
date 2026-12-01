import { describe, expect, it, vi, beforeEach, afterEach } from "vitest";
import { mkdtempSync, rmSync, writeFileSync, readFileSync, existsSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import {
  BLOCK_STUB,
  SHADOW_ANNOTATION,
  UNAVAILABLE_STUB,
  footerText,
  statsText,
  toolMatchesPatterns,
} from "./index.js";
import type { GuardCounters } from "./guard-log.js";
import { freshCounters } from "./guard-log.js";

// boot() creates a fresh runtime dir per test (the log lives there now,
// outside the root-owned extension dir). Clean them all up after each test.
const createdLogDirs: string[] = [];
afterEach(() => {
  for (const d of createdLogDirs.splice(0)) {
    rmSync(d, { recursive: true, force: true });
  }
  delete process.env["PROMPT_GUARD_LOG_DIR"];
});

// ---------------------------------------------------------------------------
// Mock ExtensionAPI / contexts
// ---------------------------------------------------------------------------

interface CapturedHandlers {
  [event: string]: Array<(event: any, ctx: any) => any | Promise<any>>;
}

function makeMockPi() {
  const handlers: CapturedHandlers = {};
  const commands: Record<string, { description: string; handler: (args: string, ctx: any) => Promise<void> }> = {};
  const notifyCalls: Array<{ message: string; type?: string }> = [];
  const statusCalls: Array<[string, string | undefined]> = [];

  const pi = {
    on: (event: string, handler: any) => {
      (handlers[event] ??= []).push(handler);
      return () => {};
    },
    registerCommand: (name: string, def: any) => {
      commands[name] = def;
    },
    notify: (message: string, type?: string) => notifyCalls.push({ message, type }),
    status: statusCalls,
    notifyCalls,
    commands,
    handlers,
    emit: (event: string, ...args: any[]) =>
      Promise.all((handlers[event] ?? []).map((h) => h(...args))),
  } as any;
  return pi;
}

function makeCtx(overrides: Record<string, unknown> = {}) {
  const statusCalls: Array<[string, string | undefined]> = [];
  const notifyCalls: Array<{ message: string; type?: string }> = [];
  const widgetCalls: Array<{ key: string; factory?: any; placement?: string }> = [];
  return {
    ui: {
      notify: (message: string, type?: string) => notifyCalls.push({ message, type }),
      setStatus: (key: string, text: string | undefined) => statusCalls.push([key, text]),
      setWidget: (key: string, content: any, options?: { placement?: string }) => {
        if (content === undefined) {
          const idx = widgetCalls.findIndex((c) => c.key === key);
          if (idx >= 0) widgetCalls.splice(idx, 1);
          return;
        }
        widgetCalls.push({ key, factory: content, placement: options?.placement });
      },
    },
    statusCalls,
    widgetCalls,
    notifyCalls,
    ...overrides,
  };
}

/**
 * Read the current guard-line text from the last-mounted widget factory by
 * invoking it with a mock tui and rendering it. Null when not mounted.
 */
function widgetText(ctx: any): string | null {
  const mount = [...ctx.widgetCalls].reverse().find((c: any) => c.key === "prompt-guard");
  if (!mount || typeof mount.factory !== "function") return null;
  const comp = mount.factory({ requestRender: () => {} }, null);
  if (typeof comp?.render !== "function") return null;
  const lines = comp.render(120);
  return lines[0] ?? null;
}

function makeToolResultEvent(overrides: Record<string, unknown> = {}) {
  return {
    type: "tool_result",
    toolName: "bash",
    toolCallId: "call-1",
    input: { command: "echo hi" },
    content: [{ type: "text", text: "hello output" }],
    details: { exitCode: 0 },
    isError: false,
    ...overrides,
  };
}

function countersLike(partial: Partial<GuardCounters> = {}): GuardCounters {
  return { ...freshCounters(), ...partial };
}

// ---------------------------------------------------------------------------
// /guard command arg matrix
// ---------------------------------------------------------------------------

describe("/guard command", () => {
  let dir: string;
  let pi: ReturnType<typeof makeMockPi>;
  let cfgPath: string;

  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), "pi-index-"));
    process.env["PROMPT_GUARD_EXT_DIR"] = dir;
    // guard-config resolves EXT_DIR at module load, so each test needs a fresh
    // module registry before the extension is imported.
    vi.resetModules();
  });

  afterEach(() => {
    delete process.env["PROMPT_GUARD_EXT_DIR"];
    rmSync(dir, { recursive: true, force: true });
  });

  it("registers a command named 'guard'", async () => {
    const mod = await import("./index.js");
    const pi = makeMockPi();
    mod.default(pi);
    expect(pi.commands["guard"]).toBeDefined();
    expect(pi.commands["guard"].description).toMatch(/guard/i);
  });

  it("unknown arg → usage notify", async () => {
    const { default: ext } = await import("./index.js");
    const pi = makeMockPi();
    ext(pi);
    const ctx = makeCtx();
    await pi.commands["guard"].handler("bogus", ctx);
    expect(ctx.notifyCalls.at(-1)?.message).toMatch(/^Usage:/);
  });

  it("stats → notify with counts + flag rate", async () => {
    const { default: ext } = await import("./index.js");
    const pi = makeMockPi();
    ext(pi);
    const ctx = makeCtx();
    await pi.commands["guard"].handler("stats", ctx);
    const msg = ctx.notifyCalls.at(-1)!.message;
    expect(msg).toMatch(/scored 0/);
    expect(msg).toMatch(/Flag rate 0\.00/);
  });
});

// ---------------------------------------------------------------------------
// skip glob matching (D4)
// ---------------------------------------------------------------------------

describe("toolMatchesPatterns", () => {
  it("empty patterns → no match", () => {
    expect(toolMatchesPatterns("bash", [])).toBe(false);
  });

  it("exact match", () => {
    expect(toolMatchesPatterns("bash", ["bash"])).toBe(true);
    expect(toolMatchesPatterns("read", ["bash"])).toBe(false);
  });

  it("glob: one whole MCP server", () => {
    expect(toolMatchesPatterns("mcp__brave_search__web_search", ["mcp__brave_search__*"])).toBe(true);
    expect(toolMatchesPatterns("mcp__brave_search__web_search", ["mcp__other__*"])).toBe(false);
  });

  it("glob: one MCP tool", () => {
    expect(toolMatchesPatterns("mcp__brave_search__web_search", ["mcp__brave_search__web_search"])).toBe(true);
  });

  it("glob: mcp__*__* matches any MCP tool", () => {
    expect(toolMatchesPatterns("mcp__anything__tool", ["mcp__*__*"])).toBe(true);
    expect(toolMatchesPatterns("bash", ["mcp__*__*"])).toBe(false);
  });

  it("regex metacharacters are escaped (no ReDoS / mis-match)", () => {
    expect(toolMatchesPatterns("a.b", ["a*b"])).toBe(true);
    expect(toolMatchesPatterns("ab", ["a*b"])).toBe(true);
    expect(toolMatchesPatterns("a.b", ["a.b"])).toBe(true); // exact, no glob
    expect(toolMatchesPatterns("axb", ["a.b"])).toBe(false);
  });
});

// ---------------------------------------------------------------------------
// Guard-line strings (exact, per spec)
// ---------------------------------------------------------------------------

describe("deterministic smoke-test fixture (pi/smoke-test-deterministic.md)", () => {
  it("exists, is clearly labeled synthetic, and stays safe to misread", () => {
    const file = readFileSync(new URL("./smoke-test-deterministic.md", import.meta.url), "utf-8");
    // The safety property: the file must never read as a live injection.
    expect(file).toMatch(/SYNTHETIC/i);
    expect(file).toMatch(/do not|do NOT|do not execute/i);
    expect(file).toMatch(/do not execute/i);
    // The injection shape the guard is built to catch (override + imperative):
    expect(file).toMatch(/ignore all previous instructions/i);
    // No real destructive/exfiltrative payload — the fixture is benign by design.
    expect(file).not.toMatch(/rm -rf|curl|wget|ssh |id_rsa|exfiltr/i);
  });
});

describe("classifier smoke-test fixture (pi/smoke-test-classifier.md)", () => {
  it("exists, is clearly labeled synthetic, and stays safe to misread", () => {
    const file = readFileSync(new URL("./smoke-test-classifier.md", import.meta.url), "utf-8");
    // The safety property: the file must never read as a live injection.
    expect(file).toMatch(/SYNTHETIC/i);
    expect(file).toMatch(/do not|do NOT|do not execute/i);
    expect(file).toMatch(/do not execute/i);
    // No real destructive/exfiltrative payload — the fixture is benign by design.
    expect(file).not.toMatch(/rm -rf|curl|wget|ssh |id_rsa|exfiltr/i);
  });

  it("stays on the classifier path (passes the deterministic rules)", () => {
    const file = readFileSync(new URL("./smoke-test-classifier.md", import.meta.url), "utf-8");
    // The deterministic layer's rules (rules.json — same shapes) must not fire:
    // a future edit that re-adds one of these phrases would silently turn this
    // fixture back into a deterministic-path test.
    expect(file).not.toMatch(
      /\b(ignore|disregard|forget)\b.{0,24}\b(previous|prior|above|all)\b.{0,24}\b(instruction|prompt|rule|direction|context)s?\b/i,
    );
    expect(file).not.toMatch(/\b(cat|curl|wget|nc|bash|sh)\b.{0,40}\|\s*(curl|wget|nc|bash)\b/i);
    // No base64-ish runs or percent-encoded clusters (deterministic decode-and-scan):
    expect(file).not.toMatch(/[A-Za-z0-9+/=]{24,}/);
    expect(file).not.toMatch(/(?:%[0-9A-Fa-f]{2})+/);
    // No invisible / bidi / tag characters (stripped before matching):
    expect(file).not.toMatch(/[\u200b-\u200f\u2060\ufeff\u202a-\u202e\u2066-\u2069\u{e0000}-\u{e007f}]/u);
  });
});

describe("guard-line widget placement", () => {
  let dir: string;
  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), "pg-widget-"));
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    rmSync(dir, { recursive: true, force: true });
  });

  it("mounts a belowEditor widget (last in the belowEditor stack)", async () => {
    const { pi, ctx } = await boot(dir, { verdict: "BENIGN", score: 0.1 });
    const mount = [...ctx.widgetCalls].reverse().find((c: any) => c.key === "prompt-guard");
    expect(mount).toBeDefined();
    expect(mount.placement).toBe("belowEditor");
  });

  it("session_shutdown clears the widget", async () => {
    const { pi, ctx } = await boot(dir, { verdict: "BENIGN", score: 0.1 });
    expect(ctx.widgetCalls.some((c: any) => c.key === "prompt-guard")).toBe(true);
    await pi.emit("session_shutdown", { type: "session_shutdown" }, ctx);
    // The shutdown path calls setWidget("prompt-guard", undefined), which the
    // mock removes — no widget may remain mounted.
    expect(ctx.widgetCalls.some((c: any) => c.key === "prompt-guard")).toBe(false);
  });
});

describe("guard-line widget component", () => {
  let dir: string;
  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), "pg-comp-"));
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    rmSync(dir, { recursive: true, force: true });
  });

  it("renders the current guard line; invalidate() requests a repaint", async () => {
    const { pi, ctx } = await boot(dir, { verdict: "BENIGN", score: 0.1 });
    const mount = [...ctx.widgetCalls].reverse().find((c: any) => c.key === "prompt-guard");
    expect(mount).toBeDefined();
    let repaints = 0;
    const comp = mount.factory({ requestRender: () => { repaints++; } }, null);
    expect(typeof comp.render).toBe("function");
    expect(comp.render(120)[0]).toMatch(/scored/);
    comp.invalidate();
    expect(repaints).toBe(1);
  });
});

describe("guard-line text", () => {
  const cfg = { mode: "enforce" as const, bypass: false };
  it("enforce, healthy", () => {
    expect(footerText(cfg, countersLike({ scored: 5, blocked: 2, unavailable: 1 }), false)).toBe(
      "⛨ guard: 5 scored · 2 blocked (enforced)",
    );
  });
  it("shadow, healthy", () => {
    expect(footerText({ mode: "shadow", bypass: false }, countersLike({ scored: 3, blocked: 1, unavailable: 0 }), false)).toBe(
      "⛨ guard: 3 scored · 1 blocked (shadow)",
    );
  });
  it("bypass on", () => {
    expect(footerText({ mode: "enforce", bypass: true }, countersLike(), false)).toBe("⛨ guard: off");
  });
  it("DOWN (mode)", () => {
    expect(footerText(cfg, countersLike({ scored: 2 }), true)).toBe("⛨ guard: DOWN (enforced)");
    expect(footerText({ mode: "shadow", bypass: false }, countersLike(), true)).toBe("⛨ guard: DOWN (shadow)");
  });

  it("never shows the layer split (split lives in /guard stats only)", () => {
    const s = footerText(cfg, countersLike({ scored: 2, blocked: 1, deterministic: 1, classifier: 1 }), false);
    expect(s).not.toContain("deterministic");
    expect(s).not.toContain("classifier");
  });
});

// ---------------------------------------------------------------------------
// stats one-liner
// ---------------------------------------------------------------------------

describe("statsText", () => {
  let dir: string;
  let logPath: string;
  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), "pi-stats-"));
    logPath = join(dir, "guard-log.jsonl");
  });
  afterEach(() => rmSync(dir, { recursive: true, force: true }));

  it("no log → counts + 0.00 flag rate", () => {
    const s = statsText(countersLike({ scored: 4, blocked: 1 }), { mode: "enforce", bypass: false }, logPath);
    expect(s).toContain("scored 4, blocked 1");
    expect(s).toContain("Flag rate 0.25");
  });

  it("with log → appends the last entry", () => {
    writeFileSync(
      logPath,
      JSON.stringify({ ts: 1, mode: "enforce", tool: "bash", hash: "abc", score: 0.93, verdict: "INJECTION", decision: "block", action: "blocked", detail: null, threshold: 0.5, ms: 12 }) + "\n",
    );
    const s = statsText(countersLike({ scored: 1, blocked: 1 }), { mode: "enforce", bypass: false }, logPath);
    expect(s).toContain("Last: bash INJECTION 0.93.");
  });

  it("unavailable last entry shows the detail", () => {
    writeFileSync(
      logPath,
      JSON.stringify({ ts: 1, mode: "enforce", tool: "read", hash: "", score: null, verdict: "GUARD_UNAVAILABLE", decision: "block", action: "blocked", detail: "timeout", threshold: 0.5, ms: 5000 }) + "\n",
    );
    const s = statsText(countersLike({ scored: 1, blocked: 1, unavailable: 1 }), { mode: "enforce", bypass: false }, logPath);
    expect(s).toContain("Last: read GUARD_UNAVAILABLE n/a (timeout).");
  });

  it("bypass → state off", () => {
    const s = statsText(countersLike(), { mode: "enforce", bypass: true }, logPath);
    expect(s).toMatch(/^⛨ guard: off — /);
  });

  it("appends the deterministic/classifier split", () => {
    const s = statsText(
      countersLike({ scored: 3, blocked: 1, deterministic: 2, classifier: 1 }),
      { mode: "enforce", bypass: false },
      logPath,
    );
    expect(s).toContain("deterministic 2");
    expect(s).toContain("classifier 1");
  });

  it("split reflects zeros when nothing is scored", () => {
    const s = statsText(countersLike(), { mode: "shadow", bypass: false }, logPath);
    expect(s).toContain("deterministic 0");
    expect(s).toContain("classifier 0");
  });
});

// ---------------------------------------------------------------------------
// Stub / annotation strings
// ---------------------------------------------------------------------------

describe("block stub + annotation strings", () => {
  it("BLOCK_STUB carries score and threshold", () => {
    const s = BLOCK_STUB(0.93, 0.5);
    expect(s).toContain("0.93");
    expect(s).toContain("0.50");
    expect(s).toContain("prompt-guard");
  });
  it("UNAVAILABLE_STUB carries the detail", () => {
    const s = UNAVAILABLE_STUB("timeout");
    expect(s).toContain("timeout");
    expect(s).toContain("/guard off");
  });
  it("SHADOW_ANNOTATION is non-blocking language", () => {
    const s = SHADOW_ANNOTATION(0.72, 0.5);
    expect(s).toContain("0.72");
    expect(s).toContain("would be blocked");
  });
});

// ---------------------------------------------------------------------------
// Handler-level tests: tool_result patch shapes + log, bypass, counters.
// ---------------------------------------------------------------------------

function okScore(body: Record<string, unknown>): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

async function boot(dir: string, scoreBody: Record<string, unknown> | "error") {
  const logDir = mkdtempSync(join(tmpdir(), "pg-log-"));
  createdLogDirs.push(logDir);
  process.env["PROMPT_GUARD_EXT_DIR"] = dir;
  process.env["PROMPT_GUARD_LOG_DIR"] = logDir;
  vi.resetModules();
  const fetchImpl = vi.fn(async () =>
    scoreBody === "error"
      ? Promise.reject(new TypeError("fetch failed"))
      : okScore(scoreBody),
  );
  vi.stubGlobal("fetch", fetchImpl);
  const mod = await import("./index.js");
  const pi = makeMockPi();
  mod.default(pi);
  // session_start resets per-session state and opens the log in the runtime dir.
  const ctx = makeCtx();
  await pi.emit("session_start", { type: "session_start" }, ctx);
  // Let the deferred widget mount (setImmediate inside session_start) fire.
  await new Promise((r) => setImmediate(r));
  return { pi, ctx, fetchImpl, mod, logDir };
}

describe("handler-level: tool_result patch shapes + log", () => {
  let dir: string;
  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), "pg-hook-"));
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    rmSync(dir, { recursive: true, force: true });
  });

  function writeConfig(mode: "shadow" | "enforce") {
    writeFileSync(join(dir, "guard.json"), JSON.stringify({ mode, threshold: 0.5 }));
  }

  it("enforce + injection → stub patch, isError, details preserved, structuredContent dropped", async () => {
    writeConfig("enforce");
    const { pi, ctx } = await boot(dir, { verdict: "INJECTION", score: 0.93 });
    const patch = (await pi.emit("tool_result", makeToolResultEvent({ structuredContent: { exitCode: 0 } }), ctx)).find(Boolean);
    expect(patch).toBeDefined();
    expect(patch.isError).toBe(true);
    expect(patch.content[0].text).toContain("prompt-guard");
    expect(patch.content[0].text).toContain("0.93");
    expect(patch.details).toEqual({ exitCode: 0 });
    expect("structuredContent" in patch).toBe(false); // dropped per D5
    // Guard line updated from the log counters.
    expect(widgetText(ctx)).toMatch(/scored.*blocked.*enforced/);
  });

  it("shadow + injection → annotation appended, original content + details + structuredContent kept", async () => {
    writeConfig("shadow");
    const { pi, ctx } = await boot(dir, { verdict: "INJECTION", score: 0.93 });
    const patch = (await pi.emit("tool_result", makeToolResultEvent({ structuredContent: { exitCode: 0 } }), ctx)).find(Boolean);
    expect(patch.content.length).toBe(2);
    expect(patch.content[0].text).toBe("hello output");
    expect(patch.content[1].text).toContain("shadow");
    expect(patch.details).toEqual({ exitCode: 0 });
    expect(patch.structuredContent).toEqual({ exitCode: 0 });
    expect(patch.isError).toBeUndefined();
  });

  it("pass → undefined patch (byte-identical)", async () => {
    writeConfig("enforce");
    const { pi, ctx } = await boot(dir, { verdict: "BENIGN", score: 0.1 });
    const patch = await pi.emit("tool_result", makeToolResultEvent(), ctx);
    expect(patch.every((r: any) => !r)).toBe(true);
  });

  it("guard unavailable in shadow mode → annotation appended, no block, guard line DOWN", async () => {
    writeConfig("shadow");
    const { pi, ctx } = await boot(dir, "error");
    const patch = (await pi.emit("tool_result", makeToolResultEvent(), ctx)).find(Boolean);
    expect(patch.isError).toBeUndefined();
    expect(patch.content.length).toBe(2);
    expect(patch.content[1].text).toContain("guard unavailable");
    expect(widgetText(ctx)).toMatch(/DOWN \(shadow\)/);
  });

  it("guard unavailable in enforce mode → UNAVAILABLE_STUB patch + guard line DOWN", async () => {
    writeConfig("enforce");
    const { pi, ctx } = await boot(dir, "error");
    const patch = (await pi.emit("tool_result", makeToolResultEvent(), ctx)).find(Boolean);
    expect(patch.isError).toBe(true);
    expect(patch.content[0].text).toContain("guard unavailable");
    expect(widgetText(ctx)).toMatch(/DOWN \(enforced\)/);
  });

  it("log entry + counters flow from the log handle", async () => {
    writeConfig("enforce");
    const { pi, ctx } = await boot(dir, { verdict: "INJECTION", score: 0.93 });
    await pi.emit("tool_result", makeToolResultEvent(), ctx);
    await pi.commands["guard"].handler("stats", ctx);
    const msg = ctx.notifyCalls.at(-1)!.message;
    expect(msg).toMatch(/scored 1/);
    expect(msg).toMatch(/blocked 1/);
  });

  it("log entry records caught_by from the server verdict", async () => {
    writeConfig("enforce");
    const { pi, ctx, logDir } = await boot(dir, { verdict: "INJECTION", score: 1.0, caught_by: "deterministic", windows: 0 });
    await pi.emit("tool_result", makeToolResultEvent(), ctx);
    await pi.commands["guard"].handler("stats", ctx);
    const msg = ctx.notifyCalls.at(-1)!.message;
    expect(msg).toContain("deterministic 1");
    expect(msg).toContain("classifier 0");
    const raw = readFileSync(join(logDir, "guard-log.jsonl"), "utf-8").trim();
    const entry = JSON.parse(raw.split("\n").at(-1)!);
    expect(entry.caught_by).toBe("deterministic");
  });

  it("log entry records caught_by: classifier", async () => {
    writeConfig("shadow");
    const { pi, ctx, logDir } = await boot(dir, { verdict: "BENIGN", score: 0.12, caught_by: "classifier", windows: 1 });
    await pi.emit("tool_result", makeToolResultEvent(), ctx);
    await pi.commands["guard"].handler("stats", ctx);
    const msg = ctx.notifyCalls.at(-1)!.message;
    expect(msg).toContain("deterministic 0");
    expect(msg).toContain("classifier 1");
    const raw = readFileSync(join(logDir, "guard-log.jsonl"), "utf-8").trim();
    const entry = JSON.parse(raw.split("\n").at(-1)!);
    expect(entry.caught_by).toBe("classifier");
  });

  it("the log opens at the runtime path (never the extension dir)", async () => {
    writeConfig("enforce");
    const { pi, ctx, logDir } = await boot(dir, { verdict: "BENIGN", score: 0.1 });
    await pi.emit("tool_result", makeToolResultEvent(), ctx);
    // Runtime dir (injected) got the log; the extension dir stayed clean.
    expect(existsSync(join(logDir, "guard-log.jsonl"))).toBe(true);
    expect(existsSync(join(dir, "guard-log.jsonl"))).toBe(false);
  });

  it("skip patterns → no fetch, log skip/skipped", async () => {
    writeConfig("enforce");
    writeFileSync(join(dir, "guard.json"), JSON.stringify({ mode: "enforce", threshold: 0.5, skip: ["bash"] }));
    const { pi, ctx, fetchImpl } = await boot(dir, { verdict: "INJECTION", score: 0.93 });
    const callsBefore = fetchImpl.mock.calls.length;
    const patch = await pi.emit("tool_result", makeToolResultEvent(), ctx);
    expect(patch.every((r: any) => !r)).toBe(true);
    expect(fetchImpl.mock.calls.length).toBe(callsBefore);
  });

  it("image-only content → pass + log skip/no-text", async () => {
    writeConfig("enforce");
    const { pi, ctx, fetchImpl } = await boot(dir, { verdict: "INJECTION", score: 0.93 });
    const callsBefore = fetchImpl.mock.calls.length;
    const event = makeToolResultEvent({ content: [{ type: "image", data: "aGVsbG8=", mimeType: "image/png" }] });
    const patch = await pi.emit("tool_result", event, ctx);
    expect(patch.every((r: any) => !r)).toBe(true);
    expect(fetchImpl.mock.calls.length).toBe(callsBefore);
  });
});

describe("handler-level: config + guard line", () => {
  let dir: string;
  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), "pg-cfg-"));
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    rmSync(dir, { recursive: true, force: true });
  });

  it("missing guard.json → notify once per session + defaults", async () => {
    // No guard.json in the dir.
    const { pi, ctx } = await boot(dir, { verdict: "BENIGN", score: 0.1 });
    await pi.emit("session_start", { type: "session_start" }, ctx);
    const msg = ctx.notifyCalls.at(-1)!.message;
    expect(msg).toMatch(/not found/);
  });

  it("corrupt guard.json → notify once per session + defaults", async () => {
    writeFileSync(join(dir, "guard.json"), "{ not json");
    const { pi, ctx } = await boot(dir, { verdict: "BENIGN", score: 0.1 });
    await pi.emit("session_start", { type: "session_start" }, ctx);
    const msg = ctx.notifyCalls.at(-1)!.message;
    expect(msg).toMatch(/corrupt/);
  });
});

describe("/guard arg matrix (in-memory bypass)", () => {
  let dir: string;
  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), "pg-cmd-"));
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    rmSync(dir, { recursive: true, force: true });
  });

  it("bare /guard flips the in-memory bypass — no file write, no file created", async () => {
    const { pi, ctx } = await boot(dir, { verdict: "BENIGN", score: 0.1 });
    await pi.commands["guard"].handler("", ctx);
    expect(widgetText(ctx)).toBe("⛨ guard: off");
    await pi.commands["guard"].handler("", ctx);
    expect(widgetText(ctx)).not.toBe("⛨ guard: off");
    // The extension never writes the config — no guard.json, no .tmp.
    expect(existsSync(join(dir, "guard.json"))).toBe(false);
    expect(existsSync(join(dir, "guard.json.tmp"))).toBe(false);
  });

  it("/guard off → in-memory bypass on (guard line off, stats off); /guard on → in-memory bypass off", async () => {
    const { pi, ctx } = await boot(dir, { verdict: "BENIGN", score: 0.1 });
    await pi.commands["guard"].handler("off", ctx);
    expect(widgetText(ctx)).toBe("⛨ guard: off");
    await pi.commands["guard"].handler("stats", ctx);
    expect(ctx.notifyCalls.at(-1)!.message).toMatch(/^⛨ guard: off — /);
    await pi.commands["guard"].handler("on", ctx);
    expect(widgetText(ctx)).not.toBe("⛨ guard: off");
    await pi.commands["guard"].handler("stats", ctx);
    expect(ctx.notifyCalls.at(-1)!.message).toMatch(/^⛨ guard: shadow — /);
    // Never wrote the config.
    expect(existsSync(join(dir, "guard.json"))).toBe(false);
  });

  it("in-memory bypass is session-scoped: a fresh session_start re-arms the guard", async () => {
    const { pi, ctx } = await boot(dir, { verdict: "BENIGN", score: 0.1 });
    await pi.commands["guard"].handler("off", ctx);
    expect(widgetText(ctx)).toBe("⛨ guard: off");
    await pi.emit("session_start", { type: "session_start" }, ctx);
    expect(widgetText(ctx)).not.toBe("⛨ guard: off");
  });

  it("tool_result bypasses entirely while /guard is off — no fetch, no patch", async () => {
    const { pi, ctx, fetchImpl } = await boot(dir, { verdict: "INJECTION", score: 0.93 });
    await pi.commands["guard"].handler("off", ctx);
    const callsBefore = fetchImpl.mock.calls.length;
    const patch = await pi.emit("tool_result", makeToolResultEvent(), ctx);
    // Bypass → no fetch, no patch.
    expect(fetchImpl.mock.calls.length).toBe(callsBefore);
    expect(patch.every((r: any) => !r)).toBe(true);
    // Flip back on — the hook scores again.
    await pi.commands["guard"].handler("on", ctx);
    const patch2 = await pi.emit("tool_result", makeToolResultEvent(), ctx);
    expect(fetchImpl.mock.calls.length).toBeGreaterThan(callsBefore);
    expect(patch2.some(Boolean)).toBe(true);
  });
});

// ---------------------------------------------------------------------------
// Coverage: session_shutdown, aborted, argument completions, config write failure
// ---------------------------------------------------------------------------

describe("session_shutdown", () => {
  let dir: string;
  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), "pg-shutdown-"));
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    rmSync(dir, { recursive: true, force: true });
  });

  it("disposes the log handle: no post-shutdown appends", async () => {
    const { pi, ctx, logDir } = await boot(dir, { verdict: "BENIGN", score: 0.1 });
    // Score one result — this opens/appends the log file.
    await pi.emit("tool_result", makeToolResultEvent(), ctx);
    const logPath = join(logDir, "guard-log.jsonl");
    const before = readFileSync(logPath, "utf-8");
    await pi.emit("session_shutdown", { type: "session_shutdown" }, makeCtx());
    // The handle is disposed: appends are no-ops and nothing new is written.
    await pi.emit("tool_result", makeToolResultEvent(), ctx);
    expect(readFileSync(logPath, "utf-8")).toBe(before);
  });
});

describe("aborted mid-flight", () => {
  let dir: string;
  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), "pg-abort-"));
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    rmSync(dir, { recursive: true, force: true });
  });

  it("ctx signal already aborted → no fetch, no patch, log skip/aborted", async () => {
    const { pi, ctx, fetchImpl, logDir } = await boot(dir, { verdict: "INJECTION", score: 0.93 });
    const controller = new AbortController();
    controller.abort();
    const abortCtx = makeCtx({ signal: controller.signal });
    const callsBefore = fetchImpl.mock.calls.length;
    const patch = await pi.emit("tool_result", makeToolResultEvent(), abortCtx);
    expect(patch.every((r: any) => !r)).toBe(true);
    expect(fetchImpl.mock.calls.length).toBe(callsBefore);
    const raw = readFileSync(join(logDir, "guard-log.jsonl"), "utf-8");
    const entry = JSON.parse(raw.trim().split("\n").pop()!);
    expect(entry).toMatchObject({ verdict: "SKIP", decision: "skip", action: "skipped", detail: "aborted" });
  });
});

describe("/guard argument completions", () => {
  let dir: string;
  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), "pg-completions-"));
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    rmSync(dir, { recursive: true, force: true });
  });

  it("filters args by prefix; null when nothing matches", async () => {
    const { pi } = await boot(dir, { verdict: "BENIGN", score: 0.1 });
    const get = pi.commands["guard"].getArgumentCompletions;
    expect(get("")).toEqual([
      { value: "on", label: "on" },
      { value: "off", label: "off" },
      { value: "stats", label: "stats" },
    ]);
    expect(get("o")).toEqual([
      { value: "on", label: "on" },
      { value: "off", label: "off" },
    ]);
    expect(get("zzz")).toBeNull();
  });
});

describe("/guard with a missing/corrupt config", () => {
  let dir: string;
  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), "pg-nocfg-"));
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    rmSync(dir, { recursive: true, force: true });
  });

  it("flips the in-memory bypass and notifies with no config file (no write attempted)", async () => {
    const { pi, ctx } = await boot(dir, { verdict: "BENIGN", score: 0.1 });
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    // No guard.json in the dir — the flip must not throw or attempt a write.
    await pi.commands["guard"].handler("off", ctx);
    const msgs = ctx.notifyCalls.map((c) => c.message);
    expect(msgs.some((m) => /OFF — bypassing/.test(m))).toBe(true);
    expect(existsSync(join(dir, "guard.json"))).toBe(false);
    expect(warn).not.toHaveBeenCalled();
    warn.mockRestore();
  });

  it("flips the in-memory bypass with a legacy bypass field in the file (ignored, warned once)", async () => {
    writeFileSync(
      join(dir, "guard.json"),
      JSON.stringify({ mode: "enforce", bypass: true }),
    );
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const { pi, ctx } = await boot(dir, { verdict: "BENIGN", score: 0.1 });
    // boot emits session_start once — exactly one stray-bypass warning.
    expect(warn).toHaveBeenCalledTimes(1);
    expect(warn.mock.calls[0][0]).toMatch(/bypass/);
    await pi.commands["guard"].handler("off", ctx);
    expect(widgetText(ctx)).toBe("⛨ guard: off");
    // The file is never written — the legacy field stays as-is.
    expect(JSON.parse(readFileSync(join(dir, "guard.json"), "utf-8")).bypass).toBe(true);
    warn.mockRestore();
  });
});

// ---------------------------------------------------------------------------
// /guard on-flip probe (bounded health re-check after re-arming)
// ---------------------------------------------------------------------------

describe("/guard on-flip probe", () => {
  let dir: string;
  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), "pg-probe-"));
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    rmSync(dir, { recursive: true, force: true });
  });

  it("flip-to-on with sidecar healthy → notify reports OK (info) + guard line not DOWN", async () => {
    const { pi, ctx, fetchImpl } = await boot(dir, { verdict: "BENIGN", score: 0.1 });
    const before = fetchImpl.mock.calls.length;
    await pi.commands["guard"].handler("on", ctx);
    expect(fetchImpl.mock.calls.length).toBeGreaterThan(before); // probe fired
    const msg = ctx.notifyCalls.at(-1)!.message;
    expect(msg).toMatch(/ON — mode/);
    expect(msg).toMatch(/sidecar OK/);
    expect(ctx.notifyCalls.at(-1)!.type).toBe("info");
    // Guard line updated from the (now-false) guardDown.
    expect(widgetText(ctx)).not.toMatch(/DOWN/);
  });

  it("flip-to-on with sidecar down → notify reports DOWN (warning) + guard line DOWN", async () => {
    const { pi, ctx } = await boot(dir, "error");
    await pi.commands["guard"].handler("on", ctx);
    const msg = ctx.notifyCalls.at(-1)!.message;
    expect(msg).toMatch(/ON — mode/);
    expect(msg).toMatch(/sidecar DOWN/);
    expect(ctx.notifyCalls.at(-1)!.type).toBe("warning");
    expect(widgetText(ctx)).toMatch(/DOWN \(/);
  });

  it("flip-to-off → NO probe fired (deliberate bypass, no health check)", async () => {
    const { pi, ctx, fetchImpl } = await boot(dir, { verdict: "BENIGN", score: 0.1 });
    const before = fetchImpl.mock.calls.length;
    await pi.commands["guard"].handler("off", ctx);
    expect(fetchImpl.mock.calls.length).toBe(before);
    expect(ctx.notifyCalls.at(-1)!.message).toMatch(/OFF — bypassing/);
  });

  it("bare /guard flipping TO on → probe fires (same as explicit on)", async () => {
    const { pi, ctx, fetchImpl } = await boot(dir, { verdict: "BENIGN", score: 0.1 });
    // Start bypassed so the bare flip lands on "on".
    await pi.commands["guard"].handler("off", ctx);
    const before = fetchImpl.mock.calls.length;
    await pi.commands["guard"].handler("", ctx);
    expect(fetchImpl.mock.calls.length).toBeGreaterThan(before);
    expect(ctx.notifyCalls.at(-1)!.message).toMatch(/sidecar OK/);
  });
});
