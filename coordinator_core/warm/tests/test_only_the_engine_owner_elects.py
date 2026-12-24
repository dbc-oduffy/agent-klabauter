"""Only the engine owner starts or elects a warm server or supervisor; an owner, or a box with no
record, behaves as before. Records live in a throwaway settings home and checkout."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Optional

import pytest

from coordinator_core.warm import (
    boot_death,
    breadcrumb,
    client,
    election,
    idle,
    server,
    skew,
    supervisor,
    telemetry,
)

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="the engine owner is a Windows SID")

_STRANGER = "S-1-5-21-111111111-222222222-333333333-1006"
_CASES = ("owner", "non-owner", "no-record")
_REPO = Path(__file__).resolve().parents[3]


def _record_for(case: str) -> Optional[str]:
    return {"owner": election.current_user_sid(), "non-owner": _STRANGER, "no-record": None}[case]


@pytest.fixture
def engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    root = tmp_path / "engine"
    (root / "coordinator_core" / "warm" / "door").mkdir(parents=True)
    (root / "coordinator_core" / "_engine_stamp").write_bytes(b"test-stamp\n")
    (root / "coordinator_core" / "_engine_source_head").write_bytes(b"sha:feedface\n")
    return root.resolve()


def _set_record(root: Path, case: str) -> None:
    sid = _record_for(case)
    if sid is not None:
        election.owner_sid_record_path(root).write_text(sid + "\n", encoding="utf-8")


@pytest.fixture
def elections(monkeypatch: pytest.MonkeyPatch) -> list:
    """Every pipe name an election reached; each one then loses, so nothing boots."""
    names: list = []

    def _lose(name, *, user_sid=None):
        names.append(name)
        raise election.ElectionLost(name)

    monkeypatch.setattr(election, "elect", _lose)
    return names


@pytest.mark.parametrize("case", _CASES)
def test_server_elects_only_for_the_owner(
    engine: Path, elections: list, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, case: str
) -> None:
    _set_record(engine, case)
    lost: list = []
    monkeypatch.setattr(server, "_engine_clone_root", lambda: engine)
    monkeypatch.setattr(server, "_log_priority_boost", lambda *a: None)
    monkeypatch.setattr(server, "_raise_engine_priority", lambda: None)
    monkeypatch.setattr(server.hang_restart, "apply_service_affinity", lambda: None)
    monkeypatch.setattr(telemetry, "record_election_lost", lambda **kw: lost.append(kw))

    assert server._run_guarded() == 0

    refused = case == "non-owner"
    assert len(elections) == len(lost) == (0 if refused else 1)
    assert ("not the engine owner" in capsys.readouterr().err) is refused


@pytest.mark.parametrize("case", _CASES)
def test_supervisor_elects_only_for_the_owner(
    engine: Path, elections: list, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, case: str
) -> None:
    _set_record(engine, case)
    monkeypatch.setattr(supervisor, "_default_engine_clone", lambda: engine)
    monkeypatch.delenv("COORDINATOR_ENGINE_ROOT", raising=False)

    assert supervisor.main() == 0

    refused = case == "non-owner"
    assert len(elections) == (0 if refused else 1)
    refusal = json.loads((breadcrumb.svc_dir(engine) / supervisor.LAST_REFUSAL_FILENAME).read_text(encoding="utf-8"))
    assert refusal["reason"] == ("not_engine_owner" if refused else "election_lost")
    if refused:
        assert _STRANGER in refusal["detail"]
        assert str(election.owner_sid_record_path(engine)) in refusal["detail"]
        assert "not the engine owner" in capsys.readouterr().err


@pytest.fixture
def client_spawns(engine: Path, monkeypatch: pytest.MonkeyPatch) -> list:
    calls: list = []
    monkeypatch.delenv("COORDINATOR_WARM_SERVER_AUTOSTART", raising=False)
    monkeypatch.setattr(client, "_engine_clone_root", lambda: engine)
    monkeypatch.setattr(client, "_spawned_this_process", False)
    monkeypatch.setattr(client, "_spawn_epoch", None)
    monkeypatch.setattr(client, "_live_tree_cold", False)
    monkeypatch.setattr(client, "spawn_detached", lambda *a, **k: calls.append(a) or True)
    monkeypatch.setattr(breadcrumb, "should_spawn", lambda root: True)
    monkeypatch.setattr(idle, "ladder_gone_tombstoned", lambda root: False)
    monkeypatch.setattr(boot_death, "respawn_wait_secs", lambda path, now: 0)
    return calls


@pytest.mark.parametrize("case", _CASES)
def test_client_spawns_only_for_the_owner(engine: Path, client_spawns: list, case: str) -> None:
    _set_record(engine, case)
    client._spawn_once()
    assert len(client_spawns) == (0 if case == "non-owner" else 1)


@pytest.fixture
def listener_spawns(monkeypatch: pytest.MonkeyPatch) -> list:
    calls: list = []
    monkeypatch.delenv("COORDINATOR_WARM_LISTENER_AUTOSTART", raising=False)
    monkeypatch.setattr(supervisor, "is_engine_root", lambda root: True)
    monkeypatch.setattr(supervisor, "read_discovery", lambda root: None)
    monkeypatch.setattr(supervisor, "should_spawn", lambda root, now=None: True)
    monkeypatch.setattr(supervisor, "spawn_detached", lambda *a, **k: calls.append(a) or True)
    return calls


@pytest.mark.parametrize("case", _CASES)
def test_ensure_listener_spawns_only_for_the_owner(engine: Path, listener_spawns: list, case: str) -> None:
    _set_record(engine, case)
    assert supervisor.ensure_listener(engine) is None
    assert len(listener_spawns) == (0 if case == "non-owner" else 1)


def test_a_refused_client_says_why_and_logs_it_once(
    engine: Path, client_spawns: list, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("COORDINATOR_WARM_RUNTIME_BASE", str(tmp_path / "runtime"))
    _set_record(engine, "non-owner")
    record = str(election.owner_sid_record_path(engine))
    for _ in range(3):
        monkeypatch.setattr(client, "_cold_reason", None)
        client._spawn_once()
        assert _STRANGER in client.last_cold_reason() and record in client.last_cold_reason()

    rows = telemetry.degrade_samples(engine)
    assert len(rows) == 1
    assert rows[0]["cause"].startswith("not_engine_owner: ") and record in rows[0]["cause"]


def test_a_client_starts_nothing_while_another_account_holds_the_pipe_name(
    engine: Path, client_spawns: list, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("COORDINATOR_WARM_RUNTIME_BASE", str(tmp_path / "runtime"))
    _set_record(engine, "owner")
    monkeypatch.setattr(client, "is_warm_enabled", lambda: True)
    monkeypatch.setattr(client, "_endpoint_name", lambda token: "stub-pipe")
    monkeypatch.setattr(client, "engine_token", lambda: "stub-token")
    msg = {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}}

    def _held(endpoint):
        raise client.ForeignPipeOwner(_STRANGER, endpoint)

    def _absent(endpoint):
        raise FileNotFoundError(2, "no pipe", endpoint)

    monkeypatch.setattr(client, "_open_pipe", _held)
    for _ in range(3):
        monkeypatch.setattr(client, "_cold_reason", None)
        assert client.try_warm_dispatch(dict(msg)) is None
        assert _STRANGER in client.last_cold_reason()
    assert client_spawns == [] and not client.spawn_wanted()

    rows = [r for r in telemetry.degrade_samples(engine) if r["cause"].startswith("foreign_pipe_owner: ")]
    assert len(rows) == 1
    assert _STRANGER in rows[0]["cause"] and election.current_user_sid() in rows[0]["cause"]
    assert str(election.owner_sid_record_path(engine)) in rows[0]["cause"]

    monkeypatch.setattr(client, "_open_pipe", _absent)  # the control: an absent pipe still spawns
    client.try_warm_dispatch(dict(msg))
    assert len(client_spawns) == 1


def test_a_restricted_token_of_the_owner_starts_nothing(
    engine: Path, client_spawns: list, listener_spawns: list, elections: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_record(engine, "owner")
    monkeypatch.setattr(election, "process_token_is_restricted", lambda: True)
    client._spawn_once()
    supervisor.ensure_listener(engine)
    with pytest.raises(election.RestrictedEngineToken):
        server._elect_windows_pipe(engine, skew.compute_client_token(engine))
    assert client_spawns == listener_spawns == elections == []


def test_an_unreadable_sid_still_spawns(
    engine: Path, client_spawns: list, listener_spawns: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _unreadable():
        raise OSError("no token")

    monkeypatch.setattr(election, "current_user_sid", _unreadable)
    supervisor.ensure_listener(engine)
    assert len(listener_spawns) == 1
    client._spawn_once()
    assert len(client_spawns) >= 1


@pytest.mark.spawns_process
def test_the_real_server_refuses_a_user_who_is_not_the_owner(tmp_path: Path) -> None:
    stranger = f"{_STRANGER}-{os.getpid()}"  # no other run's pipe carries it
    home = tmp_path / "settings-home"
    (home / "bin").mkdir(parents=True)
    (home / "bin" / election.OWNER_SID_RECORD_NAME).write_text(stranger + "\n", encoding="utf-8")
    env = dict(os.environ)
    env["COORDINATOR_SETTINGS_HOME"] = str(home)
    env["COORDINATOR_WARM_RUNTIME_BASE"] = str(tmp_path / "runtime")
    env["PYTHONPATH"] = os.pathsep.join(p for p in (os.environ.get("PYTHONPATH"), str(_REPO)) if p)

    done = subprocess.run(
        [sys.executable, str(_REPO / "coordinator_core" / "warm" / "server.py")],
        cwd=_REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    assert done.returncode == 0, done.stderr
    assert f"not the engine owner {stranger}" in done.stderr
    assert election.OWNER_SID_RECORD_NAME in done.stderr
    assert not [name for name in os.listdir("\\\\.\\pipe\\") if stranger in name]
