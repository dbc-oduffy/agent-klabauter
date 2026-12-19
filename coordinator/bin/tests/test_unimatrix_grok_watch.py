"""`unimatrix-grok-listen.py --watch` prints one fixed line when mail is waiting and nothing else."""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import uuid
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BIN))
from _unimatrix.adapters import grok as pg  # noqa: E402

SID, OTHER = "sid-watch-0001", "sid-watch-0002"
PID = 4242


def _listen():
    spec = importlib.util.spec_from_file_location("unimatrix_grok_listen_watch", BIN / "unimatrix-grok-listen.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, secs: float) -> None:
        self.now += secs


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch) -> None:
    for key in ("GROK_SESSION_ID", "COORDINATOR_PARENT_SESSION_ID", "COORDINATOR_AGENT_WORKER",
                "COORDINATOR_AGENT_ROLE"):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def home(tmp_path) -> Path:
    (tmp_path / "active_sessions.json").write_text(
        json.dumps([{"session_id": SID, "pid": PID}, {"session_id": OTHER, "pid": PID}]), encoding="utf-8")
    return tmp_path


def _queue(home: Path, sid: str = SID, text: str = "secret peer text") -> str:
    msg_id = uuid.uuid4().hex
    pending = home / "unimatrix-inbox" / sid / "pending"
    pending.mkdir(parents=True, exist_ok=True)
    (pending / f"{msg_id}.json").write_text(
        json.dumps({"msg_id": msg_id, "role": "agent", "text": text, "sender": "x"}), encoding="utf-8")
    return msg_id


def _run(home, clock, polls, alive=lambda pid: True, on_poll=None, **kw):
    lines = []

    def sleep(secs):
        clock.sleep(secs)
        if on_poll:
            on_poll(len(lines))

    code = _listen().watch(home, SID, out=lines.append, sleep=sleep, clock=clock, alive=alive, pid=kw.pop("pid", 777),
                           max_polls=polls)
    assert code == 0
    return lines


def test_a_new_pending_message_prints_one_fixed_line_and_never_the_text(home) -> None:
    clock = Clock()
    mod = _listen()
    _queue(home)
    lines = _run(home, clock, 6)
    assert lines == [mod.WATCH_LINE]
    assert "secret" not in lines[0]


def test_a_message_removed_within_the_grace_prints_nothing(home) -> None:
    clock = Clock()
    msg = _queue(home)
    path = home / "unimatrix-inbox" / SID / "pending" / f"{msg}.json"
    lines = _run(home, clock, 6, on_poll=lambda n: path.unlink(missing_ok=True))
    assert lines == []


def test_a_message_pending_before_the_watcher_starts_is_announced(home) -> None:
    clock = Clock()
    _queue(home, OTHER)
    assert len(_run(home, clock, 4)) == 1


def test_the_same_message_is_not_announced_twice(home) -> None:
    clock = Clock()
    _queue(home)
    assert len(_run(home, clock, 12)) == 1


def test_a_later_message_is_announced_separately(home) -> None:
    clock = Clock()
    _queue(home)
    lines = _run(home, clock, 12, on_poll=lambda n: _queue(home) if clock.now == 1005.0 else None)
    assert len(lines) == 2


def test_a_recent_tool_offer_holds_the_announcement_until_it_ages(home) -> None:
    clock = Clock()
    msg = _queue(home)
    root = home / "unimatrix-inbox" / SID
    (root / "tool-offers.json").write_text(
        json.dumps([{"tool_use_id": "t1", "msg_ids": [msg], "at": clock.now}]), encoding="utf-8")
    assert _run(home, clock, 30) == []
    lines = _run(home, clock, 40)
    assert len(lines) == 1


def test_a_stop_offer_in_offered_json_is_aged_by_mtime(home) -> None:
    clock = Clock()
    msg = _queue(home)
    offered = home / "unimatrix-inbox" / SID / "offered.json"
    offered.write_text(json.dumps({"prompt_id": "p", "msg_ids": [msg]}), encoding="utf-8")
    os.utime(offered, (clock.now, clock.now))
    assert _run(home, clock, 30) == []
    assert len(_run(home, clock, 40)) == 1


def test_a_missing_or_garbled_offer_file_means_no_offers(home) -> None:
    clock = Clock()
    _queue(home)
    (home / "unimatrix-inbox" / SID / "tool-offers.json").write_text("{not json", encoding="utf-8")
    assert len(_run(home, clock, 5)) == 1


def test_watch_json_holds_the_live_pid_while_running_and_is_removed_after(home) -> None:
    clock = Clock()
    watch = home / "unimatrix-inbox" / SID / "watch.json"
    seen = []
    _run(home, clock, 3, on_poll=lambda n: seen.append(json.loads(watch.read_text(encoding="utf-8"))))
    assert seen and seen[0]["pid"] == 777 and isinstance(seen[0]["ts"], float)
    assert not watch.exists()


def test_a_second_watcher_for_the_session_exits_zero_and_leaves_the_first(home) -> None:
    clock = Clock()
    root = home / "unimatrix-inbox" / SID
    root.mkdir(parents=True)
    (root / "watch.json").write_text(json.dumps({"pid": 555, "ts": 1.0}), encoding="utf-8")
    _queue(home)
    assert _run(home, clock, 5) == []
    assert json.loads((root / "watch.json").read_text(encoding="utf-8"))["pid"] == 555


def test_a_dead_holder_does_not_block_a_new_watcher(home) -> None:
    clock = Clock()
    root = home / "unimatrix-inbox" / SID
    root.mkdir(parents=True)
    (root / "watch.json").write_text(json.dumps({"pid": 555, "ts": 1.0}), encoding="utf-8")
    _queue(home)
    assert len(_run(home, clock, 5, alive=lambda pid: pid != 555)) == 1


def test_listener_json_is_untouched(home) -> None:
    clock = Clock()
    root = home / "unimatrix-inbox" / SID
    root.mkdir(parents=True)
    (root / "listener.json").write_text('{"port": 1, "token": "t"}', encoding="utf-8")
    _queue(home)
    _run(home, clock, 5)
    assert (root / "listener.json").read_text(encoding="utf-8") == '{"port": 1, "token": "t"}'


def test_the_watcher_exits_when_the_grok_pid_is_gone(home) -> None:
    clock = Clock()
    _queue(home)
    polls = []
    code = _listen().watch(home, SID, out=polls.append, sleep=clock.sleep, clock=clock,
                           alive=lambda pid: pid != PID, pid=777, max_polls=None)
    assert code == 0 and polls == []


def test_a_failed_poll_does_not_stop_the_watcher(home, monkeypatch) -> None:
    clock = Clock()
    mod = _listen()
    _queue(home)
    calls = {"n": 0}
    real = mod._all_pending

    def flaky(h, s):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("transient")
        return real(h, s)

    monkeypatch.setattr(mod, "_all_pending", flaky)
    lines = []
    mod.watch(home, SID, out=lines.append, sleep=clock.sleep, clock=clock, alive=lambda p: True, pid=777, max_polls=8)
    assert lines == [mod.WATCH_LINE]


def test_a_closed_monitor_pipe_ends_the_watcher_instead_of_polling_on(home) -> None:
    clock = Clock()
    _queue(home)
    emitted = []

    def closed(line):
        emitted.append(line)
        raise BrokenPipeError

    sleeps = []

    def sleep(secs):
        sleeps.append(secs)
        clock.sleep(secs)

    code = _listen().watch(home, SID, out=closed, sleep=sleep, clock=clock, alive=lambda p: True, pid=777,
                           max_polls=50)
    assert code == 0 and len(emitted) == 1 and len(sleeps) < 10


def test_a_worker_watches_nothing(home, monkeypatch) -> None:
    monkeypatch.setenv("COORDINATOR_AGENT_WORKER", "1")
    if not pg.coordinator_worker():
        pytest.skip("worker env not recognised")
    clock = Clock()
    _queue(home)
    assert _run(home, clock, 5) == []
    assert not (home / "unimatrix-inbox" / SID / "watch.json").exists()


def test_main_without_watch_still_serves_the_inbox(home, monkeypatch) -> None:
    mod = _listen()
    served = []
    monkeypatch.setattr(pg, "serve_inbox", lambda sid: served.append(sid))
    assert mod.main(["--session-id", SID]) == 0
    assert served == [SID]


def test_main_rejects_bad_arguments() -> None:
    mod = _listen()
    for argv in ([], ["--watch"], ["--watch", "--session-id"], ["--session-id", "a", "--watch"]):
        with pytest.raises(SystemExit):
            mod.main(argv)


def test_watch_writes_nothing_to_stderr(home, capsys) -> None:
    clock = Clock()
    _queue(home)
    _run(home, clock, 5)
    assert capsys.readouterr().err == ""
