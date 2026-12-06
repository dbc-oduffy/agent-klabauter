"""Behavior pins for the codex_tui registration probe against a fake WsClient."""
import asyncio
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
SCRIPT = BIN / "codex-tui-registration-probe.py"
_spec = importlib.util.spec_from_file_location("codex_tui_registration_probe", SCRIPT)
probe = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(probe)
pcx = probe.load_sibling("unimatrix-peer-codex")

pytestmark = [pytest.mark.complete]

THREAD = "01a24654-9734-71c3-8431-e363fc4c0107"
CONNECTED = {"data": [{"name": "codex_tui", "runtimeStatus": "connected", "httpOrigin": "http://127.0.0.1:50717"}]}


class FakeWs:
    def __init__(self, reply, calls):
        self.reply, self.calls = reply, calls

    async def call(self, method, params, timeout=None):
        self.calls.append((method, params))
        return self.reply if method == "mcpServerStatus/list" else {}

    async def send(self, _):
        pass

    async def close(self):
        pass


def fake_connect(monkeypatch, reply, calls):
    async def connect(sock, **kwargs):
        assert kwargs == {"path": "/rpc"}
        calls.append(("connect", sock))
        return FakeWs(reply, calls)

    monkeypatch.setattr(pcx.WsClient, "connect", connect)


def test_connected_registration_reports_origin(monkeypatch):
    calls = []
    fake_connect(monkeypatch, CONNECTED, calls)
    assert asyncio.run(probe.probe("/s", THREAD, pcx=pcx)) == (0, "connected http://127.0.0.1:50717")
    assert ("mcpServerStatus/list", {"threadId": THREAD, "serverName": "codex_tui"}) in calls


@pytest.mark.parametrize("reply", [
    {"data": []},
    {"data": [{"name": "codex_tui", "runtimeStatus": "starting", "httpOrigin": "http://127.0.0.1:50717"}]},
    {"data": [{"name": "codex_tui", "runtimeStatus": "connected", "httpOrigin": "http://10.0.0.5:50717"}]},
])
def test_no_connected_loopback_registration_is_absent(monkeypatch, reply):
    fake_connect(monkeypatch, reply, [])
    assert asyncio.run(probe.probe("/s", THREAD, pcx=pcx)) == (1, "absent")


def test_unreachable_socket_exits_2(monkeypatch):
    async def connect(sock, **kwargs):
        raise FileNotFoundError("no socket")

    monkeypatch.setattr(pcx.WsClient, "connect", connect)
    code, line = asyncio.run(probe.probe("/missing", THREAD, pcx=pcx))
    assert code == 2 and line.startswith("unreachable: ")


def test_raw_prints_reply_then_verdict(monkeypatch, capsys):
    fake_connect(monkeypatch, CONNECTED, [])
    monkeypatch.setattr(probe, "load_sibling", lambda name: pcx)
    assert probe.main(["--sock", "/s", "--raw", THREAD]) == 0
    out = capsys.readouterr().out
    assert json.loads(out[:out.rindex("connected")]) == CONNECTED
    assert out.rstrip().endswith("connected http://127.0.0.1:50717")


def test_sock_defaults_to_peer_socket_path(monkeypatch, capsys):
    calls = []
    fake_connect(monkeypatch, {"data": []}, calls)
    monkeypatch.setattr(probe, "load_sibling", lambda name: pcx)
    monkeypatch.setattr(pcx, "socket_path", lambda: "/default.sock")
    assert probe.main([THREAD]) == 1
    assert ("connect", "/default.sock") in calls
    assert capsys.readouterr().out.strip() == "absent"


def test_help_exits_zero():
    done = subprocess.run([sys.executable, str(SCRIPT), "--help"], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0 and "codex_tui" in done.stdout
