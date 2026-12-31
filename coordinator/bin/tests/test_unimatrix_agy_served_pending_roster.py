"""A spooled pending agy leg whose hook is running lists STATE live; one with no hook activity stays pending."""
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("unimatrix_send_served", BIN / "unimatrix-send.py")
us = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(us)

CONV_SERVED = "11111111-1111-4111-8111-111111111111"
CONV_QUIET = "22222222-2222-4222-8222-222222222222"
NAME_SERVED = "agy-repo-aaaaaaaaaa-on-testbox"
NAME_QUIET = "agy-repo-bbbbbbbbbb-on-testbox"


class _FakeRouter:
    ROUTER_ENDPOINT_SEED = "x"

    def __init__(self, resp):
        self.resp = resp

    def endpoint_path(self, seed, d=None):
        return "ctl"

    def request_line(self, ctl, req):
        return self.resp


@pytest.fixture
def home(monkeypatch, tmp_path):
    settings = tmp_path / "settings"
    (settings / "unimatrix" / "agy-legs").mkdir(parents=True)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setattr(us, "_session_entries", lambda: [])
    return settings


def _leg(home, conv, name, *, log_lines=(), agy_pid=None):
    proc = us._core_module("proc")
    pid = os.getpid() if agy_pid is None else agy_pid
    legs = home / "unimatrix" / "agy-legs"
    rec = {"mode": "pending", "spooled": True, "agy_pid": pid, "agy_proc_start": proc.proc_start(os.getpid()),
           "name": name, "conversation": conv}
    (legs / f"{conv}.json").write_text(json.dumps(rec), encoding="utf-8")
    if log_lines:
        (legs / f"{conv}.log").write_text("".join(f"12:00:00 {line}\n" for line in log_lines), encoding="utf-8")
    return rec


def _list_states(monkeypatch, capsys, names):
    agents = [{"name": n, "box": "testbox", "vendor": "agy", "this_box": True, "leg_mode": "pending"} for n in names]
    resp = {"ok": True, "peers": [], "reachable": list(names), "agents": agents}
    monkeypatch.setattr(us, "_router", lambda: _FakeRouter(resp))
    assert us.main(["--list"]) == 0
    rows = [ln.split("\t") for ln in capsys.readouterr().out.strip().split("\n")[1:] if "\t" in ln]
    return {r[0]: r[4] for r in rows}


def test_list_prints_live_for_a_hook_active_pending_leg_and_pending_for_a_quiet_twin(home, monkeypatch, capsys):
    _leg(home, CONV_SERVED, NAME_SERVED, log_lines=("hook PreInvocation", "hook PreToolUse"))
    _leg(home, CONV_QUIET, NAME_QUIET, log_lines=("drain 1 ids=x",))
    states = _list_states(monkeypatch, capsys, [NAME_SERVED, NAME_QUIET])
    assert states == {NAME_SERVED: "live", NAME_QUIET: "pending"}


def test_list_prints_live_for_a_pending_leg_that_has_only_run_pre_invocation(home, monkeypatch, capsys):
    _leg(home, CONV_SERVED, NAME_SERVED, log_lines=("hook PreInvocation",))
    assert _list_states(monkeypatch, capsys, [NAME_SERVED]) == {NAME_SERVED: "live"}


def test_list_keeps_pending_when_the_hook_line_exists_but_the_owner_is_dead(home, monkeypatch, capsys):
    _leg(home, CONV_SERVED, NAME_SERVED, log_lines=("hook PreToolUse",), agy_pid=2**22 + 12345)
    assert _list_states(monkeypatch, capsys, [NAME_SERVED]) == {NAME_SERVED: "pending"}


def test_list_keeps_pending_with_no_log_file(home, monkeypatch, capsys):
    _leg(home, CONV_SERVED, NAME_SERVED)
    assert _list_states(monkeypatch, capsys, [NAME_SERVED]) == {NAME_SERVED: "pending"}


def test_agy_pending_served_reads_the_leg_log_of_the_record_conversation(home):
    proc = us._core_module("proc")
    served = _leg(home, CONV_SERVED, NAME_SERVED, log_lines=("hook PreToolUse",))
    quiet = _leg(home, CONV_QUIET, NAME_QUIET, log_lines=("drain 1 ids=x",))
    assert proc.agy_pending_served(served, home) is True
    assert proc.agy_pending_served(quiet, home) is False
    assert proc.agy_pending_served({**served, "conversation": "../escape"}, home) is False
    assert proc.agy_pending_served({"mode": "live"}, home) is False


def test_agent_row_carries_leg_served_only_with_a_pending_leg_mode():
    sys.path.insert(0, str(BIN))
    try:
        from _unimatrix import protocol
    finally:
        sys.path.remove(str(BIN))
    base = {"name": "n", "unimatrixVendor": "agy", "unimatrixBox": "b"}
    pending = protocol.agent_row({**base, "leg_mode": "pending", "leg_served": True}, "b")
    assert pending["leg_mode"] == "pending" and pending["leg_served"] is True
    assert "leg_served" not in protocol.agent_row({**base, "leg_mode": "pending"}, "b")
    assert "leg_served" not in protocol.agent_row({**base, "leg_served": True}, "b")


def _projection_router(tmp_path, rows, pending_legs, *, faces=(), pending_faces=(), fd_unbound=()):
    spec = importlib.util.spec_from_file_location("unimatrix_peer_router_footer_projection",
                                                  BIN / "unimatrix-peer-router.py")
    pr = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pr)
    for sub in ("sessions", "eps", "state"):
        (tmp_path / sub).mkdir(exist_ok=True)

    async def adapter(peer, text):
        return text

    router = pr.Router([], sessions_dir=tmp_path / "sessions", state_dir=tmp_path / "state",
                       endpoint_dir=tmp_path / "eps", adapters={"agy": adapter}, legs_dir=tmp_path / "legs")
    router.pending_legs = pending_legs
    router.faces = {name: object() for name in faces}
    router.pending_faces = set(pending_faces)
    router.fd_unbound = set(fd_unbound)
    router.peer_readiness = lambda: {}
    router._host_session_snapshot = lambda *a, **k: ([], [])
    router.roster_rows = lambda *a, **k: ([r["name"] for r in rows], rows)
    return router


def _pending_row(name, **extra):
    return {"name": name, "box": "testbox", "vendor": "agy", "this_box": True, "leg_mode": "pending", **extra}


def test_footer_projection_publishes_the_conversation_of_a_live_pending_face_and_omits_unowned_legs(tmp_path):
    other = "33333333-3333-4333-8333-333333333333"
    rows = [_pending_row(NAME_SERVED), _pending_row(NAME_QUIET), _pending_row("agy-repo-cccccccccc-on-testbox"),
            _pending_row("agy-repo-dddddddddd-on-testbox", stale=True)]
    legs = {NAME_SERVED: {"name": NAME_SERVED, "vendor": "agy", "target": CONV_SERVED},
            NAME_QUIET: {"name": NAME_QUIET, "vendor": "agy", "target": CONV_QUIET},
            "agy-repo-dddddddddd-on-testbox": {"name": "agy-repo-dddddddddd-on-testbox", "vendor": "agy",
                                               "target": other}}
    router = _projection_router(tmp_path, rows, legs, faces=(NAME_SERVED,), pending_faces=(NAME_SERVED,))
    assert router._footer_route_projection() == {"agy": {CONV_SERVED: NAME_SERVED}}


def test_footer_projection_keeps_a_pending_leg_whose_face_could_not_bind_but_not_one_without_a_face(tmp_path):
    rows = [_pending_row(NAME_SERVED), _pending_row(NAME_QUIET)]
    legs = {NAME_SERVED: {"name": NAME_SERVED, "vendor": "agy", "target": CONV_SERVED},
            NAME_QUIET: {"name": NAME_QUIET, "vendor": "agy", "target": CONV_QUIET}}
    router = _projection_router(tmp_path, rows, legs, fd_unbound=(NAME_SERVED,))
    assert router._footer_route_projection() == {"agy": {CONV_SERVED: NAME_SERVED}}
