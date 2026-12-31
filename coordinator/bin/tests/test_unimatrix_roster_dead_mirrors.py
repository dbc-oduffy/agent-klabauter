"""A bridged mirror row whose far session is gone is reaped, so a listing shows only live sessions."""
import importlib.util
import json
import os
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.usefixtures("ssh_reaches_no_box")

BIN = Path(__file__).resolve().parents[1]
FAR_SOCK = "/tmp/cc-socks/cc-msg-086bf13a2ac11a310327603bcc2288c5.sock"
REMOTE = "example-operator@192.168.0.174"
DEAD = "codex-agent-klabauter.192.168.0.174"
LIVE = "codex-example-retrieval-repo.192.168.0.174"


def load(filename, modname):
    spec = importlib.util.spec_from_file_location(modname, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def roster(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    mod = load("unimatrix-roster.py", "unimatrix_roster_dead")
    sess = tmp_path / "sessions"
    sess.mkdir()
    monkeypatch.setattr(mod, "sessions_dir", lambda: str(sess))
    # The real /tmp/cc-socks holds every live peer's socket: main() reaps there.
    socks = tmp_path / "socks"
    socks.mkdir()
    monkeypatch.setattr(mod, "LOOPBACK_SOCKS", str(socks))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    mod.killed = []
    monkeypatch.setattr(mod, "tree_kill_many", lambda pids: mod.killed.extend(pids))
    # The post-reap SIGKILL of a survivor must never reach a real pid: the "own bridge" rows record os.getpid().
    monkeypatch.setattr(mod, "_signal_pid", lambda pid, sig: None)
    mod.sess = sess
    return mod


def put(roster, pid, name, stamped, supervisor_alive: bool = True, **fields):
    """A bridged mirror row whose bridge is `pid`; `stamped` says the far row was seen lately."""
    me = os.getpid()
    row = {"pid": pid, "name": name, "vendor": "codex", "status": "idle", "macSocketPath": FAR_SOCK,
           "unimatrixRemote": REMOTE, "procStart": roster.proc_start(me) if pid == me else "gone"}
    if supervisor_alive:
        row.update(unimatrixRosterPid=me, unimatrixRosterProcStart=roster.proc_start(me))
    if stamped:
        row.update(roster.far_seen_fields())
    row.update(fields)
    (roster.sess / f"{pid}.json").write_text(json.dumps(row), encoding="utf-8")
    return row


def names(roster):
    return sorted(json.loads(p.read_text())["name"] for p in roster.sess.glob("*.json"))


def test_unstamped_mirror_is_unlisted_and_a_stamped_one_is_listed(roster) -> None:
    dead = put(roster, 999971, DEAD, stamped=False)
    live = put(roster, os.getpid(), LIVE, stamped=True)
    assert roster.mirror_unbacked(dead) and not roster.entry_listed(dead)
    assert not roster.mirror_unbacked(live)


def test_failed_poll_reaps_an_unconfirmed_mirror_its_own_bridge_included(roster) -> None:
    me = os.getpid()
    put(roster, me, DEAD, stamped=False)
    put(roster, 999972, LIVE, stamped=True)
    lines = []
    roster.reap_orphaned_mirrors(REMOTE, lines.append, unbacked=True)
    assert names(roster) == [LIVE]
    assert roster.killed == [me]
    assert len(lines) == 1 and DEAD in lines[0]


def test_after_a_successful_poll_the_callers_own_bridge_is_spared(roster) -> None:
    me = os.getpid()
    put(roster, me, DEAD, stamped=False)
    roster.reap_orphaned_mirrors(REMOTE, lambda m: None, unbacked=True, keep={me})
    assert names(roster) == [DEAD] and roster.killed == []


@pytest.mark.parametrize("marker", [
    {"name": "unimatrix-transport-stale"},
    {"unimatrixMirrorName": "unimatrix-transport-stale"},
    {"sessionId": "peer-unimatrix-transport-stale"},
    {"session_id": "peer-unimatrix-transport-stale"},
    {"vendor": "transport"},
    {"unimatrixTransport": True},
])
def test_reap_removes_transport_mirror_and_retains_backed_reply_inbox(roster, tmp_path, marker):
    me = os.getpid()
    fields = {"name": "stale-mirror", "vendor": "claude", **marker}
    transport = fields.pop("name")
    inbox = "unimatrix-transport-inbox"
    put(roster, me, transport, stamped=True, macSocketPath=str(tmp_path / "transport.sock"), **fields)
    put(roster, 999975, inbox, stamped=True, vendor="claude",
        macSocketPath=str(tmp_path / "inbox.sock"), unimatrixReplyInbox=True)

    assert roster.reap_orphaned_mirrors(REMOTE, lambda _: None, unbacked=True) == [(me, transport)]
    assert names(roster) == [inbox]
    assert roster.killed == [me]


def test_main_reaps_unconfirmed_mirrors_while_the_far_link_is_down(roster, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    me = os.getpid()
    put(roster, me, DEAD, stamped=False)
    put(roster, 999973, LIVE, stamped=True)

    class Stop(Exception):
        pass

    def down(*a, **k):
        raise OSError("roster rc=255: down")

    def stop(_):
        raise Stop

    monkeypatch.setattr(roster, "fetch_roster", down)
    monkeypatch.setattr(roster, "inbound_names", lambda: set())
    monkeypatch.setattr(roster.time, "sleep", stop)
    with pytest.raises(Stop):
        roster.main([str(tmp_path / "roster.log"), "--remote", REMOTE, "--key", "k"])
    assert names(roster) == [LIVE]


def test_send_to_a_reaped_mirror_fails_loudly_naming_the_peer(roster, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    send = load("unimatrix-send.py", "unimatrix_send_dead")
    put(roster, 999974, DEAD, stamped=False)
    roster.reap_orphaned_mirrors(REMOTE, lambda m: None, unbacked=True)

    class Router:
        ROUTER_ENDPOINT_SEED = "seed"

        @staticmethod
        def endpoint_path(seed, directory) -> str:
            return "ctl"

        @staticmethod
        def request_line(ctl, req):
            if req["to"] in names(roster):
                return {"ok": True, "written": True}
            return {"ok": False, "error": f"no session named {req['to']}", "peers": names(roster)}

    monkeypatch.setattr(send, "_router", lambda: Router)
    monkeypatch.setattr(send, "_mirror_name", lambda n: "")
    assert send.main(["--to", DEAD, "hello", "there"]) == 1
    assert DEAD in capsys.readouterr().err


def _codex_peer(tmp_path, monkeypatch, **holder) -> None:
    home = tmp_path / "home"
    (home / "unimatrix").mkdir(parents=True, exist_ok=True)
    (home / "unimatrix" / "peers.json").write_text(
        json.dumps([{"name": "codex-x", "vendor": "codex", "target": "t-1", **holder}]), encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))


def _codex_face(roster, started_ago: int = 5000):
    return {"pid": os.getpid(), "procStart": roster.proc_start(os.getpid()), "name": "codex-x", "vendor": "codex",
            "sessionId": "peer-codex-x-9", "target": "t-1", "cwd": "/home/u",
            "startedAt": int((time.time() - started_ago) * 1000)}


def test_codex_peer_face_without_a_live_holder_is_unlisted_and_a_live_one_is_listed(roster, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _codex_peer(tmp_path, monkeypatch, codexPid=2_000_000_000)
    assert not roster.entry_listed(_codex_face(roster))
    _codex_peer(tmp_path, monkeypatch, codexPid=os.getpid())
    assert roster.entry_listed(_codex_face(roster))


def test_codex_peer_face_with_no_recorded_holder_is_unlisted_once_past_its_grace(roster, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _codex_peer(tmp_path, monkeypatch)
    assert not roster.entry_listed(_codex_face(roster, 5000))
    assert roster.entry_listed(_codex_face(roster, 5))


def test_far_codex_row_reported_holderless_and_an_unreporting_row_past_grace_are_not_mirrored(roster) -> None:
    def row(**extra):
        entry = {"messagingSocketPath": "/far/a.sock", "name": "codex-x", "vendor": "codex",
                 "startedAt": int((time.time() - 5000) * 1000), **extra}
        return {"entry": entry}
    assert roster.mirrorable([row(codexHolder="dead")], set(), set()) == {}
    assert roster.mirrorable([row(codexHolder="unknown")], set(), set()) == {}
    assert roster.mirrorable([row(codexHolder="live")], set(), set()) != {}
    assert roster.mirrorable([row()], set(), set()) == {}


class _Client:
    def __init__(self, rc):
        self.rc = rc

    def poll(self):
        return self.rc


@pytest.mark.parametrize("rc", [255, 1])
def test_mirror_state_is_never_up_for_a_nonzero_rc(rc: int) -> None:
    mod = load("unimatrix-mirror-all.py", "unimatrix_mirror_all_rc")
    saved = {k: dict(mod._STATE[k]) for k in ("rc", "retry_at")} | {"unsupported": mod._STATE["unsupported"]}
    try:
        mod._STATE["unsupported"] = False
        mod._STATE["retry_at"].clear()
        mod._STATE["rc"].clear()
        mod._STATE["rc"]["mistral-x"] = rc
        states = mod.mirror_states({"mistral-x": (1, _Client(None))}, {"mistral-x": {"pid": 1}})
        assert states["mistral-x"]["state"] != "up"
        assert states["mistral-x"]["rc"] == rc
        mod._STATE["rc"].clear()
        states = mod.mirror_states({"mistral-x": (1, _Client(None))}, {"mistral-x": {"pid": 1}})
        assert states["mistral-x"]["state"] == "up"
    finally:
        for k in ("rc", "retry_at"):
            mod._STATE[k].clear()
            mod._STATE[k].update(saved[k])
        mod._STATE["unsupported"] = saved["unsupported"]


def test_local_codex_face_exports_its_holder_state_and_a_mirror_identity_never_does(roster, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _codex_peer(tmp_path, monkeypatch, codexPid=2_000_000_000)
    face = _codex_face(roster)
    assert roster.session_identity(face)["codexHolder"] == "dead"
    assert "codexHolder" not in roster.mirror_identity(face, "me@box")
