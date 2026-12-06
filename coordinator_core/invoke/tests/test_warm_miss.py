"""settle_warm_miss: the single warm-miss policy shared by the cold CLI and rung 3."""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.complete

MSG = {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}}


def _log_text(tmp_path) -> str:
    path = tmp_path / "state" / "engine-unreachable.log"
    return path.read_text(encoding="utf-8") if path.exists() else ""


def _assert_one_plain_notice(err: str, tmp_path, op: str = "ping") -> None:
    """The four parts, once, with no old label and no raw reason."""
    from coordinator_core.engine_failure import LOG_NAME, MARKER

    assert err.count(MARKER) == 1
    assert op in err
    assert "slower" in err
    assert "still runs" in err
    assert LOG_NAME in err
    for banned in ("ENGINE UNREACHABLE", "defect", "COLD"):
        assert banned not in err


@pytest.fixture
def client(monkeypatch, tmp_path):
    import coordinator_core.warm.client as wc

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.setenv("COORDINATOR_WARM_BOOT_WAIT_SECS", "0.5")
    monkeypatch.setattr(wc, "last_cold_reason", lambda: "")
    monkeypatch.setattr("coordinator_core.invoke.warm_miss._BOOT_POLL_MIN_SECS", 0.01)
    monkeypatch.setattr("coordinator_core.ipc.is_unstamped_dispatch_allowed", lambda: False)
    return wc


def test_served_within_bound_returns_response_quietly(client, monkeypatch, capsys):
    from coordinator_core.invoke.warm_miss import settle_warm_miss

    calls = []

    def fake(msg, read_deadline_secs=None):
        calls.append(msg)
        return {"jsonrpc": "2.0", "id": 1, "result": "ok"} if len(calls) >= 2 else None

    monkeypatch.setattr(client, "try_warm_dispatch", fake)
    response = settle_warm_miss(MSG)
    assert response is not None
    assert response["result"] == "ok"
    err = capsys.readouterr().err
    assert "waiting up to" in err
    assert "engine route:" not in err


def test_permanent_reason_skips_wait_and_prints_loud_line_once(client, monkeypatch, capsys, tmp_path):
    from coordinator_core.invoke.warm_miss import settle_warm_miss

    monkeypatch.setattr(client, "last_cold_reason", lambda: "ENGINE_SKEW")
    monkeypatch.setattr(
        client, "try_warm_dispatch", lambda *a, **k: pytest.fail("must not poll")
    )
    assert settle_warm_miss(MSG) is None
    err = capsys.readouterr().err
    assert "waiting up to" not in err
    _assert_one_plain_notice(err, tmp_path)
    assert "ENGINE_SKEW" not in err
    assert "ENGINE_SKEW" in _log_text(tmp_path)


def test_unstamped_by_ruling_prints_cold_by_design_not_defect(client, monkeypatch, capsys, tmp_path):
    from coordinator_core.invoke.warm_miss import settle_warm_miss

    reason = (
        "warm engine: this clone carries no engine build stamp, so it is not a "
        "warm-server host -- by ruling, not by defect."
    )
    monkeypatch.setattr(client, "last_cold_reason", lambda: reason)
    assert settle_warm_miss(MSG) is None
    err = capsys.readouterr().err
    assert "ENGINE UNREACHABLE" not in err
    assert "defect" not in err
    assert err.count("cold by design") == 1
    assert "ruling" not in err
    assert _log_text(tmp_path) == ""


def test_expiry_prints_loud_line_once(client, monkeypatch, capsys, tmp_path):
    from coordinator_core.invoke.warm_miss import settle_warm_miss

    monkeypatch.setattr(client, "try_warm_dispatch", lambda *a, **k: None)
    assert settle_warm_miss(MSG) is None
    err = capsys.readouterr().err
    _assert_one_plain_notice(err, tmp_path)
    assert "no warm server answered within" not in err
    assert "no warm server answered within" in _log_text(tmp_path)


def test_restricted_token_denial_prints_its_cause_not_a_respawn_timeout(client, monkeypatch, capsys, tmp_path):
    from coordinator_core.invoke.warm_miss import settle_warm_miss

    monkeypatch.setattr(client, "_cold_reason", None)
    monkeypatch.setattr(client, "last_cold_reason", lambda: client._cold_reason)
    monkeypatch.setattr(client, "_process_token_is_restricted", lambda: True)
    denial = PermissionError(13, "Access is denied")
    denial.winerror = 5
    client._record_restricted_token_denial(denial)
    monkeypatch.setattr(
        client, "try_warm_dispatch", lambda *a, **k: pytest.fail("must not poll")
    )
    assert settle_warm_miss(MSG) is None
    err = capsys.readouterr().err
    _assert_one_plain_notice(err, tmp_path)
    assert "winerror 5" in _log_text(tmp_path)
    assert "of a respawn" not in err


def test_in_process_serve_prints_terse_line_not_defect_text(client, monkeypatch, capsys, tmp_path):
    from coordinator_core.invoke.warm_miss import serving_in_process, settle_warm_miss

    monkeypatch.setattr(client, "try_warm_dispatch", lambda *a, **k: None)
    with serving_in_process():
        assert settle_warm_miss(MSG) is None
    err = capsys.readouterr().err
    assert "ENGINE UNREACHABLE" not in err
    assert "defect" not in err
    assert "COLD" not in err
    assert err.count("path=in-process") == 1
    assert "slower" in err

    assert settle_warm_miss(MSG) is None
    err = capsys.readouterr().err
    _assert_one_plain_notice(err, tmp_path)
    assert "path=in-process" not in err


def test_wait_off_prints_loud_line_without_waiting(client, monkeypatch, capsys, tmp_path):
    from coordinator_core.invoke.warm_miss import settle_warm_miss

    monkeypatch.setenv("COORDINATOR_WARM_BOOT_WAIT_SECS", "0")
    assert settle_warm_miss(MSG) is None
    err = capsys.readouterr().err
    _assert_one_plain_notice(err, tmp_path)
    assert "boot wait is off" in _log_text(tmp_path)


def test_allow_unstamped_carve_out_goes_cold_quietly(client, monkeypatch, capsys):
    from coordinator_core.invoke.warm_miss import settle_warm_miss

    monkeypatch.setattr("coordinator_core.ipc.is_unstamped_dispatch_allowed", lambda: True)
    monkeypatch.setattr(
        client, "try_warm_dispatch", lambda *a, **k: pytest.fail("must not poll")
    )
    assert settle_warm_miss(MSG) is None
    assert capsys.readouterr().err == ""


def test_call_after_a_stop_respawns_and_the_wait_serves_it(client, monkeypatch, tmp_path, capsys):
    """After `warm-engine-stop` the next miss spawns a server and the wait returns its answer,
    never a cold fall-through. The spawn goes through the real `_spawn_once` gate."""
    pytest.importorskip("psutil")
    from coordinator_core.invoke.warm_miss import settle_warm_miss
    from coordinator_core.warm import pair_stop

    root = tmp_path / "engine"
    root.mkdir()
    monkeypatch.setenv("COORDINATOR_WARM_RUNTIME_BASE", str(tmp_path / "runtime"))
    monkeypatch.delenv("COORDINATOR_WARM_SERVER_AUTOSTART", raising=False)
    monkeypatch.setattr(client, "_engine_clone_root", lambda: root)
    monkeypatch.setattr(client, "_live_tree_cold", False)
    monkeypatch.setattr(client, "_spawned_this_process", False)
    assert pair_stop.stop_warm_pair(root).ok()

    spawns: list = []
    monkeypatch.setattr(
        client, "spawn_detached", lambda r, script, args=None, **kw: spawns.append((r, script)) or True
    )
    polls: list = []

    def fake(msg, read_deadline_secs=None):
        client._spawn_once()
        polls.append(msg)
        return {"jsonrpc": "2.0", "id": 1, "result": "ok"} if len(polls) >= 3 else None

    monkeypatch.setattr(client, "try_warm_dispatch", fake)
    response = settle_warm_miss(MSG)
    assert response is not None and response["result"] == "ok"
    assert spawns == [(str(root), client.SERVER_ENTRY_SCRIPT)]
    assert "engine route:" not in capsys.readouterr().err


HOOK_MSG = {"jsonrpc": "2.0", "id": 1, "method": "hooks.preuse_bash_dispatch", "params": {}}


def test_hook_method_never_waits_even_with_a_nonzero_env(client, monkeypatch, capsys, tmp_path):
    from coordinator_core.invoke.warm_miss import settle_warm_miss

    monkeypatch.setenv("COORDINATOR_WARM_BOOT_WAIT_SECS", "2")
    monkeypatch.setattr(
        client, "try_warm_dispatch", lambda *a, **k: pytest.fail("must not poll")
    )
    assert settle_warm_miss(HOOK_MSG) is None
    err = capsys.readouterr().err
    assert "waiting up to" not in err
    assert "never waits on the respawn" in _log_text(tmp_path)


def test_hook_stdin_mode_env_never_waits(client, monkeypatch):
    from coordinator_core.invoke.warm_miss import _warm_boot_wait_deadline, settle_warm_miss

    monkeypatch.delenv("COORDINATOR_WARM_BOOT_WAIT_SECS", raising=False)
    monkeypatch.setenv("COORDINATOR_DOOR_STDIN_MODE", "hook")
    assert _warm_boot_wait_deadline() == 0.0
    monkeypatch.setattr(
        client, "try_warm_dispatch", lambda *a, **k: pytest.fail("must not poll")
    )
    assert settle_warm_miss(MSG) is None


def test_op_door_still_waits_the_default(monkeypatch):
    from coordinator_core.invoke.warm_miss import WARM_BOOT_WAIT_SECS, _warm_boot_wait_deadline

    monkeypatch.delenv("COORDINATOR_WARM_BOOT_WAIT_SECS", raising=False)
    monkeypatch.delenv("COORDINATOR_DOOR_STDIN_MODE", raising=False)
    assert _warm_boot_wait_deadline("invoke.from_argv") == WARM_BOOT_WAIT_SECS
    assert _warm_boot_wait_deadline() == WARM_BOOT_WAIT_SECS


def test_main_reexports_moved_names():
    import coordinator_core.invoke.__main__ as m
    import coordinator_core.invoke.warm_miss as w

    for name in ("_wait_for_warm_boot", "_warm_boot_wait_deadline", "_warm_miss_wait_secs",
                 "WARM_BOOT_WAIT_SECS"):
        assert getattr(m, name) is getattr(w, name)


def test_unreachable_line_names_the_boot_death_record_and_skips_the_wait(client, monkeypatch, tmp_path, capsys):
    """The boot-death notice names the record, stderr capture and next respawn; stage and exit stay in the log."""
    from coordinator_core.invoke.warm_miss import settle_warm_miss
    from coordinator_core.warm import boot_death

    death = boot_death.boot_death_path(tmp_path)
    stderr_log = boot_death.boot_stderr_path(tmp_path)
    for _ in range(2):
        boot_death.record_boot_death(
            death, stage="engine-root", reason="engine root resolution failed", exit_code=2, pid=9
        )
    monkeypatch.setattr(client, "_cold_reason", None)
    client._note_boot_death(death, stderr_log, 10.0)
    assert client._cold_reason is not None
    monkeypatch.setattr(client, "last_cold_reason", lambda: client._cold_reason)
    monkeypatch.setattr(
        client, "try_warm_dispatch", lambda *a, **k: pytest.fail("must not poll")
    )
    assert settle_warm_miss(MSG) is None
    err = capsys.readouterr().err
    assert "waiting up to" not in err
    _assert_one_plain_notice(err, tmp_path)
    assert f"record {death}" in err
    assert f"stderr {stderr_log}" in err
    assert "next respawn in 10s" in err
    assert "engine root resolution failed" not in err
    assert "engine root resolution failed, exit 2" in _log_text(tmp_path)


def _raise_oserror(*_a, **_k):
    raise OSError(22, "Invalid argument")


@pytest.mark.parametrize("hook_path", [False, True])
def test_preamble_failure_notice_is_plain_off_hook_and_base_on_hook(client, monkeypatch, capsys, tmp_path, hook_path):
    """Off the hook path the raw exception stays out of stderr and in the log; the hook path keeps the base line."""
    monkeypatch.setattr(client, "_try_warm_dispatch_inner", _raise_oserror)
    assert client.try_warm_dispatch_no_spawn(MSG, hook_path=hook_path) is None
    err = capsys.readouterr().err
    if hook_path:
        assert "preamble failed, falling back to cold: OSError(22" in err
        return
    _assert_one_plain_notice(err, tmp_path)
    assert "[warm-client] " in err
    assert "OSError" not in err
    assert "Invalid argument" in _log_text(tmp_path)
