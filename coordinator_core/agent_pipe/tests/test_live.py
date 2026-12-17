"""find_live against fixture ps output, injected open-files reads and a tmp_path home."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.agent_pipe import live

AGY_CONV = "11111111-aaaa-4bbb-8ccc-222222222222"
THREAD = "33333333-dddd-4eee-8fff-444444444444"
THREAD2 = "55555555-dddd-4eee-8fff-666666666666"
CWD = "/work/proj"

PS = "\n".join([
    "  100 ttys001 /opt/bin/agy",
    "  200 ttys000 /cx/bin/codex",
    "  300 ??      /cx/bin/codex app-server --listen unix:// --managed-daemon",
    "  400 ??      /cx/bin/codex app-server proxy",
    "  500 ttys002 /usr/bin/vim notes",
])


def _lsof(home: Path, codex_threads: list[str], agy_cwd: str = CWD, codex_cwd: str = CWD) -> str:
    daemon = ["p300", "fcwd", "n/"]
    for t in codex_threads:
        daemon += ["f9", f"n{home}/.codex/thread-writer-locks/{t}.lock",
                   "f10", f"n{home}/.codex/sessions/2026/11/03/rollout-2026-11-03T00-00-00-{t}.jsonl"]
    daemon += ["f11", f"n{home}/.codex/thread-writer-locks/.coordination.lock"]
    return "\n".join([
        "p100", "fcwd", f"n{agy_cwd}", "f5", f"n{home}/.gemini/antigravity-cli/brain/{AGY_CONV}",
        "f6", f"n{home}/.gemini/antigravity-cli/brain/{AGY_CONV}/scratch",
        "p200", "fcwd", f"n{codex_cwd}", "f3", "n/dev/ttys000",
        *daemon,
    ]) + "\n"


def _write_rollout(home: Path, thread: str, cwd: str) -> None:
    d = home / ".codex" / "sessions" / "2026" / "11" / "03"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"rollout-2026-11-03T00-00-00-{thread}.jsonl").write_text(
        json.dumps({"type": "session_meta", "payload": {"id": thread, "cwd": cwd}}) + "\n{}\n", encoding="utf-8")


def _parse_fixture(text: str) -> dict:
    """{pid: {"cwd", "names"}} from fixture `-Fpfn`-style text, the shape proc_read.open_files returns."""
    out: dict = {}
    pid = None
    fd = ""
    for line in text.splitlines():
        if not line:
            continue
        tag, value = line[0], line[1:]
        if tag == "p":
            pid = int(value)
            out[pid] = {"cwd": None, "names": []}
        elif tag == "f":
            fd = value
        elif tag == "n" and pid is not None:
            if fd == "cwd":
                out[pid]["cwd"] = value
            else:
                out[pid]["names"].append(value)
    return out


class Runner:
    """Fakes `ps` through run and the in-process open-files read through files_of."""

    def __init__(self, lsof_text: str) -> None:
        self.calls: list[list[str]] = []
        self.probes: list[list[int]] = []
        self.files = _parse_fixture(lsof_text)

    def __call__(self, argv, **kw) -> SimpleNamespace:
        self.calls.append(list(argv))
        return SimpleNamespace(returncode=0, stdout=PS, stderr="")

    def files_of(self, pids) -> dict:
        self.probes.append(list(pids))
        return {p: self.files[p] for p in pids if p in self.files}


def _find(runner: "Runner", **kw) -> dict:
    return live.find_live(run=runner, files_of=runner.files_of, **kw)


@pytest.fixture(autouse=True)
def _posix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live.sys, "platform", "darwin")
    monkeypatch.delenv("CODEX_HOME", raising=False)


def test_agy_pid(tmp_path: Path) -> None:
    r = Runner(_lsof(tmp_path, []))
    out = _find(r, pid=100, home=tmp_path)
    assert out == {"sessions": [{"agent": "antigravity", "pid": 100, "cwd": CWD, "conversation": AGY_CONV}]}
    assert [c[0] for c in r.calls] == ["ps"]
    assert r.probes == [[100]]


def test_codex_pid_via_daemon_rollout(tmp_path: Path) -> None:
    _write_rollout(tmp_path, THREAD, CWD)
    r = Runner(_lsof(tmp_path, [THREAD]))
    out = _find(r, pid=200, home=tmp_path)
    assert out == {"sessions": [{"agent": "codex", "pid": 200, "cwd": CWD, "conversation": THREAD}]}
    assert len(r.calls) == 1 and len(r.probes) == 1


def test_codex_lock_dir_fallback_when_no_daemon_lsof_names(tmp_path: Path) -> None:
    locks = tmp_path / ".codex" / "thread-writer-locks"
    locks.mkdir(parents=True)
    (locks / f"{THREAD}.lock").write_text("")
    (locks / ".coordination.lock").write_text("")
    _write_rollout(tmp_path, THREAD, CWD)
    out = _find(Runner(_lsof(tmp_path, [])), pid=200, home=tmp_path)
    assert [s["conversation"] for s in out["sessions"]] == [THREAD]


def test_cwd_match_returns_both_agents_and_filters_others(tmp_path: Path) -> None:
    _write_rollout(tmp_path, THREAD, CWD)
    out = _find(Runner(_lsof(tmp_path, [THREAD])), cwd=CWD, home=tmp_path)
    assert {(s["agent"], s["conversation"]) for s in out["sessions"]} == {
        ("antigravity", AGY_CONV), ("codex", THREAD)}
    assert _find(Runner(_lsof(tmp_path, [THREAD])), cwd="/elsewhere", home=tmp_path) == {"sessions": []}


def test_no_match_is_empty_list(tmp_path: Path) -> None:
    assert _find(Runner(""), pid=999, home=tmp_path) == {"sessions": []}
    assert _find(Runner(""), pid=500, home=tmp_path) == {"sessions": []}


def test_two_threads_one_cwd_one_tui_flags_ambiguous(tmp_path: Path) -> None:
    _write_rollout(tmp_path, THREAD, CWD)
    _write_rollout(tmp_path, THREAD2, CWD)
    out = _find(Runner(_lsof(tmp_path, [THREAD, THREAD2])), pid=200, home=tmp_path)
    assert len(out["sessions"]) == 2 and all(s["ambiguous"] for s in out["sessions"])


def test_codex_thread_in_other_cwd_not_attributed(tmp_path: Path) -> None:
    _write_rollout(tmp_path, THREAD, "/other")
    out = _find(Runner(_lsof(tmp_path, [THREAD])), pid=200, home=tmp_path)
    assert out == {"sessions": []}


def test_unreadable_process_table_is_unsupported(tmp_path: Path) -> None:
    def files_of(pids):
        raise live.proc_read.ProcReadUnavailable("timed out")

    out = live.find_live(pid=100, run=Runner(""), files_of=files_of, home=tmp_path)
    assert out["sessions"] == [] and "lsof unavailable" in out["unsupported"]


def _fake_stuck_lsof(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """A PATH `lsof` whose grandchild holds stdout forever; returns its recorded pids list holder."""
    import os

    pidfile = tmp_path / "lsof.pids"
    script = tmp_path / "bin" / "lsof"
    script.parent.mkdir()
    script.write_text(f'#!/bin/sh\necho $$ >> "{pidfile}"\nsleep 600 &\nexec sleep 600\n')
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{script.parent}{os.pathsep}{os.environ['PATH']}")
    return [str(pidfile)]


@pytest.mark.skipif(sys.platform == "win32", reason="posix fake lsof")
def test_stuck_lsof_on_path_is_never_spawned_and_sessions_list_in_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import time

    (pidfile,) = _fake_stuck_lsof(tmp_path, monkeypatch)
    brain = tmp_path / "brain" / AGY_CONV
    brain.mkdir(parents=True)
    held = (brain / "f").open("w")
    ps = f"  {os.getpid()} ttys001 /opt/bin/agy\n"

    def run(argv, **kw) -> SimpleNamespace:
        assert argv[0] == "ps"
        return SimpleNamespace(returncode=0, stdout=ps, stderr="")

    try:
        t0 = time.monotonic()
        out = live.find_live(pid=os.getpid(), run=run, home=tmp_path)
        elapsed = time.monotonic() - t0
    finally:
        held.close()
    assert elapsed < 5
    assert [s["conversation"] for s in out["sessions"]] == [AGY_CONV]
    assert not Path(pidfile).exists()


def test_stuck_in_process_read_degrades_within_budget_as_lsof_unavailable(tmp_path: Path) -> None:
    import threading
    import time

    release = threading.Event()

    def stuck(pids):
        return live.proc_read.open_files(pids, deadline_s=0.2, reader=lambda p: release.wait(30) and {})

    try:
        t0 = time.monotonic()
        out = live.find_live(pid=100, run=Runner(""), files_of=stuck, home=tmp_path)
        assert time.monotonic() - t0 < 5
        assert out["sessions"] == [] and "lsof unavailable" in out["unsupported"]
    finally:
        release.set()
        live.proc_read._last_thread.join(5)


def test_ps_timeout_is_unsupported(tmp_path: Path) -> None:
    def run(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 5)

    assert "ps" in live.find_live(run=run, home=tmp_path)["unsupported"]


def _no_spawn(*a, **k):
    raise AssertionError("spawned")


def _win_session(root: Path, conv: str, rec: dict | None) -> None:
    (root / "presence").mkdir(parents=True, exist_ok=True)
    (root / "presence" / f"{conv}.lock").write_text("")
    if rec is not None:
        (root / "agy-legs").mkdir(parents=True, exist_ok=True)
        (root / "agy-legs" / f"{conv}.json").write_text(json.dumps(rec), encoding="utf-8")


@pytest.fixture
def win(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setattr(live.sys, "platform", "win32")
    root = tmp_path / "appdata"
    monkeypatch.setenv("ANTIGRAVITY_APP_DATA_DIR", str(root))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    return root


def test_windows_lists_agy_from_presence_and_legs_without_spawning(tmp_path: Path, win: Path) -> None:
    _win_session(win, AGY_CONV, {"conversation": AGY_CONV, "agy_pid": 4242, "cwd": "/w/proj"})
    out = live.find_live(run=_no_spawn, home=tmp_path, held=lambda p: True)
    assert out == {"sessions": [{"agent": "antigravity", "pid": 4242, "cwd": "/w/proj", "conversation": AGY_CONV}]}
    assert "unsupported" not in out
    assert live.find_live(pid=4242, run=_no_spawn, home=tmp_path, held=lambda p: True) == out
    assert live.find_live(pid=1, run=_no_spawn, home=tmp_path, held=lambda p: True) == {"sessions": []}
    assert live.find_live(cwd="/w/proj", run=_no_spawn, home=tmp_path, held=lambda p: True) == out
    assert live.find_live(cwd="/w/else", run=_no_spawn, home=tmp_path, held=lambda p: True) == {"sessions": []}


def test_windows_unheld_lock_is_not_live(tmp_path: Path, win: Path) -> None:
    _win_session(win, AGY_CONV, {"agy_pid": 4242, "cwd": "/w/proj"})
    assert live.find_live(run=_no_spawn, home=tmp_path, held=lambda p: False) == {"sessions": []}


def test_windows_missing_dir_yields_no_sessions(tmp_path: Path, win: Path) -> None:
    assert live.find_live(run=_no_spawn, home=tmp_path) == {"sessions": []}


def test_windows_lock_without_leg_record_lists_pidless_row(tmp_path: Path, win: Path) -> None:
    _win_session(win, AGY_CONV, None)
    out = live.find_live(run=_no_spawn, home=tmp_path, held=lambda p: True)
    assert out == {"sessions": [{"agent": "antigravity", "pid": None, "cwd": None, "conversation": AGY_CONV}]}


def test_windows_root_defaults_to_home_antigravity_cli(tmp_path: Path, win: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANTIGRAVITY_APP_DATA_DIR")
    _win_session(tmp_path / ".gemini" / "antigravity-cli", AGY_CONV, {"pid": 7, "cwd": "/w/p"})
    out = live.find_live(run=_no_spawn, home=tmp_path, held=lambda p: True)
    assert [(s["pid"], s["conversation"]) for s in out["sessions"]] == [(7, AGY_CONV)]


def test_windows_reads_legs_from_settings_home_unimatrix(tmp_path: Path, win: Path) -> None:
    _win_session(win, AGY_CONV, None)
    legs = tmp_path / "settings" / "unimatrix" / "agy-legs"
    legs.mkdir(parents=True)
    (legs / f"{AGY_CONV}.json").write_text(json.dumps({"agy_pid": 9, "cwd": "/w/s"}), encoding="utf-8")
    out = live.find_live(run=_no_spawn, home=tmp_path, held=lambda p: True)
    assert (out["sessions"][0]["pid"], out["sessions"][0]["cwd"]) == (9, "/w/s")


def test_agy_two_brain_ids_picks_newest(tmp_path: Path) -> None:
    old, new = "aaaaaaaa-0000-4000-8000-000000000001", "bbbbbbbb-0000-4000-8000-000000000002"
    brain = tmp_path / ".gemini" / "antigravity-cli" / "brain"
    for i, c in enumerate((new, old)):
        (brain / c).mkdir(parents=True)
    import os
    os.utime(brain / old, (1, 1))
    os.utime(brain / new, (2000, 2000))
    text = "p100\nfcwd\nn/w\nf5\nn%s/%s\nf6\nn%s/%s\n" % (brain.as_posix(), old, brain.as_posix(), new)
    out = _find(Runner(text), pid=100, home=tmp_path)
    assert out["sessions"][0]["conversation"] == new


def _fake_msvcrt(monkeypatch, locking):
    import sys
    mod = SimpleNamespace(LK_NBLCK=2, LK_UNLCK=0, locking=locking)
    monkeypatch.setitem(sys.modules, "msvcrt", mod)


def test_lock_held_true_when_byte_range_lock_refused(tmp_path, monkeypatch):
    lock = tmp_path / "presence.lock"
    lock.write_bytes(b"x")

    def refuse(fd, mode, n):
        raise PermissionError("locked")

    _fake_msvcrt(monkeypatch, refuse)
    assert live._lock_held(lock) is True


def test_lock_held_false_when_lock_acquired_and_released(tmp_path, monkeypatch):
    lock = tmp_path / "presence.lock"
    lock.write_bytes(b"x")
    calls = []
    _fake_msvcrt(monkeypatch, lambda fd, mode, n: calls.append(mode))
    assert live._lock_held(lock) is False
    assert calls == [2, 0]


def test_lock_held_false_when_lock_file_missing(tmp_path, monkeypatch):
    _fake_msvcrt(monkeypatch, lambda fd, mode, n: None)
    assert live._lock_held(tmp_path / "absent.lock") is False
