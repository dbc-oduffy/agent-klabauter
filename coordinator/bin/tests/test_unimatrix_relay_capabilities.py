"""Behavior pins for the unimatrix relay `capabilities` verb."""
import importlib.util
import io
import json
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

RELAY = Path(__file__).resolve().parents[1] / "unimatrix-relay.py"


def load():
    spec = importlib.util.spec_from_file_location("unimatrix_relay_capabilities", RELAY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


R = load()


def test_parse_mode_accepts_bare_capabilities_only():
    assert R.parse_mode("capabilities") == ("capabilities", None)
    assert R.parse_mode("capabilities extra") is None


def test_main_prints_capabilities_and_sha(monkeypatch, capsys):
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "capabilities")
    monkeypatch.setattr("sys.argv", ["unimatrix-relay.py"])
    R.main()
    reply = json.loads(capsys.readouterr().out)
    assert reply["ok"] is True
    assert reply["relay_sha"] == R.relay_sha()
    assert reply["capabilities"] == R.CAPABILITIES
    assert "capabilities" in reply["capabilities"]
    assert reply["handover"] == 1
    assert "handover" not in R.CAPABILITIES and R.parse_mode("handover") is None


def test_capabilities_include_inbox_pipe():
    assert "inbox-pipe" in R.CAPABILITIES


def test_every_roster_row_carries_the_capabilities_beside_relay_sha(monkeypatch, capsys):
    import types
    monkeypatch.setattr(R, "engine_fields", lambda: {})
    monkeypatch.setattr(R, "load_roster", lambda: types.SimpleNamespace(session_identity=lambda d: {}))
    monkeypatch.setattr(R, "entries", lambda: iter([(1, {"name": "local-1", "pid": 1}, "1.k.key")]))
    monkeypatch.setattr(R, "codex_export_refused", lambda d, cache: False)
    monkeypatch.setattr(R, "_daemon_entries", lambda physical: [])
    monkeypatch.setattr(R, "_attest_rows", lambda rows, inbox_rows, *_: None)
    R.roster()
    row = json.loads(capsys.readouterr().out.splitlines()[0])
    assert row["capabilities"] == R.CAPABILITIES and row["relay_sha"] == R.relay_sha()


def test_every_listed_capability_is_a_parse_mode_verb():
    probes = {"roster": "roster", "source": "source", "specs": "specs", "capabilities": "capabilities",
              "send": "send 1", "send-batch": "send-batch 1", "inbox-mux": "inbox-mux",
              "inbox": "inbox abc", "reply-inbox": "reply-inbox abc",
              "membership": "membership get", "keypin": "keypin abc", "revoke": "revoke abc",
              "freshness": "freshness", "reap-scratch": "reap-scratch"}
    assert "roster-mirrors" in R.CAPABILITIES and R.parse_mode("roster --mirrors") == ("roster", "mirrors")
    for verb, cmd in probes.items():
        assert verb in R.CAPABILITIES
        parsed = R.parse_mode(cmd)
        assert parsed is not None and parsed[0] == verb, cmd
