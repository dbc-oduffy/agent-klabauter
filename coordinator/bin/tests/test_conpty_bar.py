"""conpty_bar: the Windows status-bar host. Pure helpers and the Bar writer run everywhere; run_with_bar is
driven through a fake relay off Windows and through a real pseudoconsole on win32."""
from __future__ import annotations

import os
import re
import sys
import types
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
for _p in (BIN, BIN / "lib"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from _unimatrix import conpty_bar as cb  # noqa: E402
from claude_author_control import relay_windows as rw  # noqa: E402

POSIX = pytest.mark.skipif(os.name == "nt", reason="drives the bar through a POSIX pipe fd")
win32 = pytest.mark.skipif(sys.platform != "win32", reason="ConPTY is Windows-only")


@pytest.fixture
def pipe():
    r, w = os.pipe()
    os.set_blocking(r, False)
    yield r, w
    os.close(r)
    os.close(w)


def _drain(r) -> str:
    out = b""
    while True:
        try:
            chunk = os.read(r, 65536)
        except BlockingIOError:
            break
        if not chunk:
            break
        out += chunk
    return out.decode("utf-8")


def test_the_child_gets_one_row_fewer_and_never_below_one():
    assert [cb.child_rows(n) for n in (1, 2, 24, 50)] == [1, 1, 23, 49]


def test_import_binds_no_kernel32_and_off_windows_nothing_starts():
    assert rw._api is None or sys.platform == "win32"
    if os.name != "nt":
        assert cb.run_with_bar([sys.executable, "-c", "pass"], lambda pid: "x") is None


@POSIX
def test_child_output_then_the_bar_on_the_last_row(pipe):
    r, w = pipe
    bar = cb.Bar(w, 24, 80)
    bar.set_line("name · ctx · ~$1.00")
    bar.relay(b"hello\r\n")
    out = _drain(r)
    assert out.startswith("hello\r\n")
    assert "\x1b[24;1H" in out and "name · ctx · ~$1.00" in out


@POSIX
def test_no_paint_lands_inside_a_split_escape_sequence(pipe):
    r, w = pipe
    bar = cb.Bar(w, 24, 80)
    bar.set_line("BAR")
    bar.relay(b"\x1b[3")
    assert "BAR" not in _drain(r)
    bar.relay(b"1mred")
    assert "BAR" in _drain(r)


@POSIX
def test_no_paint_between_a_cursor_save_and_its_restore(pipe):
    r, w = pipe
    bar = cb.Bar(w, 24, 80)
    bar.set_line("BAR")
    bar.relay(b"\x1b7")
    assert "BAR" not in _drain(r)
    bar.relay(b"\x1b8")
    assert "BAR" in _drain(r)


@POSIX
def test_a_stuck_sequence_is_released_after_the_wait_and_the_bar_paints(pipe, monkeypatch):
    r, w = pipe
    bar = cb.Bar(w, 24, 80)
    bar.set_line("BAR")
    ticks = iter([100.0, 100.0, 100.0 + cb.WAIT_SECONDS + 1])
    monkeypatch.setattr(cb.time, "monotonic", lambda: next(ticks))
    bar.relay(b"\x1b[3")
    assert "BAR" not in _drain(r)
    bar.tick()
    assert "BAR" not in _drain(r)
    bar.tick()
    assert "BAR" in _drain(r)


@POSIX
def test_a_changed_line_repaints_and_an_unchanged_one_waits_for_the_repaint_interval(pipe, monkeypatch):
    r, w = pipe
    bar = cb.Bar(w, 24, 80)
    bar.set_line("ONE")
    bar.tick()
    assert "ONE" in _drain(r)
    base = cb.time.monotonic()
    monkeypatch.setattr(cb.time, "monotonic", lambda: base + 0.01)
    bar.tick()
    assert _drain(r) == ""
    bar.set_line("TWO")
    bar.tick()
    assert "TWO" in _drain(r)


@POSIX
def test_growing_the_console_clears_the_old_last_row_and_paints_the_new_one(pipe):
    r, w = pipe
    bar = cb.Bar(w, 24, 80)
    bar.set_line("BAR")
    bar.tick()
    _drain(r)
    bar.resize(30, 100)
    assert bar.tracker.child_rows == 29
    assert "\x1b[24;1H\x1b[2K" in _drain(r)
    bar.tick()
    assert "\x1b[30;1H" in _drain(r)


@POSIX
def test_finish_blanks_the_row_flushes_held_bytes_and_stops_painting(pipe):
    r, w = pipe
    bar = cb.Bar(w, 24, 80)
    bar.set_line("BAR")
    bar.relay(b"\x1b[3")
    _drain(r)
    bar.finish()
    out = _drain(r)
    assert out.startswith("\x1b[3") and "\x1b[24;1H\x1b[2K" in out
    bar.set_line("LATE")
    bar.tick()
    bar.relay(b"x")
    assert "LATE" not in _drain(r)


class _FakeRelay:
    instances: list = []

    def __init__(self, api, argv, env, observers, *, reserve_rows=0, output_sink=None, on_drained=None):
        self.argv, self.env, self.reserve_rows, self.pid = argv, env, reserve_rows, 4242
        self.sink, self.on_drained = output_sink, on_drained
        _FakeRelay.instances.append(self)
        output_sink(b"child-out")

    def wait(self):
        self.on_drained()
        return 5


@POSIX
def test_the_bar_ships_off_and_a_console_launch_starts_nothing(pipe, monkeypatch):
    _, w = pipe
    _FakeRelay.instances.clear()
    assert cb.BAR_ENABLED is False
    monkeypatch.setattr(cb, "os", types.SimpleNamespace(name="nt", environ={}))
    monkeypatch.setattr(sys, "stdout", types.SimpleNamespace(fileno=lambda: w))
    monkeypatch.setattr(rw, "_get_api", lambda: object())
    monkeypatch.setattr(rw, "_std_handle", lambda api, which: which)
    monkeypatch.setattr(rw, "_console_size", lambda api, h: (80, 24))
    monkeypatch.setattr(rw, "ConPtyRelay", _FakeRelay)
    monkeypatch.setattr(cb, "_is_console", lambda rw_, api, handle: True)
    started = []
    assert cb.run_with_bar(["codex"], lambda pid: "x", on_start=started.append) is None
    assert _FakeRelay.instances == [] and started == []


@pytest.fixture
def bar_on(monkeypatch):
    monkeypatch.setattr(cb, "BAR_ENABLED", True)


@POSIX
def test_run_with_bar_on_a_console_reserves_one_row_marks_the_env_and_returns_the_exit_code(pipe, monkeypatch, bar_on):
    r, w = pipe
    _FakeRelay.instances.clear()
    monkeypatch.setattr(cb, "os", types.SimpleNamespace(name="nt", environ={"LINES": "9", "KEEP": "1"}))
    monkeypatch.setattr(sys, "stdout", types.SimpleNamespace(fileno=lambda: w))
    monkeypatch.setattr(rw, "_get_api", lambda: object())
    monkeypatch.setattr(rw, "_std_handle", lambda api, which: which)
    monkeypatch.setattr(rw, "_console_size", lambda api, h: (80, 24))
    monkeypatch.setattr(rw, "ConPtyRelay", _FakeRelay)
    monkeypatch.setattr(cb, "_is_console", lambda rw_, api, handle: True)
    started, asked = [], []

    def line_for(pid):
        asked.append(pid)
        return "BARLINE"

    code = cb.run_with_bar(["codex", "--x"], line_for, on_start=started.append)
    assert code == 5
    relay = _FakeRelay.instances[0]
    assert relay.reserve_rows == 1 and relay.argv == ["codex", "--x"]
    assert relay.env == {"KEEP": "1", cb.pty_bar.OWNED_ENV: "1"}
    assert len(started) == 1 and started[0] is relay and started[0].pid == 4242
    assert asked and set(asked) == {4242}
    out = _drain(r)
    assert out.startswith("child-out") and "\x1b[24;1H\x1b[2K" in out


@POSIX
def test_run_with_bar_without_a_console_starts_nothing(pipe, monkeypatch, bar_on):
    _, w = pipe
    _FakeRelay.instances.clear()
    monkeypatch.setattr(cb, "os", types.SimpleNamespace(name="nt", environ={}))
    monkeypatch.setattr(sys, "stdout", types.SimpleNamespace(fileno=lambda: w))
    monkeypatch.setattr(rw, "_get_api", lambda: object())
    monkeypatch.setattr(rw, "_std_handle", lambda api, which: which)
    monkeypatch.setattr(rw, "ConPtyRelay", _FakeRelay)
    monkeypatch.setattr(cb, "_is_console", lambda rw_, api, handle: False)
    assert cb.run_with_bar(["codex"], lambda pid: "x") is None
    assert _FakeRelay.instances == []


@POSIX
def test_run_with_bar_on_a_one_row_console_starts_nothing(pipe, monkeypatch, bar_on):
    _, w = pipe
    monkeypatch.setattr(cb, "os", types.SimpleNamespace(name="nt", environ={}))
    monkeypatch.setattr(sys, "stdout", types.SimpleNamespace(fileno=lambda: w))
    monkeypatch.setattr(rw, "_get_api", lambda: object())
    monkeypatch.setattr(rw, "_std_handle", lambda api, which: which)
    monkeypatch.setattr(rw, "_console_size", lambda api, h: (80, 1))
    monkeypatch.setattr(cb, "_is_console", lambda rw_, api, handle: True)
    assert cb.run_with_bar(["codex"], lambda pid: "x") is None


@POSIX
def test_windows_preflight_error_allows_one_direct_launch(pipe, monkeypatch, bar_on):
    _, w = pipe
    monkeypatch.setattr(cb, "os", types.SimpleNamespace(name="nt"))
    monkeypatch.setattr(sys, "stdout", types.SimpleNamespace(fileno=lambda: w))

    def unavailable():
        raise OSError("ConPTY unavailable")

    monkeypatch.setattr(rw, "_get_api", unavailable)
    started = []
    code = cb.run_with_bar(["muse"], lambda pid: "x", on_start=started.append)
    assert code is None
    assert started == []


@POSIX
@pytest.mark.parametrize("child_created", [False, True], ids=["ambiguous", "post-spawn"])
def test_windows_constructor_error_prevents_direct_retry(pipe, monkeypatch, bar_on, child_created):
    r, w = pipe
    monkeypatch.setattr(cb, "os", types.SimpleNamespace(name="nt", environ={}))
    monkeypatch.setattr(sys, "stdout", types.SimpleNamespace(fileno=lambda: w))
    monkeypatch.setattr(rw, "_get_api", lambda: object())
    monkeypatch.setattr(rw, "_std_handle", lambda api, which: which)
    monkeypatch.setattr(rw, "_console_size", lambda api, handle: (80, 24))
    monkeypatch.setattr(cb, "_is_console", lambda *args: True)
    events, started = [], []
    error = OSError("relay setup failed")

    def fail_setup(relay, argv, env):
        events.append(("setup", argv))
        if child_created:
            relay.pid = 4242
            relay._sink(b"child output")
        raise error

    monkeypatch.setattr(rw.ConPtyRelay, "_start", fail_setup)
    monkeypatch.setattr(rw.ConPtyRelay, "_restore_modes", lambda relay: events.append("restore modes"))
    monkeypatch.setattr(rw.ConPtyRelay, "_close_handles", lambda relay: events.append("close handles"))

    def launch():
        code = cb.run_with_bar(["muse"], lambda pid: "x", on_start=started.append)
        if code is None:
            events.append("direct launch")

    with pytest.raises(OSError, match="relay setup failed") as raised:
        launch()
    assert raised.value is error
    assert events == [("setup", ["muse"]), "restore modes", "close handles"]
    assert started == []
    if child_created:
        out = _drain(r)
        assert out.startswith("child output")
        assert "\x1b[24;1H\x1b[2K" in out


@POSIX
def test_posix_callback_receives_the_actual_child_pid_once():
    from test_pty_bar import DRIVER, _session

    driver = DRIVER.replace("len(started)", "[child.pid for child in started]")
    child = "import os, sys; print('CHILD_PID', os.getpid(), flush=True); sys.exit(7)"
    _, seen, _ = _session(child, driver=driver, limit=2)
    match = re.search(rb"CHILD_PID (\d+)", seen)
    assert match is not None, seen
    assert b"CODE 7 STARTED [" + match[1] + b"]" in seen


@POSIX
def test_posix_openpty_error_allows_direct_launch():
    from test_pty_bar import DRIVER, _session

    driver = DRIVER.replace("code = pb.run_with_bar", """import pty
def unavailable():
    raise OSError("PTY unavailable")
pty.openpty = unavailable
code = pb.run_with_bar""")
    _, seen, _ = _session("raise AssertionError('child must not start')", driver=driver, limit=2)
    assert b"CODE None STARTED 0" in seen
    assert b"child must not start" not in seen


@POSIX
def test_posix_post_spawn_setup_error_propagates_after_reaping():
    from test_pty_bar import DRIVER, _session

    driver = DRIVER.split("code = pb.run_with_bar", 1)[0] + """
import subprocess
import termios
original = termios.tcgetattr(0)
real_popen = subprocess.Popen
children = []
def spawn(*args, **kwargs):
    child = real_popen(*args, **kwargs)
    children.append(child)
    return child
subprocess.Popen = spawn
def fail_setup(*args):
    raise RuntimeError("terminal setup failed")
pb._cursor_row = fail_setup
try:
    pb.run_with_bar([sys.executable, "-c", sys.argv[2]], line_for, on_start=started.append)
except RuntimeError as error:
    restored = termios.tcgetattr(0)
    # The kernel can set PENDIN when returning to canonical input.
    pendin = getattr(termios, "PENDIN", 0)
    original[3] &= ~pendin
    restored[3] &= ~pendin
    print("ERROR", error, "REAPED", [child.returncode is not None for child in children],
          "MODES RESTORED", restored == original, "STARTED", len(started), flush=True)
"""
    _, seen, _ = _session("import time; time.sleep(1)", driver=driver, limit=2)
    assert b"ERROR terminal setup failed REAPED [True] MODES RESTORED True STARTED 0" in seen


@win32
def test_live_a_redirected_stdout_is_not_a_console_so_nothing_starts(tmp_path, monkeypatch):
    with open(tmp_path / "out.txt", "wb") as handle:
        monkeypatch.setattr(sys, "stdout", handle)
        assert cb.run_with_bar([sys.executable, "-c", "pass"], lambda pid: "x") is None
