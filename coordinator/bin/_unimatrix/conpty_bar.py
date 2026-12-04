"""Run a host under a Windows pseudoconsole one row shorter than the console; this module is the only writer of the last row.

Windows counterpart of pty_bar.run_with_bar with the same contract. The ConPTY engine is
claude_author_control.relay_windows.ConPtyRelay. Importing the module is safe everywhere: kernel32 is bound
only inside `run_with_bar`, which returns None off Windows.
"""
from __future__ import annotations

import codecs
import os
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import Callable, Optional

_BIN = Path(__file__).resolve().parents[1]
for _path in (_BIN, _BIN / "lib"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from _unimatrix import pty_bar  # noqa: E402

BAR_ROWS = 1
BAR_ENABLED = False
LINE_SECONDS = pty_bar.LINE_SECONDS
REPAINT_SECONDS = pty_bar.REPAINT_SECONDS
WAIT_SECONDS = pty_bar.WAIT_SECONDS
POLL_SECONDS = 0.25


def child_rows(outer_rows: int) -> int:
    """Rows the child gets when the console has `outer_rows`."""
    return max(outer_rows - BAR_ROWS, 1)


class _ConsoleOutput:
    def __init__(self, write_text: Callable[[str], None]) -> None:
        self._write_text = write_text
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def child(self, data: bytes, *, final: bool = False) -> None:
        text = self._decoder.decode(data, final=final)
        if text:
            self._write_text(text)

    def control(self, data: bytes) -> None:
        # invariant: a complete paint packet cannot consume an unfinished child glyph.
        self._write_text(data.decode("utf-8"))


def _wide_console_output(api, handle) -> _ConsoleOutput:
    write = api.k.WriteConsoleW
    write.argtypes = [api.w.HANDLE, api.ctypes.c_void_p, api.w.DWORD,
                      api.ctypes.POINTER(api.w.DWORD), api.ctypes.c_void_p]
    write.restype = api.w.BOOL

    def write_text(text: str) -> None:
        data = text.encode("utf-16-le")
        while data:
            count = api.w.DWORD()
            if not write(handle, data, len(data) // 2, api.ctypes.byref(count), None):
                raise api.error("WriteConsoleW")
            if not count.value:
                raise OSError("WriteConsoleW wrote 0 code units")
            data = data[2 * count.value:]

    return _ConsoleOutput(write_text)


class Bar:
    """Every byte written to the console, the child's output and the last-row paint, goes through here under one lock."""

    def __init__(self, fd: int, rows: int, cols: int, *, console: Optional[_ConsoleOutput] = None) -> None:
        self.fd, self.rows, self.cols = fd, rows, cols
        self._console = console
        self._control = console.control if console is not None else None
        self.tracker = pty_bar.OutputTracker(child_rows(rows))
        self.line = ""
        self._painted: Optional[str] = None
        self._painted_at = 0.0
        self._blocked_since: Optional[float] = None
        self._closed = False
        self._lock = threading.RLock()

    def _write_child(self, data: bytes, *, final: bool = False) -> None:
        if self._console is not None:
            self._console.child(data, final=final)
        elif data:
            pty_bar._write_all(self.fd, data)

    def relay(self, data: bytes) -> None:
        """Write one chunk of child output, then repaint the bar if it is due and the stream is at a safe point."""
        with self._lock:
            self._write_child(self.tracker.feed(data))
            self._maybe_paint(time.monotonic())

    def set_line(self, line: str) -> None:
        with self._lock:
            self.line = line

    def tick(self) -> None:
        with self._lock:
            self._maybe_paint(time.monotonic())

    def resize(self, rows: int, cols: int) -> None:
        """Follow the console to a new size; the old last row is cleared when the console grew."""
        with self._lock:
            if (rows, cols) == (self.rows, self.cols) or rows < 2 or self._closed:
                return
            if rows > self.rows:
                pty_bar.clear_row(self.fd, self.rows, write=self._control)
            self.rows, self.cols = rows, cols
            self.tracker.child_rows = child_rows(rows)
            self.tracker.dirty = True

    def finish(self) -> None:
        """Flush any held sequence, blank the last row and stop painting."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._write_child(self.tracker.abandon(), final=True)
            pty_bar.clear_row(self.fd, self.rows, write=self._control)

    def _paint(self, now: float) -> None:
        pty_bar.paint_row(self.fd, self.line, self.rows, self.cols, write=self._control)
        self._painted, self._painted_at, self.tracker.dirty, self._blocked_since = self.line, now, False, None

    def _maybe_paint(self, now: float) -> None:
        if self._closed:
            return
        due = (self.tracker.dirty or self.line != self._painted
               or now - self._painted_at >= REPAINT_SECONDS)
        if not due:
            return
        if self.tracker.paintable():
            self._paint(now)
            return
        if self._blocked_since is None:
            self._blocked_since = now
        elif now - self._blocked_since >= WAIT_SECONDS:
            if not self.tracker.at_ground():
                self._write_child(self.tracker.abandon())
            self.tracker.saved = self.tracker.sync = False
            self._paint(now)


class _NoObservers:
    def on_input(self, data: bytes) -> None:
        pass

    def on_output(self, data: bytes) -> None:
        pass


def _is_console(rw, api, handle) -> bool:
    if handle is None:
        return False
    mode = api.w.DWORD(0)
    return bool(api.k.GetConsoleMode(handle, api.ctypes.byref(mode)))


def run_with_bar(command: list[str], line_for: Callable[[int], str], *, env: Optional[dict] = None,
                 on_start: Optional[Callable] = None) -> Optional[int]:
    """Run `command` under a pseudoconsole one row shorter than the real console, relaying I/O and resizes,
    and paint `line_for(child_pid)` on a worker thread. Returns the child's exit code or None when
    preflight prevents launch. Setup errors after preflight propagate without a direct retry.
    `on_start(relay)` runs once after setup succeeds and `relay.pid` contains the child PID.
    Returns None without starting anything while BAR_ENABLED is False."""
    if not BAR_ENABLED or os.name != "nt":
        return None
    try:
        stdout_fd = sys.stdout.fileno()
    except (OSError, ValueError, AttributeError):
        return None
    from claude_author_control import relay_windows as rw

    try:
        api = rw._get_api()
        hin = rw._std_handle(api, rw.STD_INPUT_HANDLE)
        hout = rw._std_handle(api, rw.STD_OUTPUT_HANDLE)
        if not (_is_console(rw, api, hin) and _is_console(rw, api, hout)):
            return None
        cols, rows = rw._console_size(api, hout)
        console = _wide_console_output(api, hout)
    except OSError:
        return None
    if rows < 2:
        return None

    child_env = dict(os.environ if env is None else env)
    for name in ("LINES", "COLUMNS"):
        child_env.pop(name, None)
    child_env[pty_bar.OWNED_ENV] = "1"

    bar = Bar(stdout_fd, rows, cols, console=console)
    try:
        relay = rw.ConPtyRelay(api, command, child_env, _NoObservers(), reserve_rows=BAR_ROWS,
                               output_sink=bar.relay, on_drained=bar.finish)
    except BaseException:
        # A constructor failure can follow CreateProcessW, even if on_start never ran.
        with suppress(OSError):
            bar.finish()
        raise

    stop = threading.Event()

    def worker() -> None:
        next_line = 0.0
        while not stop.is_set():
            now = time.monotonic()
            if now >= next_line:
                next_line = now + LINE_SECONDS
                try:
                    bar.set_line(str(line_for(relay.pid)))
                except Exception:
                    bar.set_line("")
            try:
                new_cols, new_rows = rw._console_size(api, hout)
                bar.resize(new_rows, new_cols)
            except OSError:
                pass
            bar.tick()
            stop.wait(POLL_SECONDS)

    thread = threading.Thread(target=worker, name="conpty-bar-line", daemon=True)
    try:
        if on_start is not None:
            on_start(relay)
        thread.start()
        return relay.wait()
    finally:
        stop.set()
        if thread.is_alive():
            thread.join(timeout=WAIT_SECONDS)
        bar.finish()
