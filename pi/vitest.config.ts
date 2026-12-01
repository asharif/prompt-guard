import { defineConfig } from "vitest/config";

export default defineConfig({
  test: {
    globals: true,
    coverage: {
      provider: "v8",
      include: [
        "guard-config.ts",
        "guard-client.ts",
        "guard-log.ts",
        "index.ts",
      ],
      exclude: ["*.test.ts", "node_modules/"],
      // vitest 3 reads `thresholds` (plural); `threshold` is silently ignored.
      thresholds: {
        statements: 90,
        branches: 80,
        functions: 100,
        lines: 90,
      },
    },
  },
});
