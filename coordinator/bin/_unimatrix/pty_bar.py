"""Run a host on a pty one row shorter than the terminal; this relay is the only writer of the last row.

POSIX only: the child gets its own session with the slave as its controlling terminal. Importing the
module is safe everywhere (POSIX-only modules load inside `run_with_bar`); `paint_row` is portable.
"""
from __future__ import annotations

import errno
import os
import re
import sys
import threading
import time
import unicodedata
from typing import Callable, Optional

OWNED_ENV = "COORDINATOR_STATUS_BAR_OWNED"
WAIT_SECONDS = 1.0
REPAINT_SECONDS = 1.0
LINE_SECONDS = 1.0
CURSOR_REPORT_SECONDS = 0.25
_DROPPED_ENV = ("LINES", "COLUMNS")
_ALT_MODES = (47, 1047, 1049)
_SYNC_MODE = 2026
_PLAIN_PARAMS = re.compile(r"^[0-9;]*$")
_CURSOR_REPORT = re.compile(rb"\x1b\[(\d+);(\d+)R")
_STRING_END = re.compile(rb"[\x07\x1b]")


def _cells(ch: str) -> int:
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


_SEGMENT_SEP = " · "
_ID_TOKEN = re.compile(r"[A-Za-z0-9_-]{8,}")


def _width(text: str) -> int:
    return sum(_cells(ch) for ch in text)


def _has_id(segment: str) -> bool:
    """True when a whitespace-delimited token of `segment` is ID-like: `[A-Za-z0-9_-]`, 8+ chars, with a digit."""
    return any(_ID_TOKEN.fullmatch(tok) and any(c.isdigit() for c in tok) for tok in segment.split())


def _fit(text: str, width: int) -> str:
    """`text` with control characters blanked, whole trailing non-ID ` · ` segments dropped, then cut and padded to exactly `width` terminal cells."""
    text = "".join(" " if ch < " " or ch == "\x7f" else ch for ch in text)
    if _width(text) > width:
        segments = text.split(_SEGMENT_SEP)
        keep = [True] * len(segments)
        for index in range(len(segments) - 1, 0, -1):
            if _width(_SEGMENT_SEP.join(s for s, k in zip(segments, keep) if k)) <= width:
                break
            if not _has_id(segments[index]):
                keep[index] = False
        kept = [s for s, k in zip(segments, keep) if k]
        if _width(_SEGMENT_SEP.join(kept)) > width and len(kept) > 1 and not _has_id(kept[0]):
            kept = kept[1:]
        text = _SEGMENT_SEP.join(kept)
        if _width(text) > width:
            for segment in kept:
                words = segment.split(maxsplit=2)
                if len(words) < 2 or words[0] != "wf" or not _has_id(words[1]):
                    continue
                workflow_id = " ".join(words[:2])
                if _width(workflow_id) <= width:
                    text = segment if _width(segment) <= width else workflow_id
                break
    out, used = [], 0
    for ch in text:
        cost = _cells(ch)
        if used + cost > width:
            break
        out.append(ch)
        used += cost
    return "".join(out) + " " * (width - used)


def paint_row(fd: int, line: str, rows: int, cols: int, *, write: Optional[Callable[[bytes], None]] = None) -> None:
    """Draw `line` as a styled bar on the terminal's last row, cursor saved and restored. Does nothing below
    one row or column; never sets the scroll region."""
    if rows < 1 or cols < 1:
        return
    text = _fit(line, max(cols - 1, 0))
    body = f"\x1b[38;5;43m▌\x1b[38;5;252m{text}" if cols > 1 else ""
    data = f"\x1b7\x1b[{rows};1H\x1b[48;5;236m{body}\x1b[0m\x1b8".encode("utf-8")
    if write is None:
        _write_all(fd, data)
    else:
        write(data)


def clear_row(fd: int, rows: int, *, write: Optional[Callable[[bytes], None]] = None) -> None:
    """Blank the terminal's last row, cursor saved and restored."""
    if rows >= 1:
        data = f"\x1b7\x1b[{rows};1H\x1b[2K\x1b8".encode("utf-8")
        if write is None:
            _write_all(fd, data)
        else:
            write(data)


def drop_owned(environ=None) -> None:
    """Forget an inherited bar-ownership mark; a launcher calls this on entry, before it decides who owns the row."""
    (os.environ if environ is None else environ).pop(OWNED_ENV, None)


WRITE_STALL_SECONDS = 5.0


def _write_all(fd: int, data: bytes) -> None:
    """Write every byte, waiting out EAGAIN; a peer unwritable for WRITE_STALL_SECONDS raises TimeoutError."""
    import select
    view = memoryview(data)
    stalled_since = None
    while view:
        try:
            view = view[os.write(fd, view):]
            stalled_since = None
        except (BlockingIOError, InterruptedError):
            now = time.monotonic()
            stalled_since = now if stalled_since is None else stalled_since
            if now - stalled_since >= WRITE_STALL_SECONDS:
                raise TimeoutError(f"fd {fd} not writable for {WRITE_STALL_SECONDS}s") from None
            select.select([], [fd], [], 0.1)


def region_bytes(child_rows: int) -> bytes:
    return f"\x1b[1;{max(child_rows, 1)}r".encode()


class OutputTracker:
    """Follows the child's output as a terminal would: knows when the stream is at ground state, inside a
    cursor save or a synchronized update, and rewrites a full-region reset to the child's region.
    Incomplete sequences are held back until whole, so a rewrite never sees half a sequence."""

    def __init__(self, child_rows: int) -> None:
        self.child_rows = child_rows
        self.state = "ground"
        self.held = bytearray()
        self.tail = b""
        self.saved = False
        self.sync = False
        self.alt = False
        self.dirty = False

    def at_ground(self) -> bool:
        """True when a paint cannot split a sequence or a multibyte character."""
        return self.state == "ground" and not self._mid_character()

    def paintable(self) -> bool:
        return self.at_ground() and not self.saved and not self.sync

    def abandon(self) -> bytes:
        """Give up on a sequence that never finished: release what is held and return to ground."""
        out, self.held, self.state, self.tail = bytes(self.held), bytearray(), "ground", b""
        return out

    def _mid_character(self) -> bool:
        tail = self.tail
        for back in range(1, min(len(tail), 4) + 1):
            byte = tail[-back]
            if byte >= 0xC0:
                need = 2 if byte < 0xE0 else 3 if byte < 0xF0 else 4
                return back < need
            if byte < 0x80:
                return False
        return False

    def feed(self, data: bytes) -> bytes:
        out: list[bytes] = []
        i, n = 0, len(data)
        while i < n:
            state = self.state
            if state == "ground":
                j = data.find(b"\x1b", i)
                segment = data[i:] if j < 0 else data[i:j]
                if segment:
                    out.append(segment)
                    self.tail = (self.tail + segment)[-4:]
                if j < 0:
                    break
                self.held, self.state, self.tail, i = bytearray(b"\x1b"), "esc", b"", j + 1
            elif state == "str":
                m = _STRING_END.search(data, i)
                end = n if m is None else m.end()
                piece = data[i:end]
                if m is not None and piece[-1] == 0x1B:
                    piece = piece[:-1]
                    self.held, self.state = bytearray(b"\x1b"), "stresc"
                elif m is not None:
                    self.state = "ground"
                if piece:
                    out.append(piece)
                i = end
            elif state == "stresc":
                byte = data[i]
                if byte == 0x5C:
                    out.append(bytes(self.held) + b"\\")
                    self.held, self.state, i = bytearray(), "ground", i + 1
                else:
                    self.state = "esc"
            else:
                i = self._escape(data[i], i, out)
        return b"".join(out)

    def _escape(self, byte: int, i: int, out: list[bytes]) -> int:
        state = self.state
        if state == "esc":
            self.held.append(byte)
            if byte == 0x5B:
                self.state = "csi"
            elif byte in b"]PX^_":
                out.append(bytes(self.held))
                self.held, self.state = bytearray(), "str"
            elif 0x20 <= byte <= 0x2F:
                self.state = "escint"
            else:
                self._finish_escape(byte, out)
            return i + 1
        if state == "escint":
            self.held.append(byte)
            if 0x30 <= byte <= 0x7E:
                self._finish_escape(None, out)
            elif byte == 0x1B:
                out.append(bytes(self.held[:-1]))
                self.held, self.state = bytearray(b"\x1b"), "esc"
            return i + 1
        if byte == 0x1B:
            out.append(bytes(self.held))
            self.held, self.state = bytearray(b"\x1b"), "esc"
        elif byte in (0x18, 0x1A):
            out.append(bytes(self.held) + bytes([byte]))
            self.held, self.state = bytearray(), "ground"
        else:
            self.held.append(byte)
            if 0x40 <= byte <= 0x7E:
                self._finish_csi(chr(byte), out)
        return i + 1

    def _release(self, out: list[bytes], replacement: Optional[bytes] = None) -> None:
        out.append(bytes(self.held) if replacement is None else replacement)
        self.held, self.state, self.tail = bytearray(), "ground", b""

    def _finish_escape(self, final: Optional[int], out: list[bytes]) -> None:
        extra = b""
        if final == 0x37:
            self.saved = True
        elif final == 0x38:
            self.saved, self.dirty = False, True
        elif final == 0x63:
            self.saved = self.sync = self.alt = False
            self.dirty, extra = True, region_bytes(self.child_rows)
        self._release(out)
        if extra:
            out.append(extra)

    def _finish_csi(self, final: str, out: list[bytes]) -> None:
        params = bytes(self.held[2:-1]).decode("latin-1")
        private = params.startswith("?")
        before, after = b"", b""
        replacement = None
        if final in "hl" and private:
            nums = [int(p) for p in params[1:].split(";") if p.isdigit()]
            if any(mode in _ALT_MODES for mode in nums):
                self.alt, self.dirty = final == "h", True
                if final == "h":
                    after = region_bytes(self.child_rows)
                else:
                    before = region_bytes(self.child_rows)
            if _SYNC_MODE in nums:
                self.sync = final == "h"
                self.dirty = self.dirty or not self.sync
        elif final == "J":
            self.dirty = True
        elif final == "r" and _PLAIN_PARAMS.match(params):
            parts = (params.split(";") + ["", ""])[:2]
            top = int(parts[0]) if parts[0] else 0
            bottom = int(parts[1]) if parts[1] else 0
            if top <= 1 and (bottom == 0 or bottom >= self.child_rows):
                replacement = region_bytes(self.child_rows)
        elif final == "s" and not params:
            self.saved = True
        elif final == "u" and not params:
            self.saved, self.dirty = False, True
        elif final == "p" and params.endswith("!"):
            self.dirty, after = True, region_bytes(self.child_rows)
        if before:
            out.append(before)
        self._release(out, replacement)
        if after:
            out.append(after)


def _outer_size(fd: int) -> tuple[int, int]:
    size = os.get_terminal_size(fd)
    return size.lines, size.columns


def _cursor_row(stdin_fd: int, stdout_fd: int) -> tuple[Optional[tuple[int, int]], bytes]:
    """Ask the terminal where its cursor is (stdin must be raw). Returns (row, col) or None, plus any
    other bytes read meanwhile, which belong to the child."""
    import select

    try:
        os.write(stdout_fd, b"\x1b[6n")
    except OSError:
        return None, b""
    buf, end = b"", time.monotonic() + CURSOR_REPORT_SECONDS
    while time.monotonic() < end:
        match = _CURSOR_REPORT.search(buf)
        if match:
            return (int(match.group(1)), int(match.group(2))), buf[:match.start()] + buf[match.end():]
        if select.select([stdin_fd], [], [], max(end - time.monotonic(), 0))[0]:
            data = os.read(stdin_fd, 4096)
            if not data:
                break
            buf += data
    return None, buf


def run_with_bar(command: list[str], line_for: Callable[[int], str], *, env: Optional[dict] = None,
                 on_start: Optional[Callable] = None) -> Optional[int]:
    """Run `command` on a pty one row shorter than the real terminal, relaying I/O and resizes, and paint
    `line_for(child_pid)` on the last row. Returns the child's exit code, or None when nothing was started
    because this is not an interactive POSIX terminal launch, or 1 (reason on stderr) when admission held
    the launch. `line_for` runs on a worker thread; `on_start(proc)` runs once the child exists."""
    if os.name == "nt":
        return None
    try:
        stdin_fd, stdout_fd = sys.stdin.fileno(), sys.stdout.fileno()
    except (OSError, ValueError, AttributeError):
        return None
    if not (os.isatty(stdin_fd) and os.isatty(stdout_fd)):
        return None
    import fcntl
    import pty
    import select
    import signal
    import struct
    import subprocess
    import termios
    import tty

    try:
        from _unimatrix import spawn_admission
    except ImportError:
        import importlib.util
        from pathlib import Path

        _spec = importlib.util.spec_from_file_location(
            "_unimatrix_spawn_admission", Path(__file__).with_name("spawn_admission.py"))
        spawn_admission = importlib.util.module_from_spec(_spec)
        _spec.loader.exec_module(spawn_admission)

    admission = spawn_admission.admit_before_spawn("unimatrix-pty-bar-host", 1.5)
    if not admission.admitted:
        os.write(2, f"not admitted: {admission.reason}\r\n".encode("utf-8", "replace"))
        return 1
    try:
        rows, cols = _outer_size(stdout_fd)
        if rows < 2:
            return None
        saved = termios.tcgetattr(stdin_fd)
        master, slave = pty.openpty()
    except (OSError, termios.error):
        return None

    def size_child() -> None:
        fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", max(rows - 1, 1), cols, 0, 0))

    def become_controlling_terminal() -> None:
        try:
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)
        except OSError:
            pass

    child_env = dict(os.environ if env is None else env)
    for name in _DROPPED_ENV:
        child_env.pop(name, None)
    child_env[OWNED_ENV] = "1"
    try:
        size_child()
        proc = subprocess.Popen(command, stdin=slave, stdout=slave, stderr=slave, close_fds=True, env=child_env,
                                start_new_session=True, preexec_fn=become_controlling_terminal,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except OSError:
        os.close(master)
        return None
    finally:
        os.close(slave)
    spawn_admission.register_spawn(admission, proc)

    tracker = OutputTracker(rows - 1)
    resized: list = []
    ends = (signal.SIGTERM, signal.SIGHUP)
    old = {signal.SIGWINCH: signal.signal(signal.SIGWINCH, lambda *_: resized.append(1))}
    for number in ends:
        old[number] = signal.signal(number, lambda n, _frame: proc.send_signal(n))
    stop = threading.Event()
    current = {"line": "", "painted": None, "at": 0.0}

    def worker() -> None:
        while not stop.is_set():
            try:
                current["line"] = str(line_for(proc.pid))
            except Exception:
                current["line"] = ""
            stop.wait(LINE_SECONDS)

    thread = threading.Thread(target=worker, name="pty-bar-line", daemon=True)
    sources = [stdin_fd, master]
    pending = b""
    blocked_since: list = [None]
    clean = False
    failure = ""
    site = ["start"]

    def foreground_group() -> int:
        try:
            return os.tcgetpgrp(master)
        except OSError:
            return proc.pid

    def set_region_and_bar(restore: Optional[tuple[int, int]] = None) -> None:
        if restore is None:
            _write_all(stdout_fd, b"\x1b7" + region_bytes(rows - 1) + b"\x1b8")
        else:
            _write_all(stdout_fd, region_bytes(rows - 1) + f"\x1b[{restore[0]};{restore[1]}H".encode())

    def paint(now: float) -> None:
        paint_row(stdout_fd, current["line"], rows, cols)
        current["painted"], current["at"], tracker.dirty, blocked_since[0] = current["line"], now, False, None

    def maybe_paint() -> None:
        now = time.monotonic()
        due = tracker.dirty or current["line"] != current["painted"] or now - current["at"] >= REPAINT_SECONDS
        if not due:
            return
        if tracker.paintable():
            paint(now)
            return
        if blocked_since[0] is None:
            blocked_since[0] = now
        elif now - blocked_since[0] >= WAIT_SECONDS:
            held = tracker.abandon() if not tracker.at_ground() else b""
            if held:
                _write_all(stdout_fd, held)
            tracker.saved = tracker.sync = False
            paint(now)

    try:
        tty.setraw(stdin_fd)
        at, early = _cursor_row(stdin_fd, stdout_fd)
        pending += early
        if at is not None and at[0] >= rows:
            _write_all(stdout_fd, b"\n\n")
            at = (rows - 1, at[1])
        set_region_and_bar(None if at is None else (min(at[0], rows - 1), at[1]))
        if on_start is not None:
            on_start(proc)
        thread.start()
        paint_row(stdout_fd, "", rows, cols)
        while True:
            ended = proc.poll() is not None
            if resized:
                resized.clear()
                try:
                    now_rows, now_cols = _outer_size(stdout_fd)
                except OSError:
                    now_rows, now_cols = rows, cols
                if (now_rows, now_cols) != (rows, cols) and now_rows >= 2:
                    if now_rows > rows:
                        clear_row(stdout_fd, rows)
                    rows, cols = now_rows, now_cols
                    tracker.child_rows = rows - 1
                    size_child()
                    _write_all(stdout_fd, region_bytes(rows - 1))
                    tracker.dirty = True
                    if not ended:
                        try:
                            os.killpg(foreground_group(), signal.SIGWINCH)
                        except (ProcessLookupError, PermissionError):
                            proc.send_signal(signal.SIGWINCH)
            # trap: a large paste blocks on the pty while the child blocks writing, so input is sent only when it fits.
            ready, room, _ = select.select([master] if ended else sources,
                                           [master] if pending and not ended else [], [], 0 if ended else 0.1)
            site[0] = "write-child"
            if room:
                try:
                    pending = pending[os.write(master, pending[:512]):]
                except BlockingIOError:
                    pass
            site[0] = "read-stdin"
            if stdin_fd in ready:
                try:
                    data = os.read(stdin_fd, 65536)
                except BlockingIOError:
                    data = None
                if data is not None and not data:
                    sources.remove(stdin_fd)
                pending += data or b""
            site[0] = "relay-output"
            if master in ready:
                try:
                    data = os.read(master, 65536)
                except OSError:
                    data = b""
                if data:
                    _write_all(stdout_fd, tracker.feed(data))
                elif ended or len(sources) == 0:
                    break
                else:
                    try:
                        proc.wait(timeout=WAIT_SECONDS)
                    except subprocess.TimeoutExpired:
                        pass
            elif ended:
                break
            if not ended:
                site[0] = "paint-bar"
                maybe_paint()
        clean = True
    except OSError as error:
        failure = f"pty_bar: {type(error).__name__} errno={error.errno} ({errno.errorcode.get(error.errno, '?')}) at {site[0]}: {error}"
        if proc.poll() is None:
            proc.terminate()
    finally:
        stop.set()
        if not clean and proc.poll() is None:
            proc.terminate()
        try:
            code = proc.wait(timeout=WAIT_SECONDS)
        except subprocess.TimeoutExpired:
            proc.kill()
            code = proc.wait()
        spawn_admission.release_spawn(admission, proc)
        if thread.is_alive():
            thread.join(timeout=WAIT_SECONDS)
        for number, handler in old.items():
            signal.signal(number, handler)
        try:
            leave = b"\x1b[?1049l" if tracker.alt else b""
            _write_all(stdout_fd, leave + b"\x1b7\x1b[r" + f"\x1b[{rows};1H\x1b[2K".encode() + b"\x1b8")
        except OSError:
            pass
        try:
            termios.tcsetattr(stdin_fd, termios.TCSADRAIN, saved)
        except termios.error:
            pass
        os.close(master)
        if failure:
            try:
                os.write(2, (failure + "\r\n").encode("utf-8", "replace"))
            except OSError:
                pass
    return code if code >= 0 else 128 - code
