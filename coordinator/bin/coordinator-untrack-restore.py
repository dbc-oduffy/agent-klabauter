#!/usr/bin/env python3
"""coordinator-untrack-restore: the post-merge and post-checkout hook entry that writes back the files an
`Untracks:` commit removed from the index (`coordinator_core.ops.untrack_restore`).

Usage: coordinator-untrack-restore post-merge [<squash-flag>]
       coordinator-untrack-restore post-checkout <old-sha> <new-sha> <branch-flag>
       coordinator-untrack-restore --repo <r> --between <old> <new>

Always exits 0: a hook never fails the git operation it rides."""
from __future__ import annotations

import os
import subprocess
import sys


def _hook_args(argv: list) -> list:
    """`untrack_restore.main` argv for a hook invocation, or [] when the hook has nothing to restore."""
    if not argv:
        return []
    name, rest = argv[0], argv[1:]
    cwd = os.getcwd()
    if name == "post-merge":
        if subprocess.run(
            ["git", "rev-parse", "--verify", "-q", "ORIG_HEAD"],
            capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).returncode != 0:
            print("coordinator-untrack-restore: ORIG_HEAD missing; nothing restored", file=sys.stderr)
            return []
        return ["--repo", cwd, "--between", "ORIG_HEAD", "HEAD"]
    if name == "post-checkout":
        if len(rest) >= 3 and rest[2] == "1" and rest[0].strip("0"):
            return ["--repo", cwd, "--between", rest[0], rest[1]]
        return []
    return argv


def main(argv: list) -> int:
    if argv[:1] in (["--help"], ["-h"]):
        print(__doc__)
        return 0
    try:
        import lib  # noqa: F401 -- bootstraps coordinator/bin/lib onto sys.path
        import cc_invoke

        cc_invoke.ensure_engine_on_path(__file__)
        from coordinator_core.ops import untrack_restore
        args = _hook_args(argv)
        if args:
            untrack_restore.main(args)
    except Exception as exc:  # noqa: BLE001 -- fail open
        print(f"coordinator-untrack-restore: {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
