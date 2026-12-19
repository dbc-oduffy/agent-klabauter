"""An idle Grok/Codex recipient's sender line says it will not wake (or that it was woken); other branches keep their words."""
import importlib.util
import os
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location("unimatrix_send_idle_wording", Path(__file__).resolve().parents[1] / "unimatrix-send.py")
us = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(us)

NOT_WAKING = "queued, this session will not wake until its next turn"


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


def _send(monkeypatch, resp, to="grok-a", entries=()):
    monkeypatch.setattr(us, "_session_entries", lambda: list(entries))
    monkeypatch.setattr(us, "_router", lambda: _FakeRouter(resp))
    return us.main(["--to", to, "nonce"])


def test_a_live_grok_queued_receipt_says_waiting_and_never_asks_for_a_nudge(monkeypatch, capsys) -> None:
    resp = {"ok": True, "queued": True, "msg_id": "m1", "custody": "/c/m1.json", "delivers_on": "next-prompt",
            "woke": {"woke": False, "reason": "session process live", "live": True}}
    assert _send(monkeypatch, resp) == 0
    out = capsys.readouterr().out
    assert "queued for grok-a: m1; waiting" in out
    assert "nudge" not in out and NOT_WAKING not in out and "handed to" not in out
    assert "next tool call" in out


def test_a_grok_queued_receipt_with_no_live_key_is_also_waiting(monkeypatch, capsys) -> None:
    resp = {"ok": True, "queued": True, "msg_id": "m1b", "custody": "/c/m1.json", "delivers_on": "next-prompt"}
    assert _send(monkeypatch, resp) == 0
    out = capsys.readouterr().out
    assert "waiting" in out and "nudge" not in out


def test_an_idle_grok_that_was_not_woken_still_asks_for_a_nudge(monkeypatch, capsys) -> None:
    resp = {"ok": True, "queued": True, "msg_id": "m1c", "delivers_on": "next-prompt", "idle": True,
            "woke": {"woke": False, "reason": "grok not found"}}
    assert _send(monkeypatch, resp) == 0
    out = capsys.readouterr().out
    assert "queued for grok-a: m1c; waiting" in out and "ask for a nudge" in out


def test_an_idle_receipt_not_woken_says_it_will_not_wake(monkeypatch, capsys) -> None:
    resp = {"ok": True, "queued": True, "msg_id": "m2", "idle": True, "woke": {"woke": False, "reason": "no grok binary"}}
    assert _send(monkeypatch, resp, to="codex-a") == 0
    out = capsys.readouterr().out
    assert f"queued for codex-a: m2; {NOT_WAKING}" in out and "woken" not in out


def test_an_idle_receipt_with_no_woke_key_says_it_will_not_wake(monkeypatch, capsys) -> None:
    assert _send(monkeypatch, {"ok": True, "queued": True, "msg_id": "m3", "idle": True}, to="codex-a") == 0
    assert NOT_WAKING in capsys.readouterr().out


def test_a_woken_receipt_names_the_vendor_and_pid_not_the_will_not_wake_words(monkeypatch, capsys) -> None:
    resp = {"ok": True, "queued": True, "msg_id": "m4", "custody": "/c/m4.json", "delivers_on": "next-prompt",
            "idle": True, "woke": {"woke": True, "pid": 4242}}
    assert _send(monkeypatch, resp) == 0
    out = capsys.readouterr().out
    assert "Grok woken (pid 4242)" in out and NOT_WAKING not in out


def test_a_woken_receipt_prefers_the_vendor_the_adapter_names(monkeypatch, capsys) -> None:
    resp = {"ok": True, "queued": True, "msg_id": "m5", "idle": True, "woke": {"woke": True, "pid": 7, "vendor": "codex"}}
    assert _send(monkeypatch, resp, to="codex-a") == 0
    assert "Codex woken (pid 7)" in capsys.readouterr().out


def test_a_queued_receipt_without_idle_or_next_prompt_keeps_its_bare_line(monkeypatch, capsys) -> None:
    assert _send(monkeypatch, {"ok": True, "queued": True, "msg_id": "m6", "custody": "/x"}, to="agy-local") == 0
    out = capsys.readouterr().out
    assert "queued for agy-local: m6" in out and NOT_WAKING not in out


def test_a_far_box_hand_off_still_reads_handed_to_the_box(monkeypatch, capsys) -> None:
    mirror = {"name": "grok-a.machine-a", "pid": os.getpid(), "sessionId": "peer-grok-a-1", "vendor": "grok",
              "unimatrixBox": "machine-a", "unimatrixFarName": "grok-a",
              "unimatrixRemote": "example-operator@machine-a.local", "macSocketPath": "/tmp/s.sock"}
    monkeypatch.setattr(us, "relay_outcome", lambda n, since, receipt: {"side": "mirror-out", "ok": True, "transport": "push"})
    resp = {"ok": True, "written": True, "msg_id": "mf", "wire_digest": "d" * 64, "reached": "grok-a.machine-a"}
    assert _send(monkeypatch, resp, to="grok-a.machine-a", entries=[mirror]) == 0
    out = capsys.readouterr().out
    assert "handed to grok-a.machine-a: mf" in out and NOT_WAKING not in out
