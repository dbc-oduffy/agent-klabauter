"""No path under the push-pending memo-outbox directory is tracked by git: it is runtime state."""

from __future__ import annotations

import subprocess
from pathlib import Path

PUSH_PENDING = ".coordinator-local/memo-outbox/push-pending/"


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[4]


def test_no_push_pending_path_is_tracked():
    root = _repo_root()
    out = subprocess.run(
        ["git", "--no-optional-locks", "ls-files", "--", PUSH_PENDING],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.split()
    assert out == [], f"tracked runtime-state paths under {PUSH_PENDING}: {out}"


def test_push_pending_is_gitignored():
    root = _repo_root()
    probe = subprocess.run(
        ["git", "--no-optional-locks", "check-ignore", "-q", PUSH_PENDING + "probe.json"],
        cwd=root,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert probe.returncode == 0
