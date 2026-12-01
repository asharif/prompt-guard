#!/bin/bash
# prod-mode.sh — flip the repo between prod mode and dev mode.
#
# Usage: prod-mode.sh <true|false>
#   true   — lock the repo: chown -R root:<root's primary group>, files → 644
#            (executables preserved → 755), dirs → 755. Root-only edit after this.
#            (macOS has no "root" group — root's primary group is "wheel"; the
#            group is resolved with id -gn root so both platforms work.)
#   false  — restore ownership to the invoking user ($SUDO_USER, falling back
#            to $USER) with their group; same chmod. Idempotent.
#
# Both directions require root — they fail loudly (exit 1), never silently
# no-op. The repo root is resolved from this script's own location, never
# from the cwd. No chown logic lives in the Python wrapper — this file is
# the auditable part.
#
# Exit codes: 0 success, 1 not root / chown failed, 2 bad usage.
set -euo pipefail

if [ $# -ne 1 ] || { [ "$1" != "true" ] && [ "$1" != "false" ]; }; then
  echo "Usage: prod-mode.sh <true|false>" >&2
  exit 2
fi
arg="$1"

if [ "$(id -u)" -ne 0 ]; then
  echo "prod-mode: must run as root (e.g. sudo uv run prod-mode $arg — run from the repo root)" >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

chmod_repo() {
  # Files with any execute bit → 755; all other files → 644; dirs → 755.
  find "$REPO_ROOT" -type d -exec chmod 755 {} +
  find "$REPO_ROOT" -type f \( -perm -u+x -o -perm -g+x -o -perm -o+x \) -exec chmod 755 {} +
  find "$REPO_ROOT" -type f ! -perm -u+x ! -perm -g+x ! -perm -o+x -exec chmod 644 {} +
}

if [ "$arg" = "true" ]; then
  root_group="$(id -gn root)"
  if [ -z "$root_group" ]; then
    echo "prod-mode: could not resolve root's primary group" >&2
    exit 1
  fi
  echo "prod-mode: chowning $REPO_ROOT -> root:$root_group"
  if ! chown -R "root:$root_group" "$REPO_ROOT"; then
    echo "prod-mode: chown failed ($REPO_ROOT -> root:$root_group)" >&2
    exit 1
  fi
else
  user="${SUDO_USER:-${USER:-}}"
  if [ -z "$user" ]; then
    echo "prod-mode: could not determine the invoking user (\$SUDO_USER and \$USER are both empty)" >&2
    exit 1
  fi
  if ! id "$user" >/dev/null 2>&1; then
    echo "prod-mode: unknown user $user (SUDO_USER=${SUDO_USER:-<unset>}, USER=${USER:-<unset>})" >&2
    exit 1
  fi
  group="$(id -gn "$user")"
  if [ -z "$group" ]; then
    # Fallback: the numeric GID — always resolvable for an existing user.
    gid="$(id -g "$user")"
    if [ -n "$gid" ]; then
      group="$gid"
    else
      echo "prod-mode: could not resolve the primary group for $user" >&2
      exit 1
    fi
  fi
  echo "prod-mode: restoring ownership $REPO_ROOT -> $user:$group"
  if ! chown -R "$user:$group" "$REPO_ROOT"; then
    echo "prod-mode: chown failed ($REPO_ROOT -> $user:$group)" >&2
    exit 1
  fi
fi

if ! chmod_repo; then
  echo "prod-mode: chmod failed ($REPO_ROOT)" >&2
  exit 1
fi

echo "prod-mode: done ($arg) — $REPO_ROOT"
