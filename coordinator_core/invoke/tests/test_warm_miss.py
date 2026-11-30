"""settle_warm_miss: the single warm-miss policy shared by the cold CLI and rung 3."""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.complete

MSG = {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}}


@pytest.fixture
def client(monkeypatch):
    import coordinator_core.warm.client as wc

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
    assert "ENGINE UNREACHABLE" not in err


def test_permanent_reason_skips_wait_and_prints_loud_line_once(client, monkeypatch, capsys):
    from coordinator_core.invoke.warm_miss import settle_warm_miss

    monkeypatch.setattr(client, "last_cold_reason", lambda: "ENGINE_SKEW")
    monkeypatch.setattr(
        client, "try_warm_dispatch", lambda *a, **k: pytest.fail("must not poll")
    )
    assert settle_warm_miss(MSG) is None
    err = capsys.readouterr().err
    assert "waiting up to" not in err
    assert err.count("ENGINE UNREACHABLE") == 1
    assert "COLD: ENGINE_SKEW" in err


def test_unstamped_by_ruling_prints_cold_by_design_not_defect(client, monkeypatch, capsys):
    from coordinator_core.invoke.warm_miss import settle_warm_miss

    reason = (
        "warm engine: this clone carries no engine build stamp, so it is not a "
        "warm-server host -- by ruling, not by defect."
    )
    monkeypatch.setattr(client, "last_cold_reason", lambda: reason)
    assert settle_warm_miss(MSG) is None
    err = capsys.readouterr().err
    assert "ENGINE UNREACHABLE" not in err
    assert "This is a defect" not in err
    assert err.count("runs cold by design") == 1


def test_expiry_prints_loud_line_once(client, monkeypatch, capsys):
    from coordinator_core.invoke.warm_miss import settle_warm_miss

    monkeypatch.setattr(client, "try_warm_dispatch", lambda *a, **k: None)
    assert settle_warm_miss(MSG) is None
    err = capsys.readouterr().err
    assert err.count("ENGINE UNREACHABLE") == 1
    assert "running ping COLD: no warm server answered within" in err


def test_restricted_token_denial_prints_its_cause_not_a_respawn_timeout(client, monkeypatch, capsys):
    from coordinator_core.invoke.warm_miss import settle_warm_miss

    monkeypatch.setattr(client, "_cold_reason", None)
    monkeypatch.setattr(client, "last_cold_reason", lambda: client._cold_reason)
    monkeypatch.setattr(client, "_process_token_is_restricted", lambda: True)
    client._record_restricted_token_denial(PermissionError(13, "Access is denied", None, 5))
    monkeypatch.setattr(
        client, "try_warm_dispatch", lambda *a, **k: pytest.fail("must not poll")
    )
    assert settle_warm_miss(MSG) is None
    err = capsys.readouterr().err
    assert err.count("ENGINE UNREACHABLE") == 1
    assert "restricted (sandboxed) token" in err
    assert "winerror 5" in err
    assert "of a respawn" not in err


def test_in_process_serve_prints_terse_line_not_defect_text(client, monkeypatch, capsys):
    from coordinator_core.invoke.warm_miss import serving_in_process, settle_warm_miss

    monkeypatch.setattr(client, "try_warm_dispatch", lambda *a, **k: None)
    with serving_in_process():
        assert settle_warm_miss(MSG) is None
    err = capsys.readouterr().err
    assert "ENGINE UNREACHABLE" not in err
    assert "defect" not in err
    assert "COLD" not in err
    assert err.count("path=in-process") == 1

    assert settle_warm_miss(MSG) is None
    assert "ENGINE UNREACHABLE" in capsys.readouterr().err


def test_wait_off_prints_loud_line_without_waiting(client, monkeypatch, capsys):
    from coordinator_core.invoke.warm_miss import settle_warm_miss

    monkeypatch.setenv("COORDINATOR_WARM_BOOT_WAIT_SECS", "0")
    assert settle_warm_miss(MSG) is None
    err = capsys.readouterr().err
    assert "boot wait is off" in err
    assert err.count("ENGINE UNREACHABLE") == 1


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
    assert "ENGINE UNREACHABLE" not in capsys.readouterr().err


HOOK_MSG = {"jsonrpc": "2.0", "id": 1, "method": "hooks.preuse_bash_dispatch", "params": {}}


def test_hook_method_never_waits_even_with_a_nonzero_env(client, monkeypatch, capsys):
    from coordinator_core.invoke.warm_miss import settle_warm_miss

    monkeypatch.setenv("COORDINATOR_WARM_BOOT_WAIT_SECS", "2")
    monkeypatch.setattr(
        client, "try_warm_dispatch", lambda *a, **k: pytest.fail("must not poll")
    )
    assert settle_warm_miss(HOOK_MSG) is None
    err = capsys.readouterr().err
    assert "waiting up to" not in err
    assert "never waits on the respawn" in err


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
    assert err.count("ENGINE UNREACHABLE") == 1
    assert f"record {death}" in err
    assert "engine root resolution failed, exit 2" in err
