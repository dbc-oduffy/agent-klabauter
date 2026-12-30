"""pty_bar: the relay runs a child on a pty one row shorter and is the only writer of the last row.

POSIX cases drive `run_with_bar` in a subprocess on a real pty and fold its output into the host-parity proof's Screen.
"""

import importlib.util
import json
import os
import re
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


pb = _load("pty_bar_under_test", BIN / "_unimatrix" / "pty_bar.py")
proof = _load("host_parity_proof_for_pty_bar", BIN / "unimatrix-host-parity-proof.py")
POSIX = pytest.mark.skipif(sys.platform == "win32", reason="the pty relay is POSIX only")
BAR = "BAR-TEXT"
ROWS, COLS = 24, 80

DRIVER = """
import importlib.util, sys
spec = importlib.util.spec_from_file_location("pb", sys.argv[1])
pb = importlib.util.module_from_spec(spec)
sys.modules["pb"] = pb
spec.loader.exec_module(pb)
pb.REPAINT_SECONDS, pb.LINE_SECONDS = 0.1, 0.05
started = []
import os
calls = []
def line_for(pid):
    calls.append(1)
    if os.environ.get("BAR_FAILS") and len(calls) > 1:
        raise RuntimeError("line source failed")
    return "BAR-TEXT"
code = pb.run_with_bar([sys.executable, "-c", sys.argv[2]], line_for, on_start=started.append)
print("CODE", code, "STARTED", len(started), flush=True)
"""


FAULT_DRIVER = DRIVER.replace("code = pb.run_with_bar", """import errno
real_write, faults = os.write, []
def write(fd, data):
    if fd > 2 and len(data) <= 512 and os.environ["FAULT"] and (os.environ["FAULT"] == "eio" or not faults):
        faults.append(1)
        raise OSError(errno.EIO if os.environ["FAULT"] == "eio" else errno.EAGAIN, "injected")
    return real_write(fd, data)
os.write = write
code = pb.run_with_bar""")


@pytest.fixture(autouse=True)
def _own_home(monkeypatch, tmp_path_factory):
    """trap: `_session` reports the cursor at row 1, so a notice the driver prints about this box's settings home before
    the relay starts would be written over by the child."""
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))


def _session(child, *, typed=b"", settle=0.6, limit=20.0, cursor=(1, 1), resize=None, env_extra=None, driver=DRIVER):
    """Run `child` under run_with_bar on a ROWSxCOLS pty acting as the terminal; snapshot the screen `settle`
    seconds after the child prints READY. Returns (lines, seen, screen)."""
    import fcntl
    import pty
    import struct
    import termios

    master, slave = pty.openpty()
    fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLS, 0, 0))
    env = dict(os.environ, LINES=str(ROWS), COLUMNS=str(COLS), **(env_extra or {}))
    # trap: unbuffered, a child writes one line in pieces, and the bar is painted between them.
    env.pop("PYTHONUNBUFFERED", None)
    proc = subprocess.Popen([sys.executable, "-c", driver, str(BIN / "_unimatrix" / "pty_bar.py"), child],
                            stdin=slave, stdout=slave, stderr=slave, env=env)
    os.close(slave)
    screen = proof.Screen(ROWS, COLS)
    seen, snap, ready_at, resized, end = b"", None, None, False, time.monotonic() + limit
    try:
        while time.monotonic() < end and not re.search(rb"STARTED [^\n]*\n", seen):
            if select.select([master], [], [], 0.05)[0]:
                try:
                    data = os.read(master, 65536)
                except OSError:
                    break
                seen += data
                screen.feed(data)
                if b"\x1b[6n" in data:
                    os.write(master, f"\x1b[{cursor[0]};{cursor[1]}R".encode())
            if typed and b"READY" in seen:
                while typed:
                    typed = typed[os.write(master, typed[:512]):]
                    if select.select([master], [], [], 0)[0]:
                        data = os.read(master, 65536)
                        seen += data
                        screen.feed(data)
            if resize and not resized and b"READY" in seen:
                resized = True
                fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", resize[0], COLS, 0, 0))
                os.kill(proc.pid, signal.SIGWINCH)
                screen = proof.Screen(resize[0], COLS)
                seen += b"|RESIZED|"
                ready_at = time.monotonic() - 0.0
                snap = None
                continue
            if b"READY" in seen and snap is None:
                ready_at = ready_at or time.monotonic()
                if time.monotonic() - ready_at >= settle:
                    lines = screen.lines()
                    if not resize or (b"ROWS" in seen and BAR in lines[-1]) or time.monotonic() - ready_at >= settle + 1.0:
                        snap = lines
    finally:
        proc.kill()
        proc.wait()
        os.close(master)
    return snap, seen, screen


def _child(body):
    return "import sys, time, os\n" + body + "\nprint('READY', flush=True)\ntime.sleep(1.8)\n"


@POSIX
def test_inline_output_scrolls_above_the_bar_and_the_bar_stays_on_the_last_row():
    lines, seen, screen = _session(_child("for n in range(1, 301): print('line', n)"))
    assert BAR in lines[-1]
    assert "line 300" in "\n".join(lines[:-1]) and BAR not in "\n".join(lines[:-1])
    assert "line 1" in screen.history and b"CODE 0 STARTED 1" in seen


@POSIX
def test_an_alternate_screen_child_keeps_the_bar_after_it_clears_the_screen():
    lines, _, _ = _session(_child("sys.stdout.write('\\x1b[?1049h\\x1b[2J\\x1b[Halt-body'); sys.stdout.flush()"))
    assert BAR in lines[-1] and "alt-body" in lines[0]


@POSIX
def test_a_full_region_reset_from_the_host_is_confined_to_the_child_region():
    body = ("sys.stdout.write('\\x1b[r'); sys.stdout.flush()\n"
            "for n in range(60): print('row', n)")
    lines, _, _ = _session(_child(body))
    assert BAR in lines[-1]
    assert sum(BAR in line for line in lines) == 1


@POSIX
def test_a_region_reset_split_across_reads_is_still_rewritten():
    body = ("sys.stdout.write('\\x1b['); sys.stdout.flush(); time.sleep(0.4)\n"
            "sys.stdout.write('r'); sys.stdout.flush()\n"
            "for n in range(60): print('row', n)")
    lines, _, _ = _session(_child(body))
    assert BAR in lines[-1] and sum(BAR in line for line in lines) == 1


@POSIX
def test_a_host_that_sizes_itself_from_dev_tty_sees_one_row_fewer():
    body = ("import fcntl, struct, termios\n"
            "fd = os.open('/dev/tty', os.O_RDWR)\n"
            "r, c, _, _ = struct.unpack('HHHH', fcntl.ioctl(fd, termios.TIOCGWINSZ, b'\\0' * 8))\n"
            "print('TTY', r, c, 'STDOUT', os.get_terminal_size(1).lines)")
    _, seen, _ = _session(_child(body))
    assert b"TTY 23 80 STDOUT 23" in seen


@POSIX
def test_the_child_leads_its_own_session_and_its_env_is_marked_and_unsized():
    body = "print('SID', os.getsid(0) == os.getpid(), 'OWNED', os.environ.get('COORDINATOR_STATUS_BAR_OWNED'), 'LINES', os.environ.get('LINES'), os.environ.get('COLUMNS'))"
    _, seen, _ = _session(_child(body))
    assert b"SID True OWNED 1 LINES None None" in seen


@POSIX
def test_the_child_exit_code_comes_back():
    _, seen, _ = _session("import sys; print('READY', flush=True); sys.exit(7)")
    assert b"CODE 7" in seen


@POSIX
def test_a_large_paste_and_large_output_pass_through_whole():
    child = ("import sys,tty; tty.setraw(0); print('READY', flush=True); n=0\n"
             "while n < 60000:\n d=sys.stdin.buffer.raw.read(4096); n+=len(d)\n"
             "sys.stdout.write('y'*100000); print('GOT', n, flush=True)")
    _, seen, _ = _session(child, typed=b"x" * 60000)
    assert b"GOT 60000" in seen and seen.count(b"y") >= 100000 and b"CODE 0" in seen


@POSIX
def test_a_background_process_holding_the_terminal_does_not_keep_the_launch_open():
    child = "import subprocess,sys; subprocess.Popen([sys.executable,'-c','import time; time.sleep(8)'])"
    began = time.monotonic()
    _, seen, _ = _session(child, limit=6.0)
    assert b"CODE 0" in seen and time.monotonic() - began < 6.0


@POSIX
def test_a_cursor_save_is_not_overwritten_by_a_paint_before_its_restore():
    body = ("sys.stdout.write('\\x1b[5;5HA\\x1b7\\x1b[10;10HB'); sys.stdout.flush(); time.sleep(0.5)\n"
            "sys.stdout.write('\\x1b8C'); sys.stdout.flush()")
    lines, _, _ = _session(_child(body))
    assert lines[4].startswith("    AC") and BAR in lines[-1]


@POSIX
def test_a_resize_resizes_the_child_and_moves_the_bar_to_the_new_last_row():
    body = ("import signal\n"
            "signal.signal(signal.SIGWINCH, lambda *a: print('ROWS', os.get_terminal_size(1).lines, flush=True))")
    lines, seen, _ = _session(_child(body), resize=(30,))
    assert b"ROWS 29" in seen and len(lines) == 30 and BAR in lines[-1]


@POSIX
def test_a_cursor_on_the_last_row_is_moved_off_it_before_the_child_starts():
    lines, _, _ = _session(_child("sys.stdout.write('HERE'); sys.stdout.flush()"), cursor=(ROWS, 1))
    assert lines[ROWS - 3].startswith("HERE") and BAR in lines[-1]


def test_a_launch_without_a_terminal_starts_nothing(monkeypatch):
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("started a child"))
    assert pb.run_with_bar(["true"], lambda pid: "x") is None


def test_the_helper_imports_without_the_posix_terminal_modules():
    assert not {"termios", "pty", "fcntl", "tty", "select"} & set(vars(pb))
    assert callable(pb.paint_row)


def test_paint_row_does_nothing_below_one_row_or_column(tmp_path):
    out = tmp_path / "out"
    fd = os.open(out, os.O_WRONLY | os.O_CREAT, 0o644)
    try:
        pb.paint_row(fd, "x", 0, 10)
        pb.paint_row(fd, "x", 10, 0)
        assert out.read_bytes() == b""
        pb.paint_row(fd, "hi", 5, 1)
        assert b"\x1b[5;1H" in out.read_bytes()
    finally:
        os.close(fd)


def test_paint_row_fits_wide_text_and_blanks_controls_to_the_width(tmp_path):
    out = tmp_path / "out"
    fd = os.open(out, os.O_WRONLY | os.O_CREAT, 0o644)
    try:
        pb.paint_row(fd, "漢字漢字\x1b[2J", 3, 6)
    finally:
        os.close(fd)
    screen = proof.Screen(3, 6)
    screen.feed(out.read_bytes())
    assert screen.lines()[-1] == "▌漢字"
    assert "\x1b" not in out.read_bytes().decode().split("38;5;252m")[1].split("\x1b[0m")[0]


UUID = "0b1c2d3e-4f50-4a6b-8c7d-9e0f1a2b3c4d"


def _painted(line: str, rows: int, cols: int, tmp_path) -> str:
    out = tmp_path / "out"
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        pb.paint_row(fd, line, rows, cols)
    finally:
        os.close(fd)
    screen = proof.Screen(rows, cols)
    screen.feed(out.read_bytes())
    return screen.lines()[-1]


def test_paint_row_keeps_the_id_whole_and_drops_the_trailing_segment(tmp_path):
    shown = _painted(f"codex · {UUID} · extra", 3, 50, tmp_path)
    assert UUID in shown and "extra" not in shown and shown.startswith("▌codex · ")


def test_paint_row_keeps_every_segment_that_fits(tmp_path):
    shown = _painted(f"codex · {UUID} · extra", 3, 80, tmp_path)
    assert f"codex · {UUID} · extra" in shown


def test_paint_row_keeps_a_workflow_segment_whole_and_drops_plain_ones(tmp_path):
    shown = _painted(f"name · wf {UUID} running · ## 50% ctx · ~$1.00", 3, 62, tmp_path)
    assert f"wf {UUID} running" in shown and "ctx" not in shown and "$" not in shown


def test_paint_row_drops_a_plain_first_segment_before_cutting_an_id(tmp_path):
    shown = _painted(f"a-long-session-name · {UUID}", 3, 40, tmp_path)
    assert UUID in shown and "session-name" not in shown


def test_paint_row_shows_a_full_warp_id_at_80_columns(tmp_path):
    run_id = "warp-2026-12-02-statusline-selectable-copyable-14f72c-20261202T123955-1ddeba"
    line = f"agent-klabauter-codex-mac-mini-loc-29 · wf {run_id} running"
    shown = _painted(line, 3, 80, tmp_path)
    assert shown.rstrip() == f"▌wf {run_id}"


def test_paint_row_cuts_only_when_one_id_alone_exceeds_the_width(tmp_path):
    assert UUID[:20] in _painted(f"x · {UUID}", 3, 21, tmp_path)


def test_paint_row_still_drops_plain_segments_without_any_id(tmp_path):
    shown = _painted("alpha · beta · gamma", 3, 9, tmp_path)
    assert shown.startswith("▌alpha") and "beta" not in shown


def test_the_tracker_rewrites_a_full_region_reset_even_when_split_and_leaves_a_real_region_alone():
    t = pb.OutputTracker(23)
    assert t.feed(b"a\x1b[") == b"a" and not t.at_ground()
    assert t.feed(b"rb") == b"\x1b[1;23rb" and t.at_ground()
    assert t.feed(b"\x1b[;r") == b"\x1b[1;23r"
    assert t.feed(b"\x1b[2;10r") == b"\x1b[2;10r"
    assert t.feed(b"\x1b[1;23r") == b"\x1b[1;23r"


def test_the_tracker_gates_painting_on_save_sync_and_split_characters():
    t = pb.OutputTracker(23)
    t.feed(b"\x1b7")
    assert not t.paintable()
    t.feed(b"\x1b8")
    assert t.paintable()
    t.feed(b"\x1b[s")
    assert not t.paintable()
    t.feed(b"\x1b[u")
    t.feed(b"\x1b[?2026h")
    assert not t.paintable()
    t.feed(b"\x1b[?2026l")
    assert t.paintable() and t.dirty
    t.dirty = False
    t.feed("▌".encode()[:2])
    assert not t.paintable()
    t.feed("▌".encode()[2:])
    assert t.paintable()
    t.feed(b"\x1b]0;title")
    assert not t.paintable()
    t.feed(b"\x07")
    assert t.paintable()


def test_the_tracker_marks_clear_reset_and_alternate_screen_for_repaint_and_reasserts_the_region():
    t = pb.OutputTracker(23)
    for data in (b"\x1b[2J", b"\x1b[J", b"\x1b[?1049h", b"\x1b[?1049l", b"\x1bc", b"\x1b[!p"):
        t.dirty = False
        t.feed(data)
        assert t.dirty, data
    region = b"\x1b[1;23r"
    assert t.feed(b"\x1b[?1049h") == b"\x1b[?1049h" + region
    assert t.feed(b"\x1b[?1049l") == region + b"\x1b[?1049l"
    assert t.feed(b"\x1bc") == b"\x1bc" + region
    assert t.feed(b"\x1b[31mred\x1b[0m") == b"\x1b[31mred\x1b[0m"
    assert t.feed(b"\x1b]0;a\x1b\\x") == b"\x1b]0;a\x1b\\x"


@POSIX
def test_a_failing_line_source_clears_the_bar_instead_of_leaving_it_stale():
    lines, _, _ = _session(_child("sys.stdout.write('READY'); sys.stdout.flush()"), settle=1.0,
                           env_extra={"BAR_FAILS": "1"})
    assert BAR not in lines[-1]


@POSIX
def test_a_working_line_source_keeps_the_bar_painted():
    lines, _, _ = _session(_child("sys.stdout.write('READY'); sys.stdout.flush()"), settle=1.0)
    assert BAR in lines[-1]


HOST_REDRAWS = json.loads((Path(__file__).parent / "fixtures" / "pty_bar_host_redraws.json").read_text(encoding="utf-8"))


def _replay(chunks, rows, cols, step=64):
    tracker, screen = pb.OutputTracker(rows - 1), proof.Screen(rows, cols)
    screen.feed(pb.region_bytes(rows - 1))
    read, write = os.pipe()
    try:
        for data in chunks:
            raw = data.encode("utf-8")
            for at in range(0, len(raw), step):
                screen.feed(tracker.feed(raw[at:at + step]))
                if tracker.paintable():
                    pb.paint_row(write, BAR, rows, cols)
                    screen.feed(os.read(read, 65536))
                    tracker.dirty = False
    finally:
        os.close(read)
        os.close(write)
    return tracker, screen


@POSIX
def test_the_relay_holds_the_last_row_through_the_captured_muse_host_stream():
    stream = HOST_REDRAWS["muse_host_stream"]
    rows, cols = HOST_REDRAWS["outer_rows"], HOST_REDRAWS["outer_cols"]
    tracker, screen = _replay([stream["footer_scroll"], stream["follower_paint"], stream["turn_scroll"]], rows, cols)
    assert tracker.paintable()
    assert screen.last_row().startswith("▌") and BAR in screen.last_row()
    assert "loc-37" not in screen.last_row()


ECHO_CHILD = ("import sys, time\nprint('READY', flush=True)\nline = sys.stdin.readline()\n"
              "print('GOT', line.strip(), flush=True)\ntime.sleep(1.5)\n")


@POSIX
def test_a_transient_eagain_writing_the_child_is_retried_and_the_child_keeps_running():
    _, seen, _ = _session(ECHO_CHILD, typed=b"hello\n", env_extra={"FAULT": "eagain"}, driver=FAULT_DRIVER, settle=0.2)
    assert b"GOT hello" in seen and b"CODE 0 STARTED 1" in seen
    assert b"pty_bar:" not in seen


@POSIX
def test_a_hard_oserror_in_the_loop_logs_its_errno_and_site_before_terminating_the_child():
    _, seen, _ = _session(ECHO_CHILD, typed=b"hello\n", env_extra={"FAULT": "eio"}, driver=FAULT_DRIVER, settle=0.2)
    assert b"pty_bar: OSError errno=5 (EIO) at write-child" in seen
    assert b"GOT hello" not in seen and b"CODE 0 " not in seen and b"STARTED 1" in seen


def test_write_all_waits_out_eagain_then_gives_up_on_a_stalled_peer(monkeypatch):
    calls = {"n": 0}

    def flaky(fd, view):
        calls["n"] += 1
        if calls["n"] < 3:
            raise BlockingIOError(11, "again")
        return len(view)

    monkeypatch.setattr(pb.os, "write", flaky)
    monkeypatch.setattr("select.select", lambda *a: ([], [], []))
    pb._write_all(1, b"abc")
    assert calls["n"] == 3

    def stuck(fd, view):
        raise BlockingIOError(11, "again")

    clock = iter(x * 2.0 for x in range(100))
    monkeypatch.setattr(pb.os, "write", stuck)
    monkeypatch.setattr(pb.time, "monotonic", lambda: next(clock))
    with pytest.raises(TimeoutError):
        pb._write_all(1, b"abc")


HELD_DRIVER = DRIVER.replace("started = []", """import types
fake = types.ModuleType("_unimatrix")
fake.spawn_admission = types.SimpleNamespace(
    admit_before_spawn=lambda key, peak: types.SimpleNamespace(admitted=False, reason="HOLD memory", key=key, peak_gib=peak))
sys.modules["_unimatrix"] = fake
started = []""")


@POSIX
def test_held_admission_returns_one_with_the_reason_and_starts_no_child():
    _, seen, _ = _session(_child("pass"), driver=HELD_DRIVER)
    assert b"not admitted: HOLD memory" in seen and b"CODE 1 STARTED 0" in seen
    assert b"READY" not in seen
