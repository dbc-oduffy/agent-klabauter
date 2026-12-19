"""A same-box Grok send is confirmed locally; it never waits for a far ingest ack that no bridge will write."""
import importlib.util
import os
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location("unimatrix_send_grok_ack", Path(__file__).resolve().parents[1] / "unimatrix-send.py")
us = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(us)

LOCAL_GROK_REPLY = {"ok": True, "written": True, "msg_id": "m-local", "channel": "agent-inbox"}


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


def _send(monkeypatch, entries, resp, to):
    monkeypatch.setattr(us, "_session_entries", lambda: entries)
    monkeypatch.setattr(us, "_router", lambda: _FakeRouter(resp))
    return us.main(["--to", to, "nonce"])


def _local_grok(**extra):
    return {"name": "grok-example-retrieval-repo", "pid": os.getpid(), "sessionId": "peer-grok-example-retrieval-repo-1", "vendor": "grok",
            "unimatrixBox": "machine-a", **extra}


def test_a_same_box_grok_reply_is_not_sent_to_the_far_ack_wait(monkeypatch, capsys) -> None:
    rc = _send(monkeypatch, [_local_grok()], LOCAL_GROK_REPLY, "grok-example-retrieval-repo")
    cap = capsys.readouterr()
    assert "no far ingest ack" not in cap.err + cap.out
    assert rc == 0


def test_a_same_box_grok_inbox_ack_says_waiting_and_never_a_nudge(monkeypatch, capsys) -> None:
    rc = _send(monkeypatch, [_local_grok()], {**LOCAL_GROK_REPLY, "channel": "agent-inbox"}, "grok-example-retrieval-repo")
    out = capsys.readouterr().out
    assert out.startswith("queued, not seen for grok-example-retrieval-repo: m-local")
    assert "waiting" in out and "nudge" not in out
    assert rc == 0


def test_a_far_bridge_mirror_with_no_row_still_reports_unconfirmed(monkeypatch, capsys) -> None:
    mirror = _local_grok(name="grok-example-retrieval-repo.machine-a", unimatrixFarName="grok-example-retrieval-repo",
                         unimatrixRemote="example-operator@machine-a.local", macSocketPath="/tmp/s.sock")
    resp = {"ok": True, "written": True, "msg_id": "m-far", "wire_digest": "d" * 64, "reached": "grok-example-retrieval-repo.machine-a"}
    rc = _send(monkeypatch, [mirror], resp, "grok-example-retrieval-repo.machine-a")
    err = capsys.readouterr().err
    assert "no far ingest ack" in err
    assert "no matching deliveries.jsonl row for mirror name grok-example-retrieval-repo.machine-a" in err
    assert rc == 1


def _far_mirror():
    return _local_grok(name="grok-example-retrieval-repo.machine-a", unimatrixFarName="grok-example-retrieval-repo",
                       unimatrixRemote="example-operator@machine-a.local", macSocketPath="/tmp/s.sock")


def test_unconfirmed_names_a_missing_wire_digest(monkeypatch, capsys) -> None:
    resp = {"ok": True, "written": True, "msg_id": "m-far", "reached": "grok-example-retrieval-repo.machine-a"}
    rc = _send(monkeypatch, [_far_mirror()], resp, "grok-example-retrieval-repo.machine-a")
    err = capsys.readouterr().err
    assert "no wire digest in the router reply" in err and "msg_id m-far" in err
    assert rc == 1


def test_unconfirmed_names_a_missing_receipt(monkeypatch, capsys) -> None:
    assert "no receipt" in us._missing_evidence("m", {})
    assert "no receipt" not in us._missing_evidence("m", {"msg_id": "x"})
    assert "no receipt" not in us._missing_evidence("m", {"wire_digest": "d"})


def test_a_bounced_far_leg_is_undelivered_with_the_bounce_reason(monkeypatch, capsys, tmp_path) -> None:
    import json
    import time
    row = {"at": time.time() + 60, "msg_id": "m-far", "ok": False, "target": "grok-example-retrieval-repo.machine-a (pid 1)",
           "error": "not handed off: grok session is not listening for agent mail"}
    (tmp_path / "host" / "settings" / "unimatrix" / "deliveries.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
    resp = {"ok": True, "written": True, "msg_id": "m-far", "reached": "grok-example-retrieval-repo.machine-a"}
    rc = _send(monkeypatch, [_far_mirror()], resp, "grok-example-retrieval-repo.machine-a")
    cap = capsys.readouterr()
    assert "undelivered" in cap.err and "not listening for agent mail" in cap.err
    assert "delivered to" not in cap.out
    assert rc == 1
