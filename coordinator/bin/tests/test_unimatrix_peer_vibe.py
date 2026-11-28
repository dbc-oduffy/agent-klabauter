"""Behavior pins for the Vibe (Mistral) peer receive leg: adapter, facade and drain hook."""
import asyncio
import importlib.util
import io
import json
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))

from _unimatrix.adapters.base import HostAdapter  # noqa: E402
from _unimatrix.adapters.vibe import SPOOL_MAX_BYTES, VibeAdapter, drain, spool_append, spool_path  # noqa: E402

spec = importlib.util.spec_from_file_location("peer_vibe", BIN / "unimatrix-peer-vibe.py")
facade = importlib.util.module_from_spec(spec)
spec.loader.exec_module(facade)

spec = importlib.util.spec_from_file_location("vibe_drain", BIN / "unimatrix-vibe-hook-preagent-drain.py")
hook = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hook)

SID = "1f0e6d2e-8a41-4c66-9b2e-000000000002"


@pytest.fixture(autouse=True)
def _isolated_settings_home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))


def test_spool_append_drain_roundtrip(tmp_path):
    home = tmp_path / "settings"
    spool_append(SID, "hello", from_="agy-peer", settings_home=home)
    spool_append(SID, "second", from_="codex-peer", settings_home=home)
    path = spool_path(SID, home)
    assert path.is_file() and path.parent.name == "vibe-legs"
    msgs = drain(SID, home)
    assert [m["text"] for m in msgs] == ["hello", "second"]
    assert [m["from"] for m in msgs] == ["agy-peer", "codex-peer"]
    assert msgs[0]["ts"].endswith("Z")
    assert drain(SID, home) == []  # drain truncates
    assert path.read_text() == ""


def test_spool_append_rejects_empty_text(tmp_path):
    home = tmp_path / "settings"
    for text in ("", "   ", None):
        assert spool_append(SID, text, settings_home=home) == {"written": False, "reason": "empty"}
    assert drain(SID, home) == []


def test_drain_drops_malformed_lines_without_raising(tmp_path):
    home = tmp_path / "settings"
    path = spool_path(SID, home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("not-json\n{\"no_text\": 1}\n{\"text\": \"kept\"}\n\n")
    msgs = drain(SID, home)
    assert [m["text"] for m in msgs] == ["kept"]
    assert path.read_text() == ""


def test_overflow_keeps_newest_lines_and_drops_oldest(tmp_path, monkeypatch):
    import _unimatrix.adapters.vibe as vibe_mod
    monkeypatch.setattr(vibe_mod, "SPOOL_MAX_BYTES", 200)
    home = tmp_path / "settings"
    for i in range(6):
        spool_append(SID, f"message number {i} with some padding text", settings_home=home)
    msgs = drain(SID, home)
    texts = [m["text"] for m in msgs]
    assert texts and texts[-1] == "message number 5 with some padding text"
    assert all(len(json.dumps(m)) <= SPOOL_MAX_BYTES for m in msgs)


def test_vibe_adapter_satisfies_host_adapter_protocol():
    inst = VibeAdapter()
    assert isinstance(inst, HostAdapter)
    assert inst.vendor == "mistral"
    assert inst.discover_peers() == [] and inst.owned_endpoints() == set()


def test_adapter_deliver_writes_spool_and_receipts(tmp_path):
    home = tmp_path / "settings"
    receipt = asyncio.run(VibeAdapter().deliver({"target": SID}, "hi", from_="me"))
    assert receipt.startswith("[unimatrix-peer-vibe]") and SID in receipt
    assert [m["text"] for m in drain(SID, home)] == ["hi"]


def test_adapter_deliver_empty_text_fails_without_a_receipt():
    out = asyncio.run(VibeAdapter().deliver({"target": SID}, "   "))
    assert out.startswith("delivery failed:") and "empty" in out


def test_adapter_own_session_reads_vibe_session_id_env():
    assert VibeAdapter().own_session({"VIBE_SESSION_ID": SID}) == SID
    assert VibeAdapter().own_session({}) is None
    got = VibeAdapter().own_session()
    assert got is None or isinstance(got, str)


def test_facade_main_happy_path_prints_receipt(tmp_path, capsys):
    assert facade.main([SID, "via facade"]) == 0
    out = capsys.readouterr().out.strip()
    assert out.startswith("[unimatrix-peer-vibe]")
    assert [m["text"] for m in drain(SID, tmp_path / "settings")] == ["via facade"]


def test_facade_usage_error_on_wrong_arity():
    with pytest.raises(SystemExit, match="usage"):
        facade.main([SID])


def test_hook_pending_payload_yields_additional_context_with_all_messages(tmp_path):
    home = tmp_path / "settings"
    spool_append(SID, "first", from_="agy-peer", settings_home=home)
    spool_append(SID, "second", from_="codex-peer", settings_home=home)
    out = hook.drain_for_payload(json.dumps({"hook_event_name": "pre_agent", "session_id": SID}).encode())
    obj = json.loads(out)
    ctx = obj["hook_specific_output"]["additional_context"]
    assert obj["decision"] == "allow"
    assert "[unimatrix from agy-peer] first" in ctx and "[unimatrix from codex-peer] second" in ctx
    assert drain(SID, home) == []  # the hook drained the spool


def test_hook_empty_spool_prints_nothing(tmp_path):
    assert hook.drain_for_payload(json.dumps({"session_id": SID}).encode()) is None


def test_hook_malformed_stdin_fails_open(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["hook"])
    monkeypatch.setattr(sys, "stdin", io.StringIO("not-json"))
    assert hook.main() == 0
    assert capsys.readouterr().out == ""
