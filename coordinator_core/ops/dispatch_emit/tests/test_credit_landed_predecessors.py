"""credit_landed_predecessors credits a predecessor only on its HEAD-tree landed marker."""

from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ops.dispatch_emit import ask_fanout_contract as c
from coordinator_core.ops.dispatch_emit.tests._git_fixture import _git, seed_repo

BOGUS_SHA = "f" * 40


def _head(root: Path) -> str:
    return _git(["rev-parse", "HEAD"], root).strip()


def _marker(root: Path, rid: str, payload: dict, commit: bool = False) -> None:
    path = root / "state" / "warp" / rid / "halted.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    if commit:
        _git(["add", str(path.relative_to(root))], root)
        _git(["commit", "-q", "-m", f"marker {rid}"], root)


def _credit(root: Path, status: str = c.STATUS_HALTED) -> str:
    return c.credit_landed_predecessors(root, {"A": status, "B": c.STATUS_AFTER}, ["A"])["A"]


def test_credited_when_landed_and_reachable(tmp_path):
    root = seed_repo(tmp_path / "repo")
    _marker(root, "A", {"status": "landed", "sha": _head(root)}, commit=True)
    assert _credit(root) == c.STATUS_LANDED
    assert _credit(root, c.STATUS_READY) == c.STATUS_LANDED


def test_input_mapping_is_not_mutated(tmp_path):
    root = seed_repo(tmp_path / "repo")
    _marker(root, "A", {"status": "landed", "sha": _head(root)}, commit=True)
    statuses = {"A": c.STATUS_HALTED}
    c.credit_landed_predecessors(root, statuses, ["A"])
    assert statuses == {"A": c.STATUS_HALTED}


def test_not_credited_when_running(tmp_path):
    root = seed_repo(tmp_path / "repo")
    _marker(root, "A", {"status": "landed", "sha": _head(root)}, commit=True)
    assert _credit(root, c.STATUS_RUNNING) == c.STATUS_RUNNING


def test_not_credited_when_marker_uncommitted(tmp_path):
    root = seed_repo(tmp_path / "repo")
    _marker(root, "A", {"status": "landed", "sha": _head(root)})
    assert _credit(root) == c.STATUS_HALTED


def test_not_credited_when_sha_unresolved(tmp_path):
    root = seed_repo(tmp_path / "repo")
    _marker(root, "A", {"status": "landed", "sha": BOGUS_SHA}, commit=True)
    assert _credit(root) == c.STATUS_HALTED


def test_not_credited_when_sha_not_ancestor(tmp_path):
    root = seed_repo(tmp_path / "repo")
    _git(["checkout", "-q", "-b", "side"], root)
    (root / "side.txt").write_text("x\n", encoding="utf-8")
    _git(["add", "side.txt"], root)
    _git(["commit", "-q", "-m", "side"], root)
    side = _head(root)
    _git(["checkout", "-q", "-"], root)
    _marker(root, "A", {"status": "landed", "sha": side}, commit=True)
    assert _credit(root) == c.STATUS_HALTED


def test_not_credited_when_marker_not_landed(tmp_path):
    root = seed_repo(tmp_path / "repo")
    _marker(root, "A", {"status": "halted", "sha": _head(root)}, commit=True)
    assert _credit(root) == c.STATUS_HALTED
