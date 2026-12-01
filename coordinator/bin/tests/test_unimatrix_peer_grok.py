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
    assert pg.peer_name(SID, "/nowhere/myrepo") == "grok-myrepo-01a1c000-on-machine-b"


def test_live_entry_yields_named_grok_peer(tmp_path: Path) -> None:
    repo = tmp_path / "myrepo"
    (repo / ".git").mkdir(parents=True)
    sub = repo / "pkg"
    sub.mkdir()
    home = registry(tmp_path, [{"session_id": SID, "pid": 4242, "cwd": str(sub), "opened_at": "x"}])
    peers = pg.discover_peers(home, pid_alive=lambda pid: pid == 4242)
    assert peers == [{"name": f"grok-myrepo-01a1c000-on-{box()}", "vendor": "grok",
                      "target": SID, "cwd": str(sub)}]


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
    name = pg.peer_name(SID, str(tmp_path))
    assert pg.discover_peers(home, lambda p: True, taken_names={name}) == []
    assert pg.discover_peers(home, lambda p: True, taken_targets={SID}) == []


def test_grok_home_honours_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GROK_HOME", str(tmp_path))
    assert pg.grok_home() == tmp_path


def test_argv_is_cwd_pinned_without_add_dir_or_fork(tmp_path: Path) -> None:
    argv = pg.resume_argv("grok", SID, "hello", str(tmp_path))
    assert argv[argv.index("--cwd") + 1] == str(tmp_path)
    assert argv[argv.index("-r") + 1] == SID
    assert "--add-dir" not in argv and "--fork-session" not in argv
    assert "--always-approve" in argv
    assert "--permission-mode" not in argv


def run_turn(runner, tmp_path, timeout: int = 5):
    return asyncio.run(pg.grok_turn(SID, str(tmp_path), "hi", timeout=timeout, binary="grok", runner=runner))


def test_turn_returns_reply_and_pins_cwd(tmp_path: Path) -> None:
    seen = {}

    def runner(argv, **kw) -> "CompletedProcess[str]":
        seen.update(argv=argv, **kw)
        return subprocess.CompletedProcess(argv, 0, json.dumps({"text": "pong", "sessionId": SID}), "")

    assert run_turn(runner, tmp_path) == "pong"
    assert seen["cwd"] == str(tmp_path)
    assert seen["env"]["UNIMATRIX_GROK_SESSION_ID"] == SID
    assert "--cwd" in seen["argv"] and "--add-dir" not in seen["argv"]


def test_turn_timeout_nonzero_and_garbage_return_no_reply(tmp_path: Path) -> None:
    def timeout(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 1)

    assert run_turn(timeout, tmp_path) == pg.NO_REPLY
    assert run_turn(lambda a, **k: subprocess.CompletedProcess(a, 1, "", "err"), tmp_path) == pg.NO_REPLY
    assert run_turn(lambda a, **k: subprocess.CompletedProcess(a, 0, "garbage", ""), tmp_path) == pg.NO_REPLY
    assert run_turn(lambda a, **k: (_ for _ in ()).throw(FileNotFoundError()), tmp_path) == pg.NO_REPLY


KEYSTROKE_PRIMITIVES = ("osascript", "send-keys", "send_keys", "tmux", "keystroke", "system events", "tiocsti",
                        "import pty", "pty.", "pexpect", "xdotool", "sendkeys", "writeconsoleinput")


def test_no_peer_adapter_or_router_types_into_a_tui() -> None:
    for path in sorted(BIN.glob("unimatrix-peer-*.py")):
        src = path.read_text(encoding="utf-8").lower()
        hits = [p for p in KEYSTROKE_PRIMITIVES if p in src]
        assert not hits, f"{path.name} carries keystroke injection: {hits}"


def test_undeliverable_turn_spawns_only_the_headless_resume_and_never_a_keystroke(tmp_path: Path) -> None:
    spawned = []

    def runner(argv, **kw) -> "CompletedProcess[str]":
        spawned.append(list(argv))
        return subprocess.CompletedProcess(argv, 1, "", "busy")

    assert run_turn(runner, tmp_path) == pg.NO_REPLY
    assert len(spawned) == 1 and spawned[0][0] == "grok" and "-p" in spawned[0]
    assert not any(tok in " ".join(spawned[0]).lower() for tok in ("osascript", "send-keys", "tmux"))


def test_router_refuses_a_grok_peer_without_cwd_instead_of_typing(tmp_path: Path) -> None:
    router_spec = importlib.util.spec_from_file_location("unimatrix_peer_router_x", BIN / "unimatrix-peer-router.py")
    router = importlib.util.module_from_spec(router_spec)
    router_spec.loader.exec_module(router)
    reply = asyncio.run(router.default_adapters()["grok"]({"target": SID, "vendor": "grok"}, "hi"))
    assert reply.startswith("delivery failed:")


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
    assert result == pg.NOT_LISTENING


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
    assert result == pg.NOT_LISTENING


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


def test_peer_turn_is_argv_only_when_the_announcement_is_present(tmp_path: Path) -> None:
    seen = []

    def runner(argv, **kw):
        seen.append(argv)
        return type("P", (), {"returncode": 0})()

    text = "[example-game-repo] ping\n\nFrom agent example-game-repo, not the PM."
    assert pg.submit_peer_turn(SID, str(tmp_path), text, binary="grok", runner=runner) is None
    assert seen and seen[0][seen[0].index("-p") + 1] == text
    assert "-r" in seen[0] and "osascript" not in seen[0]
    assert pg.submit_peer_turn(SID, str(tmp_path), "ping", binary="grok", runner=runner).startswith("delivery failed")
    assert len(seen) == 1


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
                match = re.search(r"challenge (agent-klabauter-codex-test-[12]).* --to (agent-klabauter-codex-test-[12]) ", line)
                assert match and match[1] == match[2], line
                assert await send_as(endpoints / "b", {"GROK_SESSION_ID": SID}, match[2], f"reply {match[1]}") == 0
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
    assert pg.is_resumable(tmp_path, SID)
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
