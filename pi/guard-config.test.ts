import { describe, expect, it, vi, beforeEach, afterEach } from "vitest";
import { mkdtempSync, mkdirSync, writeFileSync, rmSync, existsSync } from "node:fs";
import { homedir } from "node:os";
import { tmpdir } from "node:os";
import { join } from "node:path";

import {
  CONFIG_FILE_NAME,
  LOG_FILE_NAME,
  LOG1_FILE_NAME,
  configPaths,
  defaultConfig,
  loadConfig,
  loadConfigDetailed,
  runtimeDir,
} from "./guard-config.js";

let dir: string;
beforeEach(() => {
  dir = mkdtempSync(join(tmpdir(), "pg-cfg-"));
});
afterEach(() => {
  delete process.env["PROMPT_GUARD_LOG_DIR"];
  rmSync(dir, { recursive: true, force: true });
});

const expectedDefaults = {
  mode: "shadow" as const,
  port: 8090,
  threshold: 0.5,
  timeoutMs: 5000,
  skip: [],
};

describe("defaultConfig", () => {
  it("returns the spec defaults (no bypass — it is in-memory now)", () => {
    expect(defaultConfig()).toEqual(expectedDefaults);
    expect("bypass" in defaultConfig()).toBe(false);
  });
});

describe("runtimeDir", () => {
  it("defaults to ~/.pi/agent/prompt-guard", () => {
    expect(runtimeDir()).toBe(join(homedir(), ".pi", "agent", "prompt-guard"));
  });

  it("honors PROMPT_GUARD_LOG_DIR", () => {
    process.env["PROMPT_GUARD_LOG_DIR"] = "/tmp/pg-runtime-override";
    expect(runtimeDir()).toBe("/tmp/pg-runtime-override");
  });
});

describe("configPaths", () => {
  it("resolves the config from the extension dir and the log from the runtime dir", () => {
    process.env["PROMPT_GUARD_LOG_DIR"] = join(dir, "runtime");
    const paths = configPaths(dir);
    expect(paths.configPath).toBe(join(dir, CONFIG_FILE_NAME));
    expect(paths.logPath).toBe(join(dir, "runtime", LOG_FILE_NAME));
    expect(paths.log1Path).toBe(join(dir, "runtime", LOG1_FILE_NAME));
  });

  it("defaults the log path to the runtime dir (not the extension dir)", () => {
    const paths = configPaths(dir);
    expect(paths.logPath).toBe(
      join(homedir(), ".pi", "agent", "prompt-guard", LOG_FILE_NAME),
    );
    expect(paths.logPath).not.toContain(dir);
  });
});

describe("loadConfig", () => {
  it("missing file → defaults (no write-back)", () => {
    const cfg = loadConfig(dir);
    expect(cfg).toEqual(expectedDefaults);
    expect(existsSync(join(dir, CONFIG_FILE_NAME))).toBe(false);
  });

  it("valid file → parsed values", () => {
    writeFileSync(
      join(dir, CONFIG_FILE_NAME),
      JSON.stringify({ mode: "enforce", port: 9090, threshold: 0.9, timeoutMs: 2000, skip: ["mcp__brave_search__*"] }),
    );
    expect(loadConfig(dir)).toEqual({
      mode: "enforce",
      port: 9090,
      threshold: 0.9,
      timeoutMs: 2000,
      skip: ["mcp__brave_search__*"],
    });
  });

  it("corrupt JSON → defaults, never throws", () => {
    writeFileSync(join(dir, CONFIG_FILE_NAME), "{ not json !!!");
    expect(loadConfig(dir)).toEqual(expectedDefaults);
  });

  it("non-object JSON → defaults", () => {
    writeFileSync(join(dir, CONFIG_FILE_NAME), '"just a string"');
    expect(loadConfig(dir)).toEqual(expectedDefaults);
    writeFileSync(join(dir, CONFIG_FILE_NAME), "null");
    expect(loadConfig(dir)).toEqual(expectedDefaults);
  });

  it("out-of-range values fall back per-field, valid fields survive", () => {
    writeFileSync(
      join(dir, CONFIG_FILE_NAME),
      JSON.stringify({
        mode: "bogus",          // → shadow
        port: 0,                // → 8090
        threshold: 1.5,         // → 0.5
        timeoutMs: 10,          // → 5000
        skip: "not-an-array",   // → []
      }),
    );
    expect(loadConfig(dir)).toEqual(expectedDefaults);
  });

  it("boundary values are accepted (0/1 threshold, port 1/65535, timeoutMs 500)", () => {
    writeFileSync(
      join(dir, CONFIG_FILE_NAME),
      JSON.stringify({ port: 1, threshold: 0, timeoutMs: 500 }),
    );
    const cfg = loadConfig(dir);
    expect(cfg.port).toBe(1);
    expect(cfg.threshold).toBe(0);
    expect(cfg.timeoutMs).toBe(500);
  });

  it("negative / NaN / non-numeric values fall back", () => {
    writeFileSync(
      join(dir, CONFIG_FILE_NAME),
      JSON.stringify({ port: -1, threshold: NaN, timeoutMs: "fast" }),
    );
    const cfg = loadConfig(dir);
    expect(cfg.port).toBe(8090);
    expect(cfg.threshold).toBe(0.5);
    expect(cfg.timeoutMs).toBe(5000);
  });

  it("skip with non-string elements → default []", () => {
    writeFileSync(join(dir, CONFIG_FILE_NAME), JSON.stringify({ skip: ["ok", 42] }));
    expect(loadConfig(dir).skip).toEqual([]);
  });

  it("unreadable file (guard.json is a directory) → defaults, issue corrupt", () => {
    mkdirSync(join(dir, CONFIG_FILE_NAME)); // existsSync → true; readFileSync throws
    const { config, issue } = loadConfigDetailed(dir);
    expect(config).toEqual(expectedDefaults);
    expect(issue).toBe("corrupt");
  });

  it("missing file → defaults, issue missing", () => {
    const { config, issue } = loadConfigDetailed(dir);
    expect(config).toEqual(expectedDefaults);
    expect(issue).toBe("missing");
  });

  it("valid file → issue null", () => {
    writeFileSync(join(dir, CONFIG_FILE_NAME), JSON.stringify({ mode: "enforce" }));
    const { config, issue } = loadConfigDetailed(dir);
    expect(config.mode).toBe("enforce");
    expect(issue).toBeNull();
  });
});

describe("stray legacy bypass field", () => {
  it("is ignored (never parsed into the config) and reported", () => {
    writeFileSync(
      join(dir, CONFIG_FILE_NAME),
      JSON.stringify({ mode: "enforce", bypass: true, port: 9090 }),
    );
    const { config, issue, strayBypass } = loadConfigDetailed(dir);
    expect(issue).toBeNull();
    expect(strayBypass).toBe(true);
    expect(config.mode).toBe("enforce");
    expect(config.port).toBe(9090);
    expect("bypass" in config).toBe(false);
  });

  it("is ignored even when it is not a boolean", () => {
    writeFileSync(
      join(dir, CONFIG_FILE_NAME),
      JSON.stringify({ bypass: "yes" }),
    );
    const { config, strayBypass } = loadConfigDetailed(dir);
    expect(strayBypass).toBe(true);
    expect("bypass" in config).toBe(false);
  });

  it("absent bypass → no report", () => {
    writeFileSync(
      join(dir, CONFIG_FILE_NAME),
      JSON.stringify({ mode: "enforce" }),
    );
    const { strayBypass } = loadConfigDetailed(dir);
    expect(strayBypass).toBe(false);
  });

  it("does not warn inside the loader (the caller warns once per session)", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    writeFileSync(join(dir, CONFIG_FILE_NAME), JSON.stringify({ bypass: true }));
    loadConfigDetailed(dir);
    expect(warn).not.toHaveBeenCalled();
    warn.mockRestore();
  });
});
