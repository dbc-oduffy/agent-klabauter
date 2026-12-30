"""
coordinator_core.ops.tests.test_session_peer_roster — JSON-RPC veneer tests
for "session.peer_roster".

Spec backlink: `state/handoffs/2026-08-13-live-peer-roster.md` §§ 1-2, 4
"""

from __future__ import annotations

import os
import re

from coordinator_core.ops.session_peer_roster import _session_peer_roster
from coordinator_core.session import harness_registry as hr
from pathlib import Path
import pytest
import psutil


def _record(name, socket, cwd: str = "/repo/agent-klabauter"):
    pid = os.getpid()
    return hr.RegistryRecord(
        pid=pid, start_epoch=psutil.Process(pid).create_time(), cwd=cwd, name=name, messaging_socket_path=socket
    )


def test_default_call_lists_other_repo_sessions(monkeypatch: pytest.MonkeyPatch) -> None:
    snap = {
        "sid-a": _record("agent-klabauter-57", "/sock/a.sock", cwd="/repo/agent-klabauter"),
        "sid-b": _record("other-12", "/sock/b.sock", cwd="/repo/other"),
    }
    monkeypatch.setattr(hr, "snapshot", lambda: snap)
    monkeypatch.setattr(hr, "self_record", lambda: None)
    monkeypatch.setattr(os, "getcwd", lambda: "/repo/agent-klabauter")

    result = _session_peer_roster({})
    ids = {row["session_id"] for row in result["rows"]}
    assert ids == {"sid-a", "sid-b"}


def test_default_call_addresses_a_muse_session_through_its_face_on_disk(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import json
    from datetime import datetime, timezone

    from coordinator_core.session import host_session_registry

    muse_sid = "01a22ec5-b07c-7e63-881d-401b33de3e2a"
    name = "example-retrieval-repo-muse-mac-mini-loc-3"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(hr.socket, "gethostname", lambda: "Mac-mini.local")
    monkeypatch.setattr(hr, "self_record", lambda: None)
    pid = os.getpid()
    monkeypatch.setattr(
        host_session_registry,
        "snapshot",
        lambda *a, **k: {
            muse_sid: {"session_id": muse_sid, "pid": pid, "start_epoch": psutil.Process(pid).create_time(),
                       "cwd": "/repo/muse", "name": "muse-display", "provider": "muse"}
        },
    )
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    start = datetime.fromtimestamp(psutil.Process(pid).create_time(), tz=timezone.utc).isoformat()
    (sessions / "face.json").write_text(
        json.dumps({"sessionId": "peer-muse-1", "pid": pid, "procStart": start, "name": name, "vendor": "muse",
                    "box": "mac-mini", "target": muse_sid, "messagingSocketPath": str(tmp_path / "f.sock"),
                    "cwd": "/"}),
        encoding="utf-8",
    )

    rows = _session_peer_roster({})["rows"]
    muse = [r for r in rows if r["session_id"] == muse_sid]
    assert len(muse) == 1
    assert (muse[0]["address"], muse[0]["kind"]) == (name, "muse")
    assert (muse[0]["messaging_available"], muse[0]["send_via"]) == (True, "unimatrix-send")
    assert all(r["address"] is not None for r in rows if r["messaging_available"])


def test_explicit_repo_root_param_filters(monkeypatch: pytest.MonkeyPatch) -> None:
    snap = {
        "sid-a": _record("agent-klabauter-57", "/sock/a.sock", cwd="/repo/agent-klabauter"),
        "sid-b": _record("other-12", "/sock/b.sock", cwd="/repo/other"),
    }
    monkeypatch.setattr(hr, "snapshot", lambda: snap)
    monkeypatch.setattr(hr, "self_record", lambda: None)

    result = _session_peer_roster({"repo_root": "/repo/other"})
    ids = {row["session_id"] for row in result["rows"]}
    assert ids == {"sid-b"}


def test_row_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    snap = {"sid-a": _record("agent-klabauter-57", "/sock/a.sock", cwd="/repo/agent-klabauter")}
    monkeypatch.setattr(hr, "snapshot", lambda: snap)
    monkeypatch.setattr(hr, "self_record", lambda: ("sid-a", snap["sid-a"]))

    result = _session_peer_roster({"repo_root": "/repo/agent-klabauter"})
    row = result["rows"][0]
    assert set(row) == {
        "session_id",
        "address",
        "name",
        "ref",
        "cwd",
        "status",
        "running_seconds",
        "is_self",
        "self_determination",
        "messaging_available",
        "kind",
        "pid",
        "send_via",
        "repo",
        "provider",
        "box",
        "unimatrix_address",
        "ready",
    }
    assert row["kind"] == "claude"
    assert row["send_via"] == "SendMessage"
    assert row["pid"] == os.getpid()
    assert row["is_self"] is True
    assert re.fullmatch(r"agent-klabauter-57 \[[0-9a-f]{6,12}\]", row["address"])
    assert row["self_determination"] == "resolved"
    assert row["messaging_available"] is True


def test_codex_worker_row_on_the_wire(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.codex_runner import roster

    snap = {"sid-a": _record("agent-klabauter-57", "/sock/a.sock", cwd="/repo/agent-klabauter")}
    monkeypatch.setattr(hr, "snapshot", lambda: snap)
    monkeypatch.setattr(hr, "self_record", lambda: None)
    monkeypatch.setattr(roster, "settings_home", lambda: tmp_path)
    roster.write_record(os.getpid(), "run9", "review", "/repo/agent-klabauter")

    rows = _session_peer_roster({"repo_root": "/repo/agent-klabauter"})["rows"]
    codex = [r for r in rows if r["kind"] == "codex"]
    assert len(codex) == 1 and codex[0]["pid"] == os.getpid()
    assert [r["kind"] for r in rows if r["kind"] != "codex"] == ["claude"]


def test_null_address_rows_say_the_harness_inbox_is_unbound(monkeypatch: pytest.MonkeyPatch) -> None:
    snap = {
        "sid-a": _record("agent-klabauter-57", None, cwd="/repo/agent-klabauter"),
        "sid-b": _record("agent-klabauter-58", None, cwd="/repo/agent-klabauter"),
    }
    monkeypatch.setattr(hr, "snapshot", lambda: snap)
    monkeypatch.setattr(hr, "self_record", lambda: None)

    rows = _session_peer_roster({"repo_root": "/repo/agent-klabauter"})["rows"]
    assert len(rows) == 2
    assert all(row["address"] is None for row in rows)
    assert all(row["messaging_available"] is False for row in rows)


def test_joined_fields_on_every_wire_row(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.session import peer_roster

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    sock = tmp_path / "a.sock"
    sock.write_text("")
    snap = {
        "sid-a": _record("agent-klabauter-57", str(sock), cwd=str(repo)),
        "sid-b": _record("other-12", str(tmp_path / "absent.sock"), cwd=str(tmp_path)),
    }
    monkeypatch.setattr(hr, "snapshot", lambda: snap)
    monkeypatch.setattr(hr, "self_record", lambda: None)

    rows = {r["session_id"]: r for r in _session_peer_roster({})["rows"]}
    assert all(r["box"] == peer_roster._local_box() and r["provider"] == "claude" for r in rows.values())
    assert (rows["sid-a"]["repo"], rows["sid-a"]["unimatrix_address"], rows["sid-a"]["ready"]) == (
        str(repo), "agent-klabauter-57", True)
    assert (rows["sid-b"]["repo"], rows["sid-b"]["unimatrix_address"], rows["sid-b"]["ready"]) == (
        None, "other-12", False)


def test_foreign_box_selector_is_refused_not_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ipc import CallerFacingValidationError

    monkeypatch.setattr(hr, "snapshot", lambda: {"sid-a": _record("agent-klabauter-57", "/sock/a.sock")})
    monkeypatch.setattr(hr, "self_record", lambda: None)
    with pytest.raises(CallerFacingValidationError, match="box"):
        _session_peer_roster({"box": "machine-a", "repo_root": "/repo/agent-klabauter"})


def test_result_states_its_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hr, "snapshot", lambda: {"sid-a": _record("agent-klabauter-57", "/sock/a.sock")})
    monkeypatch.setattr(hr, "self_record", lambda: None)
    result = _session_peer_roster({})
    assert result["scope"] == "this box, local sessions only"
    assert result["rows"]


def test_registered_schema_accepts_only_repo_root() -> None:
    from coordinator_core import ipc
    from coordinator_core.ops import session_peer_roster  # noqa: F401  (registers the op)

    schema = ipc._PARAMS_SCHEMA["session.peer_roster"]
    assert schema["additionalProperties"] is False
    assert set(schema["properties"]) == {"repo_root"}


def test_empty_registry_yields_empty_rows_no_raise() -> None:
    result = _session_peer_roster({"repo_root": "/repo/agent-klabauter"})
    assert result == {"rows": []} or result["rows"] == []


def test_op_reads_no_process_argv_and_does_not_scan_the_external_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.session import host_session_registry as er
    from coordinator_core.session import peer_roster

    monkeypatch.setattr(hr, "snapshot", lambda: {"sid-a": _record("agent-klabauter-57", "/sock/a.sock")})
    monkeypatch.setattr(hr, "self_record", lambda: None)
    argv, scans = [], []
    monkeypatch.setattr(peer_roster, "_cmdline_of", lambda pid: argv.append(pid))
    monkeypatch.setattr(er, "snapshot", lambda *a, **k: scans.append(1) or {})
    result = _session_peer_roster({"repo_root": "/repo/agent-klabauter"})
    assert [r["session_id"] for r in result["rows"]] == ["sid-a"]
    assert argv == [] and scans == []
