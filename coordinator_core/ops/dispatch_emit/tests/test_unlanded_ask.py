"""unlanded_ask: the clock that refires, or names, the sizing of every run that ended without landing."""

from __future__ import annotations

import subprocess
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import pytest

from coordinator_core.ask_spool import record as spool
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import (
    halt_split_tree,
    halted_run,
    pause_resume,
    pending_oracle,
    run_token,
    stage_wait,
    stranded_wait,
    unlanded_ask,
)
from coordinator_core.ops.dispatch_emit.minted_run import ABANDON_REASON
from coordinator_core.ops.dispatch_emit.tests._git_fixture import write_checkout_head
from coordinator_core.warm import live_runs

pytestmark = pytest.mark.complete

SIZING = "state/sizings/2026-11/2026-11-30-thing-aaaaaa.yaml"
PLAN = "docs/plans/2026-11/thing.md"
DAY = 86400.0


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _stamp(epoch: float, tail: str = "aaaaaa") -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + tail


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    write_checkout_head(root)
    (root / SIZING).parent.mkdir(parents=True)
    (root / SIZING).write_text(f"status: routed  # draft | routed | shipped\nplan: \"{PLAN}\"\n", encoding="utf-8")
    (root / PLAN).parent.mkdir(parents=True)
    (root / PLAN).write_text("# Plan\n", encoding="utf-8")
    from coordinator_core.session import liveness

    monkeypatch.setattr(liveness, "session_live_with_basis", lambda *args, **kwargs: (False, "host-gone"))
    unlanded_ask.reset()
    return root


@pytest.fixture(autouse=True)
def mail(monkeypatch: pytest.MonkeyPatch) -> list:
    """Every bridge send as `(to, text)`; delivery succeeds, no session has ended, no baton names an owner."""
    from types import SimpleNamespace

    from coordinator_core.agent_pipe import bridge
    from coordinator_core.ops.workflow_fire import completion

    sent: list = []
    monkeypatch.setattr(bridge, "route", lambda msg: sent.append((msg.to_identity, msg.content)) or SimpleNamespace(status="delivered"))
    monkeypatch.setattr(completion, "recipient_ended", lambda target: False)
    monkeypatch.setattr(unlanded_ask, "_chain_owner", lambda root, sizing: None)
    monkeypatch.setattr(unlanded_ask, "_live_repo_ems", lambda root: [])
    return sent


@pytest.fixture
def ended(mail, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every EM session has ended, so no wake leg delivers and the Group EM is the only recipient left."""
    from coordinator_core.ops.workflow_fire import completion

    monkeypatch.setattr(completion, "recipient_ended", lambda target: True)


@pytest.fixture
def gem(monkeypatch: pytest.MonkeyPatch) -> list:
    sent: list = []
    monkeypatch.setattr(halt_split_tree, "send_live_gem", lambda root, text: sent.append(text) or True)
    return sent


def _run(
    root: Path, run_id: str, *, now: float, quiet: float = 7200.0, stage: str | None = "minted", sizing: str | None = SIZING,
    marker: dict | None = None, session: str | None = "sess-1", plan_started: bool = False, phase: str | None = None,
    run_dir: bool = False, extra_run: dict | None = None,
) -> Path:
    rd = root / "state" / "warp" / run_id
    rd.mkdir(parents=True, exist_ok=True)
    if stage is not None:
        body: dict = {"stage": stage, "last_activity_at": _iso(now - quiet), "started_at": _iso(now - quiet - 60)}
        if session:
            body["session_id"] = session
            body["submitter_session_id"] = session
        if plan_started:
            body["plan_started_at"] = _iso(now - quiet - 30)
        if phase:
            body["phase"] = phase
        (rd / "run-stage.json").write_text(json.dumps(body), encoding="utf-8")
    run = {**({"sizing_rel": sizing} if sizing else {}), **(extra_run or {})}
    (rd / "run.json").write_text(json.dumps(run), encoding="utf-8")
    if marker is not None:
        from coordinator_core.group_em import box_registry

        (rd / "halted.json").write_text(
            json.dumps({"sizing_rel": sizing, "writer_box": box_registry.ensure_identity(), **marker}), encoding="utf-8"
        )
    if run_dir:
        scratch = root / "scratch" / "warp" / run_id
        scratch.mkdir(parents=True, exist_ok=True)
        (scratch / "brief.md").write_text("x", encoding="utf-8")
    return rd


def _entries(root: Path) -> list:
    out = []
    for sid in spool.list_pending(str(root)):
        header, payload = spool.read_entry(spool.entry_path(str(root), sid))
        out.append((header, json.loads(payload)))
    return out


def _refires(root: Path) -> list:
    return [body["tool_input"]["args"]["resume_run_id"] for _, body in _entries(root)]


def _now() -> float:
    return time.time()


@pytest.mark.parametrize("first", ["holder", "unlanded"])
def test_stage_holder_and_unlanded_watchers_publish_once_across_restart(repo, first) -> None:
    now = _now()
    holder = f"ask-{_stamp(now - 7200)}"
    predecessor = f"ask-{_stamp(now - 7300, 'bbbbbb')}"
    holder_dir = _run(repo, holder, now=now, stage="halted")
    halted_run._write(holder_dir, {"status": "halted", "halted": "parked", "sizing_rel": SIZING})
    landed = _run(repo, predecessor, now=now, stage="landed", sizing=None)
    (landed / "halted.json").write_text(json.dumps({"status": "landed", "sha": "b" * 40}), encoding="utf-8")
    stage_wait.park(repo, "waiter", [holder], [])
    stage_wait.park(repo, holder, [{"kind": "run_landed", "ref": predecessor}], [], sizing_rel=SIZING)

    if first == "unlanded":
        unlanded_ask.tick(repo, now)
        assert not spool.list_pending(str(repo))
    stage_wait.sweep_terminal(repo)
    assert stage_wait.read(repo, holder)["started"] is True
    if first == "holder":
        unlanded_ask.tick(repo, now)
    (entry,) = spool.list_pending(str(repo))
    assert spool.claim(str(repo), entry)
    minted = spool.mark_minted(str(repo), entry)
    header, _ = spool.read_entry(minted)
    assert header["recovery_event"]["clearing_witness"] == {
        "kind": "run_landed", "ref": predecessor, "sha": "b" * 40,
    }
    unlanded_ask.reset()
    unlanded_ask.tick(repo, now + 300)
    assert stage_wait.resume_halted_holders(repo) == []
    assert spool.list_pending(str(repo)) == []


def test_a_halted_run_is_refired_with_no_request_and_an_idle_spool(repo) -> None:
    now = _now()
    run = f"ask-{_stamp(now - 7200)}"
    _run(repo, run, now=now, stage="halted", marker={"status": "halted", "halted": "minted_without_dispatch", "reason": "never dispatched"})

    acts = unlanded_ask.tick(repo, now)

    assert [(a["action"], a["run_id"]) for a in acts] == [("refire", run)]
    ((header, body),) = _entries(repo)
    assert body["tool_input"]["args"] == {"sizing": SIZING, "resume_run_id": run, "repo": str(repo.resolve())}
    assert header["recovery_event"]["clearing_witness"] == {"kind": "run_ended", "ref": run}
    assert header["queued"] is True
    assert header["typed_blockers"] == [{"kind": "file_state", "ref": SIZING, "expect": "exists"}]
    assert "minted_without_dispatch" in header["reason"] and "never dispatched" in header["reason"]


@pytest.mark.auto_resume_live
@pytest.mark.parametrize("refused", [True, False])
def test_a_refused_workflow_is_never_resumed_after_minted_timeout(repo, monkeypatch, refused) -> None:
    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit import auto_resume_gate

    monkeypatch.setattr(auto_resume_gate, "since", lambda: 0.0)
    now = _now()
    run = f"ask-{_stamp(now - 7200)}"
    _run(repo, run, now=now, stage="halted", marker={
        "status": "halted", "halted": "minted_without_dispatch", "reason": "never dispatched",
    })
    if refused:
        transcript = repo / "transcript.jsonl"
        transcript.write_text(json.dumps({"message": {"content": [
            {"type": "tool_result", "tool_use_id": "toolu_denied", "is_error": True, "content": "refused"},
        ]}}) + "\n", encoding="utf-8")
        warp_live.record_submission(
            repo, run, session_id="sess-1", transcript_path=str(transcript),
            script_path=f"scratch/warp/{run}.workflow.mjs", sizing_rel=None, tool_use_id="toolu_denied",
        )

    actions = unlanded_ask._tick(repo, now)
    assert _refires(repo) == ([] if refused else [run])
    assert any(a["action"] == "refire" for a in actions) == (not refused)


def test_a_refused_call_started_by_minted_run_then_halted_for_room_resumes(repo) -> None:
    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit import ask_contract, minted_run
    from coordinator_core.session.core import session_identity_override, warm_served_request

    now = _now()
    run = f"ask-{_stamp(now - 7200)}"
    sid = "11111111-2222-4111-8111-111111111111"
    rd = _run(repo, run, now=now, session=sid)
    transcript = repo / "transcript.jsonl"
    transcript.write_text(json.dumps({"message": {"content": [
        {"type": "tool_result", "tool_use_id": "toolu_denied", "is_error": True, "content": "refused"},
    ]}}) + "\n", encoding="utf-8")
    script = f"scratch/warp/{run}.workflow.mjs"
    warp_live.record_submission(repo, run, session_id=sid, transcript_path=str(transcript),
                                script_path=script, sizing_rel=None, tool_use_id="toolu_denied")
    (repo / script).write_text("await workflow('reader');\n", encoding="utf-8")
    assert warp_live.workflow_refused(repo, run)
    with warm_served_request(), session_identity_override(sid):
        out = minted_run._handler({"run_id": run, "action": "start"}, repo)
    assert out.get("ok"), out.get("refusal")
    assert sid in ask_contract.read_run_stage(repo, run)["driver_session_ids"]
    run_token.consume(repo, run)
    halted_run.write_halt_marker(rd, halted="room", sizing_rel=SIZING)
    marker = rd / halted_run.HALTED_FILE
    details = json.loads(marker.read_bytes())
    details[halted_run.REVISED_AT_FIELD] = _iso(now + 1)
    marker.write_text(json.dumps(details), encoding="utf-8")
    assert not warp_live.workflow_refused(repo, run)
    actions = unlanded_ask._tick(repo, now + 7200)
    assert any(a.get("action") == "resume" and a.get("run_id") == run for a in actions)
    assert _refires(repo) == [run]


def test_a_room_halt_never_scans_a_large_transcript(repo, monkeypatch, record_property):
    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit import auto_resume_gate

    now = _now()
    transcript = repo / "transcript.jsonl"
    with transcript.open("wb") as handle:
        handle.truncate(68 * 1024 * 1024)
        handle.seek(0, 2)
        for i in range(45):
            handle.write(("\n" + json.dumps({"message": {"content": [
                {"type": "tool_result", "tool_use_id": f"toolu_{i}", "is_error": True},
            ]}}) + "\n").encode())
    for i in range(45):
        run = f"ask-{_stamp(now - 7200, f'b{i:05d}')}"
        sizing = SIZING.replace("aaaaaa", f"b{i:05d}").replace("thing-", f"item{i}-")
        (repo / sizing).write_text("status: routed\n", encoding="utf-8")
        _run(repo, run, now=now, stage="halted", sizing=sizing, marker={
            "status": "halted", "halted": "room", halted_run.REVISED_AT_FIELD: _iso(now - 60),
        })
        warp_live.record_submission(repo, run, session_id="sess-1", transcript_path=str(transcript),
                                    script_path=f"scratch/warp/{run}.workflow.mjs", sizing_rel=None,
                                    tool_use_id=f"toolu_{i}")
    reads, gates = [], set()
    gate_ns = 0
    original, gate = warp_live._tail, auto_resume_gate.barred

    def counted(path):
        reads.append(path)
        return original(path)

    def checked(root, run_id, *args, **kw):
        nonlocal gate_ns
        gates.add(run_id)
        start = time.process_time_ns()
        try:
            return gate(root, run_id, *args, **kw)
        finally:
            gate_ns += time.process_time_ns() - start

    monkeypatch.setattr(warp_live, "_tail", counted)
    monkeypatch.setattr(auto_resume_gate, "barred", checked)
    begin = time.process_time()
    unlanded_ask._tick(repo, now)
    record_property("tick_ms", round(1000 * (time.process_time() - begin), 2))
    record_property("transcript_reads", len(reads))
    record_property("gate_count", len(gates))
    record_property("gate_ms", round(gate_ns / 1_000_000, 2))
    # A production tick can stop at its CPU limit before considering the last record.
    assert 0 < len(gates) <= 45
    assert not reads


def test_a_record_dir_older_than_a_day_is_still_examined(repo) -> None:
    now = _now()
    run = f"ask-{_stamp(now - 40 * DAY)}"
    rd = _run(repo, run, now=now, quiet=40 * DAY, stage="minted")
    os.utime(rd, (now - 40 * DAY, now - 40 * DAY))

    assert [a["action"] for a in unlanded_ask.tick(repo, now)] == ["refire"]
    assert _refires(repo) == [run]


@pytest.mark.parametrize("plan_started", [False, True], ids=["no-plan-started", "plan-started"])
@pytest.mark.parametrize("run_dir", [False, True], ids=["no-run-dir", "run-dir"])
def test_minted_executing_with_no_live_worker_is_refired_whatever_its_shape(repo, plan_started, run_dir) -> None:
    now = _now()
    run = f"warp-thing-{_stamp(now - 40 * DAY)}"
    _run(repo, run, now=now, quiet=40 * DAY, stage="minted", phase="executing", plan_started=plan_started, run_dir=run_dir)

    assert [(a["action"], a["run_id"]) for a in unlanded_ask.tick(repo, now)] == [("refire", run)]


def test_minted_with_no_phase_is_refired(repo) -> None:
    now = _now()
    run = f"ask-{_stamp(now - 7200)}"
    _run(repo, run, now=now, stage="minted")

    assert [a["action"] for a in unlanded_ask.tick(repo, now)] == ["refire"]


def test_stale_ownership_without_a_positive_death_witness_does_not_refire(repo, monkeypatch) -> None:
    from coordinator_core.session import liveness

    now = _now()
    _run(repo, f"ask-{_stamp(now - 7200)}", now=now, stage="minted")
    monkeypatch.setattr(liveness, "session_live_with_basis", lambda *args, **kw: (False, "stale"))

    assert unlanded_ask.tick(repo, now) == []
    assert not _entries(repo)


def test_a_parent_whose_run_stage_records_a_warp_run_is_refired(repo) -> None:
    now = _now()
    run = f"ask-{_stamp(now - 7200)}"
    rd = _run(repo, run, now=now, stage="halted", marker={"status": "halted", "halted": "minted_without_dispatch", "reason": "re-fire the child's ask"})
    stage = json.loads((rd / "run-stage.json").read_text())
    (rd / "run-stage.json").write_text(json.dumps({**stage, "warp_run": f"warp-thing-{_stamp(now - 7000)}"}))

    assert [a["action"] for a in unlanded_ask.tick(repo, now)] == ["refire"]


@pytest.mark.parametrize("plan_started", [False, True])
@pytest.mark.parametrize("run_dir", [False, True])
def test_a_live_token_leaves_each_shape_alone(repo, plan_started, run_dir) -> None:
    now = _now()
    run = f"warp-thing-{_stamp(now - 7200)}"
    _run(repo, run, now=now, stage="minted", phase="executing", plan_started=plan_started, run_dir=run_dir)
    run_token.mint(repo, run, "w.mjs", marker=True, session_id="sess-1", sizing_rel=SIZING)

    assert unlanded_ask.tick(repo, now) == []
    assert _refires(repo) == []


def test_a_live_owner_session_leaves_a_quiet_run_alone(repo, monkeypatch) -> None:
    now = _now()
    run = f"warp-thing-{_stamp(now - 7200)}"
    _run(repo, run, now=now, stage="minted", phase="executing")
    monkeypatch.setattr(live_runs, "_owner_live", lambda session, memo=None: True)

    assert unlanded_ask.tick(repo, now) == []


def test_a_run_quiet_for_less_than_the_token_window_is_left_alone(repo) -> None:
    now = _now()
    _run(repo, f"ask-{_stamp(now - 600)}", now=now, quiet=600.0, stage="minted")

    assert unlanded_ask.tick(repo, now) == []


@pytest.mark.parametrize(
    "marker,stage",
    [
        ({"status": "closed", "halted": "x"}, "halted"),
        ({"status": "superseded", "halted": "x"}, "halted"),
        ({"status": "landed", "halted": "x"}, "halted"),
        ({"status": "halted", "halted": "x", "retracted_at": "2026-11-01T00:00:00Z"}, "halted"),
        (None, "landed"),
        (None, "complete"),
    ],
    ids=["closed", "superseded", "landed-marker", "retracted", "landed-stage", "complete-stage"],
)
def test_stop_states_are_never_refired(repo, marker, stage) -> None:
    now = _now()
    _run(repo, f"ask-{_stamp(now - 7200)}", now=now, stage=stage, marker=marker)

    assert unlanded_ask.tick(repo, now) == []


def test_a_cancelled_run_is_final_never_spooled_and_never_charged(repo) -> None:
    now = _now()
    run = f"ask-{_stamp(now - 7200)}"
    _run(repo, run, now=now, stage="halted", marker={"status": "halted", "halted": "cancelled", "reason": "Release owner hold"})

    assert unlanded_ask.tick(repo, now) == []
    assert _entries(repo) == []
    assert unlanded_ask.tick(repo, now + 3600) == []
    assert _entries(repo) == []
    assert not (repo / "state" / "warp" / run / "refire-budget.json").exists()


def test_a_halt_that_is_not_cancelled_is_still_refired(repo) -> None:
    now = _now()
    run = f"ask-{_stamp(now - 7200)}"
    _run(repo, run, now=now, stage="halted", marker={"status": "halted", "halted": "cancelled_by_nobody", "reason": "x"})

    assert [(a["action"], a["run_id"]) for a in unlanded_ask.tick(repo, now)] == [("refire", run)]


def test_a_shipped_sizing_is_never_refired(repo) -> None:
    now = _now()
    (repo / SIZING).write_text("status: shipped\n", encoding="utf-8")
    _run(repo, f"ask-{_stamp(now - 7200)}", now=now, stage="minted")

    assert unlanded_ask.tick(repo, now) == []


def test_a_landed_outcome_is_never_refired(repo) -> None:
    now = _now()
    run = f"ask-{_stamp(now - 7200)}"
    _run(repo, run, now=now, stage="halted", marker={"status": "halted", "halted": "x"})
    outcome = repo / "state" / "run-evidence" / run / "outcome.json"
    outcome.parent.mkdir(parents=True)
    outcome.write_text(json.dumps({"state": "landed"}), encoding="utf-8")

    assert unlanded_ask.tick(repo, now) == []


def test_a_run_its_em_abandoned_is_never_reminded(repo, gem, ended) -> None:
    now = _now()
    run = f"ask-{_stamp(now - 7200)}"
    _run(repo, run, now=now, stage="halted", sizing=None, marker={"status": "halted", "halted": "abandoned", "reason": ABANDON_REASON, "sizing_rel": None})

    assert unlanded_ask.tick(repo, now) == []
    assert unlanded_ask.tick(repo, now + 3600) == []
    assert _entries(repo) == [] and gem == []


def test_a_run_abandoned_by_tracked_outcome_is_never_reminded(repo, gem, ended) -> None:
    now = _now()
    run = f"ask-{_stamp(now - 7200)}"
    _run(repo, run, now=now, stage="halted", sizing=None, marker={"status": "halted", "halted": "minted_never_launched", "sizing_rel": None})
    outcome = repo / "state" / "run-evidence" / run / "outcome.json"
    outcome.parent.mkdir(parents=True)
    outcome.write_text(json.dumps({"state": "abandoned"}), encoding="utf-8")

    assert unlanded_ask.tick(repo, now) == []
    assert _entries(repo) == [] and gem == []


def test_only_the_newest_run_of_a_sizing_is_a_candidate(repo) -> None:
    now = _now()
    older, newer = f"ask-{_stamp(now - 9000)}", f"ask-{_stamp(now - 100, 'bbbbbb')}"
    _run(repo, older, now=now, quiet=9000.0, stage="halted", marker={"status": "halted", "halted": "x"})
    _run(repo, newer, now=now, quiet=100.0, stage="executing")

    assert unlanded_ask.tick(repo, now) == []


def test_earlier_ended_runs_do_not_exhaust_recovery(repo, gem, ended) -> None:
    now = _now()
    for i in range(4):
        _run(repo, f"ask-{_stamp(now - 90000 - i * 100, f'a{i:05d}')}", now=now, quiet=90000.0 + i * 100, stage="halted", marker={"status": "halted", "halted": "x"})
    newest = f"ask-{_stamp(now - 7200, 'bbbbbb')}"
    _run(repo, newest, now=now, stage="halted", marker={"status": "halted", "halted": "x"})

    acts = unlanded_ask.tick(repo, now)

    assert _refires(repo) == [newest]
    assert [(a["action"], a["run_id"]) for a in acts] == [("refire", newest)]


def test_a_chain_parent_is_not_an_earlier_run(repo) -> None:
    now = _now()
    parent = f"ask-{_stamp(now - 9000)}"
    child = f"warp-thing-{_stamp(now - 7200, 'bbbbbb')}"
    _run(repo, parent, now=now, quiet=9000.0, stage="halted", marker={"status": "halted", "halted": "x"})
    _run(repo, child, now=now, stage="minted", extra_run={"chain_parent": parent})

    assert [(a["action"], a["run_id"]) for a in unlanded_ask.tick(repo, now)] == [("refire", child)]
    assert _refires(repo) == [child]


def test_an_outstanding_spool_entry_for_the_sizing_blocks_a_second_refire(repo) -> None:
    now = _now()
    _run(repo, f"ask-{_stamp(now - 7200)}", now=now, stage="minted")
    assert [a["action"] for a in unlanded_ask.tick(repo, now)] == ["refire"]

    assert unlanded_ask.tick(repo, now + 7200) == []
    assert len(_entries(repo)) == 1


def test_a_foreign_outstanding_entry_for_the_sizing_blocks_the_refire(repo) -> None:
    now = _now()
    run = f"ask-{_stamp(now - 7200)}"
    _run(repo, run, now=now, stage="halted", marker={"status": "halted"})
    event = {"repo": str(repo.resolve()), "delivery_id": SIZING, "clearing_witness": {"kind": "run_ended", "ref": run}}
    assert pending_oracle.spool_refire(repo, run, SIZING, 1, source="stranded-wait", recovery_event=event)

    assert unlanded_ask.tick(repo, now) == []


def test_withdrawn_entry_for_same_witness_is_not_republished(repo) -> None:
    now = _now()
    run = f"ask-{_stamp(now - 7200)}"
    _run(repo, run, now=now, stage="minted")
    unlanded_ask.tick(repo, now)
    for sid in spool.list_pending(str(repo)):
        os.unlink(spool.entry_path(str(repo), sid))

    assert unlanded_ask.tick(repo, now + 120) == []
    assert unlanded_ask.tick(repo, now + stranded_wait.REFIRE_COOLDOWN_S + 120) == []
    assert not _entries(repo)


def test_an_unstarted_stage_wait_record_owns_the_run(repo) -> None:
    now = _now()
    run = f"ask-{_stamp(now - 7200)}"
    _run(repo, run, now=now, stage="minted")
    stage_wait.park(repo, run, ["ask-20261123T084702-0bac9d"], [], session_id="s1", sizing_rel=SIZING, reason="co-tenant-wait")

    assert unlanded_ask.tick(repo, now) == []


def test_an_open_pending_oracle_flag_owns_the_run(repo) -> None:
    now = _now()
    run = f"ask-{_stamp(now - 7200)}"
    _run(repo, run, now=now, stage="halted", marker={"status": "halted", "halted": "x"})
    pending_oracle.write_pm_flag(repo, run, "r1", {"owner": "o", "closing_check": {}, "requester_citation": "c"})

    assert unlanded_ask.tick(repo, now) == []


def test_the_tick_runs_at_most_once_per_minute_per_repo(repo) -> None:
    now = _now()
    _run(repo, f"ask-{_stamp(now - 7200)}", now=now, stage="minted")
    assert [a["action"] for a in unlanded_ask.tick(repo, now)] == ["refire"]

    assert unlanded_ask.tick(repo, now + 30) == []
    unlanded_ask.reset()
    assert unlanded_ask.tick(repo, now + 30) == []


def test_old_runs_refire_oldest_first_one_outstanding_per_repo(repo) -> None:
    now = _now()
    sizings = []
    for i, age in enumerate((50 * DAY, 40 * DAY, 30 * DAY)):
        sizing = f"state/sizings/2026-11/s{i}.yaml"
        (repo / sizing).write_text("status: routed\n", encoding="utf-8")
        sizings.append(sizing)
        _run(repo, f"ask-{_stamp(now - age, f'c{i:05d}')}", now=now, quiet=age, stage="minted", sizing=sizing)

    first = unlanded_ask.tick(repo, now)
    second = unlanded_ask.tick(repo, now + 120)

    assert [a["run_id"] for a in first] == [f"ask-{_stamp(now - 50 * DAY, 'c00000')}"]
    assert second == []
    assert len(_entries(repo)) == 1


def test_new_runs_are_not_paced(repo) -> None:
    now = _now()
    for i in range(3):
        sizing = f"state/sizings/2026-11/s{i}.yaml"
        (repo / sizing).write_text("status: routed\n", encoding="utf-8")
        _run(repo, f"ask-{_stamp(now - 7200 - i, f'd{i:05d}')}", now=now, stage="minted", sizing=sizing)

    assert [a["action"] for a in unlanded_ask.tick(repo, now)] == ["refire"] * 3


def test_a_quota_pause_messages_the_submitter_and_the_group_em_once_per_run_and_cause(repo, gem, ended) -> None:
    now = _now()
    run = f"ask-{_stamp(now - 7200)}"
    _run(repo, run, now=now, stage="halted", marker={"status": "halted", "halted": "usage_limit", "reason": "boom"})

    acts = unlanded_ask.tick(repo, now)
    again = unlanded_ask.tick(repo, now + 120)

    assert [a["action"] for a in acts] == ["message"] and again == []
    assert _refires(repo) == []
    assert len(gem) == 1 and run in gem[0] and "quota clearance unverified" in gem[0]
    notices = (repo / ".coordinator-local" / "ask-spool" / "notices").glob("*")
    text = "".join(p.read_text() for p in notices)
    assert run in text and "unlanded_ask_pause" in text


def test_a_later_manual_run_that_ends_is_loud_again(repo, gem, ended) -> None:
    now = _now()
    first = f"ask-{_stamp(now - 9000)}"
    _run(repo, first, now=now, quiet=9000.0, stage="halted", marker={"status": "halted", "halted": "usage_limit"})
    unlanded_ask.tick(repo, now)
    second = f"ask-{_stamp(now - 7200, 'bbbbbb')}"
    _run(repo, second, now=now, stage="halted", marker={"status": "halted", "halted": "usage_limit"})

    unlanded_ask.tick(repo, now + 120)

    assert len(gem) == 2 and second in gem[1]


def test_an_unknown_submitter_messages_the_group_em_alone(repo, gem) -> None:
    now = _now()
    _run(repo, f"ask-{_stamp(now - 7200)}", now=now, stage="halted", marker={"status": "halted", "halted": "usage_limit"}, session=None)

    unlanded_ask.tick(repo, now)

    assert len(gem) == 1
    assert not (repo / ".coordinator-local" / "ask-spool" / "notices").exists()


def test_a_missing_group_em_is_retried_without_repeating_the_submitters_notice(repo, monkeypatch, ended) -> None:
    now = _now()
    run = f"ask-{_stamp(now - 7200)}"
    _run(repo, run, now=now, stage="halted", marker={"status": "halted", "halted": "usage_limit"})
    sent: list = []
    live = {"up": False}
    monkeypatch.setattr(halt_split_tree, "send_live_gem", lambda root, text: sent.append(text) or live["up"])

    assert unlanded_ask.tick(repo, now) == []
    live["up"] = True
    assert [a["action"] for a in unlanded_ask.tick(repo, now + 120)] == ["message"]

    notices = list((repo / ".coordinator-local" / "ask-spool" / "notices").glob("*"))
    assert sum(len(p.read_text().splitlines()) for p in notices) == 1
    assert len(sent) == 2


def test_one_group_em_send_carries_every_new_line(repo, gem, ended) -> None:
    now = _now()
    for i in range(3):
        sizing = f"state/sizings/2026-11/s{i}.yaml"
        (repo / sizing).write_text("status: routed\n", encoding="utf-8")
        _run(repo, f"ask-{_stamp(now - 7200 - i, f'e{i:05d}')}", now=now, stage="halted", marker={"status": "halted", "halted": "usage_limit"}, sizing=sizing)

    unlanded_ask.tick(repo, now)

    assert len(gem) == 1 and len(gem[0].splitlines()) == 3


def _archive_sizing(repo: Path, text: str) -> None:
    archived = repo / "archive" / "sizings" / "2026-11" / Path(SIZING).name
    archived.parent.mkdir(parents=True)
    archived.write_text(text, encoding="utf-8")
    (repo / SIZING).unlink()


def test_a_halted_run_whose_sizing_is_only_archived_is_refired_not_resubmitted(repo, gem, ended) -> None:
    now = _now()
    _archive_sizing(repo, f"status: routed\nplan: \"{PLAN}\"\n")
    run = f"ask-{_stamp(now - 7200)}"
    _run(repo, run, now=now, stage="halted", marker={"status": "halted", "halted": "ledger-check"})

    acts = unlanded_ask.tick(repo, now)

    assert [(a["action"], a["run_id"]) for a in acts] == [("refire", run)] and _refires(repo) == [run]
    ((_, body),) = _entries(repo)
    assert body["tool_input"]["args"]["sizing"] == f"archive/sizings/2026-11/{Path(SIZING).name}"
    assert not any("re-submit" in text for text in gem)


def test_a_halted_run_whose_sizing_is_archived_shipped_closes_naming_the_sha_not_resubmitted(repo, gem, ended) -> None:
    now = _now()
    sha = "215e4e4766356c9d9f751f9a872293e90e6b77f5"
    _archive_sizing(repo, f"status: shipped  # landed at {sha}\n")
    run = f"ask-{_stamp(now - 7200)}"
    _run(repo, run, now=now, stage="halted", marker={"status": "halted", "halted": "ledger-check"})

    acts = unlanded_ask.tick(repo, now)

    assert [(a["action"], a["cause"]) for a in acts] == [("message", "shipped")] and _refires(repo) == []
    assert any(sha in text for text in gem) and not any("re-submit" in text for text in gem)
    assert unlanded_ask.tick(repo, now + 120) == []


def test_an_archived_shipped_sizing_with_no_recorded_sha_still_closes_and_says_so(repo, gem, ended) -> None:
    now = _now()
    _archive_sizing(repo, "status: shipped\n")
    _run(repo, f"ask-{_stamp(now - 7200)}", now=now, stage="halted", marker={"status": "halted", "halted": "ledger-check"})

    acts = unlanded_ask.tick(repo, now)

    assert [(a["action"], a["cause"]) for a in acts] == [("message", "shipped")] and _refires(repo) == []
    assert any("no shipping sha recorded" in text for text in gem)


def test_an_archived_shipped_sizing_names_the_sha_off_the_sizing_shipped_trailer(repo, gem, ended) -> None:
    import shutil
    import subprocess

    now = _now()
    shutil.rmtree(repo / ".git")
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    git_setup.run([*git, "init", "-q"], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    shipped = "3c806161788c82cbc4614e9ff149297dac46b754"
    body = f"close: 1 path\n\nSizing-Shipped: {SIZING} {shipped}\n"
    git_setup.run([*git, "commit", "-q", "--allow-empty", "-m", body], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    _archive_sizing(repo, "status: shipped\n")
    run = f"ask-{_stamp(now - 7200)}"
    _run(repo, run, now=now, stage="halted", marker={"status": "halted", "halted": "ledger-check"})

    acts = unlanded_ask.tick(repo, now)

    assert [(a["action"], a["cause"]) for a in acts] == [("message", "shipped")] and _refires(repo) == []
    assert any(shipped in text and "closed" in text for text in gem) and not any("re-submit" in text for text in gem)


def test_a_sizing_in_neither_place_still_names_no_readable_sizing(repo, gem, ended) -> None:
    now = _now()
    (repo / SIZING).unlink()
    run = f"ask-{_stamp(now - 7200)}"
    _run(repo, run, now=now, stage="halted", marker={"status": "halted", "halted": "ledger-check"})

    acts = unlanded_ask.tick(repo, now)

    assert [a["action"] for a in acts] == ["message"] and _refires(repo) == []
    assert "re-submit" in gem[0]


def test_a_run_with_no_sizing_is_messaged_never_skipped(repo, gem, ended) -> None:
    now = _now()
    run = f"ask-{_stamp(now - 7200)}"
    _run(repo, run, now=now, stage="halted", sizing=None, marker={"status": "halted", "halted": "minted_never_launched", "sizing_rel": None})

    acts = unlanded_ask.tick(repo, now)

    assert [a["action"] for a in acts] == ["message"] and _refires(repo) == []
    assert run in gem[0] and "re-submit" in gem[0]


def _gate_plan(repo: Path, cleared: object, *, condition: str = "memo actioned") -> None:
    gate = {"owner_repo": "coordinator-content-repo", "condition": condition}
    if cleared is not None:
        gate["cleared"] = cleared
    rows = [{"id": "C1", "disposition": "open", "external_gate": [gate]}]
    import yaml

    body = yaml.safe_dump(rows, sort_keys=False)
    (repo / PLAN).parent.mkdir(parents=True, exist_ok=True)
    (repo / PLAN).write_text(f"# plan\n\n## Tasks\n\n```yaml plan-tasks\n{body}```\n", encoding="utf-8")


def test_an_uncleared_gate_messages_and_waits_then_refires_without_charge_when_it_clears(repo, gem, ended) -> None:
    from coordinator_core.ops.dispatch_emit import halt_pauses

    now = _now()
    run = f"ask-{_stamp(now - 7200)}"
    _run(repo, run, now=now, stage="halted", marker={"status": "halted", "halted": "x"})
    _gate_plan(repo, None)
    state = repo / unlanded_ask.STATE_DIR / unlanded_ask._STATE_FILE
    state.parent.mkdir(parents=True)
    key = f"{Path(SIZING).stem}|{run}|budget-spent"
    state.write_text(json.dumps({"notified": {
        key: {"run": run, "cause": "budget-spent", "line": "legacy budget notice", "gem": now},
    }}), encoding="utf-8")

    waiting = unlanded_ask.tick(repo, now)
    idle = unlanded_ask.tick(repo, now + 120)

    assert [a["action"] for a in waiting] == ["gate-wait", "message"] and idle == []
    assert _refires(repo) == [] and "coordinator-content-repo: memo actioned" in gem[0]
    (pause,) = halt_pauses.paused_runs(repo)["pauses"]
    assert pause["owner"] == "coordinator-content-repo" and Path(pause["evidence"]) == repo / PLAN
    assert key in _state(repo)
    legacy = repo / ".coordinator-local/refire-budget" / f"{Path(SIZING).stem}.json"
    legacy.parent.mkdir(parents=True)
    legacy.write_text('{"count": 4}', encoding="utf-8")
    _gate_plan(repo, True)
    os.utime(repo / PLAN, (now + 500, now + 500))

    acts = unlanded_ask.tick(repo, now + 240 + stranded_wait.REFIRE_COOLDOWN_S)

    assert [a["action"] for a in acts] == ["gate-refire"]
    assert _refires(repo) == [run] and len(gem) == 1
    assert key not in _state(repo) and not halt_pauses.paused_runs(repo)["pauses"]


def test_a_cleared_gate_refires_as_usual(repo) -> None:
    now = _now()
    _run(repo, f"ask-{_stamp(now - 7200)}", now=now, stage="halted", marker={"status": "halted", "halted": "x"})
    _gate_plan(repo, True)

    assert [a["action"] for a in unlanded_ask.tick(repo, now)] == ["refire"]


@pytest.mark.parametrize("observe_original", [False, True])
def test_legacy_gate_requires_the_original_blocker_to_clear(repo, observe_original) -> None:
    from coordinator_core.ops.dispatch_emit import halt_pauses

    now = _now()
    run = f"ask-{_stamp(now - 7200)}"
    _run(repo, run, now=now, stage="halted", marker={"status": "halted", "halted": "x"})
    _gate_plan(repo, None)
    state = repo / unlanded_ask.STATE_DIR / unlanded_ask._STATE_FILE
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"sizings": {Path(SIZING).stem: {"gate": {
        "plan": PLAN, "run": run, "sig": unlanded_ask._plan_sig(repo, PLAN),
    }}}}), encoding="utf-8")

    if observe_original:
        unlanded_ask.tick(repo, now)
    _gate_plan(repo, True, condition="unrelated gate")
    unlanded_ask.reset()
    unlanded_ask.tick(repo, now + 120)
    assert _refires(repo) == []

    if observe_original:
        _gate_plan(repo, True)
        unlanded_ask.tick(repo, now + 240)
        assert _refires(repo) == [run]
    else:
        (pause,) = halt_pauses.paused_runs(repo)["pauses"]
        assert pause["run_id"] == run and pause["owner"] == "dispatch"
        assert Path(pause["evidence"]) == state


def test_cached_scans_read_nothing_again_and_a_cold_start_reuses_the_cache_file(repo, monkeypatch) -> None:
    now = _now()
    for i in range(50):
        _run(repo, f"ask-{_stamp(now - 100000 - i, f'f{i:05d}')}", now=now, quiet=100000.0, stage="landed", sizing=f"state/sizings/s{i}.yaml")
    unlanded_ask.tick(repo, now)
    unlanded_ask.reset()
    reads: list = []
    real = unlanded_ask._summarise
    monkeypatch.setattr(unlanded_ask, "_summarise", lambda *a, **k: reads.append(a[1]) or real(*a, **k))

    unlanded_ask.tick(repo, now + 120)

    assert reads == []


def test_at_most_the_scan_budget_of_uncached_dirs_is_read_per_tick(repo, monkeypatch) -> None:
    now = _now()
    total = unlanded_ask.SCAN_BUDGET + 10
    for i in range(total):
        _run(repo, f"ask-{_stamp(now - 100000 - i, f'g{i:05d}')}", now=now, quiet=100000.0, stage="landed", sizing=f"state/sizings/s{i}.yaml")
    reads: list = []
    real = unlanded_ask._summarise
    monkeypatch.setattr(unlanded_ask, "_summarise", lambda *a, **k: reads.append(a[1]) or real(*a, **k))

    unlanded_ask.tick(repo, now)
    assert len(reads) == unlanded_ask.SCAN_BUDGET
    unlanded_ask.tick(repo, now + 120)
    assert len(set(reads)) == total


def test_fifty_runs_cost_under_fifty_milliseconds_of_process_time(repo) -> None:
    now = _now()
    for i in range(50):
        _run(repo, f"ask-{_stamp(now - 100000 - i, f'h{i:05d}')}", now=now, quiet=100000.0, stage="landed", sizing=f"state/sizings/s{i}.yaml")
    unlanded_ask.tick(repo, now)

    start = time.process_time()
    unlanded_ask.tick(repo, now + 120)

    assert time.process_time() - start < 0.05


def test_tick_never_raises(repo, monkeypatch) -> None:
    monkeypatch.setattr(unlanded_ask, "_scan", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))

    assert unlanded_ask.tick(repo, _now()) == []


def test_state_for_a_vanished_run_dir_is_pruned_once_its_notice_was_sent(repo, gem) -> None:
    now = _now()
    run = f"ask-{_stamp(now - 7200)}"
    rd = _run(repo, run, now=now, stage="halted", marker={"status": "halted", "halted": "usage_limit", "reason": "boom"})
    unlanded_ask.tick(repo, now)
    state = repo / ".coordinator-local" / "unlanded-ask" / "state.json"
    before = json.loads(state.read_text())
    assert before["notified"] and all(e["gem"] is not None for e in before["notified"].values())

    for child in rd.iterdir():
        child.unlink()
    rd.rmdir()
    unlanded_ask.reset()
    unlanded_ask.tick(repo, now + 120)

    after = json.loads(state.read_text())
    assert after["notified"] == {} and after["settled"] == {}


def test_an_unsent_notice_survives_while_its_run_dir_is_gone(repo, monkeypatch, ended) -> None:
    now = _now()
    run = f"ask-{_stamp(now - 7200)}"
    monkeypatch.setattr(halt_split_tree, "send_live_gem", lambda root, text: False)
    rd = _run(repo, run, now=now, stage="halted", marker={"status": "halted", "halted": "usage_limit", "reason": "boom"})
    unlanded_ask.tick(repo, now)
    for child in rd.iterdir():
        child.unlink()
    rd.rmdir()
    unlanded_ask.reset()
    unlanded_ask.tick(repo, now + 120)

    state = json.loads((repo / ".coordinator-local" / "unlanded-ask" / "state.json").read_text())
    assert list(state["notified"]) != []


# --- reminders -------------------------------------------------------------------------------------------------

REMIND = unlanded_ask.REMIND_EVERY_S


@pytest.fixture
def live(monkeypatch: pytest.MonkeyPatch) -> set:
    from coordinator_core.session import liveness

    sessions: set = set()
    monkeypatch.setattr(liveness, "session_live", lambda sid, cwd=None: sid in sessions)
    return sessions


def _read(root: Path, session: str) -> list:
    """The session's pending notice lines; reading consumes them."""
    from coordinator_core.ask_spool import notice

    return [n["reason"] for n in notice.consume_notices(str(root), session)]


def _spent_run(root: Path, now: float, *, session: str | None = "sess-1", sizing: str = SIZING, tail: str = "aaaaaa") -> str:
    run = f"ask-{_stamp(now - 7200, tail)}"
    _run(root, run, now=now, stage="halted", marker={"status": "halted", "halted": "room", "reason": "boom"}, session=session, sizing=sizing)
    return run


def _wakes(mail: list, session: str) -> list:
    """The wake texts sent to `session` since the last call; reading drains them."""
    texts = [text for to, text in mail if to == session]
    mail.clear()
    return texts


def test_a_notice_repeats_after_the_interval_to_a_live_submitter_alone(repo, gem, live, mail) -> None:
    now = _now()
    live.add("sess-1")
    run = _spent_run(repo, now)
    unlanded_ask.tick(repo, now)
    assert len(_read(repo, "sess-1")) == 1
    _wakes(mail, "sess-1")

    assert unlanded_ask.tick(repo, now + REMIND - 300) == []
    assert _read(repo, "sess-1") == []
    unlanded_ask.tick(repo, now + REMIND + 120)

    assert _read(repo, "sess-1") == []
    (line,) = _wakes(mail, "sess-1")
    assert line.startswith("Reminder 1, unresolved for ") and run in line and "resume_run_id" not in line and "paused" in line
    assert gem == []


def test_reminders_keep_coming_every_interval(repo, gem, live, mail) -> None:
    now = _now()
    live.add("sess-1")
    _spent_run(repo, now)
    unlanded_ask.tick(repo, now)
    _read(repo, "sess-1")
    _wakes(mail, "sess-1")

    unlanded_ask.tick(repo, now + REMIND + 120)
    lines = _wakes(mail, "sess-1")
    unlanded_ask.tick(repo, now + 2 * REMIND + 240)
    lines += _wakes(mail, "sess-1")

    assert [l.split(",")[0] for l in lines] == ["Reminder 1", "Reminder 2"]
    assert _read(repo, "sess-1") == []


def test_reminder_state_survives_a_cold_start(repo, gem, live, mail) -> None:
    now = _now()
    live.add("sess-1")
    _spent_run(repo, now)
    unlanded_ask.tick(repo, now)
    _read(repo, "sess-1")
    _wakes(mail, "sess-1")
    unlanded_ask.reset()

    unlanded_ask.tick(repo, now + REMIND + 120)

    assert len(_wakes(mail, "sess-1")) == 1
    assert _read(repo, "sess-1") == []


def _land(root: Path, run: str, now: float) -> None:
    rd = root / "state" / "warp" / run
    (rd / "run-stage.json").write_text(json.dumps({"stage": "landed", "last_activity_at": _iso(now)}), encoding="utf-8")


def _close(root: Path, run: str, now: float) -> None:
    (root / "state" / "warp" / run / "halted.json").write_text(json.dumps({"sizing_rel": SIZING, "status": "closed"}), encoding="utf-8")


def _later_run(root: Path, run: str, now: float) -> None:
    _run(root, f"ask-{_stamp(now + REMIND, 'bbbbbb')}", now=now + REMIND + 100, quiet=100.0, stage="executing")


def _ship(root: Path, run: str, now: float) -> None:
    (root / SIZING).write_text("status: shipped\n", encoding="utf-8")


def _spool(root: Path, run: str, now: float) -> None:
    payload = json.dumps({"tool_input": {"args": {"sizing": SIZING, "resume_run_id": run}}}).encode()
    _, created = spool.spool_ask(str(root), payload, session_id="operator", reason="another submission",
                                 spooled_at=now, header_extra={"sizing_rel": SIZING})
    assert created


@pytest.mark.parametrize("stop", [_land, _close, _later_run, _ship], ids=["landed", "closed", "later-run", "sizing-shipped"])
def test_a_reminder_stops_once_the_run_or_its_sizing_is_settled(repo, gem, live, stop) -> None:
    now = _now()
    live.add("sess-1")
    run = _spent_run(repo, now)
    unlanded_ask.tick(repo, now)
    _read(repo, "sess-1")
    stop(repo, run, now)

    unlanded_ask.tick(repo, now + REMIND + 120)
    unlanded_ask.tick(repo, now + 3 * REMIND)

    assert _read(repo, "sess-1") == [] and gem == []
    state = json.loads((repo / ".coordinator-local" / "unlanded-ask" / "state.json").read_text())
    assert state["notified"] == {}


def test_a_no_sizing_notice_repeats(repo, gem, live, mail) -> None:
    now = _now()
    live.add("sess-1")
    run = f"ask-{_stamp(now - 7200)}"
    _run(repo, run, now=now, stage="halted", sizing=None, marker={"status": "halted", "halted": "x"})
    unlanded_ask.tick(repo, now)
    _read(repo, "sess-1")
    _wakes(mail, "sess-1")

    unlanded_ask.tick(repo, now + REMIND + 120)

    assert _read(repo, "sess-1") == []
    (line,) = _wakes(mail, "sess-1")
    assert "Reminder 1" in line and "no readable sizing" in line


@pytest.mark.parametrize("archived_status", ["shipped", "routed"])
def test_pending_no_sizing_notice_rechecks_the_dated_archive(repo, gem, live, mail, monkeypatch, archived_status) -> None:
    now = _now()
    sizing = "state/sizings/2026-10-23-legacy-aaaaaa.yaml"
    run = _spent_run(repo, now, sizing=sizing, session=None)
    offered: list = []
    monkeypatch.setattr(halt_split_tree, "send_live_gem", lambda root, text: offered.append(text) or False)
    monkeypatch.setattr(unlanded_ask, "_live_repo_ems", lambda root: ["repo-em"])
    wake = unlanded_ask._wake
    monkeypatch.setattr(unlanded_ask, "_wake", lambda target, entry: None)
    unlanded_ask.tick(repo, now)
    entry = _state_entry(repo)
    assert entry["cause"] == "no-sizing" and entry["call"].startswith("re-submit the ask") and entry["gem"] is None

    archive = repo / "archive" / "sizings" / "2026-10" / Path(sizing).name
    archive.parent.mkdir(parents=True)
    archive.write_text(f"status: {archived_status}\n", encoding="utf-8")
    monkeypatch.setattr(unlanded_ask, "_wake", wake)
    unlanded_ask.reset()
    unlanded_ask.tick(repo, now + 120)

    if archived_status == "shipped":
        assert mail == [] and any("its sizing shipped" in text for text in offered)
        ledger = json.loads((repo / ".coordinator-local" / "unlanded-ask" / "state.json").read_text())
        assert ledger["settled"][run] == "sizing-shipped"
        assert _refires(repo) == []
    else:
        assert _refires(repo) == []
        assert _state_entry(repo)["cause"] == "pause"


def test_known_missing_sizing_does_not_spend_a_candidate_slot(repo, live, mail, monkeypatch) -> None:
    now = _now()
    _spent_run(repo, now, sizing="state/sizings/2026-10-23-legacy-aaaaaa.yaml", session=None)
    unlanded_ask.tick(repo, now)
    monkeypatch.setattr(unlanded_ask, "EVAL_BUDGET", 1)
    live.add("sess-1")
    run = _spent_run(repo, now + 120, tail="bbbbbb")

    unlanded_ask.tick(repo, now + 120)

    assert any(to == "sess-1" and run in line for to, line in mail)


def test_a_queued_refire_is_a_one_time_notice_and_retires_on_withdrawal(repo, live, mail) -> None:
    now = _now()
    live.add("sess-1")
    run = f"ask-{_stamp(now - 7200)}"
    _run(repo, run, now=now, stage="halted", marker={"status": "halted", "halted": "x"})
    unlanded_ask.tick(repo, now)
    (line,) = _read(repo, "sess-1")
    assert "the engine re-runs it (attempt 1)" in line
    mail.clear()

    unlanded_ask.tick(repo, now + REMIND + 120)
    assert mail == [] and _read(repo, "sess-1") == []
    assert _state_entry(repo)["cause"] == "refired"

    (spool_id,) = spool.list_pending(str(repo))
    os.remove(spool.entry_path(str(repo), spool_id))
    unlanded_ask.tick(repo, now + REMIND + 240)

    assert _state(repo) == {} and mail == []


def test_a_gate_notice_repeats_until_the_gate_clears(repo, gem, live, mail) -> None:
    now = _now()
    live.add("sess-1")
    _run(repo, f"ask-{_stamp(now - 7200)}", now=now, stage="halted", marker={"status": "halted", "halted": "x"})
    _gate_plan(repo, None)
    unlanded_ask.tick(repo, now)
    _read(repo, "sess-1")
    _wakes(mail, "sess-1")

    unlanded_ask.tick(repo, now + REMIND + 120)

    assert _read(repo, "sess-1") == []
    (line,) = _wakes(mail, "sess-1")
    assert "Reminder 1" in line and "coordinator-content-repo: memo actioned" in line
    assert _refires(repo) == []


def test_an_unstarted_stage_wait_is_reminded_after_the_interval_never_refired(repo, gem, live, mail) -> None:
    now = _now()
    live.add("sess-1")
    run = f"ask-{_stamp(now - 4 * 3600)}"
    _run(repo, run, now=now, quiet=4 * 3600.0, stage="halted", marker={"status": "halted", "halted": "x"})
    stage_wait.park(repo, run, ["ask-20261123T084702-0bac9d"], [], session_id="s1", sizing_rel=SIZING, reason="co-tenant-wait", now=now - 3 * 3600)

    unlanded_ask.tick(repo, now)
    (first,) = _read(repo, "sess-1")
    _wakes(mail, "sess-1")
    unlanded_ask.tick(repo, now + REMIND + 120)
    assert _read(repo, "sess-1") == []
    (again,) = _wakes(mail, "sess-1")

    assert "un-started stage wait" in first and "0bac9d" in first and "the engine resumes it" in first
    assert "Reminder 1" in again
    assert _refires(repo) == []


def test_a_stage_wait_younger_than_the_interval_is_not_yet_reminded(repo, gem, live) -> None:
    from coordinator_core.ops.dispatch_emit import halt_pauses

    now = _now()
    live.add("sess-1")
    run = f"ask-{_stamp(now - 7200)}"
    _run(repo, run, now=now, stage="halted", marker={"status": "halted", "halted": "x"})
    stage_wait.park(repo, run, ["ask-20261123T084702-0bac9d"], [], session_id="s1", sizing_rel=SIZING, reason="co-tenant-wait", now=now - 600)

    assert unlanded_ask.tick(repo, now) == [] and _read(repo, "sess-1") == []
    (pause,) = halt_pauses.paused_runs(repo)["pauses"]
    assert pause["owner"] == "ask-20261123T084702-0bac9d"
    assert "run_end" in pause["cause"] and Path(pause["evidence"]).is_file()


def test_an_open_flag_is_reminded_naming_the_flag_to_resolve(repo, gem, live, mail) -> None:
    now = _now()
    live.add("sess-1")
    run = f"ask-{_stamp(now - 4 * 3600)}"
    _run(repo, run, now=now, quiet=4 * 3600.0, stage="halted", marker={"status": "halted", "halted": "x"})
    path = pending_oracle.write_pm_flag(repo, run, "r1", {"owner": "o", "closing_check": {}, "requester_citation": "c"})
    os.utime(path, (now - 3 * 3600, now - 3 * 3600))

    unlanded_ask.tick(repo, now)
    (first,) = _read(repo, "sess-1")
    _wakes(mail, "sess-1")
    unlanded_ask.tick(repo, now + REMIND + 120)
    assert _read(repo, "sess-1") == []
    (again,) = _wakes(mail, "sess-1")
    assert f"{run}.r1" in first and "resolve it" in first and "Reminder 1" in again
    assert _refires(repo) == []


def test_an_unread_notice_is_not_duplicated_and_the_reminder_goes_to_the_group_em(repo, gem, live, monkeypatch) -> None:
    from coordinator_core.ops.workflow_fire import completion

    now = _now()
    live.add("sess-1")
    _spent_run(repo, now)
    unlanded_ask.tick(repo, now)
    assert gem == []
    monkeypatch.setattr(completion, "recipient_ended", lambda target: True)

    unlanded_ask.tick(repo, now + REMIND + 120)

    assert len(_read(repo, "sess-1")) == 1
    assert gem == [] and _state_entry(repo)["gem"] is None


def test_a_gone_submitter_is_replaced_by_the_group_em_naming_it(repo, gem, live, ended) -> None:
    now = _now()
    _spent_run(repo, now)
    unlanded_ask.tick(repo, now)
    _read(repo, "sess-1")

    unlanded_ask.tick(repo, now + REMIND + 120)

    assert _read(repo, "sess-1") == []
    assert len(gem) == 1 and "holding for" not in gem[0]
    entry = _state_entry(repo)
    assert "holding for session sess-1, which is gone" in entry["line"] and entry["gem"] is None and entry["hold"]


def test_an_unrecorded_submitter_is_replaced_by_the_group_em(repo, gem, live) -> None:
    now = _now()
    _spent_run(repo, now, session=None)
    unlanded_ask.tick(repo, now)

    unlanded_ask.tick(repo, now + REMIND + 120)

    assert len(gem) == 1 and "holding for session unknown" in _state_entry(repo)["line"]


def test_an_engine_fired_run_reaches_the_original_submitter(repo, gem, live) -> None:
    now = _now()
    live.add("sess-1")
    _run(repo, f"ask-{_stamp(now - 90000, 'cccccc')}", now=now, quiet=90000.0, stage="halted", marker={"status": "halted", "halted": "x"}, session="sess-1")
    newest = _spent_run(repo, now, session="pending-oracle", tail="dddddd")

    unlanded_ask.tick(repo, now)

    (line,) = _read(repo, "sess-1")
    assert newest in line


def test_reminders_go_least_recently_sent_first(repo, gem, live, monkeypatch) -> None:
    live.add("sess-1")
    woken: list = []
    monkeypatch.setattr(unlanded_ask, "_wake", lambda target, entry: woken.append(entry["line"]) or True)
    now = _now()
    for name in ("s1", "s2"):
        (repo / f"state/sizings/2026-11/{name}.yaml").write_text("status: routed\n", encoding="utf-8")
    first = _spent_run(repo, now, sizing="state/sizings/2026-11/s1.yaml", tail="a1a1a1")
    unlanded_ask.tick(repo, now)
    second = _spent_run(repo, now + 300, sizing="state/sizings/2026-11/s2.yaml", tail="b2b2b2")
    unlanded_ask.tick(repo, now + 300)
    _read(repo, "sess-1")
    monkeypatch.setattr(unlanded_ask, "WAKES_PER_TICK", 1)

    unlanded_ask.tick(repo, now + REMIND + 400)
    unlanded_ask.tick(repo, now + REMIND + 500)

    sent = [t for t in woken if "Reminder" in t]
    assert len(sent) == 2 and first in sent[0] and second in sent[1]


def test_a_persisted_notice_without_the_new_fields_still_repeats(repo, gem, live, mail) -> None:
    now = _now()
    live.add("sess-1")
    run = _spent_run(repo, now)
    unlanded_ask.tick(repo, now)
    _read(repo, "sess-1")
    state_path = repo / ".coordinator-local" / "unlanded-ask" / "state.json"
    state = json.loads(state_path.read_text())
    for entry in state["notified"].values():
        for field in ("rem", "call", "since", "base", "last"):
            entry.pop(field, None)
    state_path.write_text(json.dumps(state), encoding="utf-8")
    unlanded_ask.reset()

    _wakes(mail, "sess-1")
    unlanded_ask.tick(repo, now + REMIND + 120)

    assert _read(repo, "sess-1") == []
    (line,) = _wakes(mail, "sess-1")
    assert "Reminder 1" in line and run in line and "resume_run_id" not in line and "workflow.revise" in line


def test_a_repeat_costs_no_spawn_and_no_second_notice_before_it_is_due(repo, gem, live) -> None:
    now = _now()
    live.add("sess-1")
    _spent_run(repo, now)
    unlanded_ask.tick(repo, now)
    _read(repo, "sess-1")

    for step in range(1, 10):
        assert unlanded_ask.tick(repo, now + step * 150) == []

    assert _read(repo, "sess-1") == [] and gem == []


# --- landed work -----------------------------------------------------------------------------------------------


def _landed_plan(repo: Path, rows: list) -> None:
    import yaml

    body = yaml.safe_dump(rows, sort_keys=False)
    (repo / PLAN).parent.mkdir(parents=True, exist_ok=True)
    (repo / PLAN).write_text(f"# plan\n\n## Tasks\n\n```yaml plan-tasks\n{body}```\n", encoding="utf-8")


def _landed_run(repo: Path, monkeypatch: pytest.MonkeyPatch, rows: list, delivered: frozenset) -> str:
    from coordinator_core.ops.dispatch_emit import checkpoint_stamp, co_tenant_owner

    now = _now()
    run = f"ask-{_stamp(now - 7200)}"
    rd = _run(repo, run, now=now, stage="halted", marker={"status": "halted", "halted": "x", "reason": "boom"})
    (rd / "manifest.json").write_text("{}", encoding="utf-8")
    _landed_plan(repo, rows)
    monkeypatch.setattr(unlanded_ask, "_head", lambda root: "a" * 40)
    monkeypatch.setattr(co_tenant_owner, "work_landed_at_head", lambda root, run_id: True)
    monkeypatch.setattr(checkpoint_stamp, "rows_landed_at_head", lambda root, plan, wanted: frozenset())
    monkeypatch.setattr(checkpoint_stamp, "rows_delivered_at_head", lambda root, plan, rest: frozenset(delivered & set(rest)))
    return run


def test_a_landed_halted_run_with_only_em_run_rows_open_is_reminded_never_refired(repo, gem, live, monkeypatch, ended) -> None:
    live.add("sess-1")
    rows = [{"id": "C1", "disposition": "open", "em_run": True, "writes": ["a.py"]}, {"id": "C2", "disposition": "done", "writes": ["b.py"]}]
    run = _landed_run(repo, monkeypatch, rows, frozenset())

    acts = unlanded_ask.tick(repo, _now())

    assert [a["action"] for a in acts] == ["message"] and _refires(repo) == []
    assert run in gem[0] and "landed at HEAD" in gem[0]
    state = json.loads((repo / ".coordinator-local" / "unlanded-ask" / "state.json").read_text())
    assert [e["cause"] for e in state["notified"].values()] == ["landed-not-closed"]


def test_a_landed_halted_run_with_a_delivered_row_open_is_not_refired(repo, gem, monkeypatch) -> None:
    rows = [{"id": "C1", "disposition": "open", "writes": ["a.py"]}]
    _landed_run(repo, monkeypatch, rows, frozenset({"C1"}))

    unlanded_ask.tick(repo, _now())

    assert _refires(repo) == []


def test_a_landed_halted_run_with_an_undelivered_row_is_refired(repo, gem, monkeypatch) -> None:
    rows = [{"id": "C1", "disposition": "open", "em_run": True, "writes": ["a.py"]}, {"id": "C2", "disposition": "open", "writes": ["b.py"]}]
    run = _landed_run(repo, monkeypatch, rows, frozenset())

    assert [(a["action"], a["run_id"]) for a in unlanded_ask.tick(repo, _now())] == [("refire", run)]


def test_a_run_whose_work_is_not_landed_is_refired(repo, gem, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    rows = [{"id": "C1", "disposition": "open", "em_run": True}]
    run = _landed_run(repo, monkeypatch, rows, frozenset())
    monkeypatch.setattr(co_tenant_owner, "work_landed_at_head", lambda root, run_id: False)

    assert [a["action"] for a in unlanded_ask.tick(repo, _now())] == ["refire"] and _refires(repo) == [run]


def test_at_most_one_uncached_landed_verdict_is_read_per_tick(repo, gem, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    now = _now()
    calls: list = []
    rows = [{"id": "C1", "disposition": "open", "em_run": True}]
    _landed_run(repo, monkeypatch, rows, frozenset())
    for i in range(3):
        sizing = f"state/sizings/2026-11/m{i}.yaml"
        (repo / sizing).write_text(f'status: routed\nplan: "{PLAN}"\n', encoding="utf-8")
        run = f"ask-{_stamp(now - 7300 - i, f'e{i:05d}')}"
        rd = _run(repo, run, now=now, stage="halted", marker={"status": "halted", "halted": "x"}, sizing=sizing)
        (rd / "manifest.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(co_tenant_owner, "work_landed_at_head", lambda root, run_id: calls.append(run_id) or True)

    unlanded_ask.tick(repo, now)
    assert len(calls) == 1
    unlanded_ask.tick(repo, now + 120)
    assert len(calls) == 2


def _state(root: Path) -> dict:
    return json.loads((root / ".coordinator-local" / "unlanded-ask" / "state.json").read_text())["notified"]


def test_remind_interval_is_thirty_minutes() -> None:
    assert unlanded_ask.REMIND_EVERY_S == 1800.0


def test_a_delivered_em_wake_means_the_group_em_never_gets_the_line(repo, live, mail, monkeypatch) -> None:
    sent: list = []
    monkeypatch.setattr(halt_split_tree, "send_live_gem", lambda root, text: sent.append(text) or True)
    now = _now()
    live.add("sess-1")
    _spent_run(repo, now)

    assert unlanded_ask.tick(repo, now) == []

    assert sent == [] and [to for to, _ in mail] == ["sess-1"]
    ((entry,),) = [list(_state(repo).values())]
    assert entry["wake"] == now and entry["gem"] == -1.0


def test_a_halted_runs_live_submitter_is_woken_through_the_mailbox_on_the_first_tick(repo, gem, live, mail) -> None:
    now = _now()
    live.add("sess-1")
    run = _spent_run(repo, now)

    unlanded_ask.tick(repo, now)

    ((to, text),) = mail
    assert to == "sess-1" and run in text and "Resume: " in text and "resume_run_id" not in text
    assert len(_read(repo, "sess-1")) == 1


def test_a_delivered_wake_stamps_its_epoch_and_a_failed_one_is_retried(repo, gem, live, mail, monkeypatch) -> None:
    from types import SimpleNamespace

    from coordinator_core.agent_pipe import bridge

    now = _now()
    live.add("sess-1")
    _spent_run(repo, now)
    monkeypatch.setattr(bridge, "route", lambda msg: mail.append((msg.to_identity, msg.content)) or SimpleNamespace(status="unroutable"))

    unlanded_ask.tick(repo, now)
    ((entry,),) = [list(_state(repo).values())]
    assert entry["wake"] is None and len(mail) == 1

    monkeypatch.setattr(bridge, "route", lambda msg: mail.append((msg.to_identity, msg.content)) or SimpleNamespace(status="delivered"))
    unlanded_ask.tick(repo, now + 120)

    ((entry,),) = [list(_state(repo).values())]
    assert entry["wake"] == now + 120 and len(mail) == 2


def test_an_ended_submitter_is_not_sent_a_mailbox_message(repo, gem, live, mail, monkeypatch) -> None:
    from coordinator_core.ops.workflow_fire import completion

    now = _now()
    _spent_run(repo, now)
    monkeypatch.setattr(completion, "recipient_ended", lambda target: True)

    unlanded_ask.tick(repo, now)

    assert mail == []
    ((entry,),) = [list(_state(repo).values())]
    assert entry["wake"] == -1.0


def test_the_chain_owner_is_woken_too_keyed_own_and_skipped_when_it_is_the_submitter(repo, gem, live, mail, monkeypatch) -> None:
    now = _now()
    live.add("sess-1")
    monkeypatch.setattr(unlanded_ask, "_chain_owner", lambda root, sizing: "baton-owner")
    run = _spent_run(repo, now)

    unlanded_ask.tick(repo, now)

    assert sorted(to for to, _ in mail) == ["baton-owner", "sess-1"]
    assert all(run in text for _, text in mail)
    ((entry,),) = [list(_state(repo).values())]
    assert entry["own"] == "baton-owner" and entry["own_at"] == now


def test_an_owner_equal_to_the_submitter_is_not_recorded(repo, gem, live, mail, monkeypatch) -> None:
    now = _now()
    monkeypatch.setattr(unlanded_ask, "_chain_owner", lambda root, sizing: "sess-1")
    _spent_run(repo, now)

    unlanded_ask.tick(repo, now)

    assert [to for to, _ in mail] == ["sess-1"]
    ((entry,),) = [list(_state(repo).values())]
    assert entry["own"] is None


def test_chain_owner_is_the_authoring_session_of_the_handoff_for_the_sizing(repo, monkeypatch) -> None:
    from types import SimpleNamespace

    from coordinator_core import baton_index

    monkeypatch.undo()
    other = "docs/handoffs/2026-11-30-other.md"
    mine = "docs/handoffs/2026-11-30-mine.md"
    for rel, session in ((other, "someone-else"), (mine, "baton-owner")):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(f"---\nauthoring_session: {session}\n---\nbody\n", encoding="utf-8")
    handoffs = {
        other: SimpleNamespace(created="2026-11-30", sizing_object="state/sizings/other.yaml"),
        mine: SimpleNamespace(created="2026-11-30", sizing_object=SIZING),
    }
    monkeypatch.setattr(baton_index, "load", lambda root: SimpleNamespace(handoffs=handoffs))

    assert unlanded_ask._chain_owner(repo, SIZING) == "baton-owner"
    assert unlanded_ask._chain_owner(repo, "state/sizings/none.yaml") is None
    assert unlanded_ask._chain_owner(repo, None) is None


def test_a_refired_run_still_produces_a_refired_notice_that_wakes_the_submitter(repo, gem, live, mail) -> None:
    now = _now()
    live.add("sess-1")
    run = f"ask-{_stamp(now - 7200)}"
    _run(repo, run, now=now, stage="halted", marker={"status": "halted", "halted": "x", "reason": "boom"})

    acts = unlanded_ask.tick(repo, now)

    assert [a["action"] for a in acts][0] == "refire"
    ((key, entry),) = _state(repo).items()
    assert key.endswith(f"|{run}|refired") and entry["cause"] == "refired"
    assert [to for to, _ in mail] == ["sess-1"] and "the engine re-runs it" in mail[0][1] and run in mail[0][1]


def test_a_nag_survives_a_spool_entry_and_a_later_ended_run_until_a_successor_is_live(repo, gem, live, mail) -> None:
    now = _now()
    live.add("sess-1")
    run = _spent_run(repo, now)
    unlanded_ask.tick(repo, now)
    _read(repo, "sess-1")
    _spool(repo, run, now)
    later = f"ask-{_stamp(now + 60, 'bbbbbb')}"
    _run(repo, later, now=now + 60, quiet=0.0, stage="halted", marker={"status": "halted", "halted": "x"})
    mail.clear()

    unlanded_ask.tick(repo, now + REMIND + 120)

    assert any(to == "sess-1" and "Reminder 1" in text and run in text for to, text in mail)

    (repo / "state" / "warp" / later / "run-stage.json").write_text(
        json.dumps({"stage": "executing", "last_activity_at": _iso(now + 2 * REMIND), "session_id": "sess-1"}), encoding="utf-8"
    )
    os.utime(repo / "state" / "warp" / later, (now + 2 * REMIND, now + 2 * REMIND))
    mail.clear()
    unlanded_ask.tick(repo, now + 2 * REMIND + 240)
    unlanded_ask.tick(repo, now + 4 * REMIND)

    assert not any(run in text for _, text in mail)
    assert run not in {e["run"] for e in _state(repo).values()}


def test_with_no_live_group_em_a_sent_entry_still_comes_due_and_resends_the_wake(repo, live, mail, monkeypatch) -> None:
    now = _now()
    live.add("sess-1")
    monkeypatch.setattr(halt_split_tree, "send_live_gem", lambda root, text: False)
    run = _spent_run(repo, now)
    unlanded_ask.tick(repo, now)
    _read(repo, "sess-1")
    ((entry,),) = [list(_state(repo).values())]
    assert entry["gem"] == -1.0 and entry["wake"] == now

    assert unlanded_ask.tick(repo, now + REMIND - 300) == []
    assert len(mail) == 1
    unlanded_ask.tick(repo, now + REMIND + 120)

    assert [to for to, _ in mail] == ["sess-1", "sess-1"]
    assert "Reminder 1" in mail[1][1] and run in mail[1][1]
    ((entry,),) = [list(_state(repo).values())]
    assert entry["wake"] == now + REMIND + 120


def _seed_notified(repo: Path, now: float, stems: list, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(unlanded_ask, "_notify", lambda repo_, now_: [])
    d = repo / ".coordinator-local" / "unlanded-ask"
    d.mkdir(parents=True, exist_ok=True)
    notified = {
        f"{stem}|run-{stem}|halted": {"run": f"run-{stem}", "cause": "halted", "ended": now - 3600.0, "call": "c"}
        for stem in stems
    }
    (d / "state.json").write_text(json.dumps({"sizings": {}, "notified": notified, "settled": {}}), encoding="utf-8")


def _landed_commits(monkeypatch: pytest.MonkeyPatch, rows: list) -> list:
    calls: list = []
    monkeypatch.setattr(unlanded_ask, "_head", lambda root: "b" * 40)
    monkeypatch.setattr(unlanded_ask, "_landed_log", lambda root, since, after=None: calls.append(after or since) or list(rows))
    return calls


def test_a_hand_landed_stem_is_settled_and_open_asks_drops_it(repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import unlanded_ask_ledger

    now = _now()
    stems = ["2026-12-01-hand-landed-07b71f", "2026-12-01-lands-chunks-229f16", "2026-12-01-checkpointed-111111",
             "2026-12-01-halted-record-222222", "2026-12-01-still-open-333333"]
    _seed_notified(repo, now, stems, monkeypatch)
    calls = _landed_commits(monkeypatch, [
        ("a" * 40, "feat(dispatch-emit): UE repos owe the belt (07b71f)", "plain body\nRun-Id: run-2026-12-01-hand-landed-07b71f"),
        ("c" * 40, "fix: something", "Plan: x\nLands-Chunks: C1\nstem warp-2026-12-01-lands-chunks-229f16-2026\nRun-Id: run-2026-12-01-lands-chunks-229f16"),
        ("d" * 40, "checkpoint: wave 1 (111111)", "Lands-Chunks: C1"),
        ("e" * 40, "warp: record halted ask-x-222222 run artifacts", "Lands-Chunks: C1"),
        ("f" * 40, "docs: unrelated", "mentions 333333 in a body with no Lands-Chunks"),
    ])

    unlanded_ask.tick(repo, now)

    assert [e["stem"] for e in unlanded_ask_ledger.open_asks(repo)] == [
        "2026-12-01-checkpointed-111111", "2026-12-01-halted-record-222222", "2026-12-01-still-open-333333",
    ]
    saved = json.loads((repo / ".coordinator-local" / "unlanded-ask" / "state.json").read_text())
    assert set(saved["landed"]) == {"2026-12-01-hand-landed-07b71f", "2026-12-01-lands-chunks-229f16"}
    assert len(calls) == 1 and calls[0] < now - 3600.0


def test_the_landed_lookup_is_one_git_log_per_head_and_stem_set(repo, monkeypatch) -> None:
    now = _now()
    _seed_notified(repo, now, ["2026-12-01-a-aaaaa1", "2026-12-01-b-bbbbb2"], monkeypatch)
    calls = _landed_commits(monkeypatch, [])

    unlanded_ask.tick(repo, now)
    unlanded_ask.tick(repo, now + 120)
    unlanded_ask.reset()
    unlanded_ask.tick(repo, now + 240)

    assert len(calls) == 1
    monkeypatch.setattr(unlanded_ask, "_head", lambda root: "c" * 40)
    unlanded_ask.tick(repo, now + 360)
    assert len(calls) == 2 and calls[1] == "b" * 40


def test_a_new_stem_scans_its_window_and_the_commits_since_the_last_head(repo, monkeypatch) -> None:
    now = _now()
    _seed_notified(repo, now, ["2026-12-01-a-aaaaa1"], monkeypatch)
    calls = _landed_commits(monkeypatch, [])
    unlanded_ask.tick(repo, now)
    state_path = repo / ".coordinator-local" / "unlanded-ask" / "state.json"
    saved = json.loads(state_path.read_text())
    saved["notified"]["2026-12-01-b-bbbbb2|run-b|halted"] = {"run": "run-b", "cause": "halted", "ended": now - 60.0, "call": "c"}
    state_path.write_text(json.dumps(saved))
    unlanded_ask.reset()
    monkeypatch.setattr(unlanded_ask, "_head", lambda root: "c" * 40)
    unlanded_ask.tick(repo, now + 120)
    assert calls[1:] == [now - 60.0 - 86400.0, "b" * 40]


def test_a_date_hex_slug_stem_is_settled_by_its_mid_stem_tag(repo, monkeypatch) -> None:
    now = _now()
    _seed_notified(repo, now, ["2026-10-24-8d3c12-1-revise-widen-writes", "2026-10-24-541dab-2-refusal-force-arg"], monkeypatch)
    _landed_commits(monkeypatch, [("a" * 40, "fix(x): revise widen writes (8d3c12)", "Run-Id: run-2026-10-24-8d3c12-1-revise-widen-writes")])

    unlanded_ask.tick(repo, now)

    saved = json.loads((repo / ".coordinator-local" / "unlanded-ask" / "state.json").read_text())
    assert set(saved["landed"]) == {"2026-10-24-8d3c12-1-revise-widen-writes"}


def test_a_failed_git_log_settles_nothing_and_is_retried(repo, monkeypatch) -> None:
    now = _now()
    _seed_notified(repo, now, ["2026-12-01-a-aaaaa1"], monkeypatch)
    monkeypatch.setattr(unlanded_ask, "_head", lambda root: "b" * 40)
    monkeypatch.setattr(unlanded_ask, "_landed_log", lambda root, since, after=None: None)

    unlanded_ask.tick(repo, now)

    saved = json.loads((repo / ".coordinator-local" / "unlanded-ask" / "state.json").read_text())
    assert not saved.get("landed") and not saved.get("landed_scan")


def test_a_gone_submitter_never_wakes_a_non_owner_session_in_the_repo(repo, mail, monkeypatch) -> None:
    from coordinator_core.ops.workflow_fire import completion

    sent: list = []
    monkeypatch.setattr(halt_split_tree, "send_live_gem", lambda root, text: sent.append(text) or True)
    monkeypatch.setattr(completion, "recipient_ended", lambda target: target == "sess-1")
    monkeypatch.setattr(unlanded_ask, "_live_repo_ems", lambda root: ["sess-1", "repo-em"])
    now = _now()
    run = _spent_run(repo, now)

    unlanded_ask.tick(repo, now)

    assert mail == [] and len(sent) == 1 and run in sent[0]
    ((entry,),) = [list(_state(repo).values())]
    assert entry["wake"] == -1.0 and entry["em_at"] == -1.0 and entry["gem"] == now


def test_with_no_live_em_in_the_repo_the_group_em_gets_the_line(repo, mail, monkeypatch) -> None:
    from coordinator_core.ops.workflow_fire import completion

    sent: list = []
    monkeypatch.setattr(halt_split_tree, "send_live_gem", lambda root, text: sent.append(text) or True)
    monkeypatch.setattr(completion, "recipient_ended", lambda target: True)
    monkeypatch.setattr(unlanded_ask, "_live_repo_ems", lambda root: ["sess-1"])
    now = _now()
    run = _spent_run(repo, now)

    unlanded_ask.tick(repo, now)

    assert len(sent) == 1 and run in sent[0]
    ((entry,),) = [list(_state(repo).values())]
    assert entry["em_at"] == -1.0 and entry["gem"] == now


# --- gone-session reminders stay in the run's repo --------------------------------------------------------------

_REAL_LIVE_REPO_EMS: "Callable[[Path], list]" = unlanded_ask._live_repo_ems


def _state_entry(root: Path) -> dict:
    ((entry,),) = [list(_state(root).values())]
    return entry


def _roster(monkeypatch: pytest.MonkeyPatch, rows: list) -> None:
    from coordinator_core.group_em import read_pass

    monkeypatch.setattr(unlanded_ask, "_live_repo_ems", _REAL_LIVE_REPO_EMS)
    monkeypatch.setattr(read_pass, "fetch_live_agents", lambda root, **kw: [dict(r, status="idle", name=r["sessionId"]) for r in rows])


def _idle_tick(repo: Path, now: float) -> None:
    write_checkout_head(repo)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(stranded_wait.recovery_roots, "registered_roots", lambda: frozenset({repo.resolve()}))
        stranded_wait.on_idle_tick([str(repo)], now)


def test_the_idle_tick_sends_a_gone_session_reminder_to_no_other_session_even_in_the_same_repo(repo, gem, live, mail, monkeypatch) -> None:
    from coordinator_core.ops.workflow_fire import completion

    monkeypatch.setattr(completion, "recipient_ended", lambda target: target == "sess-1")
    _roster(monkeypatch, [
        {"sessionId": "repo-em", "cwd": str(repo / "sub")},
        {"sessionId": "preview-3b", "cwd": "/elsewhere/player-preview"},
    ])
    now = _now()
    _spent_run(repo, now)
    _idle_tick(repo, now)
    mail.clear()
    gem.clear()

    _idle_tick(repo, now + REMIND + 120)

    assert mail == [] and gem == []
    entry = _state_entry(repo)
    assert entry["gem"] is None and entry["rem"] == 1 and "holding for session sess-1, which is gone" in entry["line"]


def test_with_no_same_repo_session_a_gone_session_reminder_reaches_no_foreign_session_and_stays_pending(repo, gem, live, mail, monkeypatch) -> None:
    from coordinator_core.ops.workflow_fire import completion

    monkeypatch.setattr(completion, "recipient_ended", lambda target: target == "sess-1")
    _roster(monkeypatch, [{"sessionId": "preview-3b", "cwd": "/elsewhere/player-preview"}])
    now = _now()
    _spent_run(repo, now)
    _idle_tick(repo, now)
    mail.clear()
    gem.clear()

    _idle_tick(repo, now + REMIND + 120)
    _idle_tick(repo, now + REMIND + 240)

    assert mail == [] and gem == []
    entry = _state_entry(repo)
    assert entry["gem"] is None and entry["rem"] == 1

    _roster(monkeypatch, [{"sessionId": "repo-em", "cwd": str(repo)}])
    _idle_tick(repo, now + REMIND + 360)

    assert mail == [] and gem == [] and _state_entry(repo)["gem"] is None


@pytest.mark.parametrize("submitter", [None, "sess-1"])
def test_a_held_notice_never_pages_a_live_non_owner_session_in_the_repo(repo, gem, live, mail, monkeypatch, submitter) -> None:
    from coordinator_core.ops.workflow_fire import completion

    live.update({"sess-1", "repo-em"})
    monkeypatch.setattr(unlanded_ask, "_live_repo_ems", lambda root: sorted(live - {"sess-1"}))
    monkeypatch.setattr(completion, "recipient_ended", lambda target: target not in live)
    now = _now()
    run = _spent_run(repo, now, session=submitter)
    unlanded_ask.tick(repo, now)
    unlanded_ask.tick(repo, now + REMIND + 120)
    unlanded_ask.reset()
    unlanded_ask.tick(repo, now + 2 * REMIND + 240)

    assert [to for to, _ in mail] == ([submitter] if submitter else [])
    assert all(run in line for _, line in mail) and not any("Reminder" in text for text in gem)

    live.add("new-repo-em")
    unlanded_ask.tick(repo, now + 3 * REMIND + 360)
    assert [to for to, _ in mail] == ([submitter] if submitter else [])
    assert not any("Reminder" in text for text in gem)


def test_a_roster_row_with_a_foreign_cwd_is_not_a_repo_em(monkeypatch) -> None:
    _roster(monkeypatch, [
        {"sessionId": "a", "cwd": "D:\\widget-repo\\sub"},
        {"sessionId": "b", "cwd": "d:/Widget-Repo"},
        {"sessionId": "c", "cwd": "D:/widget-repo-other"},
        {"sessionId": "d", "cwd": "E:/widget-repo"},
        {"sessionId": "e", "cwd": None},
    ])

    assert unlanded_ask._live_repo_ems(Path("D:/widget-repo")) == ["a", "b"]


def _ask_with_warp(root: Path, now: float, warp_stage: str | None, *, stamp: bool = True) -> tuple:
    ask = f"ask-{_stamp(now - 7200)}"
    warp = f"warp-thing-{_stamp(now - 7000, 'bbbbbb')}"
    rd = _run(root, ask, now=now, stage="halted", marker={"status": "halted", "halted": "minted_without_dispatch"})
    if stamp:
        body = json.loads((rd / "run-stage.json").read_text())
        (rd / "run-stage.json").write_text(json.dumps({**body, "warp_run": warp}))
    if warp_stage is not None:
        _run(root, warp, now=now, stage=warp_stage, sizing=None)
    return ask, warp, rd


def test_a_halt_with_no_recorded_reason_never_prints_no_reason_recorded() -> None:
    for kind in ("minted_without_dispatch", "ledger-check", "an-unknown-kind-zzz", None):
        _, text = unlanded_ask._kind_text({"hk": kind, "hr": ""}, "halted", 0.0)
        assert "no reason recorded" not in text and text.strip()


@pytest.mark.parametrize("warp_stage", ["executing", "landed", "halted"])
def test_a_halted_ask_whose_warp_run_started_is_stamped_superseded_and_never_refired(repo, warp_stage) -> None:
    now = _now()
    ask, warp, rd = _ask_with_warp(repo, now, warp_stage)

    acts = unlanded_ask.tick(repo, now)

    marker = json.loads((rd / "halted.json").read_text())
    assert marker["status"] == "superseded"
    assert marker["superseded_evidence"]["kind"] == "superseded-by-successor"
    assert marker["superseded_evidence"]["successor"] == warp
    assert marker["superseded_evidence"]["kept_credit"] is False
    assert [a["action"] for a in acts] == ["message"]
    assert _refires(repo) == []
    (entry,) = [e for e in unlanded_ask._Repo(repo).notified.values() if e["run"] == ask]
    assert f"superseded by warp run {warp}" in entry["line"]
    assert unlanded_ask.tick(repo, now + 120) == []


@pytest.mark.parametrize("shape", ["minted-only", "absent-dir", "no-warp-run"])
def test_a_warp_run_that_never_started_does_not_supersede_the_ask(repo, shape) -> None:
    now = _now()
    ask, _, rd = _ask_with_warp(
        repo, now, "minted" if shape == "minted-only" else None, stamp=shape != "no-warp-run",
    )

    acts = unlanded_ask.tick(repo, now)

    assert json.loads((rd / "halted.json").read_text())["status"] == "halted"
    assert [a["action"] for a in acts] == ["refire"] and _refires(repo) == [ask]


def test_a_stored_notice_with_no_reason_recorded_is_rewritten_on_rearm(repo) -> None:
    repo_state = unlanded_ask._Repo(repo)
    repo_state.runs["ask-x"] = {"hk": "ledger-check"}
    entry = {
        "run": "ask-x", "halted": "unlanded_ask_flag", "since": 0.0, "ended": 0.0, "call": "c", "rem": 0, "ses": None,
        "line": "ask a run ask-x ended without landing (halted ledger-check: no reason recorded); x.",
    }

    unlanded_ask._rearm(repo_state, entry, 60.0)

    assert "no reason recorded" not in entry["line"] and "no reason recorded" not in entry["base"]
    assert halted_run.halt_reason_for("ledger-check") in entry["base"]
    assert halted_run.halt_reason_for("unlanded_ask_flag") not in entry["base"]


def test_a_stored_not_yet_due_notice_is_rewritten_on_load_and_saved_without_the_literal(repo) -> None:
    now = _now()
    ask = f"ask-{_stamp(now - 7200)}"
    _run(repo, ask, now=now, stage="halted", marker={"status": "halted", "halted": "ledger-check"})
    unlanded_ask.tick(repo, now)
    state_path = repo / unlanded_ask.STATE_DIR / "state.json"
    state = json.loads(state_path.read_text())
    (entry,) = [e for e in state["notified"].values() if e["run"] == ask]
    entry["line"] = entry["line"].replace(halted_run.halt_reason_for("ledger-check"), "no reason recorded")
    assert "no reason recorded" in entry["line"]
    state_path.write_text(json.dumps(state))

    loaded = unlanded_ask._Repo(repo)
    (loaded_entry,) = [e for e in loaded.notified.values() if e["run"] == ask]
    assert "no reason recorded" not in loaded_entry["line"]
    assert halted_run.halt_reason_for("ledger-check") in loaded_entry["line"]
    loaded.save()
    assert "no reason recorded" not in state_path.read_text()


def test_a_failed_supersede_leaves_the_marker_halted_and_the_run_unrefired_and_unannounced(repo, monkeypatch) -> None:
    now = _now()
    ask, _, rd = _ask_with_warp(repo, now, "executing")
    monkeypatch.setattr(unlanded_ask, "_supersede", lambda root, run_id, successor, at: False)

    acts = unlanded_ask.tick(repo, now)

    assert json.loads((rd / "halted.json").read_text())["status"] == "halted"
    assert acts == [] and _refires(repo) == []
    assert not [e for e in unlanded_ask._Repo(repo).notified.values() if e["run"] == ask]


def test_a_stored_notice_without_a_run_summary_takes_the_kind_named_in_its_own_text(repo) -> None:
    repo_state = unlanded_ask._Repo(repo)
    entry = {"run": "ask-gone", "halted": "unlanded_ask_flag"}

    text = unlanded_ask._fill_reason(repo_state, entry, "ended (halted ledger-check: no reason recorded); x.")

    assert halted_run.halt_reason_for("ledger-check") in text and "no reason recorded" not in text


def test_supersede_refuses_a_marker_that_is_absent_or_already_superseded(repo) -> None:
    now = _now()
    ask, warp, rd = _ask_with_warp(repo, now, "executing")
    root = repo

    assert unlanded_ask._supersede(root, "ask-never-existed", warp, now) is False
    assert unlanded_ask._supersede(root, ask, warp, now) is True
    assert unlanded_ask._supersede(root, ask, warp, now) is False
    assert json.loads((rd / "halted.json").read_text())["status"] == "superseded"


def test_elapsed_quota_reset_stays_paused_without_a_durable_clearance(repo, gem, ended, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import halt_pauses

    now = _now()
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)
    run = f"ask-{_stamp(now - 7200)}"
    rd = _run(repo, run, now=now, stage="halted")
    halted_run.write_halt_marker(rd, halted="usage_limit", sizing_rel=SIZING, reason=f"agent {_iso(now - 60)}")

    assert [a["action"] for a in unlanded_ask.tick(repo, now)] == ["message"]
    unlanded_ask.tick(repo, now + 3600)
    assert not _refires(repo)
    (pause,) = halt_pauses.paused_runs(repo)["pauses"]
    assert pause["run_id"] == run and pause["cause"] == "quota clearance unverified"
    assert pause["owner"] == "workflow-fire launcher"
    assert Path(pause["evidence"]) == rd / "halted.json"
    unlanded_ask.reset()
    unlanded_ask.tick(repo, now + 7200)
    assert not _refires(repo)
    assert halt_pauses.paused_runs(repo)["pauses"][0]["cause"] == "quota clearance unverified"


def test_resume_call_names_the_revise_answer_for_a_decision_pause_and_none_for_a_mechanical_one() -> None:
    sizing = "state/sizings/s.yaml"
    assert "workflow.revise run_id=r1" in unlanded_ask._resume_call(sizing, "r1", "room")
    assert unlanded_ask._resume_call(sizing, "r1", "targeted-tests-failed").startswith("none needed")
    assert unlanded_ask._resume_call(sizing, "r1").startswith("none needed")


def test_a_sizing_less_minted_never_launched_reminder_names_the_abandon_and_stops_after_it(repo, gem, live, mail, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import minted_run

    monkeypatch.setattr(unlanded_ask, "_live_repo_ems", lambda root: ["em-1"])

    now = _now()
    run = f"ask-{_stamp(now - 7200)}"
    rd = _run(repo, run, now=now, stage="halted", sizing=None, session=None,
              marker={"status": "halted", "halted": "minted_never_launched", "sizing_rel": None})
    command = f"""coordinator-invoke dispatch.minted_run '{{"run_id":"{run}","action":"abandon"}}'"""

    unlanded_ask.tick(repo, now)
    unlanded_ask.tick(repo, now + REMIND + 120)
    state = json.loads((repo / ".coordinator-local" / "unlanded-ask" / "state.json").read_text())
    (entry,) = state["notified"].values()
    assert command in entry["line"] and command in entry["call"] and minted_run.ACTION_ABANDON in command

    assert mail == []
    halted_run.write_halt_marker(rd, halted="abandoned", sizing_rel=None, reason=minted_run.ABANDON_REASON)
    before = list(mail)
    unlanded_ask.tick(repo, now + 3 * REMIND)
    unlanded_ask.tick(repo, now + 5 * REMIND)

    assert mail == before
    state = json.loads((repo / ".coordinator-local" / "unlanded-ask" / "state.json").read_text())
    assert state["notified"] == {}


@pytest.mark.parametrize("match", ["ask-key", "register", "ambiguous"])
def test_unlinked_notice_recovers_existing_routed_sizing(repo, gem, ended, match) -> None:
    now = datetime(2026, 11, 19, 22, tzinfo=timezone.utc).timestamp()
    run = f"ask-{_stamp(now - 7200, '8aba43')}"
    record = _run(repo, run, now=now, stage="halted", sizing=None, marker={"status": "halted", "halted": "refusal"})
    original = "Please recover the already routed sizing for this exact request."
    (record / "ask.md").write_text(original, encoding="utf-8")
    home = repo / "state/sizings/2026-11"
    name = "2026-11-19-legacy-8aba43.yaml" if match == "ask-key" else "2026-11-19-legacy-80c4ea.yaml"
    sizing = home / name
    content = (
        "status: routed\nintent: Different phrasing\nrequirement_register:\n  rows:\n"
        f"  - source_text: {original}\n"
    )
    sizing.write_text(content, encoding="utf-8")
    if match == "ambiguous":
        (home / "2026-11-19-other-2b1b1b.yaml").write_text(content, encoding="utf-8")

    unlanded_ask.tick(repo, now)

    if match == "ambiguous":
        assert "re-submit" in gem[0]
    else:
        expected = json.dumps({"sizing": sizing.relative_to(repo).as_posix()})
        assert expected in gem[0] and "re-submit" not in gem[0]
        assert _state_entry(repo)["call"].endswith(expected)
    assert _refires(repo) == []


def test_unlinked_reminder_replaces_previously_sent_resubmit_guidance(repo, gem, live, mail) -> None:
    now = datetime(2026, 11, 19, 22, tzinfo=timezone.utc).timestamp()
    live.add("sess-1")
    run = f"ask-{_stamp(now - 7200, '8aba43')}"
    _run(repo, run, now=now, stage="halted", sizing=None, marker={"status": "halted", "halted": "refusal"})
    unlanded_ask.tick(repo, now)
    assert "re-submit" in _read(repo, "sess-1")[0]
    _wakes(mail, "sess-1")

    sizing = repo / "state/sizings/2026-11/2026-11-19-existing-8aba43.yaml"
    sizing.write_text("status: routed\n", encoding="utf-8")
    unlanded_ask.tick(repo, now + REMIND + 120)

    assert _read(repo, "sess-1") == []
    (line,) = _wakes(mail, "sess-1")
    assert sizing.name in line and "re-submit" not in line
    assert _refires(repo) == []


def _dead(kind: str, at: float) -> dict:
    stamp = datetime.fromtimestamp(at, timezone.utc).isoformat()
    return {"status": "halted", "halted": kind, "reason": "the run's owner is gone", "last_signal_at": stamp}


@pytest.mark.parametrize("kind", ["abandoned", "abandoned_at_minted"])
def test_a_run_the_engine_found_dead_is_refired(repo, gem, live, kind) -> None:
    now = _now()
    run = f"ask-{_stamp(now - 7200)}"
    pause_resume.stamp_retest_since(repo, now - 7200)
    _run(repo, run, now=now, stage="halted", marker=_dead(kind, now - 3600))

    assert [(a["action"], a["run_id"]) for a in unlanded_ask.tick(repo, now)] == [("refire", run)]


@pytest.mark.parametrize("kind", ["abandoned", "abandoned_at_minted"])
@pytest.mark.parametrize("stamped", [True, False])
def test_a_dead_run_from_before_the_cut_off_stays_stopped(repo, gem, live, kind, stamped) -> None:
    now = _now()
    run = f"ask-{_stamp(now - 7200)}"
    if stamped:
        pause_resume.stamp_retest_since(repo, now - 1800)
    _run(repo, run, now=now, stage="halted", marker=_dead(kind, now - 3600))

    assert unlanded_ask.tick(repo, now) == []
    assert unlanded_ask.tick(repo, now + REMIND + 120) == []


def test_a_run_its_em_abandoned_gets_no_reminder_or_refire(repo, gem, live, mail) -> None:
    now = _now()
    live.add("sess-1")
    run = f"ask-{_stamp(now - 7200)}"
    _run(repo, run, now=now, stage="halted", marker={"status": "halted", "halted": "abandoned", "reason": ABANDON_REASON})

    assert unlanded_ask.tick(repo, now) == []
    assert unlanded_ask.tick(repo, now + REMIND + 120) == []
    assert _entries(repo) == [] and gem == [] and mail == [] and _read(repo, "sess-1") == []


def test_a_non_abandoned_halt_kind_is_still_reminded(repo, gem, live) -> None:
    now = _now()
    run = f"ask-{_stamp(now - 7200)}"
    _run(repo, run, now=now, stage="halted", marker={"status": "halted", "halted": "abandonment_review"})

    acts = unlanded_ask.tick(repo, now)

    assert [(a["action"], a["run_id"]) for a in acts] == [("refire", run)]


@pytest.mark.parametrize("marker", [
    {"status": "halted", "halted": "abandoned", "reason": ABANDON_REASON},
    {"status": "landed", "sha": "b" * 40},
    {"status": "superseded"},
], ids=["em-abandoned", "landed", "superseded"])
def test_a_sent_reminder_stops_once_the_durable_record_turns_terminal(repo, gem, live, mail, marker) -> None:
    now = _now()
    live.add("sess-1")
    run = _spent_run(repo, now)
    unlanded_ask.tick(repo, now)
    assert len(_read(repo, "sess-1")) == 1
    mail.clear()

    (repo / "state" / "warp" / run / "halted.json").write_text(json.dumps({"sizing_rel": SIZING, **marker}), encoding="utf-8")
    os.utime(repo / "state" / "warp" / run, (now + 1, now + 1))
    unlanded_ask.reset()
    unlanded_ask.tick(repo, now + REMIND + 120)
    unlanded_ask.tick(repo, now + 3 * REMIND)

    assert mail == [] and _read(repo, "sess-1") == [] and _refires(repo) == []
    assert not any("Reminder" in text for text in gem)


def test_a_reminder_stops_once_the_ask_warp_successor_has_started(repo, gem, live, mail) -> None:
    now = _now()
    live.add("sess-1")
    ask, warp, rd = _ask_with_warp(repo, now, "minted")
    unlanded_ask.tick(repo, now)
    _read(repo, "sess-1")
    mail.clear()
    (repo / "state" / "warp" / warp / "run-stage.json").write_text(json.dumps({"stage": "executing"}), encoding="utf-8")
    unlanded_ask.reset()

    unlanded_ask.tick(repo, now + REMIND + 120)

    assert not any("Reminder" in text for _, text in mail) and not any("Reminder" in text for text in gem)
    assert not any(e["run"] == ask and e.get("rem") for e in _state(repo).values())


def _research_halt(root: Path, now: float) -> str:
    run = f"ask-{_stamp(now - 7200, 'bbbbbb')}"
    _run(root, run, now=now, stage="halted", marker={"status": "halted", "halted": "research", "reason": "research sizing"})
    return run


def test_a_research_handoff_halt_with_a_linked_continuation_yields_no_pause_prompt(repo, gem, live, monkeypatch) -> None:
    now = _now()
    live.add("sess-1")
    run = _research_halt(repo, now)
    monkeypatch.setattr(unlanded_ask, "_research_run_of", lambda *a, **k: "pipeline-research-20261216T191706-aaaaaa")
    unlanded_ask.tick(repo, now)
    assert _read(repo, "sess-1") == []
    assert gem == []
    assert not any(e.get("run") == run for e in unlanded_ask._repos[str(repo)].notified.values())
    assert unlanded_ask._repos[str(repo)].settled.get(run) == "research-continuation-linked"


def test_a_research_handoff_halt_with_no_continuation_is_a_dispatch_wait_never_a_human_answer(repo, gem, live, monkeypatch) -> None:
    now = _now()
    live.add("sess-1")
    run = _research_halt(repo, now)
    monkeypatch.setattr(unlanded_ask, "_research_run_of", lambda *a, **k: None)
    unlanded_ask.tick(repo, now)
    notified = [e for e in unlanded_ask._repos[str(repo)].notified.values() if e.get("run") == run]
    assert len(notified) == 1
    assert notified[0]["status"]["cause"] == "research-continuation-fire"
    assert notified[0]["status"]["owner"] == "dispatch"
    assert "workflow.revise" not in notified[0]["line"]
    assert not _refires(repo)


def test_resume_call_for_research_names_no_revise_answer() -> None:
    assert unlanded_ask._resume_call("state/sizings/s.yaml", "r1", "research").startswith("none needed")


def test_a_dead_run_with_no_recorded_sign_of_life_stays_stopped(repo, gem, live) -> None:
    now = _now()
    run = f"ask-{_stamp(now - 7200)}"
    pause_resume.stamp_retest_since(repo, now - 7200)
    marker = {k: v for k, v in _dead("abandoned", now).items() if k != "last_signal_at"}
    _run(repo, run, now=now, stage="halted", marker={**marker, "halted_at": _iso(now)})

    assert unlanded_ask.tick(repo, now) == []


@pytest.mark.parametrize("released", [False, True])
@pytest.mark.parametrize("op", ["token", "path"])
def test_a_dead_run_somebody_released_is_never_refired(repo, gem, live, monkeypatch, op, released) -> None:
    from coordinator_core.ops.dispatch_emit import release_halted_path, release_run_token, run_record_set

    monkeypatch.setattr(run_record_set, "commit_run_record", lambda *a, **k: None)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "sess-releaser")
    now = _now()
    run = f"ask-{_stamp(now - 7200)}"
    pause_resume.stamp_retest_since(repo, now - 7200)
    held = {"run_artifacts": {"withheld": {"pkg/a.py": "why", "pkg/b.py": "why"}}}
    rd = _run(repo, run, now=now, stage="halted", marker={**_dead("abandoned", now - 3600), **held})
    (rd / "kept.json").write_text('{"chunks": {}}', encoding="utf-8")
    if released and op == "token":
        assert release_run_token._handler({"run_id": run}, repo_root=repo)["abandoned_marked"] is True
    elif released:
        out = release_halted_path._handler(
            {"run_id": run, "path": "pkg/a.py", "reason": "needed", "session_id": "sess-releaser"}, repo_root=repo)
        assert out["released"] is True

    assert [a["action"] for a in unlanded_ask.tick(repo, now)] == ([] if released else ["refire"])
    if released:
        marker = json.loads((rd / "halted.json").read_text(encoding="utf-8"))
        assert marker["reason"].startswith("released-by-hand: dispatch.release_") and "session sess-releaser" in marker["reason"]
        assert "the run's owner is gone" in marker["reason"]
        assert "pkg/b.py" in marker["run_artifacts"]["withheld"] and (rd / "kept.json").exists()
        assert unlanded_ask.tick(repo, now + REMIND + 120) == []


def test_the_halts_of_an_owner_nothing_reaches_go_to_the_group_em_in_one_message(repo, gem, monkeypatch) -> None:
    """The owner is not recorded as ended; the first miss settles it for all of its runs."""
    from types import SimpleNamespace

    from coordinator_core.agent_pipe import bridge
    from coordinator_core.ops.workflow_fire import completion

    asked: list = []
    monkeypatch.setattr(completion, "recipient_ended", lambda target: False)
    monkeypatch.setattr(unlanded_ask, "_chain_owner", lambda root, sizing: None)
    monkeypatch.setattr(unlanded_ask, "_live_repo_ems", lambda root: [])
    monkeypatch.setattr(
        bridge, "route", lambda msg: asked.append(msg.to_identity) or SimpleNamespace(status="unroutable", reason=bridge.NO_BINDING)
    )
    now = _now()
    runs = [f"ask-{_stamp(now - 7200 - n)[:-6]}{n:06x}" for n in range(4)]
    for run in runs:
        _run(repo, run, now=now, stage="minted", sizing=None, session="lost")
    for step in range(3):
        unlanded_ask.tick(repo, now + step * 60)
    assert asked == ["lost"]
    assert len(gem) == 1 and all(run in gem[0] for run in runs)


@pytest.mark.parametrize("ended", [False, True])
def test_a_holding_for_reminder_waits_for_an_owner_that_comes_back(repo, gem, live, monkeypatch, ended) -> None:
    """Nobody else is ever sent that reminder; only an owner recorded as ended closes the leg."""
    from types import SimpleNamespace

    from coordinator_core.agent_pipe import bridge, unreached
    from coordinator_core.ops.workflow_fire import completion

    now, clock, got = _now(), [0.0], []
    down, gone = [True], {"sess-1"}

    def route(msg):
        got.append((msg.to_identity, msg.content))
        return SimpleNamespace(status="unroutable", reason="codex queue: down") if down[0] else SimpleNamespace(status="delivered")

    monkeypatch.setattr(unreached.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(completion, "recipient_ended", lambda target: target in gone)
    monkeypatch.setattr(unlanded_ask, "_chain_owner", lambda root, sizing: "chief")
    monkeypatch.setattr(unlanded_ask, "_live_repo_ems", lambda root: [])
    monkeypatch.setattr(bridge, "route", route)
    _spent_run(repo, now)

    def tick(after: float) -> None:
        clock[0] = after
        unlanded_ask.tick(repo, now + after)

    for step in range(4):
        tick(step * 70)
    assert len(got) == 4 and len(gem) == 1
    for step in range(3):
        tick(REMIND + 400 + step * 60)
    entry = _state_entry(repo)
    assert entry["hold"] and entry["own_at"] is None and len(got) == 4
    down[0] = False
    if ended:
        gone.add("chief")
    for step in range(3):
        tick(unreached.ASK_AGAIN_S + 300 + step * 60)
    assert [to for to, text in got[4:] if "holding for" in text] == ([] if ended else ["chief"])
    assert len(got) == (4 if ended else 5) and len(gem) == 1
    assert (_state_entry(repo)["own_at"] == -1.0) is ended
