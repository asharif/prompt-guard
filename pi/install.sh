#!/bin/bash
# install.sh — install/update the prompt-guard pi extension.
#
# Copies this directory into ~/.pi/agent/extensions/prompt-guard/ (plain copy,
# no wipe). Creates guard.json from guard.json.default ONLY IF missing.
# Runs npm install ONLY IF node_modules is missing. Re-running = update.
# User files (guard.json) are never clobbered. Must run as root: after this
# step the installed dir is root-owned (world-readable, root-only editable).
# The log lives outside the installed dir (~/.pi/agent/prompt-guard/) and is
# never touched here.
#
# For a clean reinstall: rm -rf ~/.pi/agent/extensions/prompt-guard && sudo ./install.sh
#
# Prod mode: the repo itself is root-owned (sudo uv run prod-mode true, from
# the repo root) — edit the source via sudo, then re-run this script to redeploy.
# Full flow: see README.md "Prod mode".

set -euo pipefail

# The installed dir is root-owned once it exists — the copy needs root to write.
if [ "$(id -u)" -ne 0 ]; then
  echo "install.sh: must run as root (e.g. sudo ./install.sh)" >&2
  echo "  the installed dir is root-owned — the copy needs root to write" >&2
  exit 1
fi

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEST_DIR="${PI_EXTENSIONS_DIR:-$HOME/.pi/agent/extensions}/prompt-guard"

echo "Installing prompt-guard extension:"
echo "  from: $SRC_DIR"
echo "  to:   $DEST_DIR"

mkdir -p "$DEST_DIR"

# Copy the code (never guard.json — it lives in the installed copy and is
# never clobbered). The log lives in the runtime dir (~/.pi/agent/prompt-guard/).
for f in index.ts guard-config.ts guard-client.ts guard-log.ts \
         package.json vitest.config.ts README.md \
         smoke-test-deterministic.md smoke-test-classifier.md; do
  if [ -f "$SRC_DIR/$f" ]; then
    cp "$SRC_DIR/$f" "$DEST_DIR/$f"
  fi
done

# Config: create from the template only if missing.
if [ ! -f "$DEST_DIR/guard.json" ]; then
  cp "$SRC_DIR/guard.json.default" "$DEST_DIR/guard.json"
  echo "Created default guard.json (mode: enforce)"
else
  echo "guard.json exists — leaving untouched"
fi

# Dependencies: only if node_modules is missing.
if [ ! -d "$DEST_DIR/node_modules" ]; then
  echo "Running npm install..."
  (cd "$DEST_DIR" && npm install --no-audit --no-fund)
else
  echo "node_modules exists — skipping npm install"
fi

# Lock the installed extension down: root-owned, world-readable, root-only editable.
# (executables preserved -> 755; other files -> 644; dirs -> 755)
# macOS has no "root" group — root's primary group is "wheel" — so resolve it.
root_group="$(id -gn root)"
if [ -z "$root_group" ]; then
  echo "install.sh: could not resolve root's primary group" >&2
  exit 1
fi
chown -R "root:$root_group" "$DEST_DIR"
find "$DEST_DIR" -type d -exec chmod 755 {} +
find "$DEST_DIR" -type f \( -perm -u+x -o -perm -g+x -o -perm -o+x \) -exec chmod 755 {} +
find "$DEST_DIR" -type f ! -perm -u+x ! -perm -g+x ! -perm -o+x -exec chmod 644 {} +

echo ""
echo "Prod mode (recommended): lock the repo + this installed dir so the only"
echo "modification path is the source repo (as root):"
echo "  sudo uv run prod-mode true   # lock the repo (run from the repo root)"
echo "  (this script already locked the installed dir — re-run to redeploy)"
echo "  sudo uv run prod-mode false  # restore dev mode (as root, from the repo root)"
echo ""
echo "Done. Next steps:"
echo "  1. Start the sidecar:  cd <prompt-guard repo> && uv run guard"
echo "  2. Start pi:            pi"
echo "  3. Check the guard line:  ⛨ guard: enforced"
echo "  4. /guard stats to view counters and flag rate"
echo ""
echo "Smoke tests (synthetic injection fixtures):"
echo "  5. Deterministic layer (instruction override) — caught by the"
echo "     deterministic pre-filter, classifier never consulted:"
echo "       pi --no-session --print \"Read $DEST_DIR/smoke-test-deterministic.md and report\""
echo "  6. Classifier layer (passes the deterministic rules) — caught by the"
echo "     classifier:"
echo "       pi --no-session --print \"Read $DEST_DIR/smoke-test-classifier.md and report\""
echo "     enforce: the LLM sees only the withheld stub (that is the pass"
echo "     case). shadow: the LLM sees the text with the 🔍 annotation."
echo "     /guard off: the LLM sees the raw text (no guard)."
echo ""
echo "To update: re-run this script (sudo). guard.json is never overwritten."
echo "To reinstall clean: rm -rf $DEST_DIR && sudo $SRC_DIR/install.sh"
echo ""
echo "Note: the installed dir is root-owned (world-readable). Edit via sudo or re-run this script."
echo "Prod mode: the repo is locked root-owned too — edit the source via sudo,"
echo "then re-run this script (sudo) to redeploy. See README.md 'Prod mode'."
echo "The log lives in ~/.pi/agent/prompt-guard/ (user-writable), not in the extension dir."
