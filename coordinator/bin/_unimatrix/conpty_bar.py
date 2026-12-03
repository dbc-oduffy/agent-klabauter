"""Run a host under a Windows pseudoconsole one row shorter than the console; this module is the only writer of the last row.

Windows counterpart of pty_bar.run_with_bar with the same contract. The ConPTY engine is
claude_author_control.relay_windows.ConPtyRelay. Importing the module is safe everywhere: kernel32 is bound
only inside `run_with_bar`, which returns None off Windows.
"""
from __future__ import annotations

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


class Bar:
    """Every byte written to the console, the child's output and the last-row paint, goes through here under one lock."""

    def __init__(self, fd: int, rows: int, cols: int) -> None:
        self.fd, self.rows, self.cols = fd, rows, cols
        self.tracker = pty_bar.OutputTracker(child_rows(rows))
        self.line = ""
        self._painted: Optional[str] = None
        self._painted_at = 0.0
        self._blocked_since: Optional[float] = None
        self._closed = False
        self._lock = threading.RLock()

    def relay(self, data: bytes) -> None:
        """Write one chunk of child output, then repaint the bar if it is due and the stream is at a safe point."""
        with self._lock:
            pty_bar._write_all(self.fd, self.tracker.feed(data))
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
                pty_bar.clear_row(self.fd, self.rows)
            self.rows, self.cols = rows, cols
            self.tracker.child_rows = child_rows(rows)
            self.tracker.dirty = True

    def finish(self) -> None:
        """Flush any held sequence, blank the last row and stop painting."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            held = self.tracker.abandon()
            if held:
                pty_bar._write_all(self.fd, held)
            pty_bar.clear_row(self.fd, self.rows)

    def _paint(self, now: float) -> None:
        pty_bar.paint_row(self.fd, self.line, self.rows, self.cols)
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
                held = self.tracker.abandon()
                if held:
                    pty_bar._write_all(self.fd, held)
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
    except OSError:
        return None
    if rows < 2:
        return None

    child_env = dict(os.environ if env is None else env)
    for name in ("LINES", "COLUMNS"):
        child_env.pop(name, None)
    child_env[pty_bar.OWNED_ENV] = "1"

    bar = Bar(stdout_fd, rows, cols)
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
