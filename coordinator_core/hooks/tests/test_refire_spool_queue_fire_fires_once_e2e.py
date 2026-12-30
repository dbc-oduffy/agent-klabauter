"""A reach-budget refire carrying `queue_fire: {start: true}` is spooled by the hook's overrun leg, minted and fired once
by `drain.run`, and a later submitter start adds no fire; `refire-pending.json` is promoted into `refire-launches.jsonl`."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.ask_spool import drain, record
from coordinator_core.hooks import submit_engine_ask as sea
from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr
from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger
from coordinator_core.ops.dispatch_emit.ask_contract import RESUME_RUN_ID_ARG, RUN_DIR_ROOT, record_dir
from coordinator_core.ops.dispatch_emit.run_token import WriteGate
from coordinator_core.ops.workflow_fire import authority, op as fire_op

RUN = "warp-2026-12-17-resume-fixture-20261217T000000-aaaaaa"
SESSION = "sess-e2e"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    monkeypatch.setattr(drain, "_gem_session", lambda: None)
    monkeypatch.setattr(drain, "_notify", lambda *a, **k: True)
    monkeypatch.setattr(drain, "_session_positively_dead", lambda root, sid: False)
    monkeypatch.setattr(
        authority, "require_queue_authority",
        lambda cwd, session: SimpleNamespace(session_id=SESSION, role="em", grant_verified=False),
    )
    (tmp_path / ".git").mkdir(exist_ok=True)
    (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")


def _payload(queue_fire: dict) -> dict:
    return {
        "session_id": SESSION, "tool_use_id": "toolu_e2e", "cwd": "x", "tool_name": "Workflow",
        "tool_input": {"name": "coordinator:engine-ask", "args": {RESUME_RUN_ID_ARG: RUN}},
        "queue_fire": queue_fire,
    }


def _overran_call(root: Path, payload: dict) -> dict:
    return {
        "t0": time.monotonic(), "wall0": time.time(), "roots": [root], "minted": [], "gate": WriteGate(),
        "gates": [], "legs": [], "session": SESSION, "resume": RUN, "payload": payload,
    }


class _ResumeEngine:
    """Stands in for the submit hook the drain mints through: consumes the halt and parks the resume launcher."""

    def __init__(self, root: Path, *, submitter_fire_id: str | None = None):
        self.root, self.calls, self.submitter_fire_id = root, 0, submitter_fire_id

    def __call__(self, payload):
        self.calls += 1
        script = self.root / RUN_DIR_ROOT / f"resume-{RUN}-abc123.workflow.mjs"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_bytes(b"// resume launcher")
        rd = record_dir(self.root, RUN)
        rd.mkdir(parents=True, exist_ok=True)
        (rd / "halted.json").write_text(json.dumps({"status": "resumed", "halted": "ledger-check"}), encoding="utf-8")
        if self.submitter_fire_id:
            (rd / "run-stage.json").write_text(
                json.dumps({"stage": "staged", "fire_id": self.submitter_fire_id}), encoding="utf-8"
            )
        hrr.stage_refire_record(rd, script, "launcher", None, time.time())
        note = f"Resumed run {RUN}."
        return {
            "hookSpecificOutput": {
                "permissionDecision": "allow", "updatedInput": {"scriptPath": str(script)},
                "permissionDecisionReason": note, "additionalContext": note, "successorRunId": RUN,
            }
        }


def _recorder(monkeypatch):
    """Every fire the drain makes: a spec-carrying entry fires through `op._fire_authorized`, a bare one through `do_fire`."""
    calls: list = []

    def authorized(params, root, principal):
        calls.append((params["run_id"], Path(params["script_path"]).name))
        return {"fire_id": f"fire-{len(calls)}", "state": "running"}

    def do_fire(root, run_id, *, script=None, expected=None):
        calls.append((run_id, Path(script).name if script else None))
        return {"fire_id": f"fire-{len(calls)}", "state": "running"}

    monkeypatch.setattr(fire_op, "_fire_authorized", authorized)
    return calls, do_fire


def _log(rd: Path) -> list:
    path = rd / hrr.REFIRE_LOG_FILE
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def _seed_halted_run(root: Path) -> None:
    """The halted run the refire resumes: its run dir, authenticated EM route and halt marker, present before the
    spool entry is drained."""
    (root / RUN_DIR_ROOT / RUN).mkdir(parents=True, exist_ok=True)
    ledger.start(
        root, RUN, session_id=SESSION,
        verified_em_route={"version": 1, "session_id": SESSION, "provider": "claude"},
    )
    rd = record_dir(root, RUN)
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "halted.json").write_text(json.dumps({"status": "halted", "halted": "ledger-check"}), encoding="utf-8")


def _spool_the_overrun(root: Path) -> str:
    _seed_halted_run(root)
    answer = sea._answer_overran(_overran_call(root, _payload({"start": True})))
    assert "SPOOLED" in json.dumps(answer), answer
    (sid,) = record.list_pending(str(root))
    header, body = record.read_entry(record.entry_path(str(root), sid))
    assert header["fire"]["start"] is True and header["fire"]["token"] and b"queue_fire" not in body
    return sid


def test_an_overrun_refire_is_spooled_minted_and_fired_once_and_a_submitter_start_adds_none(tmp_path, monkeypatch):
    sid = _spool_the_overrun(tmp_path)
    engine = _ResumeEngine(tmp_path)
    calls, fire = _recorder(monkeypatch)
    counts = drain.run(str(tmp_path), evaluate=engine, fire=fire)
    assert counts["minted"] == 1 and engine.calls == 1, counts
    script_name = f"resume-{RUN}-abc123.workflow.mjs"
    assert calls == [(RUN, script_name)]

    minted, _ = record.read_entry(record.entry_path(str(tmp_path), sid, record.MINTED_SUFFIX))
    assert minted["run_id"] == RUN and minted["fired"] == "fire-1"
    rd = record_dir(tmp_path, RUN)
    assert not (rd / hrr.REFIRE_PENDING_FILE).exists()
    assert [x["fire_id"] for x in _log(rd)] == ["fire-1"]

    # The submitter starts the child after the drain's fire: the host records the fire on the run stage.
    (rd / "run-stage.json").write_text(json.dumps({"stage": "staged", "fire_id": "fire-1"}), encoding="utf-8")
    drain.run(str(tmp_path), evaluate=engine, fire=fire)
    assert calls == [(RUN, script_name)] and engine.calls == 1
    assert [x["fire_id"] for x in _log(rd)] == ["fire-1"]


def test_a_submitter_that_started_the_child_first_leaves_the_drain_nothing_to_fire(tmp_path, monkeypatch):
    sid = _spool_the_overrun(tmp_path)
    engine = _ResumeEngine(tmp_path, submitter_fire_id="fire-sub")
    calls, fire = _recorder(monkeypatch)
    drain.run(str(tmp_path), evaluate=engine, fire=fire)
    assert calls == []
    minted, _ = record.read_entry(record.entry_path(str(tmp_path), sid, record.MINTED_SUFFIX))
    assert minted["fired"] == "fire-sub"
    rd = record_dir(tmp_path, RUN)
    assert not (rd / hrr.REFIRE_PENDING_FILE).exists()
    assert [x["fire_id"] for x in _log(rd)] == ["fire-sub"]


def test_a_refire_without_queue_fire_start_is_not_fired_by_the_drain(tmp_path, monkeypatch):
    _seed_halted_run(tmp_path)
    answer = sea._answer_overran(_overran_call(tmp_path, _payload({"start": False})))
    assert "SPOOLED" in json.dumps(answer)
    engine = _ResumeEngine(tmp_path)
    calls, fire = _recorder(monkeypatch)
    drain.run(str(tmp_path), evaluate=engine, fire=fire)
    assert calls == []
