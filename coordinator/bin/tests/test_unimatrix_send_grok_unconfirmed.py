"""A claude-to-grok send whose delivery leg is dead or unconfirmed never prints plain `sent to`."""
import importlib.util
import os
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location("unimatrix_send_grok_unconfirmed", Path(__file__).resolve().parents[1] / "unimatrix-send.py")
us = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(us)


class _FakeRouter:
    ROUTER_ENDPOINT_SEED = "x"

    def __init__(self, resp) -> None:
        self.resp = resp

    def endpoint_path(self, seed, d=None) -> str:
        return "ctl"

    def request_line(self, ctl, req):
        return self.resp


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for key, sub in (("CLAUDE_CONFIG_DIR", "claude"), ("VIBE_HOME", "vibe"), ("COORDINATOR_SETTINGS_HOME", "settings"),
                     ("XDG_DATA_HOME", "xdg")):
        monkeypatch.setenv(key, str(tmp_path / "host" / sub))
    (tmp_path / "host" / "settings" / "unimatrix").mkdir(parents=True)
    (tmp_path / "host" / "settings" / "unimatrix" / "deliveries.jsonl").write_text("", encoding="utf-8")
    monkeypatch.setattr(us, "RELAY_SETTLE_SECONDS", 0)
    monkeypatch.setattr(us, "own_target", lambda: "sender-target")
    monkeypatch.setattr(us, "own_session_name", lambda *a, **k: "")


def _send(monkeypatch, resp):
    entry = {"name": "grok-example-retrieval-repo", "pid": os.getpid(), "sessionId": "peer-grok-example-retrieval-repo-1", "vendor": "grok",
             "unimatrixBox": "machine-a"}
    monkeypatch.setattr(us, "_session_entries", lambda: [entry])
    monkeypatch.setattr(us, "_router", lambda: _FakeRouter(resp))
    return us.main(["--to", "grok-example-retrieval-repo", "nonce"])


def test_a_grok_agent_inbox_ack_prints_queued_unconfirmed_not_sent(monkeypatch, capsys) -> None:
    rc = _send(monkeypatch, {"ok": True, "written": True, "msg_id": "m-1", "channel": "agent-inbox"})
    out = capsys.readouterr().out
    assert out.startswith("queued, unconfirmed for grok-example-retrieval-repo: m-1")
    assert "sent to" not in out
    assert rc == 0


def test_a_grok_queued_reply_prints_queued_not_sent(monkeypatch, capsys) -> None:
    rc = _send(monkeypatch, {"ok": True, "queued": True, "msg_id": "m-2", "delivers_on": "next-prompt"})
    out = capsys.readouterr().out
    assert out.startswith("queued for grok-example-retrieval-repo")
    assert "sent to" not in out
    assert rc == 0


def test_a_non_inbox_written_reply_still_prints_sent(monkeypatch, capsys) -> None:
    rc = _send(monkeypatch, {"ok": True, "written": True, "msg_id": "m-3"})
    assert capsys.readouterr().out.startswith("sent to grok-example-retrieval-repo")
    assert rc == 0
