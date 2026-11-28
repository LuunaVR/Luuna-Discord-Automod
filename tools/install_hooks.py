#!/usr/bin/env python3
"""Install the project's git hooks into this repository's .git/hooks directory.

Run once after cloning or initialising the repository. It never overwrites a hook that
differs from ours, so any hook you wrote yourself is left alone and reported.
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

HOOKS = ("pre-commit", "commit-msg", "pre-push")


def install(root: Path) -> int:
    source = root / "tools" / "hooks"
    target = root / ".git" / "hooks"
    if not target.is_dir():
        print("this is not a git repository, run git init first", file=sys.stderr)
        return 1
    status = 0
    for name in HOOKS:
        wanted = (source / name).read_bytes()
        destination = target / name
        if destination.exists() and destination.read_bytes() != wanted:
            print(f"{name}: a different hook already exists, not overwriting it", file=sys.stderr)
            status = 1
            continue
        destination.write_bytes(wanted)
        destination.chmod(destination.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        print(f"{name}: installed")
    return status


if __name__ == "__main__":
    raise SystemExit(install(Path(os.environ.get("AUTOMOD_REPO_ROOT", Path(__file__).resolve().parent.parent))))
