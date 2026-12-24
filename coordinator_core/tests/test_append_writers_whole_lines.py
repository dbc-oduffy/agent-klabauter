"""Every line-appending writer outside the run journals lands a long line whole, LF-terminated."""
import json
import multiprocessing
import os
import stat
import threading
from pathlib import Path

import pytest

from coordinator_core import atomic_append
from coordinator_core.agent_pipe import bridge, inbox_receipts, mailbox
from coordinator_core.agent_pipe.contract import PipeMessage
from coordinator_core.ask_spool import drain, notice
from coordinator_core.bash_guards import agent_process_ownership as ownership
from coordinator_core.review_trail import sweep_tombstone
from coordinator_core.rulings import em_flags
from coordinator_core.session.machinery_paths import tombstone_path

_BIG = "x" * 8_000
_WORKERS = 4
_CALLS = 20
_SIZES = (6_000, 20_000, 130_000, 300_000)
_START_SECS = 60
_JOIN_SECS = 120


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))


def _bridge(root: Path) -> Path:
    path = root / "bridge.jsonl"
    bridge._append_line(path, json.dumps({"v": _BIG}))
    return path


def _receipt(root: Path) -> Path:
    return inbox_receipts.write("sender", "m1", _BIG, "2026-01-01T00:00:00Z")


def _mailbox(root: Path) -> Path:
    return mailbox.append(PipeMessage("m1", "a", "c", "sess", _BIG, "2026-01-01T00:00:00Z"))


def _drain_notify(root: Path) -> Path:
    assert drain._notify(str(root), {"session_id": "sess", "spool_id": "s1"}, {"error": _BIG})
    return Path(notice.notice_path(str(root), "sess"))


def _notice(root: Path) -> Path:
    notice.append_notice(str(root), "sess", "s1", _BIG)
    return Path(notice.notice_path(str(root), "sess"))


def _halt(root: Path) -> Path:
    assert notice.append_halt_notice(str(root), "sess", "r1", "halted", _BIG)
    return Path(notice.notice_path(str(root), "sess"))


def _unstarted(root: Path) -> Path:
    assert notice.append_unstarted_notice(str(root), "sess", _BIG)
    return Path(notice.notice_path(str(root), "sess"))


def _never_launched(root: Path) -> Path:
    assert notice.append_never_launched_notice(str(root), "sess", "r1", 1.0, _BIG)
    return Path(notice.notice_path(str(root), "sess"))


def _ownership(root: Path) -> Path:
    ownership.record_agent_command("sess", "agent", _BIG)
    return ownership.ledger_path("sess")


def _em_flag(root: Path) -> Path:
    return Path(em_flags.append_flag(root, "sess", {"v": _BIG})["path"])


def _tombstone(root: Path) -> Path:
    sweep_tombstone.record_swept(str(root), "sess", [_BIG], "tester", 0.0)
    return Path(tombstone_path(str(root), "sess"))


_WRITERS = (
    _bridge, _receipt, _mailbox, _drain_notify, _notice, _halt, _unstarted, _never_launched,
    _ownership, _em_flag, _tombstone,
)


@pytest.mark.parametrize("write", _WRITERS, ids=lambda f: f.__name__.lstrip("_"))
def test_long_line_lands_whole_and_lf_terminated(tmp_path, write):
    raw = write(tmp_path).read_bytes()
    assert len(raw) >= 6_000
    assert raw.endswith(b"\n")
    assert raw.count(b"\n") == 1
    assert b"\r" not in raw
    json.loads(raw)


@pytest.mark.skipif(os.name != "nt", reason="Windows share modes")
@pytest.mark.parametrize(
    "write",
    (_bridge, _mailbox, _drain_notify, _notice, _halt, _unstarted, _never_launched),
    ids=lambda f: f.__name__.lstrip("_"),
)
def test_a_consumer_cannot_rename_the_file_under_an_open_append(tmp_path, monkeypatch, write):
    real_write = atomic_append.os.write
    prefix = atomic_append._WRITER_NAME_PREFIX
    renamed = []

    def probe(fd, data):
        sink = threading.current_thread().name.removeprefix(prefix)
        if sink.startswith(str(tmp_path)):
            try:
                os.replace(sink, sink + ".claimed")
                renamed.append(True)
            except PermissionError:
                renamed.append(False)
        return real_write(fd, data)

    monkeypatch.setattr(atomic_append.os, "write", probe)
    write(tmp_path)

    assert renamed and not any(renamed)


@pytest.mark.parametrize("option", ({"mode": 0o600}, {"share_delete": False}), ids=("mode", "share_delete"))
def test_a_droppable_append_refuses_an_option_it_cannot_carry(tmp_path, option):
    with pytest.raises(ValueError):
        atomic_append.append_line(tmp_path / "s.jsonl", b"a\n", droppable=True, **option)
    assert not (tmp_path / "s.jsonl").exists()


def test_em_flag_returns_the_written_line_number(tmp_path):
    assert [em_flags.append_flag(tmp_path, "sess", {"n": n})["line"] for n in range(3)] == [1, 2, 3]


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
@pytest.mark.parametrize(
    "write",
    (_drain_notify, _notice, _halt, _unstarted, _never_launched, _ownership),
    ids=lambda f: f.__name__.lstrip("_"),
)
def test_private_files_stay_owner_only(tmp_path, write):
    old = os.umask(0o022)
    try:
        path = write(tmp_path)
    finally:
        os.umask(old)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def _payload(wid: int, i: int) -> str:
    head = f"w{wid}:{i}:"
    return head + "abcdefgh"[wid % 8] * (_SIZES[(wid + i) % len(_SIZES)] - len(head))


def _worker(root: str, wid: int, barrier) -> None:
    barrier.wait(_START_SECS)
    for i in range(_CALLS):
        em_flags.append_flag(Path(root), "sess", {"v": _payload(wid, i)})


def test_concurrent_appends_through_an_unlocked_writer_keep_every_line(tmp_path):
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(_WORKERS)
    workers = [ctx.Process(target=_worker, args=(str(tmp_path), w, barrier)) for w in range(_WORKERS)]
    for p in workers:
        p.start()
    try:
        for p in workers:
            p.join(_JOIN_SECS)
        assert [p.exitcode for p in workers] == [0] * _WORKERS
    finally:
        for p in workers:
            if p.is_alive():
                p.terminate()

    raw = em_flags.queue_path(tmp_path, "sess").read_bytes()
    assert raw.endswith(b"\n")
    assert b"\r" not in raw
    got = []
    damaged = 0
    for line in raw.split(b"\n")[:-1]:
        try:
            got.append(json.loads(line)["v"])
        except ValueError:
            damaged += 1
    expected = sorted(_payload(w, i) for w in range(_WORKERS) for i in range(_CALLS))
    assert (damaged, len(got)) == (0, len(expected))
    assert sorted(got) == expected
