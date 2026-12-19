"""An unconfirmed far send writes a pending row that `--status` later resolves to confirmed or failed from the far relay's receipts."""
import importlib.util
import json
import time
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location("unimatrix_send_unconfirmed", Path(__file__).resolve().parents[1] / "unimatrix-send.py")
us = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(us)

FAR = "grok-example.machine-a"
DIGEST = "d" * 64
RESP = {"ok": True, "written": True, "msg_id": "m-far", "wire_digest": DIGEST, "reached": FAR}
MIRROR = {"name": FAR, "pid": 1, "sessionId": "s-far", "vendor": "grok", "unimatrixBox": "machine-a",
          "unimatrixFarName": "grok-example", "unimatrixRemote": "op@machine-a.local", "macSocketPath": "/tmp/s.sock"}


class _FakeRouter:
    ROUTER_ENDPOINT_SEED = "x"

    def __init__(self, resp) -> None:
        self.resp = resp

    def endpoint_path(self, seed, d=None) -> str:
        return "ctl"

    def request_line(self, ctl, req):
        return self.resp


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    for key, sub in (("CLAUDE_CONFIG_DIR", "claude"), ("VIBE_HOME", "vibe"), ("COORDINATOR_SETTINGS_HOME", "settings"),
                     ("XDG_DATA_HOME", "xdg")):
        monkeypatch.setenv(key, str(tmp_path / "host" / sub))
    monkeypatch.setattr(us, "RELAY_SETTLE_SECONDS", 0)
    monkeypatch.setattr(us, "own_target", lambda: "sender-target")
    monkeypatch.setattr(us, "own_session_name", lambda *a, **k: "")
    monkeypatch.setattr(us, "_session_entries", lambda: [MIRROR])
    monkeypatch.setattr(us, "_router", lambda: _FakeRouter(RESP))
    return tmp_path / "host" / "settings" / "unimatrix" / "deliveries.jsonl"


def _journal(path):
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def _unconfirmed_send(capsys):
    assert us.main(["--to", FAR, "hi"]) == 1
    return capsys.readouterr().err


def _status(capsys, key="m-far"):
    assert us.main(["--status", key]) == 0
    return capsys.readouterr().out


def test_an_unconfirmed_send_names_status_and_writes_a_pending_row(capsys, _env) -> None:
    err = _unconfirmed_send(capsys)
    assert "check with:" in err and "--status m-far" in err and "`receipts" not in err
    (row,) = _journal(_env)
    assert row["kind"] == "far-confirm-pending" and row["msg_id"] == "m-far" and row["wire_digest"] == DIGEST
    assert row["box"] == "machine-a" and row["remote"] == "op@machine-a.local" and row["session_ref"] == "grok-example"
    assert isinstance(row["started"], float)


def test_a_send_without_a_wire_digest_keeps_the_hand_advice_and_writes_no_row(monkeypatch, capsys, _env) -> None:
    monkeypatch.setattr(us, "_router", lambda: _FakeRouter({k: v for k, v in RESP.items() if k != "wire_digest"}))
    err = _unconfirmed_send(capsys)
    assert "`receipts grok-example " in err and "--status" not in err
    assert _journal(_env) == []


def test_status_confirms_when_a_far_receipt_matches_the_wire_digest(monkeypatch, capsys, _env) -> None:
    _unconfirmed_send(capsys)
    seen = []
    monkeypatch.setattr(us, "_far_receipts", lambda remote, ref, since: seen.append((remote, ref, since)) or [{"digest": DIGEST, "at": 1}])
    out = _status(capsys)
    assert out.startswith("handed to machine-a") and "no app receipt" in out
    assert seen[0][:2] == ("op@machine-a.local", "grok-example")
    resolved = [r for r in _journal(_env) if r["kind"] == "far-confirm-resolved"]
    assert [r["outcome"] for r in resolved] == ["confirmed"] and resolved[0]["receipt"]["digest"] == DIGEST


def test_a_resolved_row_short_circuits_the_far_query(monkeypatch, capsys) -> None:
    _unconfirmed_send(capsys)
    monkeypatch.setattr(us, "_far_receipts", lambda *a: [{"digest": DIGEST}])
    _status(capsys)

    def boom(*a):
        raise AssertionError("the far relay was asked again")

    monkeypatch.setattr(us, "_far_receipts", boom)
    assert _status(capsys).startswith("handed to machine-a")


def test_no_matching_row_before_the_deadline_stays_unconfirmed(monkeypatch, capsys, _env) -> None:
    _unconfirmed_send(capsys)
    monkeypatch.setattr(us, "_far_receipts", lambda *a: [{"digest": "e" * 64}])
    assert _status(capsys).startswith("delivery unconfirmed")
    assert [r["kind"] for r in _journal(_env)] == ["far-confirm-pending"]


def test_no_matching_row_after_the_deadline_is_failed(monkeypatch, capsys, _env) -> None:
    _unconfirmed_send(capsys)
    monkeypatch.setattr(us, "_far_receipts", lambda *a: [])
    monkeypatch.setattr(us.time, "time", lambda real=time.time: real() + us.FAR_CONFIRM_DEADLINE_SECONDS + 5)
    out = _status(capsys)
    assert out.startswith("failed") and "not enqueued" in out
    assert _journal(_env)[-1]["outcome"] == "failed"


def test_a_far_query_that_cannot_run_is_never_confirmed_or_failed_even_past_the_deadline(monkeypatch, capsys, _env) -> None:
    _unconfirmed_send(capsys)
    monkeypatch.setattr(us, "_far_receipts", lambda *a: None)
    monkeypatch.setattr(us.time, "time", lambda real=time.time: real() + us.FAR_CONFIRM_DEADLINE_SECONDS + 5)
    assert _status(capsys).startswith("delivery unconfirmed")
    assert [r["kind"] for r in _journal(_env)] == ["far-confirm-pending"]


def test_status_by_wire_digest_resolves_the_same_row(monkeypatch, capsys) -> None:
    _unconfirmed_send(capsys)
    monkeypatch.setattr(us, "_far_receipts", lambda *a: [{"digest": DIGEST}])
    assert _status(capsys, DIGEST).startswith("handed to machine-a")
