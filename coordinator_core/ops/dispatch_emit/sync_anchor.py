"""Upstream/HEAD sha anchors recorded on EM-run evidence entries, and the ancestry check that judges a sync criterion against them."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional

_GIT_TIMEOUT = 30


def _git(root: Path, *args: str) -> Optional["subprocess.CompletedProcess[str]"]:
    try:
        return subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _rev_parse(root: Path, rev: str) -> Optional[str]:
    done = _git(root, "rev-parse", "--verify", "--quiet", rev)
    if done is None or done.returncode != 0:
        return None
    sha = done.stdout.strip()
    return sha or None


def upstream_sha(root: Path) -> Optional[str]:
    """Full sha of `@{upstream}` in `root`; None when the branch has no upstream or git fails."""
    return _rev_parse(Path(root), "@{upstream}")


def head_sha(root: Path) -> Optional[str]:
    """Full sha of HEAD in `root`; None when git fails."""
    return _rev_parse(Path(root), "HEAD")


def reached(root: Path, sha: str) -> Optional[bool]:
    """True when `sha` is an ancestor of HEAD in `root`, False when it is not, None when git cannot tell (unknown sha, no git)."""
    if not isinstance(sha, str) or not sha or sha.startswith("-"):
        return None
    done = _git(Path(root), "merge-base", "--is-ancestor", sha, "HEAD")
    if done is None:
        return None
    if done.returncode == 0:
        return True
    if done.returncode == 1:
        return False
    return None


def recorded_anchors(plan_text: str, plan_file: Path) -> Dict[str, dict]:
    """`{row_id: {upstream_sha, head_sha, recorded_at}}` for each EM-run row whose latest evidence entry carries a sha stamp.

    The latest entry wins. Never raises: a missing sidecar or unparsable spine yields `{}`.
    """
    try:
        from coordinator_core.ops.dispatch_emit.em_leg_met import _is_em_leg
        from coordinator_core.ops.plan_tasks_mutate import read_row_evidence
        from coordinator_core.ops.plan_tasks_render import load_rows

        rows = load_rows(plan_text).rows
        if not rows:
            return {}
        evidence = read_row_evidence(plan_file)
        anchors: Dict[str, dict] = {}
        for row in rows:
            rid = row.get("id")
            if not isinstance(rid, str) or not _is_em_leg(row):
                continue
            entries = evidence.get(rid) if isinstance(evidence, dict) else None
            if not isinstance(entries, list) or not entries or not isinstance(entries[-1], dict):
                continue
            latest = entries[-1]
            up, head = latest.get("upstream_sha"), latest.get("head_sha")
            if not (isinstance(up, str) and up) and not (isinstance(head, str) and head):
                continue
            anchors[rid] = {
                "upstream_sha": up if isinstance(up, str) and up else None,
                "head_sha": head if isinstance(head, str) and head else None,
                "recorded_at": str(latest.get("recorded_at") or ""),
            }
        return anchors
    except Exception:
        return {}


def anchors_with_reached(plan_file: Path, root: Path) -> Dict[str, dict]:
    """`recorded_anchors` for `plan_file`, each entry gaining `reached` judged in `root` against its recorded upstream sha."""
    plan_file = Path(plan_file)
    try:
        text = plan_file.read_text(encoding="utf-8")
    except OSError:
        return {}
    out = recorded_anchors(text, plan_file)
    for info in out.values():
        sha = info.get("upstream_sha")
        info["reached"] = reached(root, sha) if sha else None
    return out


def main(argv: Optional[List[str]] = None) -> int:
    """Print the plan's recorded sync anchors with `reached` as JSON (`{}` when none); always exits 0."""
    parser = argparse.ArgumentParser(prog="sync_anchor")
    parser.add_argument("plan")
    parser.add_argument("--root", default=".")
    args = parser.parse_args(argv)
    print(json.dumps(anchors_with_reached(Path(args.plan), Path(args.root)), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
