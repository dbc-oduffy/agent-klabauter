"""On-demand unlanded-ask sweep: `python -m coordinator_core.ops.dispatch_emit.unlanded_ask_sweep [--repo ROOT]`.

Runs the same `unlanded_ask.tick` the warm-server idle tick runs, from a cold cache, and prints its actions as JSON.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional

from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.lifecycle import main_worktree_root
from coordinator_core.ops.dispatch_emit import unlanded_ask


def main(argv: Optional[list] = None) -> int:
    """Sweep `--repo` (default: the main worktree of the current directory) once; print the actions as JSON; exit 0."""
    parser = argparse.ArgumentParser(prog="unlanded_ask_sweep", description=__doc__)
    parser.add_argument("--repo", default=None, help="repository root (default: main worktree of the cwd)")
    args = parser.parse_args(argv)
    start = Path(args.repo) if args.repo else Path.cwd()
    root = main_worktree_root(resolve_git_common_dir(start))
    unlanded_ask.reset()
    print(json.dumps(unlanded_ask.tick(root)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
