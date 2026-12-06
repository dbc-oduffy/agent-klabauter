"""find_live against fixture ps/lsof output and a tmp_path home."""
from __future__ import annotations

import json
import subprocess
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


class Runner:
    def __init__(self, lsof_text: str) -> None:
        self.calls: list[list[str]] = []
        self.lsof_text = lsof_text

    def __call__(self, argv, **kw) -> SimpleNamespace:
        self.calls.append(list(argv))
        out = PS if argv[0] == "ps" else self.lsof_text
        return SimpleNamespace(returncode=0, stdout=out, stderr="")


@pytest.fixture(autouse=True)
def _posix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live.sys, "platform", "darwin")
    monkeypatch.delenv("CODEX_HOME", raising=False)


def test_agy_pid(tmp_path: Path) -> None:
    r = Runner(_lsof(tmp_path, []))
    out = live.find_live(pid=100, run=r, home=tmp_path)
    assert out == {"sessions": [{"agent": "antigravity", "pid": 100, "cwd": CWD, "conversation": AGY_CONV}]}
    assert [c[0] for c in r.calls] == ["ps", "lsof"]
    assert "100" in r.calls[1] and "300" not in r.calls[1][2]


def test_codex_pid_via_daemon_rollout(tmp_path: Path) -> None:
    _write_rollout(tmp_path, THREAD, CWD)
    r = Runner(_lsof(tmp_path, [THREAD]))
    out = live.find_live(pid=200, run=r, home=tmp_path)
    assert out == {"sessions": [{"agent": "codex", "pid": 200, "cwd": CWD, "conversation": THREAD}]}
    assert len(r.calls) == 2


def test_codex_lock_dir_fallback_when_no_daemon_lsof_names(tmp_path: Path) -> None:
    locks = tmp_path / ".codex" / "thread-writer-locks"
    locks.mkdir(parents=True)
    (locks / f"{THREAD}.lock").write_text("")
    (locks / ".coordination.lock").write_text("")
    _write_rollout(tmp_path, THREAD, CWD)
    out = live.find_live(pid=200, run=Runner(_lsof(tmp_path, [])), home=tmp_path)
    assert [s["conversation"] for s in out["sessions"]] == [THREAD]


def test_cwd_match_returns_both_agents_and_filters_others(tmp_path: Path) -> None:
    _write_rollout(tmp_path, THREAD, CWD)
    out = live.find_live(cwd=CWD, run=Runner(_lsof(tmp_path, [THREAD])), home=tmp_path)
    assert {(s["agent"], s["conversation"]) for s in out["sessions"]} == {
        ("antigravity", AGY_CONV), ("codex", THREAD)}
    assert live.find_live(cwd="/elsewhere", run=Runner(_lsof(tmp_path, [THREAD])), home=tmp_path) == {"sessions": []}


def test_no_match_is_empty_list(tmp_path: Path) -> None:
    assert live.find_live(pid=999, run=Runner(""), home=tmp_path) == {"sessions": []}
    assert live.find_live(pid=500, run=Runner(""), home=tmp_path) == {"sessions": []}


def test_two_threads_one_cwd_one_tui_flags_ambiguous(tmp_path: Path) -> None:
    _write_rollout(tmp_path, THREAD, CWD)
    _write_rollout(tmp_path, THREAD2, CWD)
    out = live.find_live(pid=200, run=Runner(_lsof(tmp_path, [THREAD, THREAD2])), home=tmp_path)
    assert len(out["sessions"]) == 2 and all(s["ambiguous"] for s in out["sessions"])


def test_codex_thread_in_other_cwd_not_attributed(tmp_path: Path) -> None:
    _write_rollout(tmp_path, THREAD, "/other")
    out = live.find_live(pid=200, run=Runner(_lsof(tmp_path, [THREAD])), home=tmp_path)
    assert out == {"sessions": []}


def test_lsof_absent_is_unsupported(tmp_path: Path) -> None:
    def run(argv, **kw) -> SimpleNamespace:
        if argv[0] == "lsof":
            raise FileNotFoundError("lsof")
        return SimpleNamespace(returncode=0, stdout=PS, stderr="")

    out = live.find_live(pid=100, run=run, home=tmp_path)
    assert out["sessions"] == [] and "lsof" in out["unsupported"]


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
    out = live.find_live(pid=100, run=Runner(text), home=tmp_path)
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
