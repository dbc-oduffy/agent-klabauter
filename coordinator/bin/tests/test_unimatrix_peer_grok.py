"""Behavior pins for the unimatrix grok peer: registry discovery and the cwd-pinned headless resume."""
import asyncio
import contextvars
import importlib.util
import json
import os
import re
import socket
import subprocess
import tempfile
import threading
from pathlib import Path

import pytest
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from subprocess import CompletedProcess

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("unimatrix_peer_grok", BIN / "unimatrix-peer-grok.py")
pg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pg)

SID = "01a1c000-0000-7000-8000-00000000c0c0"


@pytest.fixture(autouse=True)
def _live_grok_rows_are_roots(monkeypatch):
    """grok's summary.json names each fixture session a root, which session_role requires before a row enrolls."""
    import sys
    sys.path.insert(0, str(BIN))
    from _unimatrix.adapters import grok
    monkeypatch.setattr(grok, "native_session_kind", lambda *a, **k: "headless")


def load_script(filename):
    spec = importlib.util.spec_from_file_location(Path(filename).stem.replace("-", "_"), BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def registry(tmp_path, rows):
    (tmp_path / "active_sessions.json").write_text(json.dumps(rows), encoding="utf-8")
    return tmp_path


def box():
    return pg._clean(pg._contract().box_id(socket.gethostname()))


@pytest.mark.parametrize("host", ["Machine-b.local", "machine-b", "Machine-b"])
def test_peer_name_suffix_is_one_box_across_hostname_spellings(monkeypatch: pytest.MonkeyPatch, host) -> None:
    monkeypatch.setattr(socket, "gethostname", lambda: host)
    assert pg.legacy_peer_name(SID, "/nowhere/myrepo") == "grok-myrepo-01a1c000-on-machine-b"


def test_peer_name_is_short_and_ordinal_past_the_first() -> None:
    assert pg.peer_name(SID, "/nowhere/myrepo") == f"grok-myrepo.{box()}"
    assert pg.peer_name(SID, "/nowhere/myrepo", 2) == f"grok-myrepo-2.{box()}"
    assert pg.peer_name(SID, "/nowhere/myrepo", 2, box_fn=lambda: "Mac-mini") == "grok-myrepo-2.Mac-mini"


def test_two_boxes_with_one_repo_get_distinct_names(tmp_path: Path) -> None:
    repo = tmp_path / "myrepo"
    (repo / ".git").mkdir(parents=True)
    home = registry(tmp_path, [{"session_id": SID, "pid": 1, "cwd": str(repo)}])
    here = pg.discover_peers(home, pid_alive=lambda pid: True, box_fn=lambda: "boxa")
    there = pg.discover_peers(home, pid_alive=lambda pid: True, box_fn=lambda: "boxb")
    assert [p["name"] for p in here] == ["grok-myrepo.boxa"]
    assert [p["name"] for p in there] == ["grok-myrepo.boxb"]
    assert here[0]["name"] != there[0]["name"]


def test_a_bare_held_name_is_adopted_with_the_box_suffix(tmp_path: Path) -> None:
    repo = tmp_path / "myrepo"
    repo.mkdir()
    home = registry(tmp_path, [{"session_id": SID, "pid": 1, "cwd": str(repo)}])
    for held in ("grok-myrepo-2", "grok-myrepo-2.boxa"):
        (peer,) = pg.discover_peers(home, pid_alive=lambda pid: True, box_fn=lambda: "boxa", held_names={SID: held})
        assert peer["name"] == "grok-myrepo-2.boxa" and "grok-myrepo-2" in peer["aliases"]


def test_live_entry_yields_named_grok_peer(tmp_path: Path) -> None:
    repo = tmp_path / "myrepo"
    (repo / ".git").mkdir(parents=True)
    sub = repo / "pkg"
    sub.mkdir()
    home = registry(tmp_path, [{"session_id": SID, "pid": 4242, "cwd": str(sub), "opened_at": "x"}])
    peers = pg.discover_peers(home, pid_alive=lambda pid: pid == 4242)
    assert peers == [{"name": f"grok-myrepo.{box()}", "vendor": "grok", "target": SID, "cwd": str(sub), "pid": 4242,
                      "aliases": ["grok-myrepo", f"grok-myrepo-01a1c000-on-{box()}"]}]


def test_two_live_rows_in_one_repo_are_ordered_by_process_birth(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "myrepo"
    (repo / ".git").mkdir(parents=True)
    other = "01a1c000-0000-7000-8000-00000000d1d1"
    home = registry(tmp_path, [{"session_id": SID, "pid": 11, "cwd": str(repo)},
                               {"session_id": other, "pid": 22, "cwd": str(repo)}])
    starts = {11: "900", 22: "100"}
    monkeypatch.setattr(pg._proc(), "proc_start", lambda pid: starts[pid])
    peers = {p["target"]: p["name"] for p in pg.discover_peers(home, pid_alive=lambda pid: True)}
    assert peers == {other: f"grok-myrepo.{box()}", SID: f"grok-myrepo-2.{box()}"}


def test_unreadable_process_start_sorts_last_and_is_not_dropped(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "myrepo"
    (repo / ".git").mkdir(parents=True)
    other = "01a1c000-0000-7000-8000-00000000d1d1"
    home = registry(tmp_path, [{"session_id": SID, "pid": 11, "cwd": str(repo)},
                               {"session_id": other, "pid": 22, "cwd": str(repo)}])

    def start(pid):
        if pid == 11:
            raise OSError("racing exit")
        return "5"

    monkeypatch.setattr(pg._proc(), "proc_start", start)
    peers = {p["target"]: p["name"] for p in pg.discover_peers(home, pid_alive=lambda pid: True)}
    assert peers == {other: f"grok-myrepo.{box()}", SID: f"grok-myrepo-2.{box()}"}


def test_rows_in_different_repos_each_take_the_bare_name(tmp_path: Path) -> None:
    for n in ("alpha", "beta"):
        (tmp_path / n / ".git").mkdir(parents=True)
    other = "01a1c000-0000-7000-8000-00000000d1d1"
    home = registry(tmp_path, [{"session_id": SID, "pid": 1, "cwd": str(tmp_path / "alpha")},
                               {"session_id": other, "pid": 2, "cwd": str(tmp_path / "beta")}])
    names = sorted(p["name"] for p in pg.discover_peers(home, pid_alive=lambda pid: True))
    assert names == [f"grok-alpha.{box()}", f"grok-beta.{box()}"]


def test_dead_pid_yields_no_peer(tmp_path: Path) -> None:
    home = registry(tmp_path, [{"session_id": SID, "pid": 4242, "cwd": str(tmp_path)}])
    assert pg.discover_peers(home, pid_alive=lambda pid: False) == []


@pytest.mark.parametrize("content", ["not json", "{}", "[1, 'x', {\"session_id\": 3}]",
                                     '[{"session_id": "a", "cwd": "/x", "pid": "9"}]'])
def test_malformed_registry_yields_no_peers(tmp_path: Path, content) -> None:
    (tmp_path / "active_sessions.json").write_text(content, encoding="utf-8")
    assert pg.discover_peers(tmp_path, pid_alive=lambda pid: True) == []


def test_absent_registry_yields_no_peers(tmp_path: Path) -> None:
    assert pg.discover_peers(tmp_path, pid_alive=lambda pid: True) == []


def test_taken_name_and_target_are_skipped(tmp_path: Path) -> None:
    home = registry(tmp_path, [{"session_id": SID, "pid": 1, "cwd": str(tmp_path)}])
    name, second, third = (pg.peer_name(SID, str(tmp_path), n) for n in (1, 2, 3))
    assert [p["name"] for p in pg.discover_peers(home, lambda p: True, taken_names={name})] == [second]
    assert [p["name"] for p in pg.discover_peers(home, lambda p: True, taken_names={name, second})] == [third]
    assert pg.discover_peers(home, lambda p: True, taken_targets={SID}) == []


def test_surviving_grok_keeps_its_allocated_name_when_a_new_sibling_arrives(tmp_path: Path) -> None:
    repo = tmp_path / "myrepo"
    repo.mkdir()
    other = "01a1c000-0000-7000-8000-00000000d1d1"
    home = registry(tmp_path, [{"session_id": SID, "pid": 11, "cwd": str(repo)},
                               {"session_id": other, "pid": 22, "cwd": str(repo)}])
    held = {SID: f"grok-myrepo-2.{box()}"}
    rows = pg.discover_peers(home, pid_alive=lambda pid: True, held_names=held)
    assert {p["target"]: p["name"] for p in rows} == {SID: f"grok-myrepo-2.{box()}", other: f"grok-myrepo.{box()}"}
    rows = pg.discover_peers(home, pid_alive=lambda pid: pid == 22, held_names=held)
    assert {p["target"]: p["name"] for p in rows} == {other: f"grok-myrepo.{box()}"}


def test_grok_home_honours_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GROK_HOME", str(tmp_path))
    assert pg.grok_home() == tmp_path


def test_adapter_has_no_headless_reply_path() -> None:
    for name in ("submit_peer_" + "turn", "grok_" + "turn", "parse_" + "reply"):
        assert not hasattr(pg, name), name
    assert callable(pg.wake) and callable(pg.resume_argv)


KEYSTROKE_PRIMITIVES = ("osascript", "send-keys", "send_keys", "tmux", "keystroke", "system events", "tiocsti",
                        "import pty", "pty.", "pexpect", "xdotool", "sendkeys", "writeconsoleinput")


def test_no_peer_adapter_or_router_types_into_a_tui() -> None:
    for path in sorted(BIN.glob("unimatrix-peer-*.py")):
        src = path.read_text(encoding="utf-8").lower()
        hits = [p for p in KEYSTROKE_PRIMITIVES if re.search(r"(?<![a-z0-9_])" + re.escape(p), src)]
        assert not hits, f"{path.name} carries keystroke injection: {hits}"


def test_router_refuses_a_grok_peer_without_cwd_instead_of_typing(tmp_path: Path) -> None:
    router_spec = importlib.util.spec_from_file_location("unimatrix_peer_router_x", BIN / "unimatrix-peer-router.py")
    router = importlib.util.module_from_spec(router_spec)
    router_spec.loader.exec_module(router)
    reply = asyncio.run(router.default_adapters()["grok"]({"target": SID, "vendor": "grok"}, "hi"))
    assert reply.startswith("not handed off:")


def test_own_session_matches_an_ancestor_pid_to_the_registry_pid(tmp_path: Path) -> None:
    home = registry(tmp_path, [{"session_id": SID, "pid": 100, "cwd": str(tmp_path)}])
    parents = {900: 500, 500: 100, 100: 1}
    peer = pg.own_session(home, pid_alive=lambda p: True, parent_of=parents.get, start=900)
    assert peer["target"] == SID and peer["name"] == pg.peer_name(SID, str(tmp_path))


def test_own_session_none_when_no_ancestor_is_a_registry_pid(tmp_path: Path) -> None:
    home = registry(tmp_path, [{"session_id": SID, "pid": 100, "cwd": str(tmp_path)}])
    parents = {900: 500, 500: 1}
    assert pg.own_session(home, pid_alive=lambda p: True, parent_of=parents.get, start=900) is None


def test_own_session_ignores_a_dead_registry_row_and_survives_a_parent_cycle(tmp_path: Path) -> None:
    home = registry(tmp_path, [{"session_id": SID, "pid": 100, "cwd": str(tmp_path)}])
    assert pg.own_session(home, pid_alive=lambda p: False, parent_of={900: 100}.get, start=900) is None
    live = registry(tmp_path, [{"session_id": SID, "pid": 7, "cwd": str(tmp_path)}])
    assert pg.own_session(live, pid_alive=lambda p: True, parent_of={900: 500, 500: 900}.get, start=900) is None


def test_own_session_empty_registry_never_walks_processes(tmp_path: Path) -> None:
    def boom(pid):
        raise AssertionError("walked")

    assert pg.own_session(registry(tmp_path, []), parent_of=boom, start=1) is None
    assert pg.own_session(tmp_path / "missing", parent_of=boom, start=1) is None


def test_real_parent_pid_finds_this_processes_parent() -> None:
    assert pg.parent_pid(os.getpid()) == os.getppid()


def _chunk(text):
    return json.dumps({"method": "session/update", "params": {"update": {
        "sessionUpdate": "user_message_chunk", "content": {"type": "text", "text": text}}}})


def test_peer_text_is_not_typed_and_not_resumed_as_the_user(tmp_path: Path) -> None:
    home = registry(tmp_path, [{"session_id": SID, "pid": 4242, "cwd": str(tmp_path), "tty": "/dev/ttys004"}])
    pg.mark_resumable(home, SID, str(tmp_path))

    def submit(tty, text):
        raise AssertionError("tty")

    def runner(argv, **kw):
        raise AssertionError("resume")

    result = asyncio.run(pg.deliver(SID, str(tmp_path), "hello from peer", home=home, binary="grok",
                                    runner=runner, is_live_grok=lambda pid: pid == 4242, submit=submit))
    assert result["queued"] is True and result["delivers_on"] == "next-prompt"
    assert Path(result["custody"]).is_file()


def test_marked_session_is_not_resumed_as_the_user(tmp_path: Path) -> None:
    cwd = str(tmp_path)
    home = registry(tmp_path, [{"session_id": SID, "pid": 4242, "cwd": cwd, "tty": "/dev/ttys004"}])
    pg.mark_resumable(home, SID, cwd)

    def submit(tty, text):
        raise AssertionError("tty submit")

    def runner(argv, **kw):
        raise AssertionError("resume")

    result = asyncio.run(pg.deliver(SID, cwd, "hello from peer", home=home, binary="grok",
                                    runner=runner, is_live_grok=lambda pid: pid == 4242, submit=submit))
    assert result["queued"] is True and Path(result["custody"]).is_file()


def test_stale_listener_socket_failure_keeps_the_file_and_returns_queued(tmp_path: Path) -> None:
    root = pg.inbox_root(tmp_path, SID)
    root.mkdir(parents=True)
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    dead_port = probe.getsockname()[1]
    probe.close()
    (root / "listener.json").write_text(json.dumps({"port": dead_port, "token": "t"}), encoding="utf-8")
    result = pg.post_agent_mail(tmp_path, SID, "survives a dead socket")
    assert result["queued"] is True and result["msg_id"] and result["delivers_on"] == "next-prompt"
    saved = json.loads(Path(result["custody"]).read_text(encoding="utf-8"))
    assert saved["text"] == "survives a dead socket" and saved["role"] == "agent"


def test_queued_file_drains_to_on_line_at_the_next_listener_start_and_is_never_deleted_before(tmp_path: Path) -> None:
    queued = pg.post_agent_mail(tmp_path, SID, "queued while bare")
    path = Path(queued["custody"])
    assert pg.post_agent_mail(tmp_path, SID, "second")["queued"] is True and path.is_file()
    seen = []
    inbox = pg.AgentInbox(tmp_path, SID, on_line=seen.append)
    inbox.start()
    try:
        assert sorted(seen) == sorted(["UNIMATRIX-AGENT-MAIL queued while bare", "UNIMATRIX-AGENT-MAIL second"])
        assert list((pg.inbox_root(tmp_path, SID) / "pending").glob("*.json")) == []
        assert pg.post_agent_mail(tmp_path, SID, "live")["written"] is True
    finally:
        inbox.stop()
    assert seen[-1] == "UNIMATRIX-AGENT-MAIL live"


def test_queued_file_drains_to_on_text_at_the_next_listener_start(tmp_path: Path) -> None:
    import threading
    pg.post_agent_mail(tmp_path, SID, "queued for a turn")
    got, seen = threading.Event(), []
    inbox = pg.AgentInbox(tmp_path, SID)
    inbox.on_text = lambda text: (seen.append(text), got.set())
    inbox.start()
    try:
        assert got.wait(20)
    finally:
        inbox.stop()
    assert seen == ["queued for a turn"]


def test_post_agent_mail_has_no_unlink_on_any_failure_path(tmp_path: Path, monkeypatch) -> None:
    unlinked = []
    real = Path.unlink
    monkeypatch.setattr(Path, "unlink", lambda self, *a, **k: (unlinked.append(self), real(self, *a, **k))[1])
    root = pg.inbox_root(tmp_path, SID)
    root.mkdir(parents=True)
    pg.post_agent_mail(tmp_path, SID, "no listener")
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)

    def refuse():
        conn, _ = listener.accept()
        conn.recv(256)
        conn.sendall(b"no\n")
        conn.close()

    t = threading.Thread(target=refuse, daemon=True)
    t.start()
    (root / "listener.json").write_text(
        json.dumps({"port": listener.getsockname()[1], "token": "t"}), encoding="utf-8")
    refused = pg.post_agent_mail(tmp_path, SID, "refused")
    t.join(5)
    listener.close()
    assert refused["queued"] is True
    assert unlinked == []
    assert len(list((root / "pending").glob("*.json"))) == 2


def test_delivery_keeps_legacy_timeout_keyword_and_positional_slots(tmp_path: Path, monkeypatch) -> None:
    cwd = str(tmp_path)
    home = registry(tmp_path, [{"session_id": SID, "pid": 4242, "cwd": cwd}])
    peer = {"target": SID, "cwd": cwd, "grok_home": home}
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "default-home"))
    posted = []

    def post(home, session_id, text):
        posted.append((home, session_id, text))
        return "received"

    def runner(*args, **kwargs):
        pytest.fail("inbox delivery spawned a process")

    monkeypatch.setattr(pg._grok(), "post_agent_mail", post)
    assert asyncio.run(pg.deliver(SID, cwd, "module keyword", timeout=1, home=home)) == "received"
    assert asyncio.run(pg.deliver(SID, cwd, "module positional", 1, "grok", runner, home)) == "received"
    adapter = pg.GrokAdapter()
    assert asyncio.run(adapter.deliver(peer, "adapter keyword", timeout=1)) == "received"
    assert asyncio.run(adapter.deliver({**peer, "grok_home": None}, "adapter positional",
                                       1, "grok", runner, home)) == "received"
    assert posted == [(home, SID, text) for text in (
        "module keyword", "module positional", "adapter keyword", "adapter positional",
    )]


def test_listening_session_receives_agent_mail_without_a_user_turn(tmp_path: Path) -> None:
    cwd = str(tmp_path)
    home = registry(tmp_path, [{"session_id": SID, "pid": 4242, "cwd": cwd, "tty": "/dev/ttys004"}])
    pg.mark_resumable(home, SID, cwd)
    seen = []
    inbox = pg.AgentInbox(home, SID, on_line=seen.append)
    inbox.start()
    try:
        result = asyncio.run(pg.deliver(SID, cwd, "[example-game-workbench-repo-fe] ping", home=home,
                                        binary="grok",
                                        runner=lambda *a, **k: (_ for _ in ()).throw(AssertionError("resume")),
                                        submit=lambda *a, **k: (_ for _ in ()).throw(AssertionError("tty"))))
    finally:
        inbox.stop()
    assert result["written"] is True and result["channel"] == "agent-inbox"
    assert seen == ["UNIMATRIX-AGENT-MAIL [example-game-workbench-repo-fe] ping"]
    assert list((home / "unimatrix-inbox" / SID / "pending").glob("*.json")) == []


def test_cli_returns_delivery_receipt_while_the_agent_turn_is_pending(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GROK_HOME", str(tmp_path))
    turn_started = threading.Event()
    release_turn = threading.Event()
    turn_finished = threading.Event()

    def handle(_):
        turn_started.set()
        release_turn.wait(2)
        turn_finished.set()

    inbox = pg.AgentInbox(tmp_path, SID)
    inbox.on_text = handle
    inbox.start()
    try:
        assert pg.main([SID, str(tmp_path), "peer request"]) == 0
        assert json.loads(capsys.readouterr().out)["written"] is True
        assert turn_started.wait(2)
        assert not turn_finished.is_set()
    finally:
        release_turn.set()
        inbox.stop()


@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_wrapped_mail_shows_sender_and_body_only(tmp_path: Path, monkeypatch, platform) -> None:
    router = load_script("unimatrix-peer-router.py")
    monkeypatch.setattr(router.sys, "platform", platform)
    wrapped = router.wrap_inbound("example-game-repo", "n0nce one fact\nsecond line")
    assert "From agent" in wrapped
    cwd = str(tmp_path)
    home = registry(tmp_path, [{"session_id": SID, "pid": 4242, "cwd": cwd, "tty": "/dev/ttys004"}])
    seen = []
    inbox = pg.AgentInbox(home, SID, on_line=seen.append)
    inbox.start()
    try:
        for _ in range(2):
            asyncio.run(pg.deliver(SID, cwd, wrapped, home=home, binary="grok"))
    finally:
        inbox.stop()
    line = "UNIMATRIX-AGENT-MAIL [example-game-repo] n0nce one fact\\nsecond line"
    assert seen == [line, line]


def test_shown_line_cuts_only_the_appended_trailer() -> None:
    quoted = "[a] see\n\nFrom agent b, not the PM. as quoted"
    assert pg.shown_line(quoted) == "UNIMATRIX-AGENT-MAIL [a] see\\n\\nFrom agent b, not the PM. as quoted"
    no_reply = "[cli] hi\n\nNo verified reply address; ask the sender to use native SendMessage."
    assert pg.shown_line(no_reply).endswith("native SendMessage.")


def test_stop_hook_blocks_only_a_finished_turn(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("GROK_SESSION_ID", raising=False)
    import importlib.util
    path = Path(__file__).resolve().parents[1] / "unimatrix-grok-stop.py"
    spec = importlib.util.spec_from_file_location("unimatrix_grok_stop", path)
    stop = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(stop)
    pg.append_shown(tmp_path, SID, "UNIMATRIX-AGENT-MAIL [example-game-repo] ping")
    assert stop.decide({"promptId": "p1", "session_id": SID}, home=tmp_path)["decision"] == "block"
    assert stop.decide({"promptId": "p2", "session_id": SID}, home=tmp_path) is None
    pg.append_shown(tmp_path, SID, "UNIMATRIX-AGENT-MAIL kept")
    assert stop.decide({"session_id": SID}, home=tmp_path) is None
    assert pg.take_shown(tmp_path, SID) == "UNIMATRIX-AGENT-MAIL kept"


def test_interleaved_held_mail_replies_to_each_origin_after_reconnect(tmp_path, monkeypatch):
    router = load_script("unimatrix-peer-router.py")
    sender = load_script("unimatrix-send.py")
    stop = load_script("unimatrix-grok-stop.py")
    home = registry(tmp_path, [{"session_id": SID, "pid": os.getpid(), "cwd": str(tmp_path)}])
    monkeypatch.setenv("GROK_HOME", str(home))
    monkeypatch.delenv("GROK_SESSION_ID", raising=False)
    monkeypatch.setattr(sender, "_session_entries", lambda: [])
    origins = {
        "agent-klabauter-codex-test-1": "01a1c001-0000-7000-8000-000000000001",
        "agent-klabauter-codex-test-2": "01a1c002-0000-7000-8000-000000000002",
    }
    monkeypatch.setattr(router, "codex_thread_metadata",
                        lambda home, targets=None: {target: {"source": "cli"} for target in origins.values()})
    monkeypatch.setattr(router._liveness(), "codex_holder_live", lambda row: True)
    (grok_peer,) = pg.discover_peers(home)
    peers = [grok_peer, *({"name": name, "vendor": "codex", "target": target}
                          for name, target in origins.items())]
    replies = {}

    async def receive_codex(peer, text):
        replies[peer["target"]] = text
        return {"written": True}

    async def exercise(endpoints):
        async def connect(endpoint_dir):
            adapters = router.default_adapters()
            adapters["codex"] = receive_codex
            instance = router.Router(peers, state_dir=tmp_path, sessions_dir=tmp_path / "sessions",
                                     endpoint_dir=endpoint_dir, adapters=adapters)
            return await instance._bind_control()

        send_env = contextvars.ContextVar("send_env")
        own_target = sender.own_target
        monkeypatch.setattr(sender, "own_target", lambda: own_target(send_env.get(), grok=lambda: ""))
        monkeypatch.setattr(sender, "_router", lambda: router)

        async def send_as(endpoint_dir, env, destination, text):
            send_env.set(env)
            argv = ["--endpoint-dir", str(endpoint_dir), "--to", destination, text]
            return await asyncio.to_thread(sender.main, argv)

        inbox = pg.AgentInbox(home, SID, on_line=lambda line: pg.append_shown(home, SID, line))
        first = await connect(endpoints / "a")
        inbox.start()
        try:
            results = await asyncio.gather(*(send_as(endpoints / "a", {"CODEX_THREAD_ID": target},
                                                     grok_peer["name"], f"challenge {name}")
                                             for name, target in origins.items()))
            assert results == [0, 0]
        finally:
            first.close()
            inbox.stop()

        second = await connect(endpoints / "b")
        reconnected = pg.AgentInbox(home, SID)
        reconnected.start()
        try:
            picked_up = stop.decide({"promptId": "later", "session_id": SID}, home=home)
            assert picked_up["decision"] == "block"
            lines = picked_up["reason"].splitlines()
            assert len(lines) == 2
            for line in lines:
                match = re.fullmatch(r"UNIMATRIX-AGENT-MAIL \[(agent-klabauter-codex-test-[12])\] challenge (agent-klabauter-codex-test-[12])", line)
                assert match and match[1] == match[2], line
                assert await send_as(endpoints / "b", {"GROK_SESSION_ID": SID}, match[1], f"reply {match[2]}") == 0
            assert stop.decide({"promptId": "next", "session_id": SID}, home=home) is None
        finally:
            second.close()
            reconnected.stop()

    with tempfile.TemporaryDirectory(prefix="umx-", dir=None if os.name == "nt" else "/tmp") as endpoints:
        asyncio.run(exercise(Path(endpoints)))
    assert set(replies) == set(origins.values())
    for name, target in origins.items():
        assert replies[target].startswith(f"[{grok_peer['name']}] reply {name}\n")


def test_record_launch_marks_the_session_the_stdout_names(tmp_path: Path) -> None:
    argv = pg.launch_argv("grok", str(tmp_path), "open")
    assert "--dangerously-skip-permissions" in argv and "-r" not in argv and "--fork-session" not in argv
    assert pg.record_launch(tmp_path, json.dumps({"sessionId": SID}), str(tmp_path)) == SID
    assert pg._resumable_path(tmp_path, SID).is_file()
    assert pg.record_launch(tmp_path, "{}", str(tmp_path)) is None



def test_mail_is_acked_before_its_turn_runs_and_turns_run_one_at_a_time(tmp_path):
    import threading
    release, done, running, seen = threading.Event(), threading.Event(), [], []

    def turn(text):
        running.append(text)
        assert len(running) == 1
        release.wait(20)
        seen.append(running.pop())
        if len(seen) == 2:
            done.set()

    inbox = pg.AgentInbox(tmp_path, SID)
    inbox.on_text = turn
    inbox.start()
    try:
        assert pg.post_agent_mail(tmp_path, SID, "one")["written"] is True
        assert pg.post_agent_mail(tmp_path, SID, "two")["written"] is True
        assert seen == []
        release.set()
        assert done.wait(20)
    finally:
        release.set()
        inbox.stop()
    assert seen == ["one", "two"]
    assert list((pg.inbox_root(tmp_path, SID) / "pending").iterdir()) == []


def test_accepted_mail_left_by_a_stopped_listener_runs_at_the_next_start(tmp_path):
    import threading
    pending = pg.inbox_root(tmp_path, SID) / "pending"
    pending.mkdir(parents=True)
    (pending / f"{'a' * 32}.json").write_text(json.dumps({"role": "agent", "text": "left over"}), encoding="utf-8")
    got = threading.Event()
    seen = []
    inbox = pg.AgentInbox(tmp_path, SID)
    inbox.on_text = lambda text: (seen.append(text), got.set())
    inbox.start()
    try:
        assert got.wait(20)
    finally:
        inbox.stop()
    assert seen == ["left over"]
