"""A box whose asks the native engine drains: nothing here claims, starts or sweeps a spool entry. Taking an ask in still keeps it."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time

import pytest

from coordinator_core.ask_spool import drain, minted_bound, record
from coordinator_core.ask_spool.tests.test_drain import Engine, _spool, _spool_ask

SWITCH = "MACHINE_LOCAL_ENGINE_NATIVE_ASKS"


@pytest.fixture(autouse=True)
def registry(tmp_path, monkeypatch):
    folder = tmp_path / "registry"
    folder.mkdir()
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(folder))
    monkeypatch.delenv(SWITCH, raising=False)
    return folder


def _files(root):
    folder = record.spool_dir(str(root))
    return {name: open(os.path.join(folder, name), "rb").read() for name in os.listdir(folder) if os.path.isfile(os.path.join(folder, name))}


def boom(*args, **kwargs):
    raise AssertionError("must not be reached while the native engine drains")


def test_the_setting_is_read_from_the_registry(registry):
    assert record.native_owner() is False
    (registry / "registry.local.toml").write_text("[engine]\nnative_asks = true\n", encoding="utf-8")
    assert record.native_owner() is True
    (registry / "registry.local.toml").write_text("[engine]\nnative_asks = false \n", encoding="utf-8")
    assert record.native_owner() is False


def test_settings_that_cannot_be_read_leave_an_entry_waiting(tmp_path, registry):
    _spool(tmp_path)
    (registry / "registry.local.toml").write_text("[engine\n", encoding="utf-8")
    before = _files(tmp_path)
    drain.run(str(tmp_path), evaluate=boom, fire=boom)
    assert _files(tmp_path) == before


def test_an_entry_is_kept_and_left_alone(tmp_path, monkeypatch):
    monkeypatch.setenv(SWITCH, "true")
    sid = _spool(tmp_path)
    before = _files(tmp_path)
    assert set(drain.run(str(tmp_path), evaluate=boom, fire=boom).values()) == {0}
    assert record.claim(str(tmp_path), sid) is None
    assert drain.held_tick([tmp_path], boom) is False
    assert _files(tmp_path) == before
    monkeypatch.delenv(SWITCH)
    engine = Engine(tmp_path)
    assert drain.run(str(tmp_path), evaluate=engine, fire=lambda *_: {"fire_id": "f"})["minted"] == 1


def test_a_pass_under_way_stops_at_the_next_entry(tmp_path, monkeypatch):
    for n in range(3):
        _spool(tmp_path, tuid=f"tu{n}", sid=f"sess{n}")
    engine = Engine(tmp_path)

    def takes_over(payload):
        monkeypatch.setenv(SWITCH, "true")
        return engine(payload)

    drain.run(str(tmp_path), evaluate=takes_over, fire=boom)
    assert engine.calls == 1
    assert len(record.list_pending(str(tmp_path))) == 2


def test_no_owed_start_and_no_halt(tmp_path, monkeypatch):
    sid = _spool(tmp_path)
    drain.run(str(tmp_path), evaluate=Engine(tmp_path), fire=lambda *_: (_ for _ in ()).throw(RuntimeError("no launcher")))
    drain._owe_fire(str(tmp_path), sid, 0.0)
    monkeypatch.setenv(SWITCH, "true")
    before = _files(tmp_path)
    drain._fire_minted(str(tmp_path), boom, time.time() + 1)
    for name in ("_sweep_minted_without_dispatch", "_sweep_stalled_launcher_children"):
        monkeypatch.setattr(drain, name, boom)
    minted_bound._run_sweeps(str(tmp_path), time.time() + 10_000)
    assert _files(tmp_path) == before


def test_the_native_engine_has_one_entry_served(tmp_path, monkeypatch):
    first, second = _spool(tmp_path, tuid="tu1", sid="sess1"), _spool(tmp_path, tuid="tu2", sid="sess2")
    monkeypatch.setenv(SWITCH, "true")
    engine = Engine(tmp_path)
    assert drain.serve(str(tmp_path), first, evaluate=engine, fire=boom)["minted"] == 1
    assert engine.calls == 1 and record.list_pending(str(tmp_path)) == [second]
    assert record.native_owner() is True


def test_an_entry_the_native_engine_did_not_judge_is_judged_here(tmp_path, monkeypatch):
    sid = _spool(tmp_path)
    path = record.entry_path(str(tmp_path), sid)
    header, payload = record.read_entry(path)
    waits = {**header, "queued": True, "typed_blockers": [{"kind": "file_state", "ref": "not/there"}]}
    drain._rewrite(path, waits, payload)
    monkeypatch.setenv(SWITCH, "true")
    drain.serve(str(tmp_path), sid, evaluate=boom, fire=boom)
    assert record.list_pending(str(tmp_path)) == [sid]
    assert drain.serve(str(tmp_path), sid, cleared=True, evaluate=Engine(tmp_path), fire=boom)["minted"] == 1


def test_without_an_entry_only_the_sweeps_run(tmp_path, monkeypatch):
    sid = _spool(tmp_path)
    monkeypatch.setenv(SWITCH, "true")
    swept = []
    monkeypatch.setattr(drain, "_sweep_minted_without_dispatch", lambda *a, **k: swept.append(a))
    drain.serve(str(tmp_path), evaluate=boom, fire=boom)
    assert swept and record.list_pending(str(tmp_path)) == [sid]


def test_the_op_refuses_while_python_drains(tmp_path, monkeypatch):
    from coordinator_core.ipc import CallerFacingValidationError
    from coordinator_core.ops import ask_spool_serve

    sid = _spool(tmp_path)
    with pytest.raises(CallerFacingValidationError):
        ask_spool_serve._handler({"spool_id": sid}, tmp_path)
    monkeypatch.setenv(SWITCH, "true")
    monkeypatch.setattr(drain, "serve", lambda *a, **k: {})
    assert ask_spool_serve._handler({"spool_id": sid}, tmp_path)["state"] == "pending"


def test_the_same_work_served_twice_is_minted_once(tmp_path, monkeypatch):
    first, second = _spool_ask(tmp_path, "tu1", "Fix it", sid="sess1"), _spool_ask(tmp_path, "tu2", "fix  it", sid="sess2")
    monkeypatch.setenv(SWITCH, "true")
    engine = Engine(tmp_path)
    assert drain.serve(str(tmp_path), first, evaluate=engine, fire=lambda *_: {"fire_id": "f"})["minted"] == 1
    assert drain.serve(str(tmp_path), second, evaluate=engine, fire=lambda *_: {"fire_id": "f"})["coalesced"] == 1
    assert engine.calls == 1


def _died(root, run_id, pid):
    from coordinator_core.ops.dispatch_emit import minted_run

    path = minted_run._emit_record_path(root, run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"pid": pid, "run_id": run_id, "token": "t", "birth": 1.0, "kind": "first-submit"}))


@pytest.fixture
def dead_pid():
    gone = subprocess.Popen([sys.executable, "-c", ""])
    gone.wait()
    return gone.pid


def test_a_mint_that_died_with_nothing_saved_is_given_up(tmp_path, monkeypatch, dead_pid):
    from coordinator_core.ops.dispatch_emit import minted_run

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    given_up = []
    monkeypatch.setattr(minted_run, "abandon_dead_emit", lambda root, run_id: given_up.append(run_id) or True)
    run_id = "ask-20260101T000000-aaaaaa"
    assert not drain._gave_up_dead_mint(tmp_path, None)
    assert not drain._gave_up_dead_mint(tmp_path, run_id), "nothing says that it died"
    _died(tmp_path, run_id, dead_pid)
    assert drain._gave_up_dead_mint(tmp_path, run_id) and given_up == [run_id]
    warp = tmp_path / "scratch" / "warp"
    warp.mkdir(parents=True)
    script = warp / f"{run_id}.workflow.mjs"
    script.write_text("x")
    assert not drain._gave_up_dead_mint(tmp_path, run_id), "its script can be started"
    script.unlink()
    monkeypatch.setattr(minted_run, "_holder_live", lambda held: held is not None)
    assert not drain._gave_up_dead_mint(tmp_path, run_id), "somebody is at it"


def test_a_mint_that_died_before_its_emit_record_is_known_by_its_launcher(tmp_path, monkeypatch, dead_pid):
    from coordinator_core.ops.dispatch_emit import run_token

    run_id = "ask-20260101T000000-aaaaaa"
    for pid, age, died in ((dead_pid, 60, True), (dead_pid, 1, False), (os.getpid(), 60, False), (None, 60, False)):
        token = {"run_id": run_id, "launcher_pid": pid, "minted_at": time.time() - age}
        monkeypatch.setattr(run_token, "live_records", lambda root, token=token: [token])
        assert drain._emitter_died(tmp_path, run_id) is died, (pid, age)


def test_a_mint_that_died_with_its_params_saved_is_emitted_from_them(tmp_path, monkeypatch, dead_pid):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    run_id = "ask-20260101T000000-aaaaaa"
    warp = tmp_path / "scratch" / "warp"
    warp.mkdir(parents=True)
    (warp / "defer-params-0a.json").write_text(json.dumps({"preminted_run_id": run_id, "ask": "Fix it", "emit_kind": "first-submit"}))
    asked = []

    def reemit(root, params):
        assert "emit_kind" not in params, "dispatch.emit refuses it"
        asked.append(params["ask"])
        script = warp / f"{run_id}.workflow.mjs"
        script.write_text("x")
        return {"path": str(script)}

    assert not drain._emitted_after_all(tmp_path, run_id, reemit, [5], time.time()) and not asked
    _died(tmp_path, run_id, dead_pid)
    assert not drain._gave_up_dead_mint(tmp_path, run_id)
    assert drain._emitted_after_all(tmp_path, run_id, reemit, [5], time.time()) and asked == ["Fix it"]
    assert not drain._emitted_after_all(tmp_path, run_id, reemit, [5], time.time()) and len(asked) == 1


def test_a_run_emitted_for_its_dead_emitter_is_launched_too(tmp_path, monkeypatch, dead_pid):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv(SWITCH, "true")
    run_id = "ask-20260101T000000-aaaaaa"
    sid = _spool_ask(tmp_path, "tu1", "Fix it", sid="sess1")
    warp = tmp_path / "scratch" / "warp"
    warp.mkdir(parents=True)
    (warp / "defer-params-0a.json").write_text(json.dumps({"preminted_run_id": run_id, "ask": "Fix it"}))
    _died(tmp_path, run_id, dead_pid)
    monkeypatch.setattr(drain, "_find_run", lambda *a, **k: (run_id, True))

    def reemit(root, params):
        (warp / run_id).mkdir()
        script = warp / f"{run_id}.workflow.mjs"
        script.write_text("x")
        return {"path": str(script)}

    drain.serve(str(tmp_path), sid, cleared=True, evaluate=boom, reemit=reemit, fire=lambda *_: {"fire_id": "f"})
    header, _ = record.read_entry(record.entry_path(str(tmp_path), sid, record.MINTED_SUFFIX))
    assert header["run_id"] == run_id and header["minted_here"] is True
