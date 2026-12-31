"""A halted research run with no sizing is re-emitted and launched exactly once from its spool entry.

Every run here is made up; `research_resume.recompute` and `research_resume.emit` stand in for the engine's emit."""
from __future__ import annotations

import json
import os
import time

import pytest

from coordinator_core.ask_spool import drain, record
from coordinator_core.benchmarks import unclearable_recovery_replay as replay
from coordinator_core.ops.dispatch_emit import (
    auto_resume_gate, halted_run, pending_oracle, pipeline_run, research_resume, returned_halt,
)
from coordinator_core.testing import suite_admission

ORIGIN = "pipeline-research-topic-20260101T000000-aaaaaa"
RERUN = "pipeline-scouts-20260102T000000-bbbbbb"
LATER = "pipeline-scouts-20260103T000000-cccccc"


def _emit_files(root, run_id: str, at: float) -> str:
    base = root / "scratch" / "warp"
    base.mkdir(parents=True, exist_ok=True)
    script = base / f"{run_id}.workflow.mjs"
    script.write_bytes(b"// research\n")
    receipt = base / f"{run_id}.workflow.mjs.emitted.json"
    receipt.write_text(json.dumps({"brief": f"scratch/warp/{ORIGIN}/ask.md", "session_id": research_resume.EMITTER}), encoding="utf-8")
    os.utime(receipt, (at, at))
    return f"scratch/warp/{run_id}.workflow.mjs"


class World:
    def __init__(self, root, monkeypatch) -> None:
        self.root = root
        self.free_mb = 1_000_000.0
        self.emits = 0
        self.fire = replay.Fire()
        self.clock = time.time() + 60.0
        self.refusal = ""
        self.scratch = root / "scratch" / "warp" / ORIGIN
        _emit_files(root, ORIGIN, time.time() - 500.0)
        self.scratch.mkdir(parents=True)
        (self.scratch / "ask.md").write_text("What is X?", encoding="utf-8")
        halt = {"halted": "scouts", "results": [], "decision_required": "no sources"}
        assert returned_halt.write_research_stage_halt(root, ORIGIN, halt) is not None
        monkeypatch.setattr(suite_admission, "_live_free_ram_mb", lambda: self.free_mb)
        monkeypatch.setattr(research_resume, "recompute", self._recompute)
        monkeypatch.setattr(research_resume, "emit", self._emit)

    def _recompute(self, root, run_id: str) -> dict:
        if self.refusal:
            raise research_resume.RerunRefused(self.refusal)
        return {"research": True, "scratch_dir": self.scratch.as_posix()}

    def _emit(self, root, params: dict) -> dict:
        self.emits += 1
        path = _emit_files(root, RERUN, time.time())
        return {"run_id": RERUN, "script_path": path, "sha256": "unused"}

    def event(self) -> dict:
        return {"repo": str(self.root), "research_origin": ORIGIN,
                "clearing_witness": {"kind": "run_ended", "ref": ORIGIN}}

    def spool(self) -> bool:
        return pending_oracle.spool_research_rerun(
            self.root, ORIGIN, ORIGIN, reason="halted", recovery_event=self.event()
        )

    def drain(self, times: int = 1) -> None:
        for _ in range(times):
            drain.run(str(self.root), fire=self.fire, now=self.clock)
            self.clock += 7200.0

    def marker(self) -> dict:
        return halted_run.read_strict(pipeline_run.state_run_dir(self.root, ORIGIN))

    def entries(self, suffix: str) -> list:
        base = record.spool_dir(str(self.root))
        return [record.read_entry(os.path.join(base, n)) for n in os.listdir(base) if n.endswith(suffix)]

    def hold(self, run_id: str):
        path = pipeline_run.state_run_dir(self.root, run_id) / "held.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"holder_session": replay.OWNER_SESSION}), encoding="utf-8")
        return path


@pytest.fixture
def world(tmp_path, monkeypatch):
    home = tmp_path / "settings-home"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    since = home.joinpath(*auto_resume_gate.SINCE_PARTS)
    since.parent.mkdir(parents=True)
    since.write_text(json.dumps({"since": "2026-01-01T00:00:00Z"}), encoding="utf-8")
    return World(replay.make_root(tmp_path / "repo", monkeypatch), monkeypatch)


def _assert_launched_once(world) -> None:
    assert world.emits == 1 and world.fire.calls == 1
    marker = world.marker()
    assert marker["status"] == halted_run.STATUS_SUPERSEDED
    assert marker[halted_run.SUPERSEDED_EVIDENCE_FIELD]["successor"] == RERUN


def test_one_entry_gives_one_emit_and_one_launch(world):
    assert world.spool() is True
    assert world.spool() is False
    ((header, payload),) = world.entries(record.PENDING_SUFFIX)
    assert "sizing" not in json.loads(payload)["tool_input"]["args"]
    assert header["typed_blockers"][0]["ref"].endswith(f"{ORIGIN}/halted.json")
    world.drain(4)
    _assert_launched_once(world)
    assert (world.scratch.with_name(f"{ORIGIN}.kept-{ORIGIN}") / "ask.md").is_file()


def test_a_stop_between_emit_and_stamp_adopts_the_emitted_run(world, monkeypatch):
    world.spool()
    with monkeypatch.context() as mp:
        def stop(*args, **kwargs):
            raise RuntimeError("stopped")

        mp.setattr(drain, "_stamp_recovery_mint", stop)
        world.drain()
    assert world.emits == 1 and world.fire.calls == 0
    world.drain(3)
    _assert_launched_once(world)


def test_a_stop_between_emit_and_launch_reuses_the_run(world, monkeypatch):
    world.spool()
    with monkeypatch.context() as mp:
        mp.setattr(drain, "_fire_minted", lambda *args, **kwargs: None)
        world.drain()
    assert world.emits == 1 and world.fire.calls == 0 and world.marker()["status"] == halted_run.STATUS_HALTED
    world.drain(3)
    _assert_launched_once(world)


def test_a_stop_between_receipt_and_fired_settles_on_the_next_pass(world, monkeypatch):
    world.spool()
    with monkeypatch.context() as mp:
        def stop(*args):
            raise RuntimeError("stopped")

        mp.setattr(research_resume, "settle", stop)
        world.drain()
    assert world.fire.calls == 1 and world.marker()["status"] == halted_run.STATUS_HALTED
    world.drain(3)
    _assert_launched_once(world)


# The root conftest grants every admission unless the test carries this mark.
@pytest.mark.auto_resume_live
def test_short_memory_starts_later(world):
    world.free_mb = 10.0
    world.spool()
    world.drain(3)
    assert world.fire.calls == 0 and world.marker()["status"] == halted_run.STATUS_HALTED
    ((header, _),) = world.entries(record.MINTED_SUFFIX)
    assert header["recovery_wait"]["cause"].startswith("memory")
    world.free_mb = 1_000_000.0
    world.drain(3)
    _assert_launched_once(world)


@pytest.mark.parametrize("held_run", [ORIGIN, RERUN], ids=["halted_run", "successor"])
def test_a_hold_set_after_the_mint_stops_the_launch(world, monkeypatch, held_run):
    world.spool()
    with monkeypatch.context() as mp:
        mp.setattr(drain, "_fire_minted", lambda *args, **kwargs: None)
        world.drain()
    path = world.hold(held_run)
    world.drain(3)
    assert world.fire.calls == 0
    path.unlink()
    world.drain(3)
    _assert_launched_once(world)


def test_a_held_run_is_not_spooled(world):
    world.hold(ORIGIN)
    assert world.spool() is False


def test_a_refusal_at_mint_withdraws_without_a_notice(world):
    world.spool()
    world.refusal = "research.rerun_emit: no recorded input"
    world.drain(3)
    ((header, _),) = world.entries(record.WITHDRAWN_SUFFIX)
    assert header["withdraw_reason"] == world.refusal
    assert world.emits == 0 and world.fire.calls == 0 and world.marker()["status"] == halted_run.STATUS_HALTED
    assert not list((world.root / record.spool_dir(str(world.root)) / drain.NOTICES_DIR).glob("*.jsonl"))


def test_a_failed_evidence_copy_emits_nothing(world):
    world.spool()
    world.scratch = world.scratch / "ask.md"  # a file cannot be copied as a folder
    world.drain(drain.RERUN_TRIES - 1)
    assert not world.entries(record.WITHDRAWN_SUFFIX)
    world.drain()
    ((header, _),) = world.entries(record.WITHDRAWN_SUFFIX)
    assert "could not be copied" in header["withdraw_reason"]
    assert world.emits == 0 and world.fire.calls == 0


def test_an_emit_that_fails_once_is_tried_again(world, monkeypatch):
    emit = research_resume.emit

    def locked(root, params):
        monkeypatch.setattr(research_resume, "emit", emit)
        raise research_resume.RerunRefused("dispatch.emit failed: PermissionError", transient=True)

    monkeypatch.setattr(research_resume, "emit", locked)
    world.spool()
    world.drain()
    assert world.emits == 0 and not world.entries(record.WITHDRAWN_SUFFIX)
    world.drain(2)
    _assert_launched_once(world)


def test_the_rerun_carries_the_revision(world):
    pipeline_run.append_revision(world.root, ORIGIN, "narrow to cell A", "pm", "note")
    world.spool()
    world.drain(3)
    (entry,) = pipeline_run.revision_entries(world.root, RERUN)
    assert "narrow to cell A" in entry["note"]


def test_a_later_live_rerun_stops_the_resume(world):
    assert world.spool() is True
    _emit_files(world.root, LATER, time.time())
    intake = pipeline_run.state_run_dir(world.root, LATER) / "fire-intake.json"
    intake.parent.mkdir(parents=True, exist_ok=True)
    intake.write_text("{}", encoding="utf-8")
    world.drain(3)
    assert world.emits == 0 and world.fire.calls == 0
    ((header, _),) = world.entries(record.WITHDRAWN_SUFFIX)
    assert LATER in header["withdraw_reason"]
    assert world.spool() is False


def test_an_entry_with_neither_sizing_nor_research_rerun_is_refused(world):
    payload = json.dumps({
        "tool_name": "Workflow", "session_id": "pending-oracle", "tool_use_id": "k",
        "tool_input": {"name": "coordinator:engine-ask", "args": {"resume_run_id": ORIGIN, "repo": str(world.root)}},
    }).encode("utf-8")
    record.spool_ask(
        str(world.root), payload, session_id="pending-oracle", tool_use_id="k", reason="r",
        header_extra={"recovery_event": world.event(), "queued": True},
    )
    world.drain()
    ((header, _),) = world.entries(record.WITHDRAWN_SUFFIX)
    assert "malformed recovery entry" in header["withdraw_reason"]
    assert world.emits == 0 and world.fire.calls == 0
