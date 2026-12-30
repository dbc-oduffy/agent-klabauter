"""submit_engine_ask._slice_deny: a predecessor with no scratch status releases its sibling on a tracked, reachable landed halted.json."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask as sea
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import ask_fanout_contract as c
from coordinator_core.win_portability import no_console_creationflags

PARENT = "ask-parent-20261018T022939-250228"
A = "ask-20261018T022939-ca3355"
B = "ask-20261018T022939-a68bdf"

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _git(root, *args):
    return git_setup.run(
        ["git", *args], cwd=str(root), check=True, capture_output=True, text=True,
        **no_console_creationflags(),
    ).stdout.strip()


def _write(root, rel, text) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit(root, msg) -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", msg)
    return _git(root, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _write(root, "src/a.py", "a\n")
    rec = c.ParentRecord(parent_id=PARENT, runs=(
        c.SiblingRun(A, "a", status=c.STATUS_RUNNING), c.SiblingRun(B, "b", after=(A,), status=c.STATUS_AFTER),
    ))
    _write(root, c.parent_record_rel(PARENT), json.dumps(rec.to_json()))
    _commit(root, "base")
    return root


def _marker(root, rel_status="landed", sha=None, commit=True) -> None:
    _write(root, f"state/warp/{A}/halted.json", json.dumps({"status": rel_status, "sha": sha}))
    if commit:
        _commit(root, "record")


def test_reachable_landed_marker_admits(repo) -> None:
    _write(repo, "src/b.py", "b\n")
    sha = _commit(repo, "work")
    _marker(repo, sha=sha)
    from coordinator_core.ops.dispatch_emit import sibling_hold

    assert sea._slice_deny(repo, (PARENT, B)) is None
    assert sibling_hold.landed_without_close(repo, A) == sha


def test_uncommitted_marker_holds(repo) -> None:
    sha = _git(repo, "rev-parse", "HEAD")
    _marker(repo, sha=sha, commit=False)
    why = sea._slice_deny(repo, (PARENT, B))
    assert why is not None and A in why


def test_unresolved_sha_holds(repo) -> None:
    _marker(repo, sha="f" * 40)
    assert sea._slice_deny(repo, (PARENT, B)) is not None


def test_non_ancestor_sha_holds(repo) -> None:
    _git(repo, "checkout", "-q", "-b", "side")
    _write(repo, "src/side.py", "s\n")
    side = _commit(repo, "side")
    _git(repo, "checkout", "-q", "-")
    _marker(repo, sha=side)
    assert sea._slice_deny(repo, (PARENT, B)) is not None


def test_non_landed_marker_holds(repo) -> None:
    sha = _git(repo, "rev-parse", "HEAD")
    _marker(repo, rel_status="halted", sha=sha)
    assert sea._slice_deny(repo, (PARENT, B)) is not None


def test_stale_halted_status_yields_to_reachable_landed_marker(repo) -> None:
    from coordinator_core.ops.dispatch_emit import sibling_hold

    _write(repo, "src/b.py", "b\n")
    sha = _commit(repo, "work")
    _marker(repo, sha=sha)
    _write(repo, c.status_rel(A), json.dumps({"status": "halted", "parent_id": PARENT}))
    assert sibling_hold.landed_without_close(repo, A) == sha
    assert sea._slice_deny(repo, (PARENT, B)) is None


def test_stale_halted_status_with_worktree_only_marker_holds(repo) -> None:
    sha = _git(repo, "rev-parse", "HEAD")
    _marker(repo, sha=sha, commit=False)
    _write(repo, c.status_rel(A), json.dumps({"status": "halted", "parent_id": PARENT}))
    assert sea._slice_deny(repo, (PARENT, B)) is not None


def test_malformed_worktree_copy_does_not_mask_tracked_marker(repo) -> None:
    _write(repo, "src/b.py", "b\n")
    sha = _commit(repo, "work")
    _marker(repo, sha=sha)
    _write(repo, f"state/warp/{A}/halted.json", "{not json")
    assert sea._slice_deny(repo, (PARENT, B)) is None


def test_explicit_running_status_holds_despite_landed_marker(repo) -> None:
    sha = _git(repo, "rev-parse", "HEAD")
    _marker(repo, sha=sha)
    _write(repo, c.status_rel(A), json.dumps({"status": "running", "parent_id": PARENT}))
    why = sea._slice_deny(repo, (PARENT, B))
    assert why is not None and "has not landed (running)" in why


def _sizing(root, marked: bool) -> str:
    rel = f"state/sizings/{B}.yaml"
    analysis = {"ask_parent": f"{PARENT} {B}"} if marked else {}
    _write(root, rel, json.dumps({"em_analysis": analysis, "rows": []}))
    return rel


def _fire(root, rel):
    from coordinator_core.hooks.tests.test_submit_engine_ask import _Emit, _payload

    emit = _Emit()
    sea.evaluate(_payload(root, {"sizing": rel}), emit=emit)
    return emit.calls


def test_marked_sizing_of_admitted_child_emits_once_with_its_reservation(repo) -> None:
    _write(repo, "src/b.py", "b\n")
    sha = _commit(repo, "work")
    _marker(repo, sha=sha)
    rel = _sizing(repo, marked=True)
    calls = _fire(repo, rel)
    assert len(calls) == 1
    assert calls[0][0].get("reserved_run_id") == B


def test_unmarked_sizing_of_admitted_child_emits_once_unreserved(repo) -> None:
    _write(repo, "src/b.py", "b\n")
    sha = _commit(repo, "work")
    _marker(repo, sha=sha)
    rel = _sizing(repo, marked=False)
    calls = _fire(repo, rel)
    assert len(calls) == 1
    assert "reserved_run_id" not in calls[0][0]


@pytest.mark.parametrize("halt", ["review_blocked", "halted"])
def test_reaped_scratch_reports_recorded_halt_not_unstarted(repo, halt) -> None:
    sha = _git(repo, "rev-parse", "HEAD")
    _marker(repo, rel_status=halt, sha=sha)
    why = sea._slice_deny(repo, (PARENT, B))
    assert why is not None and "halted" in why and "not started" not in why


def test_worktree_only_halt_marker_stays_not_started(repo) -> None:
    sha = _git(repo, "rev-parse", "HEAD")
    _marker(repo, rel_status="review_blocked", sha=sha, commit=False)
    why = sea._slice_deny(repo, (PARENT, B))
    assert why is not None and "not started" in why
