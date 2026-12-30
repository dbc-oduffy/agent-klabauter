"""Two runs of one split over the same three files, the first mid-landing: a repo for `dispatch.ask_stage`.

`build(root, ...)` makes the repo and returns the `ask_stage` params for run `second`;
`python3 <this file> <new dir> [--holder-pid N]` does the same and prints them as JSON.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

from coordinator_core.ops.dispatch_emit import run_token  # noqa: E402
from coordinator_core.ops.dispatch_emit.ask_stage import stage  # noqa: E402
from coordinator_core.win_portability import no_console_creationflags  # noqa: E402

SHARED_FILES = ("pkg/a.py", "pkg/b.py", "pkg/c.py")
BUDGET_SECS = 600.0
_ASK_PARENT = "ask-parent-20261222T000000-000000 ask-20261222T000000-000000"
_RUNS = ("first", "second")


def restamp_claim(root: Path, run_id: str, *, deadline_offset: float = -60.0, holder_pid: Optional[int] = None) -> None:
    """Rewrite the run's claimed token record: `deadline` = now + `deadline_offset`, held by
    `holder_pid` (default: the parent process)."""
    claimed = run_token._record_path(root, run_id, claimed=True)
    record = json.loads(claimed.read_text(encoding="utf-8"))
    record["deadline"] = time.time() + deadline_offset
    record["pid"] = os.getppid() if holder_pid is None else holder_pid
    claimed.write_text(json.dumps(record, sort_keys=True), encoding="utf-8", newline="\n")


def sizing_rel(run_id: str) -> str:
    return f"state/sizings/2026-12/split-{run_id}.yaml"


def _plan_rel(run_id: str) -> str:
    return f"docs/plans/2026-12-22-split-{run_id}.md"


def script_rel(run_id: str) -> str:
    return f"scratch/warp/{run_id}.workflow.mjs"


def _sizing_text(run_id: str) -> str:
    return (
        f"intent: Split slice {run_id}\n"
        f"exit_criterion:\n  statement: the {run_id} slice works\n"
        f"deliverable_id: dlv-split-{run_id}-abc123\n"
        f"em_analysis:\n  ask_parent: {_ASK_PARENT}\n"
    )


def _plan_text(run_id: str) -> str:
    rows = "".join(
        f"- id: C{n}\n  title: {run_id} edits {path}\n  change_kind: code-edit\n"
        f"  surface: {path}\n  writes:\n    - {path}\n"
        for n, path in enumerate(SHARED_FILES, 1)
    )
    return (
        f"---\ndeliverable_id: dlv-split-{run_id}-abc123\n---\n# Split slice {run_id}\n\n"
        f"## Problem\n\nBoth slices edit the same files.\n\n## Tasks\n\n```yaml plan-tasks\n{rows}```\n"
    )


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(root), check=True, capture_output=True, **no_console_creationflags())


def _put(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _make_repo(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    for run_id in _RUNS:
        _put(root, sizing_rel(run_id), _sizing_text(run_id))
        _put(root, _plan_rel(run_id), _plan_text(run_id))
    for path in SHARED_FILES:
        _put(root, path, "# seed\n")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "seed")
    for run_id in _RUNS:
        _put(root, script_rel(run_id), "export const meta = { name: 'x' }\nreturn 1;\n")


def build(root: Path, *, deadline_offset: float = -60.0, holder_pid: Optional[int] = None) -> dict:
    """Make the repo at `root`, stage `first` and leave its landing claim held by `holder_pid`
    (default: the parent process) with `deadline` = now + `deadline_offset`; mint `second` and return
    the `dispatch.ask_stage` params for it."""
    root = Path(root).resolve()
    _make_repo(root)
    tokens = {
        run_id: run_token.mint(root, run_id, script_rel(run_id), sizing_rel=sizing_rel(run_id))
        for run_id in _RUNS
    }
    stage(root, run_id="first", plan_rel=_plan_rel("first"), commit_sizing_rel=sizing_rel("first"))
    if not run_token.redeem(root, "first", tokens["first"], script_rel("first"), budget_secs=BUDGET_SECS):
        raise RuntimeError("the landing claim of run `first` was not taken")
    restamp_claim(root, "first", deadline_offset=deadline_offset, holder_pid=holder_pid)
    return {"run_id": "second", "plan_path": _plan_rel("second"), "commit_sizing_path": sizing_rel("second")}


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="a new directory")
    parser.add_argument("--holder-pid", type=int, default=None)
    args = parser.parse_args(argv)
    if args.root.exists() and any(args.root.iterdir()):
        parser.error(f"{args.root} is not empty")
    print(json.dumps(build(args.root, holder_pid=args.holder_pid)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
