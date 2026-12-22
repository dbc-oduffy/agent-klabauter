"""A Codex-backend fire of a minted ask either returns a live launcher or halts the run in the same call."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.ask_spool import drain
from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.workflow_fire import headless, native_route, op

RUN_ID = "ask-20261203T215316-aaaaaa"
OWNER = "11111111-1111-4111-8111-111111111111"


def _script(tmp_path: Path) -> Path:
    script = tmp_path / "scratch" / "warp" / f"{RUN_ID}.workflow.mjs"
    script.parent.mkdir(parents=True)
    script.write_text("// minted ask\n", encoding="utf-8")
    return script


def _fire(tmp_path: Path, **extra) -> dict:
    from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger

    ledger.bind_verified_route(tmp_path, extra.get("run_id", RUN_ID), {"version": 1, "session_id": OWNER, "provider": "codex"})
    params = {"script_path": str(_script(tmp_path)), "executor": "headless", "backend": "codex", "run_id": RUN_ID, **extra}
    return op._fire_authorized(params, tmp_path, SimpleNamespace(role="em", session_id="sess-1"))


def _marker(tmp_path: Path) -> dict:
    return json.loads((record_dir(tmp_path, RUN_ID) / halted_run.HALTED_FILE).read_text(encoding="utf-8"))


def _start_returning(monkeypatch: pytest.MonkeyPatch, record: dict) -> None:
    monkeypatch.setattr(headless, "start", lambda *a, **kw: dict(record))


def test_live_launcher_is_not_halted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _start_returning(monkeypatch, {"fire_id": "f1", "pid": 4242, "state": "running"})
    reply = _fire(tmp_path)
    assert reply["state"] == "running" and "halt_cause" not in reply
    assert not (record_dir(tmp_path, RUN_ID) / halted_run.HALTED_FILE).exists()


def test_already_fired_dead_worker_record_halts_in_the_same_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _start_returning(
        monkeypatch,
        {"fire_id": "f1", "state": "exited", "execution_started": None, "already_fired": True, "script_path": "x"},
    )
    reply = _fire(tmp_path)
    marker = _marker(tmp_path)
    assert marker["status"] == "halted" and marker["halted"] == drain.FIRE_SEAM_NO_LAUNCHER
    assert "already_fired" in marker["reason"] and "f1" in marker["reason"]
    assert reply["halted"] is True and reply["halt_cause"] == marker["reason"] and reply["started"] is False


def test_exited_before_execution_halts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _start_returning(monkeypatch, {"fire_id": "f2", "state": "exited", "execution_started": False, "exit_code": 2})
    reply = _fire(tmp_path)
    assert _marker(tmp_path)["halted"] == drain.FIRE_SEAM_NO_LAUNCHER and reply["halted"] is True


def test_preflight_refusal_halts_and_still_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*a, **kw):
        raise ValueError("unknown backend 'nope'")

    monkeypatch.setattr(headless, "start", refuse)
    with pytest.raises(ValueError):
        _fire(tmp_path)
    marker = _marker(tmp_path)
    assert marker["halted"] == drain.FIRE_SEAM_NO_LAUNCHER and "unknown backend 'nope'" in marker["reason"]


def test_a_non_ask_run_is_not_halted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _start_returning(monkeypatch, {"fire_id": "f3", "state": "exited", "execution_started": None})
    reply = _fire(tmp_path, run_id="warp-2026-12-03-x")
    assert "halted" not in reply
    assert not (record_dir(tmp_path, "warp-2026-12-03-x") / halted_run.HALTED_FILE).exists()


def test_the_halt_kind_is_not_refired_by_the_never_launched_sweep(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _start_returning(monkeypatch, {"fire_id": "f4", "state": "exited", "execution_started": None})
    _fire(tmp_path)
    stage = {"stage": "halted"}
    assert drain._never_launched_candidate(tmp_path, RUN_ID, stage) is False
    drain._halt_minted_without_dispatch(tmp_path, RUN_ID, None, 0, cause="generic")
    assert drain._never_launched_candidate(tmp_path, RUN_ID, stage) is True


def test_a_codex_spec_never_routes_native() -> None:
    route, _ = drain._spec_route({"backend": "codex", "notify_to": "sess-claude", "principal": {"session_id": "s"}})
    assert route.kind != native_route.NATIVE


def _stage(tmp_path: Path, stage: str) -> None:
    rd = record_dir(tmp_path, RUN_ID)
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "run-stage.json").write_text(json.dumps({"stage": stage}), encoding="utf-8")


def test_a_run_past_minted_is_not_halted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import ask_contract

    _stage(tmp_path, "staged")
    assert ask_contract.read_run_stage(tmp_path, RUN_ID)["stage"] == "staged"
    _start_returning(monkeypatch, {"fire_id": "f5", "state": "exited", "execution_started": None, "exit_code": 1})
    reply = _fire(tmp_path)
    assert reply["halted"] is False
    assert not (record_dir(tmp_path, RUN_ID) / halted_run.HALTED_FILE).exists()


def test_a_run_still_minted_is_halted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stage(tmp_path, "minted")
    _start_returning(monkeypatch, {"fire_id": "f6", "state": "exited", "execution_started": None, "exit_code": 1})
    assert _fire(tmp_path)["halted"] is True


def test_an_exit_zero_record_is_not_halted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _start_returning(monkeypatch, {"fire_id": "f7", "state": "exited", "execution_started": None, "exit_code": 0})
    assert "halted" not in _fire(tmp_path)


def test_a_pending_record_is_not_halted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _start_returning(monkeypatch, {"fire_id": "f8", "state": "pending"})
    assert "halted" not in _fire(tmp_path)


def test_the_halt_cause_does_not_promise_a_refire_clears_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _start_returning(monkeypatch, {"fire_id": "f9", "state": "exited", "execution_started": False, "exit_code": 2})
    assert "repeat workflow.fire with refire" not in _fire(tmp_path)["halt_cause"]
