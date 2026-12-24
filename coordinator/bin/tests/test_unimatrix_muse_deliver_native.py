"""Muse deliver pushes through `muse session-message send` first; the receipt names the real delivery state."""
import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("unimatrix_send_c7", BIN / "unimatrix-send.py")
us = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(us)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(BIN))
    from _unimatrix.adapters import muse
    sid = str(uuid.uuid4())
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "native"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "coord"))
    monkeypatch.setenv("MUSE_SESSION_ID", sid)
    monkeypatch.setenv("MUSE_THREAD_ID", sid)
    record = muse._native_record(sid)
    record.parent.mkdir(parents=True)
    record.write_text(json.dumps({"schema_version": 1, "session_id": sid, "target_eligibility": "message_capable",
                                  "process_generation_hint": f"pid={os.getpid()}"}))
    state = {"accept": True, "calls": []}

    def run(argv, **kwargs):
        state["calls"].append((argv, kwargs))
        if argv[1:2] == ["sessions"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps({"sessions": [{"sessionId": sid, "openedBy": "tui"}]}))
        if state["accept"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps(
                {"status": "accepted", "target_verification": "verified_linux_registered_process"}))
        return subprocess.CompletedProcess(argv, 1, json.dumps({"status": "refused"}))

    monkeypatch.setenv("MUSE_BIN", sys.executable)
    monkeypatch.setattr(muse.subprocess, "run", run)
    return muse, sid, state


def enroll(muse, sid):
    muse.handle_hook({"hook_event_name": "SessionStart", "session_id": sid}, lambda out: None)


def send(muse, sid, text="nonce"):
    return asyncio.run(muse.deliver({"target": sid, "source_name": "codex.box"}, text))


def test_accepted_native_send_is_delivered_native_with_body_on_stdin(env):
    muse, sid, state = env
    enroll(muse, sid)
    receipt = send(muse, sid)
    argv, kwargs = [c for c in state["calls"] if c[0][1:2] == ["session-message"]][0]
    assert argv[1:] == ["session-message", "send", "--target", sid, "--json"]
    assert kwargs["input"] == b"[unimatrix from codex.box] nonce"
    assert receipt["delivery_state"] == "delivered-native" and receipt["written"] is True
    assert receipt["target_verification"] == "verified_linux_registered_process"
    assert not (muse._legs() / f"{sid}.queue").exists()


def test_refused_native_send_falls_back_to_queue_with_custody(env):
    muse, sid, state = env
    enroll(muse, sid)
    state["accept"] = False
    receipt = send(muse, sid)
    assert receipt["delivery_state"] == "queued-until-next-turn" and receipt["queued"] is True
    assert receipt["custody"] and Path(receipt["custody"]).is_file()
    assert (muse._legs() / f"{sid}.queue").is_file()
    assert "refused" in receipt["native_refused"]


def test_hooks_not_live_and_native_refused_is_not_receiving(env):
    muse, sid, state = env
    state["accept"] = False
    reply = send(muse, sid)
    assert isinstance(reply, str) and reply.startswith("not handed off: not-receiving")
    assert "not enrolled" in reply


def test_native_accepted_without_hooks_still_delivers(env):
    muse, sid, state = env
    assert send(muse, sid)["delivery_state"] == "delivered-native"


def test_non_accepted_status_is_a_refusal_even_on_exit_zero(env, monkeypatch):
    muse, sid, state = env
    enroll(muse, sid)
    monkeypatch.setattr(muse.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(
        argv, 0, json.dumps({"status": "pending"})))
    assert send(muse, sid)["delivery_state"] == "queued-until-next-turn"


class _Router:
    ROUTER_ENDPOINT_SEED = "x"

    def __init__(self, resp):
        self.resp = resp

    def endpoint_path(self, seed, d=None):
        return "ctl"

    def request_line(self, ctl, req):
        return self.resp


def _send(monkeypatch, resp, to, relay=None):
    monkeypatch.setattr(us, "_router", lambda: _Router(resp))
    if relay is not None:
        monkeypatch.setattr(us, "_mirror_name", lambda n: n)
        monkeypatch.setattr(us, "relay_outcome", lambda n, since, receipt: relay)
    return us.main(["--to", to, "hi"])


@pytest.mark.parametrize("resp", [
    {"ok": True, "written": True, "msg_id": "m", "delivery_state": "delivered-native"},
    {"ok": True, "written": True, "msg_id": "m"},
])
def test_local_muse_send_never_says_reached_and_names_state(monkeypatch, capsys, resp):
    rc = _send(monkeypatch, {**resp, "reached": "muse-abcdef12", "reached_box": "gipsy"}, "muse-abcdef12")
    out = capsys.readouterr().out
    assert rc == 0 and "reached" not in out
    assert ("handed to muse-abcdef12" if "delivery_state" in resp else "delivery state not reported") in out


def test_cross_box_ssh_muse_send_never_says_reached(monkeypatch, capsys):
    rc = _send(monkeypatch, {"ok": True, "written": True, "msg_id": "m", "reached": "muse-01a2319b.gipsy",
                             "reached_box": "gipsy"}, "muse-01a2319b.gipsy",
               relay={"ok": True, "box": "gipsy", "transport": "ssh", "injected": True, "reached_session": "s1"})
    out = capsys.readouterr().out
    assert rc == 0 and "reached" not in out and "delivery state not reported" in out
    assert "[box gipsy, transport ssh]" in out


def test_queued_muse_receipt_names_next_prompt_delivery_and_custody(monkeypatch, capsys):
    rc = _send(monkeypatch, {"ok": True, "queued": True, "msg_id": "m", "delivers_on": "next-prompt",
                             "custody": "/c/m.queued", "delivery_state": "queued-until-next-turn"}, "muse-abc")
    out = capsys.readouterr().out
    assert rc == 0 and "queued, not seen for muse-abc" in out and "next prompt" in out and "/c/m.queued" in out and "reached" not in out


def test_non_muse_cross_box_send_keeps_its_reached_note(monkeypatch, capsys):
    rc = _send(monkeypatch, {"ok": True, "written": True, "msg_id": "m", "reached": "fe", "reached_box": "machine-a"},
               "fe", relay={"ok": True, "box": "machine-a", "transport": "ssh", "injected": True, "reached_session": "s1"})
    assert rc == 0 and "handed to fe: m (handed to fe on machine-a)" in capsys.readouterr().out


def test_queued_path_delay_is_bound_to_the_next_prompt_hook(env, capsys):
    """A queued message sits untouched until the UserPromptSubmit hook drains it: delay = idle time to next turn."""
    muse, sid, state = env
    enroll(muse, sid)
    state["accept"] = False
    receipt = send(muse, sid)
    drained = []
    muse.handle_hook({"hook_event_name": "SessionStart", "session_id": sid}, drained.append)
    assert not drained and (muse._legs() / f"{sid}.queue").is_file()
    muse.handle_hook({"hook_event_name": "UserPromptSubmit", "session_id": sid}, drained.append)
    assert drained and "nonce" in json.dumps(drained)
    assert (muse._custody_dir() / f"{receipt['msg_id']}.delivered").is_file()
    assert not (muse._legs() / f"{sid}.queue").exists()


def test_custody_reaping_preserves_undelivered_records(env, monkeypatch):
    muse, _, _ = env
    monkeypatch.setattr(muse, "CUSTODY_MAX_FILES", 2)
    custody = muse._custody_dir()
    names = ("old.stranded", "old.queued", "old.delivered", "old.retired",
             "new.delivered", "new.retired")
    for index, name in enumerate(names):
        path = custody / name
        path.write_text(name, encoding="utf-8")
        os.utime(path, (100 + index * 10, 100 + index * 10))
        if name == "old.retired":
            assert {p.name for p in muse._custody_dir().iterdir()} == set(names[:4])

    assert {p.name for p in muse._custody_dir().iterdir()} == {
        "old.stranded", "old.queued", "new.delivered", "new.retired",
    }
    for name in ("old.stranded", "old.queued"):
        assert (custody / name).read_text(encoding="utf-8") == name


def test_cross_box_muse_prefix_send_is_worded_by_delivery_state_from_the_far_row(monkeypatch, capsys):
    rc = _send(monkeypatch, {"ok": True, "written": True, "msg_id": "m", "reached": "muse-01a2319b.gipsy",
                             "reached_box": "gipsy"}, "muse-01a2319b.gipsy",
               relay={"ok": True, "box": "gipsy", "transport": "ssh", "injected": True, "reached_session": "s1",
                      "delivery_state": "delivered-native"})
    out = capsys.readouterr().out
    assert rc == 0 and "handed to muse-01a2319b.gipsy: m" in out
    assert "reached" not in out and "not reported" not in out


def test_a_far_row_that_refused_the_muse_push_stays_a_refusal_with_exit_one(monkeypatch, capsys):
    rc = _send(monkeypatch, {"ok": True, "written": True, "msg_id": "m", "reached": "muse-01a2319b.gipsy"},
               "muse-01a2319b.gipsy",
               relay={"ok": False, "error": "relay: not handed off: not-receiving: Muse root is not enrolled"})
    cap = capsys.readouterr()
    assert rc == 1 and cap.err.startswith("undelivered:") and "delivered-native" not in cap.out


def test_muse_route_pattern_takes_a_full_uuid_or_an_eight_hex_prefix_only():
    for ok in ("muse-01a2319b", "muse-01a2319b.gipsy", "muse-01a2319b-0000-4000-8000-000000000001.gipsy"):
        assert us._MUSE_ROUTE.match(ok)
    for bad in ("muse-01a2319", "muse-01a2319bc", "xmuse-01a2319b", "muse-01a2319b-0000"):
        assert not us._MUSE_ROUTE.match(bad)


def test_native_send_finds_the_binary_in_home_local_bin_under_a_bare_service_path(env, monkeypatch, tmp_path):
    muse, sid, state = env
    home = tmp_path / "home"
    binary = home / ".local" / "bin" / "muse"
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\n")
    monkeypatch.delenv("MUSE_BIN", raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
    receipt = muse._native_send({"target": sid, "source_name": "codex.box"}, "hi")
    assert isinstance(receipt, dict) and receipt["delivery_state"] == "delivered-native"
    assert state["calls"][0][0][0] == str(binary)


def test_unresolved_binary_refusal_names_the_rungs_tried(env, monkeypatch, tmp_path):
    muse, sid, state = env
    monkeypatch.delenv("MUSE_BIN", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))
    monkeypatch.setenv("PATH", str(tmp_path / "nowhere"))
    reason = muse._native_send({"target": sid, "source_name": "codex.box"}, "hi")
    assert isinstance(reason, str) and reason.startswith("muse CLI not found")
    assert "MUSE_BIN env var" in reason and "~/.local/bin/muse" in reason and not state["calls"]


def test_verified_root_resolves_the_binary_through_the_resolver(env, monkeypatch):
    muse, sid, state = env
    assert muse._verified_root(sid, os.getpid()) is True
    assert state["calls"][0][0][0] == sys.executable
