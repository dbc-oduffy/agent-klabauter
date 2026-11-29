"""console_title: live pid title on win32, None on start mismatch, dead pid or non-win32."""

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _unimatrix import console_title as ct  # noqa: E402
from _unimatrix import proc  # noqa: E402

win32 = pytest.mark.skipif(sys.platform != "win32", reason="Windows console attach")

CHILD = (
    "import ctypes,sys,time;"
    "ctypes.windll.kernel32.SetConsoleTitleW(sys.argv[1]);"
    "print('ready',flush=True);time.sleep(60)"
)


@pytest.fixture
def child():
    p = subprocess.Popen(
        [sys.executable, "-c", CHILD, "tab-title-probe"],
        stdout=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        assert p.stdout.readline().strip() == b"ready"
        yield p
    finally:
        p.kill()
        p.wait()


@win32
def test_live_child_title_returned(child):
    assert ct.console_title(child.pid, proc.proc_start(child.pid)) == "tab-title-probe"


@win32
def test_mismatched_start_returns_none(child):
    assert ct.console_title(child.pid, "1") is None


@win32
def test_repeated_reads_stay_stable_and_restore_own_console(child):
    start = proc.proc_start(child.pid)
    assert [ct.console_title(child.pid, start) for _ in range(3)] == ["tab-title-probe"] * 3


@win32
def test_dead_pid_returns_none():
    p = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    start = proc.proc_start(p.pid)
    p.wait()
    assert ct.console_title(p.pid, start) is None


@win32
def test_attach_denied_returns_none(monkeypatch):
    monkeypatch.setattr(ct, "_start_matches", lambda pid, start: True)
    monkeypatch.setattr(ct, "_read_title", lambda pid: None)
    assert ct.console_title(4242, "1") is None


def test_start_mismatch_skips_attach(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ct, "_start_matches", lambda pid, start: False)
    monkeypatch.setattr(ct, "_read_title", lambda pid: pytest.fail("attached despite mismatch"))
    assert ct.console_title(4242, "1") is None


def test_start_changing_during_read_returns_none(monkeypatch):
    seen = iter([True, False])
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ct, "_start_matches", lambda pid, start: next(seen))
    monkeypatch.setattr(ct, "_read_title", lambda pid: "stale")
    assert ct.console_title(4242, "1") is None


def test_matching_start_returns_title(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ct, "_start_matches", lambda pid, start: True)
    monkeypatch.setattr(ct, "_read_title", lambda pid: "claude - proj")
    assert ct.console_title(4242, "1") == "claude - proj"


@pytest.mark.parametrize("pid,start", [(0, "1"), (-3, "1"), (True, "1"), ("7", "1"), (7, ""), (7, None)])
def test_invalid_arguments_return_none(monkeypatch, pid, start):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ct, "_read_title", lambda p: pytest.fail("attached on invalid input"))
    assert ct.console_title(pid, start) is None


@pytest.mark.parametrize("plat", ["darwin", "linux"])
def test_non_win32_returns_none(monkeypatch, plat):
    monkeypatch.setattr(sys, "platform", plat)
    monkeypatch.setattr(ct, "_read_title", lambda p: pytest.fail("attached off win32"))
    assert ct.console_title(4242, "1") is None
