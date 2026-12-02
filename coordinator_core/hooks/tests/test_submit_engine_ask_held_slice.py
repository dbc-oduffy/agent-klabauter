"""submit_engine_ask._slice_deny: a held slice is denied with its hold reason and the supersede release."""

from __future__ import annotations

import json

from coordinator_core.hooks import submit_engine_ask as sea
from coordinator_core.ops.dispatch_emit import ask_fanout_contract as c
from pathlib import Path
import pytest

PARENT = "ask-parent-20261019T155440-64a119"
A = "ask-20261019T155440-aaaaaa"
B = "ask-20261019T155440-bbbbbb"
REASON = "blocked_by hq-01, which is not in this fan-out"


def _write(root, rel, text) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _parent(root, runs) -> None:
    rec = c.ParentRecord(parent_id=PARENT, runs=tuple(runs))
    _write(root, c.parent_record_rel(PARENT), json.dumps(rec.to_json()))


def _blocker(monkeypatch: pytest.MonkeyPatch, state: str) -> None:
    from coordinator_core.ops.dispatch_emit import blocker_check

    monkeypatch.setattr(blocker_check, "evaluate", lambda root, blocker: blocker_check.Verdict(state, {}))


def _held(root, **kw) -> None:
    _parent(root, [c.SiblingRun(A, "a", slice_sizing="state/sizings/a.yaml", status=c.STATUS_HELD, hold_reason=REASON, held_on="hq-01", **kw)])


def test_held_slice_is_denied_with_reason_and_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import blocker_check

    _held(tmp_path)
    _blocker(monkeypatch, blocker_check.PENDING)
    why = sea._slice_deny(tmp_path, (PARENT, A))
    assert why is not None
    assert REASON in why
    assert "engine-ask {sizing: state/sizings/a.yaml}" in why
    assert "fresh {ask" not in why


def test_held_slice_with_landed_blocker_is_admitted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import blocker_check

    _held(tmp_path)
    _blocker(monkeypatch, blocker_check.CLEARED)
    assert sea._slice_deny(tmp_path, (PARENT, A)) is None


def test_held_slice_with_landed_blocker_still_checks_after_predecessor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import blocker_check

    _parent(
        tmp_path,
        [
            c.SiblingRun(A, "a", slice_sizing="state/sizings/a.yaml", status=c.STATUS_RUNNING),
            c.SiblingRun(B, "b", after=(A,), status=c.STATUS_HELD, hold_reason=REASON, held_on="hq-01"),
        ],
    )
    _write(tmp_path, c.status_rel(A), json.dumps({"status": "queued", "parent_id": PARENT}))
    _blocker(monkeypatch, blocker_check.CLEARED)
    why = sea._slice_deny(tmp_path, (PARENT, B))
    assert why is not None and f"Predecessor {A} has not landed (queued)" in why


def _reviewed(root, plan) -> None:
    _held(root)
    body = ("plan: " + plan + "\n") if plan else "goal: x\n"
    _write(root, "state/sizings/a.yaml", body)
    _write(root, c.run_parent_copy_rel(A), json.dumps(c.ParentRecord(parent_id=PARENT, runs=(
        c.SiblingRun(A, "a", slice_sizing="state/sizings/a.yaml", status=c.STATUS_HELD, hold_reason=REASON, held_on="hq-01"),
    )).to_json()))


def test_reviewed_slice_sizing_returns_sizing_with_plan_edge(tmp_path: Path) -> None:
    _reviewed(tmp_path, "docs/plans/p.md")
    assert sea._reviewed_slice_sizing(tmp_path, A) == "state/sizings/a.yaml"


def test_reviewed_slice_sizing_refuses_sizing_without_plan_edge(tmp_path: Path) -> None:
    _reviewed(tmp_path, "")
    assert sea._reviewed_slice_sizing(tmp_path, A) is None


def test_reviewed_slice_sizing_none_without_parent_copy(tmp_path: Path) -> None:
    assert sea._reviewed_slice_sizing(tmp_path, A) is None


def test_held_and_superseded_slice_keeps_superseded_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _parent(tmp_path, [c.SiblingRun(A, "a", status=c.STATUS_HELD, hold_reason=REASON)])
    monkeypatch.setattr(c, "read_superseded_by", lambda root, run_id: B)
    why = sea._slice_deny(tmp_path, (PARENT, A))
    assert why == f"Run {A} is superseded by {B}; it does not start."


def _after_pair(root, pred_status) -> None:
    _parent(
        root,
        [c.SiblingRun(A, "a", status=c.STATUS_RUNNING), c.SiblingRun(B, "b", after=(A,), status=c.STATUS_AFTER)],
    )
    _write(root, c.status_rel(A), json.dumps(pred_status))


def test_halted_predecessor_deny_names_record_op(tmp_path: Path) -> None:
    _after_pair(tmp_path, {"status": "halted", "parent_id": PARENT})
    why = sea._slice_deny(tmp_path, (PARENT, B))
    assert why is not None
    assert "dispatch.record_halted_run_landed" in why
    assert f'{{ask, supersedes: "{B}"}}' in why


def test_landed_predecessor_with_sha_does_not_deny(tmp_path: Path) -> None:
    _after_pair(tmp_path, {"status": "landed", "sha": "abc123def456", "parent_id": PARENT})
    assert sea._slice_deny(tmp_path, (PARENT, B)) is None


def test_queued_predecessor_deny_names_no_phantom_call(tmp_path: Path) -> None:
    _parent(
        tmp_path,
        [c.SiblingRun(A, "a", status=c.STATUS_RUNNING), c.SiblingRun(B, "b", after=(A,), status=c.STATUS_AFTER)],
    )
    _write(tmp_path, c.status_rel(A), json.dumps({"status": "queued", "parent_id": PARENT}))
    why = sea._slice_deny(tmp_path, (PARENT, B))
    assert why is not None and f"Predecessor {A} has not landed (queued)" in why
    assert "fire call" not in why


def test_not_started_predecessor_deny_names_its_fire_line(tmp_path: Path) -> None:
    _parent(
        tmp_path,
        [c.SiblingRun(A, "a", slice_sizing="state/sizings/a.yaml", status=c.STATUS_RUNNING), c.SiblingRun(B, "b", after=(A,), status=c.STATUS_AFTER)],
    )
    why = sea._slice_deny(tmp_path, (PARENT, B))
    assert why is not None and "not started" in why
    assert "engine-ask {sizing: state/sizings/a.yaml}" in why
    assert "fire call" not in why


class _Emit:
    """Stands in for `dispatch.emit`: records the params it is handed and mints no run."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, params: dict, root: Path) -> dict:
        self.calls.append(params)
        return {"ok": True, "path": str(root / "w.mjs"), "run_id": B, "fire_args": {"repoRoot": str(root)}}


def _supersede(root: Path, monkeypatch: pytest.MonkeyPatch, args: dict) -> tuple[dict, _Emit]:
    from coordinator_core import warp_fire

    for name in ("CLAUDE_CODE_REMOTE", "CLAUDE_CODE_REMOTE_SESSION_ID", "CLAUDE_CODE_CONTAINER_ID", "CLAUDE_CODE_ENTRYPOINT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(sea, "_is_first_turn", lambda _payload: True)
    emit = _Emit()
    payload = {
        "tool_name": "Workflow",
        "tool_input": {"name": warp_fire.SUBMIT_WORKFLOW_NAME, "args": args},
        "session_id": "sess-1",
        "transcript_path": str(root / "transcript.jsonl"),
        "cwd": str(root),
    }
    return sea.evaluate(payload, emit=emit), emit


def test_supersede_ask_of_a_reviewed_slice_carries_its_sizing_forward(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".git" / "objects").mkdir(parents=True)
    (tmp_path / ".git" / "refs").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    _reviewed(tmp_path, "docs/plans/p.md")
    out, emit = _supersede(tmp_path, monkeypatch, {"ask": "redo the slice", "supersedes": A})
    assert emit.calls, out
    assert emit.calls[0].get("sizing_path") == "state/sizings/a.yaml"


def test_supersede_sizing_of_a_held_slice_with_landed_blocker_is_admitted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import blocker_check

    (tmp_path / ".git" / "objects").mkdir(parents=True)
    (tmp_path / ".git" / "refs").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    _reviewed(tmp_path, "docs/plans/p.md")
    _blocker(monkeypatch, blocker_check.CLEARED)
    out, emit = _supersede(tmp_path, monkeypatch, {"sizing": "state/sizings/a.yaml", "supersedes": A})
    assert emit.calls, out
    assert emit.calls[0].get("sizing_path") == "state/sizings/a.yaml"


def test_supersede_ask_of_an_unreviewed_slice_is_not_rewritten(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".git" / "objects").mkdir(parents=True)
    (tmp_path / ".git" / "refs").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    _reviewed(tmp_path, "")
    out, emit = _supersede(tmp_path, monkeypatch, {"ask": "redo the slice", "supersedes": A})
    assert emit.calls, out
    assert emit.calls[0].get("sizing_path") != "state/sizings/a.yaml"
