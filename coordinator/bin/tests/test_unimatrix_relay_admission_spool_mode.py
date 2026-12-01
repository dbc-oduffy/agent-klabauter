"""Behavior pins for the unimatrix relay `admission-spool <offset>` mode."""
import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.group_em import box_transport

pytestmark = pytest.mark.complete

RELAY = Path(__file__).resolve().parents[1] / "unimatrix-relay.py"


def load():
    spec = importlib.util.spec_from_file_location("unimatrix_relay_admission_spool", RELAY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_parse_accepts_admission_spool_with_a_decimal_offset_only():
    relay = load()
    assert relay.parse_mode("admission-spool 0") == ("admission-spool", 0)
    assert relay.parse_mode("admission-spool 123") == ("admission-spool", 123)
    assert "admission-spool" in relay.CAPABILITIES
    for bad in ("admission-spool", "admission-spool -1", "admission-spool x", "admission-spool 1 2", "admission-spool 1.5"):
        assert relay.parse_mode(bad) is None


def test_admission_spool_returns_the_reader_reply_and_passes_the_offset():
    seen = []
    reply = {"ok": True, "lines": ["a"], "next_offset": 2}
    assert load().admission_spool(7, read=lambda o: seen.append(o) or reply) == reply
    assert seen == [7]


def test_a_reader_exception_is_a_refusal_not_a_raise():
    def boom(offset):
        raise OSError("x")

    assert load().admission_spool(0, read=boom) == {"ok": False, "reason": "admission_spool_failed:OSError"}


def test_main_serves_the_mode(monkeypatch, capsys):
    relay = load()
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "admission-spool 0")
    monkeypatch.setattr("sys.argv", ["unimatrix-relay.py"])
    monkeypatch.setattr(relay, "admission_spool", lambda offset: {"ok": True, "lines": [], "next_offset": offset})
    with pytest.raises(SystemExit) as exc:
        relay.main()
    assert exc.value.code == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True, "lines": [], "next_offset": 0}


def test_read_admission_spool_names_a_far_relay_without_the_mode(monkeypatch):
    box = {"box_id": "b", "transport": {"kind": "ssh", "host": "mini", "relay_key": "/keys/k"}}
    monkeypatch.setattr(
        box_transport, "_deliver_via",
        lambda *a, **k: {"ok": False, "reason": "bad_reply", "unknown": True, "stderr": "usage: unimatrix-relay"},
    )
    res = box_transport.read_admission_spool(box, 0)
    assert res["ok"] is False and res["reason"] == "relay_mode_absent"


def test_read_admission_spool_never_raises_on_a_runner_that_raises(monkeypatch):
    def boom(*a, **k):
        raise TypeError("cannot unpack non-iterable NoneType object")

    monkeypatch.setattr(box_transport, "_deliver_via", boom)
    res = box_transport.read_admission_spool({"box_id": "b"}, 0)
    assert res["ok"] is False and res["reason"].startswith("admission_spool_read_failed:TypeError")
