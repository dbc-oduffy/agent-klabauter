"""Pin: no run-dir raw blob store (withheld-blobs, stage-dirt-blobs) is git-tracked."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.testing import git_setup
from coordinator_core.testing.git_template import git_template_session, init_repo_from_template  # noqa: F401

pytestmark = [pytest.mark.spawns_process]

BLOB_STORE_PATHSPECS = ("state/warp/*/withheld-blobs/*", "state/warp/*/stage-dirt-blobs/*")
REPO_ROOT = Path(__file__).resolve().parents[2]


def _ls_files(root: Path, *pathspecs: str) -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", "-z", "--", *pathspecs],
        cwd=str(root),
        capture_output=True,
        check=True,
        **no_console_creationflags(),
    ).stdout
    return [p.decode("utf-8", "surrogateescape") for p in out.split(b"\0") if p]


def test_no_tracked_run_dir_blob_store_paths() -> None:
    if not (REPO_ROOT / ".git").exists():
        pytest.skip("not a git checkout")
    assert _ls_files(REPO_ROOT, *BLOB_STORE_PATHSPECS) == []


def test_pathspecs_match_tracked_blob_store_paths(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    init_repo_from_template(root, branch="main")
    hit = [
        "state/warp/run-a/withheld-blobs/abc",
        "state/warp/run-b/stage-dirt-blobs/def",
    ]
    miss = ["state/warp/run-a/halted.json", "state/other/withheld-blobs-note.md"]
    for rel in hit + miss:
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x\n", encoding="utf-8")
    git_setup.run(["git", "add", "-f", "."], cwd=str(root), check=True, **no_console_creationflags())
    assert sorted(_ls_files(root, *BLOB_STORE_PATHSPECS)) == sorted(hit)
