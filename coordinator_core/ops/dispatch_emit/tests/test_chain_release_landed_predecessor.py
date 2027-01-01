"""A predecessor whose halt marker is landed at an ancestor of HEAD releases its successor without a refire."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import run_close
from coordinator_core.win_portability import no_console_creationflags

pytestmark = pytest.mark.spawns_process

PRED = "ask-20261023T145034-5e68da"
SUCC = "ask-20261023T145034-3c1297"
_SLICE = "state/sizings/succ-slice.yaml"


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(root), check=True, capture_output=True, text=True, **no_console_creationflags()
    ).stdout.strip()


def _repo(tmp_path: Path, marker_sha: str | None, sibling_status: str = "routed") -> tuple[Path, str]:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@t.example")
    _git(root, "config", "user.name", "t")
    (root / "a.txt").write_text("a", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "seed")
    head = _git(root, "rev-parse", "HEAD")
    if marker_sha is not None:
        rd = root / "state" / "warp" / PRED
        rd.mkdir(parents=True)
        sha = head if marker_sha == "HEAD" else marker_sha
        (rd / "halted.json").write_text(
            json.dumps({"status": "landed", "halted": "commit", "sizing_rel": "state/sizings/x.yaml", "sha": sha}),
            encoding="utf-8",
        )
        _git(root, "add", "state")
        _git(root, "commit", "-q", "-m", "marker")
    sd =root / "scratch" / "warp" / PRED
    sd.mkdir(parents=True)
    (sd / "sibling-status.json").write_text(json.dumps({"status": sibling_status}), encoding="utf-8")
    return root, head


def _parent() -> contract.ParentRecord:
    return contract.ParentRecord(
        parent_id="p",
        runs=(
            contract.SiblingRun(run_id=PRED, label="first", status=contract.STATUS_READY),
            contract.SiblingRun(run_id=SUCC, label="second", after=(PRED,), status=contract.STATUS_AFTER, slice_sizing=_SLICE),
        ),
    )


def test_landed_marker_at_an_ancestor_releases_the_successor_though_status_reads_routed(tmp_path: Path) -> None:
    root, _head = _repo(tmp_path, "HEAD")
    statuses, summary = run_close.release_view(root, _parent())
    assert statuses[PRED] != contract.STATUS_LANDED
    assert len(summary["released"]) == 1 and _SLICE in summary["released"][0]


def test_a_non_ancestor_sha_releases_nothing(tmp_path: Path) -> None:
    root, _head = _repo(tmp_path, "f" * 40)
    _statuses, summary = run_close.release_view(root, _parent())
    assert not summary["released"]


def test_no_marker_releases_nothing(tmp_path: Path) -> None:
    root, _head = _repo(tmp_path, None)
    _statuses, summary = run_close.release_view(root, _parent())
    assert not summary["released"]


def test_an_uncommitted_marker_releases_nothing_and_mints_no_run(tmp_path: Path) -> None:
    root, _head = _repo(tmp_path, "HEAD")
    _git(root, "rm", "-q", "--cached", f"state/warp/{PRED}/halted.json")
    _git(root, "commit", "-q", "-m", "untrack marker")
    _statuses, summary = run_close.release_view(root, _parent())
    assert not summary["released"]
    assert sorted(p.name for p in (root / "state" / "warp").iterdir()) == [PRED]
