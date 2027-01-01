"""End to end: a halt records a file carrying a peer run's unlanded hunk and leaves the tree bytes as they are."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halt_tree_evict
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

PATH = "pkg/mod.py"
HEAD = b"a = 1\nb = 2\nc = 3\nd = 4\n"
PEER_LIVE = b"a = 1\nb = 2\n# peer hunk one\npeer_two = 2\nc = 3\nd = 4\n"
OWN = "ask-own"


def _git(root: Path, *args: str) -> str:
    out = git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=root, check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return out.stdout.strip()


def _world(tmp_path: Path) -> tuple[Path, Path, str]:
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    _git(root, "init", "-q")
    (root / PATH).write_bytes(HEAD)
    _git(root, "add", PATH)
    _git(root, "commit", "-q", "-m", "base")
    base_sha = _git(root, "rev-parse", f"HEAD:{PATH}")
    peer = f"ask-{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-aaaaaa"
    rdir = root / "state" / "warp" / peer
    rdir.mkdir(parents=True)
    (rdir / "manifest.json").write_text(
        json.dumps({"rows": [{"id": "C1", "writes": [PATH]}], "doc_writes": [], "write_baseline": {PATH: base_sha}}),
        encoding="utf-8",
    )
    (rdir / "halted.json").write_text(
        json.dumps({"status": "halted", "run_artifacts": {"withheld": {PATH: "left in tree"}}}), encoding="utf-8"
    )
    (root / PATH).write_bytes(PEER_LIVE)
    return root, tmp_path / "rec", peer


def test_halt_over_a_file_carrying_peer_hunks_records_it_and_keeps_the_tree(tmp_path):
    root, rec, _peer = _world(tmp_path)
    index = halt_tree_evict.evict(root, rec, [PATH])
    assert index[PATH]["head"] == _git(root, "rev-parse", f"HEAD:{PATH}") != index[PATH]["blob"]
    assert (rec / halt_tree_evict.BLOBS_DIR / index[PATH]["blob"]).read_bytes() == PEER_LIVE
    assert (root / PATH).read_bytes() == PEER_LIVE


def test_halt_over_an_own_edit_on_a_peer_hunk_keeps_the_tree(tmp_path):
    root, rec, _peer = _world(tmp_path)
    mine = PEER_LIVE + b"mine = 1\n"
    (root / PATH).write_bytes(mine)
    index = halt_tree_evict.evict(root, rec, [PATH])
    assert PATH in index
    assert (root / PATH).read_bytes() == mine
