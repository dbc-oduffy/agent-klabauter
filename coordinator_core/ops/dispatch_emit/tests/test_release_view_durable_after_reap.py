"""release_view reads terminal sibling status from tracked halted.json once scratch is reaped."""

from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ops.dispatch_emit import ask_fanout_contract as c
from coordinator_core.ops.dispatch_emit import run_close, sibling_status
from coordinator_core.ops.dispatch_emit.tests._git_fixture import _git, seed_repo
from coordinator_core.warp_fire import fire_command

PARENT = "ask-parent-20261015T000000-abcdef"
BOGUS_SHA = "f" * 40


def _run(rid, after=(), status=c.STATUS_READY):
    return c.SiblingRun(rid, rid, tuple(after), f"state/sizings/{rid}.yaml", status)


def _repo(tmp_path: Path) -> Path:
    root = seed_repo(tmp_path / "repo")
    parent = c.ParentRecord(PARENT, (_run("A"), _run("B", ["A"], c.STATUS_AFTER)))
    rec = root / c.parent_record_rel(PARENT)
    rec.parent.mkdir(parents=True, exist_ok=True)
    rec.write_text(json.dumps(parent.to_json()), encoding="utf-8")
    return root


def _head(root: Path) -> str:
    return _git(["rev-parse", "HEAD"], root).strip()


def _marker(root: Path, rid: str, payload: dict, commit: bool = False):
    path = root / "state" / "warp" / rid / "halted.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    if commit:
        _git(["add", str(path.relative_to(root))], root)
        _git(["commit", "-q", "-m", f"marker {rid}"], root)


def _parent(root: Path) -> c.ParentRecord:
    return c.ParentRecord.from_json(json.loads((root / c.parent_record_rel(PARENT)).read_text()))


def _call_op(root: Path, params: dict) -> dict:
    return sibling_status.sibling_status(params, root)


def test_committed_landed_marker_without_scratch_status_releases_successor(tmp_path):
    root = _repo(tmp_path)
    _marker(root, "A", {"status": "landed", "sha": _head(root)}, commit=True)
    assert not (root / c.status_rel("A")).exists()
    out = _call_op(root, {"run_id": "A"})
    assert out["exit_code"] == 0
    assert [(s["run_id"], s["status"]) for s in out["siblings"]] == [("A", "landed"), ("B", "after")]
    assert out["released"] == [fire_command("state/sizings/B.yaml")]


def test_release_view_landing_verdict_is_sibling_hold_landed_marker_head(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import sibling_hold

    root = _repo(tmp_path)
    _marker(root, "A", {"status": "landed", "sha": _head(root)}, commit=True)
    monkeypatch.setattr(sibling_hold, "landed_marker_head", lambda base, run_id: None)
    statuses, view = run_close.release_view(root, _parent(root))
    assert statuses["A"] == c.STATUS_READY
    assert view["released"] == []


def test_uncommitted_landed_marker_stays_held(tmp_path):
    root = _repo(tmp_path)
    _marker(root, "A", {"status": "landed", "sha": _head(root)})
    statuses, view = run_close.release_view(root, _parent(root))
    assert statuses["A"] == c.STATUS_READY
    assert view["released"] == []


def test_committed_landed_marker_with_unresolved_sha_stays_held(tmp_path):
    root = _repo(tmp_path)
    _marker(root, "A", {"status": "landed", "sha": BOGUS_SHA}, commit=True)
    statuses, view = run_close.release_view(root, _parent(root))
    assert statuses["A"] == c.STATUS_READY
    assert view["released"] == []


def test_committed_landed_marker_with_non_ancestor_sha_stays_held(tmp_path):
    root = _repo(tmp_path)
    base = _head(root)
    _git(["checkout", "-q", "-b", "side"], root)
    (root / "side.txt").write_text("x\n", encoding="utf-8")
    _git(["add", "side.txt"], root)
    _git(["commit", "-q", "-m", "side"], root)
    side = _head(root)
    _git(["checkout", "-q", "-"], root)
    assert _head(root) == base
    _marker(root, "A", {"status": "landed", "sha": side}, commit=True)
    statuses, view = run_close.release_view(root, _parent(root))
    assert statuses["A"] == c.STATUS_READY
    assert view["released"] == []


def test_explicit_running_scratch_status_beats_landed_marker(tmp_path):
    root = _repo(tmp_path)
    _marker(root, "A", {"status": "landed", "sha": _head(root)}, commit=True)
    status_path = root / c.status_rel("A")
    status_path.parent.mkdir(parents=True, exist_ok=True)
    status_path.write_text(json.dumps({"status": c.STATUS_RUNNING}), encoding="utf-8")
    statuses, view = run_close.release_view(root, _parent(root), own_run_id="A")
    assert statuses["A"] == c.STATUS_RUNNING
    assert view["released"] == []


def test_without_marker_sibling_stays_at_snapshot_status(tmp_path):
    root = _repo(tmp_path)
    statuses, view = run_close.release_view(root, _parent(root))
    assert statuses["A"] == c.STATUS_READY
    assert view["released"] == []


def test_halted_marker_with_closed_by_counts_complete(tmp_path):
    root = _repo(tmp_path)
    _marker(root, "A", {"status": "halted", c.CLOSED_BY_KEY: "close-x"})
    statuses, view = run_close.release_view(root, _parent(root))
    assert statuses["A"] == c.STATUS_HALTED
    assert view["released"] == [fire_command("state/sizings/B.yaml")]


def test_halted_marker_without_close_does_not_release(tmp_path):
    root = _repo(tmp_path)
    _marker(root, "A", {"status": "halted"})
    statuses, view = run_close.release_view(root, _parent(root))
    assert statuses["A"] == c.STATUS_HALTED
    assert view["released"] == []


def _deny(root: Path) -> "str | None":
    from coordinator_core.hooks import submit_engine_ask as sea

    return sea._slice_deny(root, (PARENT, "B"))


def test_slice_deny_admits_committed_landed_marker_with_reaped_scratch(tmp_path):
    root = _repo(tmp_path)
    _marker(root, "A", {"status": "landed", "sha": _head(root)}, commit=True)
    assert _deny(root) is None


def test_slice_deny_reports_reaped_review_halt_as_halted_not_unstarted(tmp_path):
    root = _repo(tmp_path)
    _marker(root, "A", {"status": "review_blocked"}, commit=True)
    why = _deny(root)
    assert why is not None and "halted" in why and "not started" not in why


def test_slice_deny_worktree_only_marker_stays_not_started(tmp_path):
    root = _repo(tmp_path)
    _marker(root, "A", {"status": "review_blocked"})
    why = _deny(root)
    assert why is not None and "not started" in why


def test_slice_deny_uncommitted_landed_marker_stays_held(tmp_path):
    root = _repo(tmp_path)
    _marker(root, "A", {"status": "landed", "sha": _head(root)})
    why = _deny(root)
    assert why is not None and "not started" in why


def test_slice_deny_running_scratch_beats_committed_landed_marker(tmp_path):
    root = _repo(tmp_path)
    _marker(root, "A", {"status": "landed", "sha": _head(root)}, commit=True)
    status_path = root / c.status_rel("A")
    status_path.parent.mkdir(parents=True, exist_ok=True)
    status_path.write_text(json.dumps({"status": c.STATUS_RUNNING}), encoding="utf-8")
    why = _deny(root)
    assert why is not None and "not landed" in why
