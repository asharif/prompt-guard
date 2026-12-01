"""prod-mode — thin wrapper around scripts/prod-mode.sh.

The auditable chown/chmod work lives in bash (scripts/prod-mode.sh). This
module only parses argv, resolves the repo root from its own location, and
subprocess-calls the bash script, propagating its exit code. No chown logic
lives here.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

# src/prompt_guard/prod_mode.py → repo root is two levels up.
REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "prod-mode.sh"

USAGE = "Usage: prod-mode <true|false>"


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if len(args) != 1:
        print(USAGE, file=sys.stderr)
        return 2
    arg = args[0]
    if arg not in ("true", "false"):
        print(f"Unknown argument: {arg!r}", file=sys.stderr)
        print(USAGE, file=sys.stderr)
        return 2
    rc = subprocess.run([str(SCRIPT), arg]).returncode
    return rc


if __name__ == "__main__":
    sys.exit(main())
