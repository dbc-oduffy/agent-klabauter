"""A positive host-gone witness outranks the Layer-2 recency window; every non-positive case keeps the recency verdict."""

from __future__ import annotations

import subprocess
import json
from pathlib import Path

import pytest

from coordinator_core.session import core
from coordinator_core.session import host_session_registry as registry
from coordinator_core.session import harness_registry, liveness

SID = "01a233f1-2520-73c1-b6c8-030ae61642da"


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    sessions = tmp_path / "sessions"
    sdir = sessions / SID
    sdir.mkdir(parents=True)
    (sdir / "meta.json").write_text(json.dumps({"pid": "1", "last_activity": core.now_iso()}), encoding="utf-8")
    monkeypatch.setattr(core, "session_dir", lambda sid, cwd=None: str(sessions / sid))
    monkeypatch.setattr(harness_registry, "registry_dir", lambda: tmp_path / "no-harness")
    monkeypatch.setattr(liveness, "_registry_snapshot_cache", None, raising=False)
    rows = tmp_path / "settings" / "host-sessions" / "grok"
    rows.mkdir(parents=True)
    probes: list[tuple] = []
    state = {"alive": False}

    def probe(pid, *a, **k):
        probes.append((pid, k))
        return state["alive"]

    monkeypatch.setattr(core, "stable_pid_alive", probe)

    def write_row(**over) -> Path:
        row = {"schema_version": 1, "provider": "grok", "session_id": SID, "pid": 4242,
               "start_epoch": 1700000000.0, "cwd": str(tmp_path)}
        row.update(over)
        row = {k: v for k, v in row.items() if v is not _DROP}
        path = rows / f"{SID}.json"
        path.write_text(json.dumps(row), encoding="utf-8")
        return path

    return {"write_row": write_row, "state": state, "probes": probes, "sdir": sdir, "rows": rows}


_DROP = object()


def test_host_gone_true_for_dead_host_pid(world):
    world["write_row"]()
    assert registry.host_gone(SID) is True
    assert world["probes"][0][0] == 4242
    assert world["probes"][0][1] == {"stored_start_epoch": "1700000000"}


def test_host_gone_false_for_alive_host(world):
    world["write_row"]()
    world["state"]["alive"] = True
    assert registry.host_gone(SID) is False


def test_host_gone_false_for_absent_row(world):
    assert registry.host_gone(SID) is False
    assert world["probes"] == []


@pytest.mark.parametrize("over", [
    {"pid": 0}, {"pid": True}, {"pid": "4242"}, {"start_epoch": 0}, {"start_epoch": float("nan")},
    {"start_epoch": "x"}, {"schema_version": 2}, {"provider": "nope"}, {"session_id": "other"},
])
def test_host_gone_false_for_malformed_row(world, over):
    world["write_row"](**over)
    assert registry.host_gone(SID) is False
    assert world["probes"] == []


def test_host_gone_false_for_unparseable_row(world):
    (world["rows"] / f"{SID}.json").write_text("{not json", encoding="utf-8")
    assert registry.host_gone(SID) is False


def test_host_gone_false_for_ended_row(world):
    world["write_row"](ended_at=1700000001.0)
    assert registry.host_gone(SID) is False
    assert world["probes"] == []


def test_host_gone_false_when_probe_raises(world, monkeypatch):
    world["write_row"]()

    def boom(*a, **k):
        raise RuntimeError("psutil unavailable")

    monkeypatch.setattr(core, "stable_pid_alive", boom)
    assert registry.host_gone(SID) is False


def test_row_rewritten_on_resume_with_live_host_pid_is_not_gone(world, monkeypatch):
    world["write_row"]()
    assert registry.host_gone(SID) is True
    world["write_row"](pid=9999, start_epoch=1700000500.0)
    monkeypatch.setattr(core, "stable_pid_alive", lambda pid, **k: pid == 9999)
    assert registry.host_gone(SID) is False


def test_decide_session_live_dead_host_inside_recency_window_is_dead(world):
    world["write_row"]()
    assert liveness._decide_session_live(SID) == (False, "host-gone", None)


def test_decide_session_live_alive_host_keeps_recency_verdict(world):
    world["write_row"]()
    world["state"]["alive"] = True
    live, basis, _ = liveness._decide_session_live(SID)
    assert live is True and basis != "host-gone"


def test_decide_session_live_absent_or_malformed_row_keeps_recency_verdict(world):
    assert liveness._decide_session_live(SID)[:2] == (True, "recency-window")
    world["write_row"](pid=0)
    assert liveness._decide_session_live(SID)[:2] == (True, "recency-window")


def test_decide_session_live_ended_row_is_superseded_not_host_gone(world):
    world["write_row"](ended_at=1700000001.0)
    assert liveness._decide_session_live(SID)[:2] == (False, "harness-registry-superseded")


def test_verdict_for_sdir_dead_host_agrees_with_claim_surface(world):
    world["write_row"]()
    verdict = liveness._verdict_for_sdir(SID, str(world["sdir"]), None, core.now_epoch())
    assert verdict == (False, "host-gone", None)


def test_verdict_for_sdir_stable_pid_without_witness_dead_host(world):
    (world["sdir"] / "meta.json").write_text(
        json.dumps({"stable_pid": "7", "pid": "1", "last_activity": core.now_iso()}), encoding="utf-8")
    world["write_row"]()
    verdict = liveness._verdict_for_sdir(SID, str(world["sdir"]), None, core.now_epoch())
    assert verdict == (False, "host-gone", None)


def test_verdict_for_sdir_alive_host_keeps_recency_basis(world):
    world["write_row"]()
    world["state"]["alive"] = True
    live, basis, elapsed = liveness._verdict_for_sdir(SID, str(world["sdir"]), None, core.now_epoch())
    assert live is True and basis != "host-gone"


def _terminal_receipt(world, **over) -> None:
    row = {"pid": 5151, "start_epoch": 1700000000.0, "exit_code": 0, **over}
    assert registry.record_terminal_receipt(SID, **row) is True


def test_decide_session_live_terminal_receipt_dead_pid_is_dead(world):
    _terminal_receipt(world)
    assert liveness._decide_session_live(SID) == (False, "terminal-receipt", None)


def test_decide_session_live_terminal_receipt_alive_pid_keeps_recency(world):
    _terminal_receipt(world)
    world["state"]["alive"] = True
    live, basis, _ = liveness._decide_session_live(SID)
    assert live is True and basis != "terminal-receipt"


def test_decide_session_live_no_receipt_keeps_recency(world):
    assert liveness._decide_session_live(SID)[:2] == (True, "recency-window")


def test_decide_session_live_terminal_receipt_ended_row_stays_superseded(world):
    _terminal_receipt(world)
    world["write_row"](ended_at=1700000001.0)
    assert liveness._decide_session_live(SID)[:2] == (False, "harness-registry-superseded")


def test_decide_session_live_terminal_receipt_live_host_row_is_held(world, monkeypatch):
    _terminal_receipt(world)
    world["write_row"](pid=9999)
    monkeypatch.setattr(core, "stable_pid_alive", lambda pid, **k: pid == 9999)
    live, basis, _ = liveness._decide_session_live(SID)
    assert live is True and basis != "terminal-receipt"


def test_verdict_for_sdir_terminal_receipt_both_layer2_arms(world):
    _terminal_receipt(world)
    assert liveness._verdict_for_sdir(SID, str(world["sdir"]), None, core.now_epoch()) == (False, "terminal-receipt", None)
    (world["sdir"] / "meta.json").write_text(
        json.dumps({"stable_pid": "7", "pid": "1", "last_activity": core.now_iso()}), encoding="utf-8")
    assert liveness._verdict_for_sdir(SID, str(world["sdir"]), None, core.now_epoch()) == (False, "terminal-receipt", None)


def test_verdict_for_sdir_terminal_receipt_alive_keeps_recency(world):
    _terminal_receipt(world)
    world["state"]["alive"] = True
    live, basis, _ = liveness._verdict_for_sdir(SID, str(world["sdir"]), None, core.now_epoch())
    assert live is True and basis != "terminal-receipt"


def _setup_codex_shared_app_server(world, monkeypatch, tmp_path: Path, *, holder_live: bool, argv=None, observed_offset: float = -30.0):
    import importlib.util
    import time
    from types import SimpleNamespace
    from coordinator_core.session import claims

    codex_home = tmp_path / "codex_home"
    (codex_home / "thread-writer-locks").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    codex_rows = tmp_path / "settings" / "host-sessions" / "codex"
    codex_rows.mkdir(parents=True, exist_ok=True)
    live_sid = "01a233f1-2520-73c1-b6c8-999999999999"
    for target_sid in (SID, live_sid):
        row = {
            "schema_version": 1,
            "provider": "codex",
            "session_id": target_sid,
            "pid": 21456,
            "start_epoch": 1700000000.0,
            "cwd": str(tmp_path),
            "observed_at": time.time() + observed_offset,
            "registration_generation": f"gen-{target_sid[-4:]}",
        }
        (codex_rows / f"{target_sid}.json").write_text(json.dumps(row), encoding="utf-8")
    (world["sdir"] / "meta.json").write_text(
        json.dumps({
            "stable_pid": "21456",
            "stable_pid_start_epoch": "1700000000",
            "pid": "21456",
            "last_activity": core.now_iso(),
        }),
        encoding="utf-8",
    )
    world["state"]["alive"] = True

    host_argv = argv if argv is not None else ["codex.exe", "app-server", "--listen", "ws://127.0.0.1:4500"]
    fake_proc = SimpleNamespace(
        pid=21456,
        is_running=lambda: True,
        name=lambda: "codex.exe",
        create_time=lambda: 1700000000.0,
        cmdline=lambda: list(host_argv),
    )
    import psutil
    monkeypatch.setattr(psutil, "Process", lambda pid: fake_proc if pid == 21456 else (_ for _ in ()).throw(psutil.NoSuchProcess(pid)))

    router = harness_registry._unimatrix_router_module()
    proc_mod = router._liveness()
    monkeypatch.setattr(proc_mod, "proc_start", lambda pid, platform=None: "1700000000")
    monkeypatch.setattr(
        proc_mod,
        "codex_holder_live",
        lambda probe, *a, **k: True if probe.get("target") == live_sid else holder_live,
    )
    monkeypatch.setattr(proc_mod, "_codex_peer_rows", lambda home=None: [])
    monkeypatch.setattr(proc_mod, "_logged_holder_live", lambda thread, row, rows: False)
    return {"codex_rows": codex_rows, "live_sid": live_sid, "claims": claims}


def test_unloaded_codex_thread_stays_live_until_explicit_fenced_retirement_and_preserves_siblings(
    world, monkeypatch, tmp_path: Path
):
    ctx = _setup_codex_shared_app_server(world, monkeypatch, tmp_path, holder_live=False)
    live_sid = ctx["live_sid"]
    claims = ctx["claims"]

    # Bare notLoaded on a live shared app-server is NOT auto-retired without explicit justification.
    assert liveness.session_live_with_basis(SID, str(tmp_path))[0] is True
    assert registry.retire_unloaded_codex_thread(SID, "") == (False, "missing-justification")
    assert registry.retire_unloaded_codex_thread(live_sid, "attempt on live sibling") == (False, "thread-live")

    # Explicit fenced retirement marks only the unloaded thread ended -> harness-registry-superseded.
    assert registry.retire_unloaded_codex_thread(SID, "PM confirmed thread dead") == (True, "retired")
    assert liveness.session_live_with_basis(SID, str(tmp_path)) == (False, "harness-registry-superseded")
    retired_row = json.loads((ctx["codex_rows"] / f"{SID}.json").read_text(encoding="utf-8"))
    assert retired_row.get("ended_reason") == "codex-thread-retired"
    assert retired_row.get("retired_justification") == "PM confirmed thread dead"
    assert isinstance(retired_row.get("ended_at"), float)

    # Sibling thread on the same shared app-server PID 21456 stays live and keeps its binding.
    assert liveness.session_live_with_basis(live_sid, str(tmp_path))[0] is True
    sibling_row = json.loads((ctx["codex_rows"] / f"{live_sid}.json").read_text(encoding="utf-8"))
    assert "ended_at" not in sibling_row

    # Handoff claim takeover now succeeds cleanly on positive dead basis harness-registry-superseded.
    sessions_root = world["sdir"].parent
    monkeypatch.setattr(core, "sessions_dir", lambda cwd=None: str(sessions_root))
    claim_dir = sessions_root / "handoff-claims" / "2026-12-06-loop-2.md"
    claim_dir.mkdir(parents=True)
    (claim_dir / "session_id").write_text(SID, encoding="utf-8")
    monkeypatch.setattr(core, "resolve_session_id", lambda cwd=None: live_sid)
    assert claims.take_over_handoff_claim(
        "2026-12-06-loop-2.md", "PM reassigned dead Codex thread", "", str(tmp_path)
    ) is True
    assert (claim_dir / "session_id").read_text(encoding="utf-8").strip() == live_sid


def test_concurrent_resume_fences_retirement_and_standalone_cli_refuses(world, monkeypatch, tmp_path: Path):
    _setup_codex_shared_app_server(world, monkeypatch, tmp_path, holder_live=False, argv=["codex.exe", "resume", SID])
    assert registry.retire_unloaded_codex_thread(SID, "standalone CLI") == (False, "indeterminate")
    assert liveness.session_live_with_basis(SID, str(tmp_path))[0] is True

    # Simulate concurrent native thread/resume re-acquiring holder liveness between Read 1 and Read 2.
    ctx = _setup_codex_shared_app_server(world, monkeypatch, tmp_path, holder_live=False)
    calls = {"n": 0}
    orig_check = registry._codex_shared_thread_live

    def racing_check(sid, row, *, codex_home=None):
        calls["n"] += 1
        return False if calls["n"] == 1 else True

    monkeypatch.setattr(registry, "_codex_shared_thread_live", racing_check)
    assert registry.retire_unloaded_codex_thread(SID, "concurrent resume race") == (False, "thread-live")
    monkeypatch.setattr(registry, "_codex_shared_thread_live", orig_check)
    assert "ended_at" not in json.loads((ctx["codex_rows"] / f"{SID}.json").read_text(encoding="utf-8"))

    # Simulate concurrent SessionStart bumping registration_generation before lock acquisition.
    orig_lock = registry.held_lock
    import contextlib

    @contextlib.contextmanager
    def mutating_lock(path, **kw):
        with orig_lock(path, **kw):
            bumped = json.loads(path.read_text(encoding="utf-8"))
            bumped["registration_generation"] = "gen-resumed"
            path.write_text(json.dumps(bumped), encoding="utf-8")
            yield

    monkeypatch.setattr(registry, "held_lock", mutating_lock)
    assert registry.retire_unloaded_codex_thread(SID, "concurrent generation bump") == (False, "rebound")


def test_session_claim_cli_retire_codex_thread_subcommand(world, monkeypatch, tmp_path: Path, capsys):
    import importlib.util

    ctx = _setup_codex_shared_app_server(world, monkeypatch, tmp_path, holder_live=False)
    cli_path = Path(__file__).resolve().parents[3] / "coordinator" / "bin" / "session-claim-cli.py"
    spec = importlib.util.spec_from_file_location("_sc_cli_retire_test", cli_path)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    monkeypatch.setattr(cli, "_dispatch_import", lambda name: registry if name.endswith("host_session_registry") else __import__(name, fromlist=["*"]))

    assert cli.main(["retire-codex-thread", "bad/sid", "--justification", "bad"]) == 4
    capsys.readouterr()

    assert cli.main(["retire-codex-thread", SID, "--justification", "   "]) == 1
    assert "--justification" in capsys.readouterr().err

    assert cli.main(["retire-codex-thread", ctx["live_sid"], "--justification", "live sibling"]) == 1
    assert "thread-live" in capsys.readouterr().err

    assert cli.main(["retire-codex-thread", SID, "--justification", "PM retired unloaded thread"]) == 0
    out = capsys.readouterr().out
    assert "retired\t" in out and "liveness_basis=harness-registry-superseded" in out


def test_register_current_waiting_behind_retirement_lock_never_inherits_retired_tombstone(
    world, monkeypatch, tmp_path: Path
):
    from types import SimpleNamespace
    import psutil

    ctx = _setup_codex_shared_app_server(world, monkeypatch, tmp_path, holder_live=False)
    codex_dir = ctx["codex_rows"]
    prior_gen = json.loads((codex_dir / f"{SID}.json").read_text(encoding="utf-8"))["registration_generation"]
    assert registry.retire_unloaded_codex_thread(SID, "retire before resume", codex_dir) == (True, "retired")
    retired_stamp = json.loads((codex_dir / f"{SID}.json").read_text(encoding="utf-8"))["ended_at"]

    # Even on a coarse clock tick where time.time() inside held_lock equals retired_stamp,
    # a subsequent SessionStart (resume) clears the codex-thread-retired tombstone and rotates generation.
    host = SimpleNamespace(
        pid=21456,
        is_running=lambda: True,
        name=lambda: "codex.exe",
        create_time=lambda: 1700000000.0,
        cmdline=lambda: ["codex.exe", "app-server", "--listen", "ws://127.0.0.1:4500"],
    )
    caller = SimpleNamespace(parents=lambda: [host])
    monkeypatch.setattr(psutil, "Process", lambda pid: host if pid == 21456 else caller)
    monkeypatch.setattr(registry.time, "time", lambda: retired_stamp)

    resumed = registry.register_current(
        {"session_id": SID, "cwd": str(tmp_path), "hook_event_name": "SessionStart", "source": "resume"},
        codex_dir,
        host_pid=99999,
    )
    assert "ended_at" not in resumed
    assert resumed["registration_generation"] != prior_gen
    assert liveness.session_live_with_basis(SID, str(tmp_path))[0] is True


@pytest.mark.spawns_process
def test_live_disposable_codex_app_server_fixture_fences_attached_and_retires_disconnected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import asyncio
    import importlib.util
    import os
    import shutil
    import socket
    import subprocess
    import time

    binary = shutil.which("codex")
    if binary is None:
        pytest.skip("requires installed codex binary")

    adapter_path = Path(__file__).resolve().parents[3] / "coordinator" / "bin" / "unimatrix-peer-codex.py"
    spec = importlib.util.spec_from_file_location("_codex_ws_probe", adapter_path)
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)

    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    settings = tmp_path / "settings"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    monkeypatch.setattr(harness_registry, "registry_dir", lambda: tmp_path / "no-claude-harness")
    monkeypatch.setattr(liveness, "_registry_snapshot_cache", None, raising=False)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock_probe:
        sock_probe.bind(("127.0.0.1", 0))
        port = sock_probe.getsockname()[1]

    async def connect_ws():
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        ws = await adapter.WsClient._upgrade(reader, writer, f"127.0.0.1:{port}", "/")
        await ws.call(
            "initialize",
            {"clientInfo": {"name": "codex-tui", "version": "1"}, "capabilities": {"experimentalApi": True}},
            5,
        )
        await ws.send(json.dumps({"method": "initialized"}))
        return ws

    import psutil
    env = {**os.environ, "HOME": str(tmp_path), "CODEX_HOME": str(codex_home)}
    with subprocess.Popen(
        [binary, "app-server", "--listen", f"ws://127.0.0.1:{port}"],
        cwd=str(tmp_path),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as server_proc:
        try:
            async def run_flow():
                deadline = time.monotonic() + 8.0
                ws = None
                while time.monotonic() < deadline:
                    assert server_proc.poll() is None
                    try:
                        ws = await connect_ws()
                        break
                    except OSError:
                        await asyncio.sleep(0.05)
                assert ws is not None
                t1 = (await ws.call("thread/start", {"cwd": str(tmp_path), "threadSource": "user"}, 5))["thread"]["id"]
                t2 = (await ws.call("thread/start", {"cwd": str(tmp_path), "threadSource": "user"}, 5))["thread"]["id"]
                epoch = int(psutil.Process(server_proc.pid).create_time())
                codex_dir = registry.registry_dir(provider="codex")
                codex_dir.mkdir(parents=True, exist_ok=True)
                for tid in (t1, t2):
                    row = {
                        "schema_version": 1,
                        "provider": "codex",
                        "session_id": tid,
                        "pid": server_proc.pid,
                        "start_epoch": epoch,
                        "cwd": str(tmp_path),
                        "observed_at": time.time() - 10.0,
                        "registration_generation": f"gen-{tid[:8]}",
                    }
                    (codex_dir / f"{tid}.json").write_text(json.dumps(row) + "\n", encoding="utf-8")

                # While WebSocket client `ws` is attached (ESTABLISHED on port), retirement MUST refuse!
                router_proc = harness_registry._unimatrix_router_module()._liveness()
                router_proc._REMOTE_CLIENTS = None
                assert registry.retire_unloaded_codex_thread(t1, "client still attached") == (False, "thread-live")

                # Close the WebSocket client; wait briefly for TCP FIN so no client remains attached.
                await ws.close()
                for _ in range(40):
                    if not router_proc._established_to_port(server_proc.pid, port):
                        break
                    await asyncio.sleep(0.05)

                # Now t1 can be retired on the STILL-LIVE shared app-server PID, while t2 stays untouched!
                assert liveness.session_live_with_basis(t1, str(tmp_path))[0] is True
                assert registry.retire_unloaded_codex_thread(t1, "PM retired disconnected thread") == (True, "retired")
                monkeypatch.setattr(liveness, "_registry_snapshot_cache", None, raising=False)
                assert liveness.session_live_with_basis(t1, str(tmp_path)) == (False, "harness-registry-superseded")
                assert liveness.session_live_with_basis(t2, str(tmp_path))[0] is True

            asyncio.run(asyncio.wait_for(run_flow(), timeout=15))
        finally:
            server_proc.kill()
            server_proc.wait()
