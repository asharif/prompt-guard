/**
 * guard-config.ts — guard.json load / validate.
 *
 * The extension config lives next to the code, in the *installed* copy of the
 * extension directory (~/.pi/agent/extensions/prompt-guard/guard.json). That is
 * a different file from the server's repo-local guard.json — two processes, two
 * configs; both READMEs carry the callout.
 *
 * The config is READ-ONLY to the extension: it never writes it. The only
 * writable runtime data (the log) lives in the runtime dir (~/.pi/agent/
 * prompt-guard/), outside the root-owned extension dir.
 *
 * Never throws out of load(): missing or corrupt file → defaults (the caller
 * notifies once per session). A stray legacy `bypass` field is ignored with a
 * warning — the bypass toggle is in-memory now.
 */
import { existsSync, readFileSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

export interface GuardConfig {
  /** "shadow" (default) logs + annotates, never blocks; "enforce" blocks. */
  mode: "shadow" | "enforce";
  /** The Phase 1 sidecar's port (default 8090, matches the server default). */
  port: number;
  /** Extension-side policy (D3): block when score > threshold. Strict >. */
  threshold: number;
  /** Client-side round-trip bound; a timeout is a fail-closed block. */
  timeoutMs: number;
  /** Tool-name patterns (exact or * glob) to skip. [] = score everything. */
  skip: string[];
}

/** Directory of the *installed* extension copy — where config lives. */
export const EXT_DIR: string =
  process.env["PROMPT_GUARD_EXT_DIR"] !== undefined
    ? process.env["PROMPT_GUARD_EXT_DIR"]
    : dirname(fileURLToPath(import.meta.url));

export const CONFIG_FILE_NAME = "guard.json";
export const LOG_FILE_NAME = "guard-log.jsonl";
export const LOG1_FILE_NAME = "guard-log.jsonl.1";

/**
 * The runtime dir the log lives in (outside the root-owned extension dir).
 * Overridable via PROMPT_GUARD_LOG_DIR — tests inject a temp dir.
 */
export function runtimeDir(): string {
  return process.env["PROMPT_GUARD_LOG_DIR"] !== undefined
    ? process.env["PROMPT_GUARD_LOG_DIR"]
    : join(homedir(), ".pi", "agent", "prompt-guard");
}

export interface GuardConfigPaths {
  configPath: string;
  logPath: string;
  log1Path: string;
}

export function defaultConfig(): GuardConfig {
  return {
    mode: "shadow",
    port: 8090,
    threshold: 0.5,
    timeoutMs: 5000,
    skip: [],
  };
}

/**
 * Resolve config/log paths. `dir` defaults to the installed extension dir;
 * the log resolves from the runtime dir (never the extension dir).
 */
export function configPaths(dir: string = EXT_DIR): GuardConfigPaths {
  const runtime = runtimeDir();
  return {
    configPath: join(dir, CONFIG_FILE_NAME),
    logPath: join(runtime, LOG_FILE_NAME),
    log1Path: join(runtime, LOG1_FILE_NAME),
  };
}

/**
 * Detailed load of guard.json: the config plus how it resolved.
 * `issue` is "missing" (no file), "corrupt" (unreadable / unparseable), or
 * null (loaded fine). Per-field invalid values always fall back per-field.
 * `strayBypass` is true when the file carries a legacy `bypass` field — it is
 * ignored (the toggle is in-memory now) and reported so the caller can warn
 * once per session. Never throws.
 */
export function loadConfigDetailed(dir: string = EXT_DIR): {
  config: GuardConfig;
  issue: "missing" | "corrupt" | null;
  strayBypass: boolean;
} {
  const defaults = defaultConfig();
  const path = join(dir, CONFIG_FILE_NAME);

  let raw: string | null = null;
  let fileExists = false;
  try {
    fileExists = existsSync(path);
    if (fileExists) raw = readFileSync(path, "utf-8");
  } catch {
    raw = null; // unreadable → defaults
  }
  if (raw === null) {
    return { config: defaults, issue: fileExists ? "corrupt" : "missing", strayBypass: false };
  }

  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return { config: defaults, issue: "corrupt", strayBypass: false }; // corrupt JSON → defaults
  }
  if (typeof parsed !== "object" || parsed === null)
    return { config: defaults, issue: "corrupt", strayBypass: false };
  const obj = parsed as Record<string, unknown>;

  // A legacy/stray bypass field is ignored — the toggle is in-memory now.
  const strayBypass = "bypass" in obj;

  const cfg: GuardConfig = {
    mode: obj.mode === "enforce" || obj.mode === "shadow" ? obj.mode : defaults.mode,
    port:
      typeof obj.port === "number" && Number.isInteger(obj.port) &&
      obj.port >= 1 && obj.port <= 65535
        ? obj.port
        : defaults.port,
    threshold:
      typeof obj.threshold === "number" &&
      Number.isFinite(obj.threshold) &&
      obj.threshold >= 0 && obj.threshold <= 1
        ? obj.threshold
        : defaults.threshold,
    timeoutMs:
      typeof obj.timeoutMs === "number" &&
      Number.isFinite(obj.timeoutMs) && obj.timeoutMs >= 500
        ? obj.timeoutMs
        : defaults.timeoutMs,
    skip:
      Array.isArray(obj.skip) && obj.skip.every((s) => typeof s === "string")
        ? (obj.skip as string[])
        : defaults.skip,
  };

  return { config: cfg, issue: null, strayBypass };
}

/**
 * Load guard.json from `dir` (the extension dir by default).
 * Missing file → defaults, no write-back. Corrupt file / wrong shapes →
 * per-field defaults, never throws.
 */
export function loadConfig(dir: string = EXT_DIR): GuardConfig {
  return loadConfigDetailed(dir).config;
}
