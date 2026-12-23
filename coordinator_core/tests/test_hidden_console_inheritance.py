"""Exact process counts (job object) for which children inherit a hidden console."""
from __future__ import annotations

import ctypes
import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
from ctypes import wintypes as w
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.skipif(sys.platform != "win32", reason="Windows consoles")]

INIT = Path(__file__).resolve().parents[1] / "__init__.py"
NOWIN, DETACHED, SUSPENDED = 0x08000000, 0x8, 0x4
PROCESS_LOAD_STOP_FOR = {"console-hosts-of-hidden-parents": "test_a_console_host_per_call_put_back_turns_the_check_red"}

INNER = r'''
import ctypes, json, os, subprocess, sys
src = open(sys.argv[1], encoding="utf-8").read().split("# Hold this import")[0]
ns = {"__name__": "under_test"}
real_init = subprocess.Popen.__init__
exec(compile(src, sys.argv[1], "exec"), ns)
kind, n = sys.argv[2], int(sys.argv[3])
if kind == "private":
    ns["keep_console_private"]()
if kind == "inherited-mark":
    os.environ["COORDINATOR_CONSOLE_PRIVATE"] = "1"
    ns = {"__name__": "under_test"}
    subprocess.Popen.__init__ = real_init
    exec(compile(src, sys.argv[1], "exec"), ns)
if kind == "noconsole":
    import _winapi
    seen = []
    def spy(*a):
        seen.append(a[5])
        raise OSError("not started")
    _winapi.CreateProcess = spy
    ns["_spawner_has_console"] = lambda: False
    try:
        subprocess.run(["git", "--version"], capture_output=True, creationflags=0x08000000)
    except OSError:
        pass
    print(json.dumps(seen))
if kind in ("survive", "survive-popen"):
    mark = sys.argv[4]
    body = "import sys,time;time.sleep(5);open(sys.argv[1],'w').write('alive')"
    ns["_spawner_has_console"] = lambda: False  # a hidden console, whatever the pseudoconsole reports
    child = subprocess.Popen([sys.executable, "-I", "-c", body, mark], stdout=-1, stderr=-1)
    open(mark + ".started", "w").close()
    import time
    time.sleep(60)
if kind == "visible":
    ns["_spawner_has_console"] = lambda: True
git = ["git", "--version"]
listing = [sys.executable, "-I", "-c",
    "import ctypes;b=(ctypes.c_uint32*64)();n=ctypes.windll.kernel32.GetConsoleProcessList(b,64);print(list(b[:n]))"]
for _ in range(n):
    if kind == "popen":
        subprocess.Popen(git, stdout=-1, stderr=-1, creationflags=0x08000000).communicate()
    elif kind == "uncaptured":
        subprocess.run(git, stdout=subprocess.DEVNULL, creationflags=0x08000000)
    else:
        flags = {"group": 0x200, "breakaway": 0x01000000}.get(kind, 0)
        subprocess.run(git, capture_output=True, creationflags=flags | 0x08000000)
if kind == "long":
    child = subprocess.Popen(listing, stdout=-1, stderr=-1)
    print(json.dumps(os.getpid() in json.loads(child.communicate()[0])))
'''


class _Acc(ctypes.Structure):
    _fields_ = [(x, ctypes.c_longlong) for x in "abcd"] + [(x, w.DWORD) for x in ("pf", "total", "active", "term")]


def _counted(kind: str, n: int, parent_flags: int = NOWIN) -> tuple[int, str]:
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.restype = w.HANDLE
    job = k.CreateJobObjectW(None, None)
    proc = subprocess.Popen(
        [sys.executable, "-I", "-c", INNER, str(INIT), kind, str(n)],
        creationflags=parent_flags | SUSPENDED, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    assert k.AssignProcessToJobObject(w.HANDLE(job), w.HANDLE(int(proc._handle)))
    ctypes.WinDLL("ntdll").NtResumeProcess(w.HANDLE(int(proc._handle)))
    out, err = proc.communicate(timeout=60)
    assert proc.returncode == 0, err
    acc = _Acc()
    k.QueryInformationJobObject(w.HANDLE(job), 1, ctypes.byref(acc), ctypes.sizeof(acc), None)
    k.CloseHandle(w.HANDLE(job))
    return acc.total, out.decode()


@pytest.mark.parametrize(
    "kind,parent_flags,per_call",
    [
        ("run", NOWIN, 1),
        ("visible", NOWIN, 2),
        ("uncaptured", NOWIN, 2),
        ("private", NOWIN, 2),
        ("inherited-mark", NOWIN, 2),
        ("popen", NOWIN, 2),
        ("group", NOWIN, 2),
    ],
)
def test_processes_started_per_git_call(kind, parent_flags, per_call):
    # "visible" keeps the caller's CREATE_NO_WINDOW: the visible-console branch is unchanged.
    assert _counted(kind, 6, parent_flags)[0] - _counted(kind, 1, parent_flags)[0] == 5 * per_call


def test_a_console_host_per_call_put_back_turns_the_check_red():
    assert _counted("private", 6)[0] - _counted("private", 1)[0] != 5


def test_an_unwaited_child_stays_off_the_spawners_console():
    assert json.loads(_counted("long", 0)[1]) is False


def _close_console_of_a_spawner(argv: list[str], started: Path) -> None:
    """Run argv on a pseudoconsole (no window), wait for `started`, then close that console."""
    k = ctypes.WinDLL("kernel32", use_last_error=True)

    class Coord(ctypes.Structure):
        _fields_ = [("x", ctypes.c_short), ("y", ctypes.c_short)]

    class Startup(ctypes.Structure):
        _fields_ = [("cb", w.DWORD), ("p1", ctypes.c_void_p * 3), ("n", w.DWORD * 7), ("flags", w.DWORD),
                    ("s", w.WORD * 2), ("p2", ctypes.c_void_p), ("std", w.HANDLE * 3), ("attributes", ctypes.c_void_p)]

    class Info(ctypes.Structure):
        _fields_ = [("process", w.HANDLE), ("thread", w.HANDLE), ("pid", w.DWORD), ("tid", w.DWORD)]

    in_read, in_write, out_read, out_write = (w.HANDLE() for _ in range(4))
    assert k.CreatePipe(ctypes.byref(in_read), ctypes.byref(in_write), None, 0)
    assert k.CreatePipe(ctypes.byref(out_read), ctypes.byref(out_write), None, 0)
    console = ctypes.c_void_p()
    assert k.CreatePseudoConsole(Coord(80, 25), in_read, out_write, 0, ctypes.byref(console)) == 0

    def drain() -> None:
        buffer, got = ctypes.create_string_buffer(4096), w.DWORD()
        while k.ReadFile(out_read, buffer, 4096, ctypes.byref(got), None) and got.value:
            pass

    threading.Thread(target=drain, daemon=True).start()
    size = ctypes.c_size_t()
    k.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(size))
    attributes = ctypes.create_string_buffer(size.value)
    assert k.InitializeProcThreadAttributeList(attributes, 1, 0, ctypes.byref(size))
    assert k.UpdateProcThreadAttribute(attributes, 0, ctypes.c_size_t(0x20016), console, ctypes.sizeof(console), None, None)
    startup, info = Startup(), Info()
    startup.cb, startup.flags, startup.attributes = ctypes.sizeof(startup), 0x100, ctypes.addressof(attributes)
    assert k.CreateProcessW(None, ctypes.create_unicode_buffer(subprocess.list2cmdline(argv)), None, None, False,
                            0x80000, None, None, ctypes.byref(startup), ctypes.byref(info))
    try:
        deadline = time.monotonic() + 20
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        assert started.exists()
        k.ClosePseudoConsole(console)
        assert k.WaitForSingleObject(info.process, 20000) == 0  # the close ended the spawner
    finally:
        k.TerminateProcess(info.process, 1)
        for handle in (info.process, info.thread, in_read, in_write, out_write):
            k.CloseHandle(handle)


def test_a_child_survives_the_closing_of_its_spawners_console(tmp_path):
    mark = tmp_path / "alive"
    started = tmp_path / "alive.started"
    _close_console_of_a_spawner([sys.executable, "-I", "-c", INNER, str(INIT), "survive", "0", str(mark)], started)
    deadline = time.monotonic() + 20
    while not mark.exists() and time.monotonic() < deadline:
        time.sleep(0.2)
    assert mark.exists()


def test_a_spawner_without_a_console_opens_no_window():
    flags = json.loads(_counted("noconsole", 0, DETACHED)[1])
    assert len(flags) == 1 and flags[0] & NOWIN


def test_the_warm_server_keeps_its_console_private():
    server = (INIT.parent / "warm" / "server.py").read_text(encoding="utf-8")
    assert server.index("keep_console_private()") < server.index("return _run_guarded()")


def test_the_lease_liveness_fallback_sends_no_console_event(monkeypatch):
    spec = importlib.util.spec_from_file_location("lease_under_test", INIT.parent / "walk_leg" / "lease.py")
    lease = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lease)
    sent = []
    monkeypatch.setattr(os, "kill", lambda *a: sent.append(a))
    assert lease._pid_exists(os.getpid()) is True
    assert sent == []


def test_a_breakaway_or_new_group_child_keeps_no_window(monkeypatch):
    ns = {"__name__": "under_test"}
    real = subprocess.Popen.__init__
    seen = []
    monkeypatch.setattr(subprocess.Popen, "__init__", lambda self, *a, **k: seen.append(k["creationflags"]))
    try:
        exec(compile(INIT.read_text(encoding="utf-8").split("# Hold this import")[0], str(INIT), "exec"), ns)
        ns["_spawner_has_console"] = lambda: False
        ns["_spawner_on_console"] = lambda: True
        for flags in (0x01000000, 0x200):
            subprocess.Popen.__init__(object(), ["x"], creationflags=flags)
    finally:
        subprocess.Popen.__init__ = real
    assert all(f & NOWIN for f in seen) and len(seen) == 2
