"""dispatch.cancel_run: terminal cancel of a minted, re-armed or halted run; refusal on a live fire or withheld path.

The run's ready_to_fire baton closes `cancelled`; any other baton state and a missing baton file are reported, never raised."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from coordinator_core.frontmatter.primitives import read_fm_field_unquoted
from coordinator_core.ops.dispatch_emit import halted_run, run_cancel_terminal, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage, record_dir, write_run_stage_at
from coordinator_core.ops.tests.test_sizing_ship import _init_repo, _sizing_body
from coordinator_core.session import record_homes

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

RUN = "ask-20261210T121411-398708"
NAME = "20261210-hair-service.yaml"


@pytest.fixture
def repo(tmp_path) -> Path:
    r = tmp_path / "repo"
    _init_repo(r)
    return r


def _sizing(repo: Path, status: str = "routed") -> tuple:
    path = Path(record_homes.record_path(str(repo), "sizings", NAME))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_sizing_body(status=status), encoding="utf-8")
    return path, Path(os.path.relpath(path, repo)).as_posix()


def _run(repo: Path, marker: dict | None = None, stage: str = "minted") -> Path:
    _, rel = _sizing(repo)
    rd = record_dir(repo, RUN)
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "run.json").write_text(json.dumps({"sizing_rel": rel}), encoding="utf-8")
    write_run_stage_at(rd, stage)
    if marker is not None:
        (rd / halted_run.HALTED_FILE).write_text(json.dumps({"sizing_rel": rel, **marker}), encoding="utf-8")
    return rd


def _cancel(repo: Path, **over) -> dict:
    params = {"run_id": RUN, "reason": "duplicate mint", **over}
    return run_cancel_terminal._handler(params, repo_root=repo / ".git")


def _marker(rd: Path) -> dict:
    return json.loads((rd / halted_run.HALTED_FILE).read_text(encoding="utf-8"))


def _sizing_status(repo: Path) -> str:
    path = Path(record_homes.record_path(str(repo), "sizings", NAME))
    return read_fm_field_unquoted(path.read_text(encoding="utf-8"), "status")


def _assert_cancelled(repo: Path, rd: Path, reply: dict, sizing_status: str) -> None:
    assert reply["ok"] is True and reply["already_cancelled"] is False, reply
    marker = _marker(rd)
    assert marker["status"] == halted_run.STATUS_CLOSED
    assert marker[run_cancel_terminal.CANCELLED_FIELD]["reason"] == "duplicate mint"
    assert (read_run_stage(repo, RUN) or {}).get("stage") == "halted"
    assert not run_token.is_live(repo, RUN)
    assert _sizing_status(repo) == sizing_status
    assert halted_run.read_strict_run(rd)["status"] == halted_run.STATUS_CLOSED


def test_minted_run_without_marker_cancels_declined(repo):
    rd = _run(repo)
    _assert_cancelled(repo, rd, _cancel(repo), "declined")


def test_rearmed_run_without_halt_record_cancels_superseded(repo):
    rd = _run(repo, stage="staged")
    reply = _cancel(repo, superseded_by="ask-20261210T130000-aaaaaa")
    _assert_cancelled(repo, rd, reply, "superseded")
    assert reply["superseded_by"] == "ask-20261210T130000-aaaaaa"
    assert _marker(rd)["cancelled"]["superseded_by"] == "ask-20261210T130000-aaaaaa"


def test_resumed_marker_cancels(repo):
    rd = _run(repo, marker={"status": halted_run.STATUS_RESUMED, "halted": "research_belt"}, stage="staged")
    _assert_cancelled(repo, rd, _cancel(repo), "declined")


def test_halted_run_withholding_nothing_cancels_and_leaves_the_pause_listing(repo):
    from coordinator_core.ops.dispatch_emit import halt_pauses

    rd = _run(repo, marker={"status": halted_run.STATUS_HALTED, "halted": "research_belt", "run_artifacts": {"withheld": {}}}, stage="halted")
    _assert_cancelled(repo, rd, _cancel(repo), "declined")
    assert RUN not in {p["run_id"] for p in halt_pauses.paused_runs(repo)["pauses"]}


def test_cancel_stamps_the_run_stage_file_halted_over_a_staged_stage(repo):
    rd = _run(repo, stage="staged")
    assert json.loads((rd / "run-stage.json").read_text(encoding="utf-8"))["stage"] == "staged"
    assert _cancel(repo)["ok"] is True
    assert json.loads((rd / "run-stage.json").read_text(encoding="utf-8"))["stage"] == "halted"
    assert read_run_stage(repo, RUN)["stage"] == "halted"


def test_repeat_cancel_is_a_noop(repo):
    _run(repo)
    _cancel(repo)
    again = _cancel(repo)
    assert again["ok"] is True and again["already_cancelled"] is True


def test_live_fire_refuses_and_writes_nothing(repo, monkeypatch):
    rd = _run(repo)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id: True)
    reply = _cancel(repo)
    assert reply["ok"] is False and "live fire" in reply["error"]
    assert not (rd / halted_run.HALTED_FILE).exists()
    assert _sizing_status(repo) == "routed"


def _write_fire(repo: Path, **record) -> None:
    from coordinator_core.session_hub_path import hub_for_common

    registry = hub_for_common(repo / ".git") / "workflow-fires"
    registry.mkdir(parents=True, exist_ok=True)
    body = {"fire_id": "f1", "run_id": RUN, "log_path": str(repo / "none.log"), **record}
    (registry / "f1.json").write_text(json.dumps(body), encoding="utf-8")


def test_stale_pending_fire_cancels(repo):
    import time

    rd = _run(repo)
    _write_fire(repo, state="pending", reserved_at=time.time() - 86400)
    reply = _cancel(repo)
    assert reply["ok"] is True
    assert (rd / halted_run.HALTED_FILE).exists()


def test_fresh_pending_fire_refuses(repo):
    import time

    rd = _run(repo)
    _write_fire(repo, state="pending", reserved_at=time.time())
    reply = _cancel(repo)
    assert reply["ok"] is False and "live fire" in reply["error"]
    assert not (rd / halted_run.HALTED_FILE).exists()


def test_dead_pid_running_fire_cancels(repo, monkeypatch):
    from coordinator_core.ops.workflow_fire import fire

    _run(repo)
    monkeypatch.setattr(fire, "_pid_alive", lambda pid: False)
    _write_fire(repo, state="running", pid=4242, pid_birth=1.0)
    assert _cancel(repo)["ok"] is True


def test_live_pid_running_fire_refuses(repo, monkeypatch):
    from coordinator_core.ops.workflow_fire import fire

    rd = _run(repo)
    monkeypatch.setattr(fire, "_driver_live", lambda record: True)
    _write_fire(repo, state="running", pid=4242, pid_birth=1.0)
    reply = _cancel(repo)
    assert reply["ok"] is False and "live fire" in reply["error"]
    assert not (rd / halted_run.HALTED_FILE).exists()


def test_running_fire_without_pid_birth_reads_dead(repo, monkeypatch):
    from coordinator_core.ops.workflow_fire import fire

    _run(repo)
    monkeypatch.setattr(fire, "_pid_alive", lambda pid: True)
    _write_fire(repo, state="running", pid=4242)
    assert _cancel(repo)["ok"] is True


def test_running_fire_without_pid_counts_live(repo):
    rd = _run(repo)
    _write_fire(repo, state="running")
    reply = _cancel(repo)
    assert reply["ok"] is False and "live fire" in reply["error"]
    assert not (rd / halted_run.HALTED_FILE).exists()


def test_fire_live_never_writes_the_record(repo, monkeypatch):
    from coordinator_core.ops.workflow_fire import fire
    from coordinator_core.session_hub_path import hub_for_common

    monkeypatch.setattr(fire, "_pid_alive", lambda pid: False)
    _write_fire(repo, state="running", pid=4242, pid_birth=1.0)
    path = hub_for_common(repo / ".git") / "workflow-fires" / "f1.json"
    before = path.read_bytes()
    assert halted_run.fire_live(repo, RUN) is False
    assert path.read_bytes() == before


def test_cancel_sees_a_fire_reserved_after_an_earlier_read_in_one_scope(repo):
    import time

    from coordinator_core.git import call_io_scope

    _run(repo)
    with call_io_scope.call_io_scope():
        assert halted_run.fire_live(repo, RUN) is False
        _write_fire(repo, state="pending", reserved_at=time.time())
        reply = _cancel(repo)
    assert reply["ok"] is False and "live fire" in reply["error"], reply


def test_withheld_paths_refuse(repo):
    rd = _run(repo, marker={"status": halted_run.STATUS_HALTED, "halted": "research_belt", "run_artifacts": {"withheld": {"src/a.py": "kept"}}}, stage="halted")
    reply = _cancel(repo)
    assert reply["ok"] is False and "src/a.py" in reply["error"] and "close_halted_run_superseded" in reply["error"]
    assert _marker(rd)["status"] == halted_run.STATUS_HALTED


def test_landed_run_refuses(repo):
    _run(repo, marker={"status": halted_run.STATUS_LANDED, "halted": "x"}, stage="landed")
    assert _cancel(repo)["ok"] is False


def test_reason_is_required(repo):
    _run(repo)
    assert _cancel(repo, reason="  ")["ok"] is False


def _baton(repo: Path, rd: Path, state: str) -> Path:
    path = repo / "state" / "handoffs" / "20261218-halt-spawned.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '---\ntitle: "Halt spawned"\ncreated: 2026-12-18\nbranch: work/test/2026-12-18\nstatus: open\n'
        'category: uncategorized\nsummary: "A halt-spawned baton nobody claimed."\n'
        f'predecessor: "none"\ndeployment_state: {state}\n---\n\n# Baton\n',
        encoding="utf-8",
    )
    (rd / "run-baton.json").write_text(json.dumps({"baton": "state/handoffs/20261218-halt-spawned.md"}), encoding="utf-8")
    return path


def _state(path: Path) -> str:
    return read_fm_field_unquoted(path.read_text(encoding="utf-8"), "deployment_state")


def test_cancel_closes_the_runs_ready_to_fire_baton(repo):
    rd = _run(repo)
    baton = _baton(repo, rd, "ready_to_fire")
    reply = _cancel(repo)
    assert reply["ok"] is True and reply["baton"] == {"rel": "state/handoffs/20261218-halt-spawned.md", "deployment_state": "closed"}, reply
    assert _state(baton) == "closed"
    assert read_fm_field_unquoted(baton.read_text(encoding="utf-8"), "closed_reason") == "cancelled"


def test_cancel_leaves_a_baton_that_is_not_ready_to_fire(repo):
    rd = _run(repo)
    baton = _baton(repo, rd, "shipped")
    reply = _cancel(repo)
    assert reply["ok"] is True and reply["baton"]["deployment_state"] == "shipped"
    assert _state(baton) == "shipped"


def test_cancel_reports_a_missing_baton_file_without_raising(repo):
    rd = _run(repo)
    (rd / "run-baton.json").write_text(json.dumps({"baton": "state/handoffs/gone.md"}), encoding="utf-8")
    reply = _cancel(repo)
    assert reply["ok"] is True and "error" in reply["baton"]
    assert _marker(rd)["status"] == halted_run.STATUS_CLOSED


def test_cancel_without_a_run_baton_replies_unbound(repo):
    _run(repo)
    assert _cancel(repo)["baton"] == {"rel": None, "status": "unbound"}


def test_unknown_run_refuses(repo):
    assert _cancel(repo)["ok"] is False


def test_op_is_resolvable_through_the_registry():
    from coordinator_core.ipc import get_op_handler

    assert get_op_handler(run_cancel_terminal.OP_NAME) is not None


CHILD = "ask-20261210T130000-aaaaaa"


def _child(
    repo: Path, rel: str, *, chain_parent: str | None = RUN, marker: dict | None = None, token: bool = False,
) -> None:
    rd = record_dir(repo, CHILD)
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "run.json").write_text(
        json.dumps({"sizing_rel": rel, **({"chain_parent": chain_parent} if chain_parent else {})}), encoding="utf-8"
    )
    write_run_stage_at(rd, "staged")
    if marker is not None:
        (rd / halted_run.HALTED_FILE).write_text(json.dumps({"sizing_rel": rel, **marker}), encoding="utf-8")
    if token:
        run_token.mint(repo, CHILD, "child.mjs", session_id="5e1f0000-0000-4000-8000-0000000000c1")


def _sizing_bytes(repo: Path) -> bytes:
    return Path(record_homes.record_path(str(repo), "sizings", NAME)).read_bytes()


@pytest.mark.parametrize("token", [True, False], ids=["token-held", "tokenless-unlanded"])
def test_a_live_chained_child_keeps_the_shared_sizing_untouched(repo, token):
    rd = _run(repo)
    _child(repo, _sizing(repo)[1], token=token)
    before = _sizing_bytes(repo)
    reply = _cancel(repo)
    assert reply["ok"] is True and reply["already_cancelled"] is False, reply
    assert reply["sizing"] == {"rel": _sizing(repo)[1], "kept": f"bound to live run {CHILD}"}
    assert _marker(rd)["status"] == halted_run.STATUS_CLOSED
    assert _sizing_bytes(repo) == before and _sizing_status(repo) == "routed"


def test_a_live_chained_child_keeps_the_sizing_on_a_supersede_cancel_too(repo):
    _run(repo)
    _child(repo, _sizing(repo)[1], token=True)
    reply = _cancel(repo, superseded_by="ask-20261210T140000-bbbbbb")
    assert reply["sizing"]["kept"] == f"bound to live run {CHILD}"
    assert _sizing_status(repo) == "routed"


@pytest.mark.parametrize("status", [halted_run.STATUS_LANDED, halted_run.STATUS_CLOSED, halted_run.STATUS_SUPERSEDED])
def test_an_ended_chained_child_does_not_keep_the_sizing(repo, status):
    rd = _run(repo)
    _child(repo, _sizing(repo)[1], marker={"status": status, "halted": "x"})
    _assert_cancelled(repo, rd, _cancel(repo), "declined")


def test_a_co_bound_run_that_is_neither_chained_nor_token_holding_does_not_keep_the_sizing(repo):
    rd = _run(repo)
    _child(repo, _sizing(repo)[1], chain_parent=None)
    _assert_cancelled(repo, rd, _cancel(repo), "declined")


def test_a_token_holding_co_bound_run_keeps_the_sizing_without_a_chain_link(repo):
    _run(repo)
    _child(repo, _sizing(repo)[1], chain_parent=None, token=True)
    assert _cancel(repo)["sizing"]["kept"] == f"bound to live run {CHILD}"
    assert _sizing_status(repo) == "routed"


def test_a_chained_child_bound_to_another_sizing_does_not_keep_this_one(repo):
    rd = _run(repo)
    _child(repo, "state/sizings/2026-12/other.yaml", token=True)
    _assert_cancelled(repo, rd, _cancel(repo), "declined")
