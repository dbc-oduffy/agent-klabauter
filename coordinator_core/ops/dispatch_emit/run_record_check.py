"""Check one run: its records are committed, it left nothing untracked, and the ignore rules agree
with the kept-file list.

    python coordinator_core/ops/dispatch_emit/run_record_check.py --repo <root> --run <run_id>

Prints one JSON line; exits 0 clean, 1 on a finding, 2 when the check could not be made.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional, Sequence

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from coordinator_core.git.run import GitResult, run_git  # noqa: E402
from coordinator_core.ops.dispatch_emit import run_artifacts  # noqa: E402
from coordinator_core.ops.state_commit_policy import (  # noqa: E402
    CROSS_BOX_RECORD_FILES,
    is_cross_box_record,
)
from coordinator_core.session.record_homes import home_rel  # noqa: E402

GENERATES = []

_UNLISTED_PROBE = "prompts/a.md"


class CheckError(Exception):
    """The check could not be made; never a clean result."""


def _git(root: Path, args: Sequence[str], *, ok: "tuple[int, ...]" = (0,), data: Optional[bytes] = None) -> GitResult:
    result = run_git(list(args), cwd=str(root), binary=True, input=data)
    if result.returncode not in ok:
        raise CheckError(f"git {' '.join(args[:3])} failed ({result.returncode}): {result.stderr.strip()}")
    return result


def _fields(result: GitResult) -> "list[str]":
    return [f.decode("utf-8", "surrogateescape") for f in result.stdout_bytes.split(b"\0") if f]


def _untracked(root: Path, pathspecs: Sequence[str]) -> "list[str]":
    out = _git(
        root,
        ["--no-optional-locks", "--literal-pathspecs", "status", "--porcelain", "-z", "-uall", "--no-renames",
         "--", *pathspecs],
    )
    return sorted(f[3:] for f in _fields(out) if f.startswith("?? "))


def _uncommitted(root: Path, records: Sequence[str]) -> "list[str]":
    present = [r for r in records if (root / r).is_file()]
    if not present:
        return []
    # An unborn HEAD holds nothing.
    if _git(root, ["rev-parse", "--verify", "-q", "HEAD"], ok=(0, 1)).returncode:
        return sorted(present)
    at_head = set(_fields(_git(root, ["ls-tree", "-r", "-z", "--name-only", "HEAD", "--", *present])))
    differs = set(_fields(_git(
        root, ["--literal-pathspecs", "diff", "--name-only", "-z", "--no-renames", "HEAD", "--", *present]
    )))
    return sorted(r for r in present if r not in at_head or r in differs)


def _lists_agree(root: Path, run_dir: str) -> bool:
    probes = [f"{run_dir}/{name}" for name in (*sorted(CROSS_BOX_RECORD_FILES), _UNLISTED_PROBE)]
    ignored = set(_fields(_git(
        root, ["check-ignore", "--no-index", "-z", "--stdin"], ok=(0, 1),
        data=b"".join(p.encode("utf-8") + b"\0" for p in probes),
    )))
    return all((p in ignored) != is_cross_box_record(p) for p in probes)


def check(repo_root: Path, run_id: str) -> dict:
    """``{run, untracked, uncommitted_records, lists_agree}`` for ``run_id``; raises ``CheckError``
    when the run dir does not exist or git cannot answer."""
    root = Path(repo_root).resolve()
    run_dir = f"{home_rel('warp').rstrip('/')}/{run_id}"
    if run_id in ("", ".", "..") or "/" in run_id or "\\" in run_id or not (root / run_dir).is_dir():
        raise CheckError(f"no run dir for {run_id!r} under {root}")
    outcome = run_artifacts.outcome_locate(root, run_id)
    candidates = run_artifacts.candidate_paths(root, run_id).paths()
    evidence_dir = outcome.rpartition("/")[0]
    return {
        "run": run_id,
        "untracked": _untracked(root, [run_dir, evidence_dir, *candidates]),
        "uncommitted_records": _uncommitted(root, sorted({*candidates, outcome})),
        "lists_agree": _lists_agree(root, run_dir),
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="run_record_check", description=__doc__.partition("\n\n")[0])
    parser.add_argument("--repo", required=True, help="repository root")
    parser.add_argument("--run", required=True, help="run id under state/warp")
    args = parser.parse_args(argv)
    try:
        report = check(Path(args.repo), args.run)
    except CheckError as exc:
        print(f"run_record_check: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report))
    clean = not report["untracked"] and not report["uncommitted_records"] and report["lists_agree"]
    return 0 if clean else 1


if __name__ == "__main__":
    sys.exit(main())
