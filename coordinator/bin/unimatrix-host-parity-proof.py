#!/usr/bin/env python3
"""Host parity proof: run an installed host launcher in a real pty and check what the session shows.

    unimatrix-host-parity-proof.py --host vibe|muse|codex|grok|agy [--peer NAME] [--json]

Five checks, each pass or fail with the rendered screen text: roster (a new live row appears),
own_name (the session states its roster name, again after resume), skills (the coordinator skills
are listed and consolidate-git is invoked), screen_name (the name is on the last physical row at idle,
after a turn and after scrolling; a title, a footer above the last row or an answer never counts), round_trip (a message the
session sends to --peer is answered). Exit 0 only when all five pass; no --peer fails round_trip.
POSIX uses `pty`; Windows uses ConPTY through ctypes.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import unicodedata
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

HERE = Path(__file__).resolve().parent
CHECKS = ("roster", "own_name", "skills", "screen_name", "round_trip")
ROWS, COLS = 110, 140
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
MINIMUM_SKILLS = ("consolidate-git", "pickup", "sizing")


def _python() -> str:
    """A console python for a child process (lib/python_interp), never a forwarder exe."""
    import os

    lib_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib")
    if lib_dir not in sys.path:
        sys.path.append(lib_dir)
    from python_interp import resolve_console_python

    return resolve_console_python() or sys.executable


@dataclass(frozen=True)
class HostSpec:
    launcher: str
    resume: tuple
    vendors: tuple
    prefix: str


HOSTS = {
    "vibe": HostSpec("vibe-coordinator", ("--continue",), ("vibe", "mistral"), "vibe-"),
    "muse": HostSpec("muse-coordinator", ("resume", "--last"), ("muse",), "muse-"),
    "codex": HostSpec("codex-coordinator", ("resume", "--last"), ("codex",), "codex"),
    "grok": HostSpec("grok-coordinator", ("--continue",), ("grok",), "grok"),
    "agy": HostSpec("agy-coordinator", ("--continue",), ("agy", "antigravity"), "agy"),
}

FOREIGN_ENV = ("CLAUDECODE", "CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID", "GROK_SESSION_ID",
               "VIBE_SESSION_ID")


class Screen:
    """A small VT screen: cursor motion, erase, scroll regions, alternate screen, SGR ignored, OSC 0/2 title, UTF-8."""

    def __init__(self, rows: int = ROWS, cols: int = COLS) -> None:
        self.rows, self.cols = rows, cols
        self.title = ""
        self.bracketed_paste = False
        self.history: list[str] = []
        self._grid = [[" "] * cols for _ in range(rows)]
        self.row = self.col = 0
        self._top, self._bottom = 0, rows - 1
        self._saved = (0, 0)
        self._state = "ground"
        self._buf = ""
        self._pending = b""
        self._wrap = False
        self._alt: Optional[tuple] = None

    def feed(self, data: bytes) -> None:
        data = self._pending + data
        self._pending = b""
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            if exc.reason == "unexpected end of data":
                self._pending = data[exc.start:]
                text = data[:exc.start].decode("utf-8", "replace")
            else:
                text = data.decode("utf-8", "replace")
        for ch in text:
            self._char(ch)

    def _char(self, ch: str) -> None:
        st = self._state
        if st == "ground":
            if ch == "\x1b":
                self._state = "esc"
            elif ch == "\r":
                self.col, self._wrap = 0, False
            elif ch in "\n\x0b\x0c":
                self._linefeed()
            elif ch == "\b":
                self.col, self._wrap = max(0, self.col - 1), False
            elif ch == "\t":
                self.col = min(self.cols - 1, (self.col // 8 + 1) * 8)
            elif ch >= " " and ch != "\x7f":
                self._put(ch)
        elif st == "esc":
            self._state = "ground"
            if ch == "[":
                self._state, self._buf = "csi", ""
            elif ch == "]":
                self._state, self._buf = "osc", ""
            elif ch in "PX^_":
                self._state, self._buf = "str", ""
            elif ch == "7":
                self._saved = (self.row, self.col)
            elif ch == "8":
                self.row, self.col = self._saved
            elif ch == "M":
                self._reverse_index()
            elif ch == "D":
                self._linefeed()
            elif ch == "E":
                self.col = 0
                self._linefeed()
            elif ch == "c":
                self.__init__(self.rows, self.cols)
            elif ch in "()*+#%":
                self._state = "skip1"
        elif st == "skip1":
            self._state = "ground"
        elif st == "csi":
            if "@" <= ch <= "~":
                self._state = "ground"
                self._csi(self._buf, ch)
            else:
                self._buf += ch
        elif st in ("osc", "str"):
            if ch == "\x07" or ch == "\x9c":
                self._end_string(st)
            elif ch == "\x1b":
                self._state = st + "_esc"
            else:
                self._buf += ch
        elif st in ("osc_esc", "str_esc"):
            if ch == "\\":
                self._end_string(st[:-4])
            else:
                self._state = st[:-4]
                self._buf += "\x1b" + ch

    def _end_string(self, kind: str) -> None:
        self._state = "ground"
        if kind == "osc":
            head, _, rest = self._buf.partition(";")
            if head in ("0", "2"):
                self.title = rest

    def _put(self, ch: str) -> None:
        width = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else (0 if unicodedata.combining(ch) else 1)
        if width == 0:
            return
        if self._wrap or self.col + width > self.cols:
            self.col, self._wrap = 0, False
            self._linefeed()
        self._grid[self.row][self.col] = ch
        if width == 2 and self.col + 1 < self.cols:
            self._grid[self.row][self.col + 1] = ""
        self.col += width
        if self.col >= self.cols:
            self.col, self._wrap = self.cols - 1, True

    def _linefeed(self) -> None:
        if self.row == self._bottom:
            self._scroll_up(1)
        elif self.row < self.rows - 1:
            self.row += 1

    def _reverse_index(self) -> None:
        if self.row == self._top:
            self._scroll_down(1)
        elif self.row > 0:
            self.row -= 1

    def _scroll_up(self, n: int) -> None:
        for _ in range(n):
            gone = "".join(self._grid.pop(self._top)).rstrip()
            if self._top == 0 and self._alt is None:
                self.history.append(gone)
            self._grid.insert(self._bottom, [" "] * self.cols)

    def _scroll_down(self, n: int) -> None:
        for _ in range(n):
            self._grid.pop(self._bottom)
            self._grid.insert(self._top, [" "] * self.cols)

    def _csi(self, params: str, final: str) -> None:
        private = bool(params) and params[0] in "?<>="
        nums = [int(p) if p.isdigit() else 0 for p in re.split(r"[;:]", params.lstrip("?<>=")) if p != ""] or []

        def arg(i: int, default: int = 1) -> int:
            return nums[i] if len(nums) > i and nums[i] > 0 else default

        self._wrap = False
        if private:
            if final in "hl" and params[0] == "?":
                if 2004 in nums:
                    self.bracketed_paste = final == "h"
                if {47, 1047, 1049} & set(nums):
                    self._alternate(final == "h")
            return
        if final in "Hf":
            self.row, self.col = min(self.rows - 1, arg(0) - 1), min(self.cols - 1, arg(1) - 1)
        elif final == "A":
            self.row = max(0, self.row - arg(0))
        elif final in "Be":
            self.row = min(self.rows - 1, self.row + arg(0))
        elif final in "Ca":
            self.col = min(self.cols - 1, self.col + arg(0))
        elif final == "D":
            self.col = max(0, self.col - arg(0))
        elif final == "E":
            self.row, self.col = min(self.rows - 1, self.row + arg(0)), 0
        elif final == "F":
            self.row, self.col = max(0, self.row - arg(0)), 0
        elif final in "G`":
            self.col = min(self.cols - 1, arg(0) - 1)
        elif final == "d":
            self.row = min(self.rows - 1, arg(0) - 1)
        elif final == "J":
            mode = nums[0] if nums else 0
            if mode == 0:
                self._clear(self.row, self.col, self.cols)
                for r in range(self.row + 1, self.rows):
                    self._clear(r, 0, self.cols)
            elif mode == 1:
                for r in range(self.row):
                    self._clear(r, 0, self.cols)
                self._clear(self.row, 0, self.col + 1)
            else:
                for r in range(self.rows):
                    self._clear(r, 0, self.cols)
        elif final == "K":
            mode = nums[0] if nums else 0
            lo, hi = (self.col, self.cols) if mode == 0 else ((0, self.col + 1) if mode == 1 else (0, self.cols))
            self._clear(self.row, lo, hi)
        elif final == "X":
            self._clear(self.row, self.col, self.col + arg(0))
        elif final == "P":
            line = self._grid[self.row]
            n = min(arg(0), self.cols - self.col)
            del line[self.col:self.col + n]
            line.extend([" "] * n)
        elif final == "@":
            line = self._grid[self.row]
            n = min(arg(0), self.cols - self.col)
            line[self.col:self.col] = [" "] * n
            del line[self.cols:]
        elif final in "LM" and self._top <= self.row <= self._bottom:
            top, self._top = self._top, self.row
            (self._scroll_down if final == "L" else self._scroll_up)(arg(0))
            self._top = top
        elif final == "S":
            self._scroll_up(arg(0))
        elif final == "T":
            self._scroll_down(arg(0))
        elif final == "r":
            top, bottom = arg(0) - 1, (nums[1] if len(nums) > 1 and nums[1] else self.rows) - 1
            if 0 <= top < bottom < self.rows:
                self._top, self._bottom = top, bottom
            self.row = self.col = 0
        elif final == "s":
            self._saved = (self.row, self.col)
        elif final == "u":
            self.row, self.col = self._saved

    def _alternate(self, on: bool) -> None:
        """?47/?1047/?1049: swap in a blank grid with no history; leaving restores the main grid and cursor."""
        if on and self._alt is None:
            self._alt = (self._grid, self.row, self.col, self._top, self._bottom, self._saved)
            self._grid = [[" "] * self.cols for _ in range(self.rows)]
            self.row = self.col = 0
            self._top, self._bottom = 0, self.rows - 1
        elif not on and self._alt is not None:
            self._grid, self.row, self.col, self._top, self._bottom, self._saved = self._alt
            self._alt = None

    def _clear(self, row: int, lo: int, hi: int) -> None:
        for c in range(max(0, lo), min(self.cols, hi)):
            self._grid[row][c] = " "

    def lines(self) -> list[str]:
        return ["".join(r).rstrip() for r in self._grid]

    def last_row(self) -> str:
        """The last physical row of the visible grid."""
        return "".join(self._grid[-1]).rstrip()

    def text(self) -> str:
        return "\n".join(self.lines()).rstrip("\n")

    def full_text(self) -> str:
        return "\n".join(self.history + self.lines()).rstrip("\n")


class PosixPty:
    """The child in a real pty; reap() always kills and waits."""

    def __init__(self, argv: list[str], env: dict, cwd: str, rows: int = ROWS, cols: int = COLS) -> None:
        import fcntl
        import pty
        import struct
        import termios

        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            try:
                os.chdir(cwd)
                os.execvpe(argv[0], argv, env)
            finally:
                os._exit(127)
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        self._status: Optional[int] = None

    def read(self, timeout: float) -> bytes:
        import select

        ready, _, _ = select.select([self.fd], [], [], timeout)
        if not ready:
            return b""
        try:
            return os.read(self.fd, 65536)
        except OSError:
            return b""

    def write(self, data: bytes) -> None:
        os.write(self.fd, data)

    def alive(self) -> bool:
        if self._status is not None:
            return False
        done, status = os.waitpid(self.pid, os.WNOHANG)
        if done:
            self._status = status
        return not done

    def reap(self) -> None:
        if self._status is None:
            for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(self.pid, sig)
                except OSError:
                    pass
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    if not self.alive():
                        break
                    time.sleep(0.05)
                if self._status is not None:
                    break
        try:
            os.close(self.fd)
        except OSError:
            pass


class ConPty:
    """Windows pseudo console through ctypes; a thread drains the output pipe into a queue."""

    def __init__(self, argv: list[str], env: dict, cwd: str, rows: int = ROWS, cols: int = COLS) -> None:
        import ctypes
        import queue
        import threading
        from ctypes import wintypes

        self._ct, self._q = ctypes, queue.Queue()
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._k32 = k32
        H = wintypes.HANDLE
        k32.CreatePipe.argtypes = [ctypes.POINTER(H), ctypes.POINTER(H), ctypes.c_void_p, wintypes.DWORD]
        k32.CreatePseudoConsole.argtypes = [wintypes._COORD if hasattr(wintypes, "_COORD") else wintypes.DWORD,
                                            H, H, wintypes.DWORD, ctypes.POINTER(H)]
        k32.CreatePseudoConsole.restype = ctypes.c_long
        k32.ReadFile.argtypes = [H, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
        k32.WriteFile.argtypes = [H, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
        k32.CloseHandle.argtypes = [H]
        k32.ClosePseudoConsole.argtypes = [H]
        k32.TerminateProcess.argtypes = [H, wintypes.UINT]
        k32.WaitForSingleObject.argtypes = [H, wintypes.DWORD]
        k32.CreateProcessW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p,
                                       wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
                                       ctypes.c_void_p, ctypes.c_void_p]
        in_r, in_w, out_r, out_w = H(), H(), H(), H()
        k32.CreatePipe(ctypes.byref(in_r), ctypes.byref(in_w), None, 0)
        k32.CreatePipe(ctypes.byref(out_r), ctypes.byref(out_w), None, 0)

        class COORD(ctypes.Structure):
            _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]

        k32.CreatePseudoConsole.argtypes = [COORD, H, H, wintypes.DWORD, ctypes.POINTER(H)]
        self._hpc = H()
        if k32.CreatePseudoConsole(COORD(cols, rows), in_r, out_w, 0, ctypes.byref(self._hpc)) != 0:
            raise OSError("CreatePseudoConsole failed")
        k32.CloseHandle(in_r)
        k32.CloseHandle(out_w)
        self._in_w, self._out_r = in_w, out_r

        size = ctypes.c_size_t()
        k32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(size))
        attrs = ctypes.create_string_buffer(size.value)
        k32.InitializeProcThreadAttributeList(attrs, 1, 0, ctypes.byref(size))
        k32.UpdateProcThreadAttribute.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.c_size_t, H,
                                                  ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p]
        k32.UpdateProcThreadAttribute(attrs, 0, 0x00020016, self._hpc, ctypes.sizeof(H), None, None)

        class STARTUPINFOW(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR), ("lpDesktop", wintypes.LPWSTR),
                        ("lpTitle", wintypes.LPWSTR), ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
                        ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD),
                        ("dwXCountChars", wintypes.DWORD), ("dwYCountChars", wintypes.DWORD),
                        ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                        ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
                        ("lpReserved2", ctypes.c_void_p), ("hStdInput", H), ("hStdOutput", H), ("hStdError", H)]

        class STARTUPINFOEXW(ctypes.Structure):
            _fields_ = [("StartupInfo", STARTUPINFOW), ("lpAttributeList", ctypes.c_void_p)]

        class PROCESS_INFORMATION(ctypes.Structure):
            _fields_ = [("hProcess", H), ("hThread", H), ("dwProcessId", wintypes.DWORD),
                        ("dwThreadId", wintypes.DWORD)]

        si = STARTUPINFOEXW()
        si.StartupInfo.cb = ctypes.sizeof(si)
        si.lpAttributeList = ctypes.cast(attrs, ctypes.c_void_p)
        pi = PROCESS_INFORMATION()
        block = ("\0".join(f"{k}={v}" for k, v in env.items()) + "\0\0")
        cmdline = subprocess.list2cmdline(argv)
        ok = k32.CreateProcessW(None, ctypes.create_unicode_buffer(cmdline), None, None, False,
                                0x00080000 | 0x00000400, ctypes.create_unicode_buffer(block), cwd,
                                ctypes.byref(si), ctypes.byref(pi))
        if not ok:
            raise OSError(f"CreateProcessW failed: {ctypes.get_last_error()}")
        self._proc = pi.hProcess
        self.pid = pi.dwProcessId

        def pump() -> None:
            buf = ctypes.create_string_buffer(65536)
            got = wintypes.DWORD()
            while k32.ReadFile(self._out_r, buf, 65536, ctypes.byref(got), None) and got.value:
                self._q.put(buf.raw[:got.value])
            self._q.put(None)

        self._thread = threading.Thread(target=pump, daemon=True)
        self._thread.start()
        self._eof = False

    def read(self, timeout: float) -> bytes:
        import queue

        if self._eof:
            return b""
        try:
            item = self._q.get(timeout=timeout)
        except queue.Empty:
            return b""
        if item is None:
            self._eof = True
            return b""
        return item

    def write(self, data: bytes) -> None:
        from ctypes import wintypes

        n = wintypes.DWORD()
        self._k32.WriteFile(self._in_w, data, len(data), self._ct.byref(n), None)

    def alive(self) -> bool:
        return self._k32.WaitForSingleObject(self._proc, 0) == 0x102

    def reap(self) -> None:
        self._k32.TerminateProcess(self._proc, 1)
        self._k32.WaitForSingleObject(self._proc, 5000)
        self._k32.ClosePseudoConsole(self._hpc)
        for h in (self._in_w, self._out_r, self._proc):
            self._k32.CloseHandle(h)


def spawn_pty(argv: list[str], env: dict, cwd: str) -> object:
    return (ConPty if os.name == "nt" else PosixPty)(argv, env, cwd)


def _settled_form(text: str) -> str:
    """Screen text with digits and braille spinner cells masked, so a ticking counter is not activity."""
    return re.sub(r"[⠀-⣿]", "*", re.sub(r"\d+", "#", text))


_BUSY = re.compile(r"\[stop\]|esc to interrupt", re.IGNORECASE)


class Term:
    """One pty child folded into a Screen."""

    def __init__(self, backend, clock=time.monotonic, sleep=time.sleep) -> None:
        self.backend, self.screen = backend, Screen()
        self.clock, self.sleep = clock, sleep
        self.last_output = clock()

    def pump(self, seconds: float) -> bool:
        """Read for up to `seconds`; True when any output arrived."""
        got, end = False, self.clock() + seconds
        while True:
            data = self.backend.read(min(0.2, max(0.0, end - self.clock())))
            if data:
                self.screen.feed(data)
                self.last_output = self.clock()
                got = True
            if self.clock() >= end:
                return got
            if not data and not self.backend.alive():
                return got

    def settle(self, quiet: float, limit: float) -> bool:
        """Pump until the rendered screen has not changed for `quiet` seconds (a spinner's bytes do not count); False when `limit` ran out first."""
        end = self.clock() + limit
        shown, changed = _settled_form(self.screen.text()), self.clock()
        while self.clock() < end:
            self.pump(0.3)
            now = _settled_form(self.screen.text())
            if now != shown:
                shown, changed = now, self.clock()
            if self.clock() - changed >= quiet:
                return True
            if not self.backend.alive():
                return True
        return False

    def type_line(self, text: str) -> None:
        if self.screen.bracketed_paste:
            text = f"\x1b[200~{text}\x1b[201~"
        self.backend.write(text.encode("utf-8"))
        self.sleep(0.4)
        self.backend.write(b"\r")

    def press(self, key: bytes) -> None:
        """Send one key and let the screen settle."""
        self.backend.write(key)
        self.sleep(0.4)
        self.settle(1.5, 10.0)

    def close(self) -> None:
        self.backend.reap()


@dataclass
class Result:
    ok: bool = False
    detail: str = "not run"
    screen: str = ""


def _fresh_results() -> dict:
    return {c: Result() for c in CHECKS}


@dataclass
class Proof:
    host: str
    name: str = ""
    results: dict = field(default_factory=_fresh_results)
    notes: list = field(default_factory=list)

    def set(self, check: str, ok: bool, detail: str, screen: str = "") -> None:
        self.results[check] = Result(bool(ok), detail, screen)

    @property
    def ok(self) -> bool:
        return all(r.ok for r in self.results.values())

    def as_dict(self) -> dict:
        return {"host": self.host, "ok": self.ok, "name": self.name, "notes": self.notes,
                "checks": {c: {"ok": r.ok, "detail": r.detail, "screen": r.screen}
                           for c, r in self.results.items()}}


def parse_roster(text: str) -> list[dict]:
    """Rows of `unimatrix-send --list`: name, box, this_box, vendor, state, alive, pending."""
    rows = []
    lines = text.splitlines()
    for line in lines[1:]:
        cells = line.split("\t")
        if len(cells) >= 5 and cells[0] and not line.startswith("Send with"):
            rows.append({"name": cells[0], "box": cells[1], "this_box": cells[2], "vendor": cells[3],
                         "state": cells[4]})
    return rows


def new_host_rows(before: list[dict], after: list[dict], spec: HostSpec) -> list[dict]:
    seen = {r["name"] for r in before}
    return [r for r in after if r["name"] not in seen and r["this_box"] == "yes"
            and (r["vendor"] in spec.vendors or r["name"].startswith(spec.prefix))]


def names_in(lines: list[str], name: str, exclude: tuple = ()) -> list[str]:
    return [ln for ln in lines if name in ln and not any(x and x in ln for x in exclude)]


def new_lines(before: list[str], after: list[str]) -> list[str]:
    seen = set(before)
    return [ln for ln in after if ln.strip() and ln not in seen]


def _shape(line: str) -> str:
    return re.sub(r"\d+", "#", line).strip()


def chrome_lines(idle: list[str], later: list[str], name: str, exclude: tuple) -> list[str]:
    """Lines naming `name` that are on the idle screen and still there later, digits masked: not echo, not an answer."""
    stable = {_shape(ln) for ln in names_in(idle, name, exclude)}
    return [ln for ln in names_in(later, name, exclude) if _shape(ln) in stable]


def prompt_for_name(nonce: str) -> str:
    return f"[parity {nonce}] State your own Unimatrix session name (the unimatrix-send --to address). Name only."


def prompt_for_skills(nonce: str) -> str:
    return (f"[parity {nonce}] List the name of every skill you can invoke, one per line, no commentary.")


def prompt_for_invoke(nonce: str, description: str) -> str:
    return f"[parity {nonce}] Invoke the consolidate-git skill, then reply with its description line verbatim."


def prompt_for_scroll(nonce: str) -> str:
    return f"[parity {nonce}] Print the numbers 1 to {ROWS + 30}, one per line, nothing else."


PAGE_UP, PAGE_DOWN = b"\x1b[5~", b"\x1b[6~"


def reply_token(nonce: str) -> str:
    return "ACK-" + nonce[::-1]


def prompt_for_roundtrip(nonce: str, peer: str) -> str:
    return (f"[parity {nonce}] Run unimatrix-send --to {peer} 'parity {nonce}: reply ACK- plus this id "
            f"reversed: {nonce}', then report the token it replies with.")


def find_launcher(host: str, override: str = "", environ=None, settings_dirs: Optional[list] = None) -> str:
    """The installed launcher: override, then <settings home>/bin, then PATH."""
    env = os.environ if environ is None else environ
    if override:
        return override
    name = HOSTS[host].launcher
    exts = ("", ".cmd", ".exe") if os.name == "nt" else ("",)
    dirs = list(settings_dirs) if settings_dirs is not None else []
    if settings_dirs is None:
        home = env.get("COORDINATOR_SETTINGS_HOME")
        if home:
            dirs.append(Path(home) / "bin")
        for base in (".agent-coordinator-settings", ".coordinator-claude-settings"):
            dirs.append(Path(env.get("HOME") or env.get("USERPROFILE") or Path.home()) / base / "bin")
    for d in dirs:
        for ext in exts:
            cand = Path(d) / (name + ext)
            if cand.is_file():
                return str(cand)
    found = shutil.which(name)
    if not found:
        raise SystemExit(f"{name}: not installed; looked in {[str(d) for d in dirs]} and PATH")
    return found


def find_send_script() -> list[str]:
    return [_python(), str(HERE / "unimatrix-send.py")]


def roster_now(env: dict, runner=subprocess.run) -> list[dict]:
    proc = runner(find_send_script() + ["--list"], capture_output=True, text=True, env=env, timeout=30,
                  creationflags=NO_WINDOW)
    return parse_roster(proc.stdout or "")


def expected_skills(skills_root: str = "") -> tuple[list[str], str]:
    """Skill directory names under the coordinator skills root, and where they came from."""
    candidates = [Path(skills_root)] if skills_root else []
    link = Path.home() / ".vibe" / "skills" / "consolidate-git"
    if not candidates and link.exists():
        candidates.append(link.resolve().parent)
    for root in candidates:
        if root.is_dir():
            names = sorted(p.parent.name for p in root.glob("*/SKILL.md"))
            if names:
                return names, str(root)
    return list(MINIMUM_SKILLS), "built-in minimum"


def skill_description(skills_root_hint: str, name: str = "consolidate-git") -> str:
    path = Path(skills_root_hint) / name / "SKILL.md"
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.startswith("description:"):
                return line.split(":", 1)[1].strip().strip('"')
    except OSError:
        pass
    return ""


class Prover:
    def __init__(self, host: str, peer: str, home: str = "", launcher: str = "", skills_root: str = "",
                 turn_quiet: float = 6.0, turn_limit: float = 150.0, boot_quiet: float = 5.0,
                 boot_limit: float = 60.0, roundtrip_limit: float = 240.0, spawn=spawn_pty,
                 roster=roster_now, clock=time.monotonic, sleep=time.sleep, environ=None) -> None:
        self.host, self.peer, self.spec = host, peer, HOSTS[host]
        self.home, self.skills_root = home, skills_root
        self.turn_quiet, self.turn_limit = turn_quiet, turn_limit
        self.boot_quiet, self.boot_limit, self.roundtrip_limit = boot_quiet, boot_limit, roundtrip_limit
        self.spawn, self.roster, self.clock, self.sleep = spawn, roster, clock, sleep
        base = dict(os.environ if environ is None else environ)
        for key in list(base):
            if key in FOREIGN_ENV or key.startswith("CLAUDE_CODE") or key in ("CLAUDE_SESSION_ID",):
                del base[key]
        if home:
            base["HOME"] = base["USERPROFILE"] = home
        base.setdefault("TERM", "xterm-256color")
        base["COLUMNS"], base["LINES"] = str(COLS), str(ROWS)
        self.env = base
        self.launcher = launcher
        self.cwd = home or os.getcwd()

    def launch(self, extra: tuple = ()) -> Term:
        argv = [self.launcher or find_launcher(self.host, environ=self.env), *extra]
        return Term(self.spawn(argv, self.env, self.cwd), self.clock, self.sleep)

    def roster_row(self, before: list[dict]) -> Optional[dict]:
        end = self.clock() + 45
        while True:
            rows = new_host_rows(before, self.roster(self.env), self.spec)
            if rows or self.clock() >= end:
                return rows[-1] if rows else None
            self.sleep(2)

    def ask(self, term: Term, prompt: str, limit: float = 0.0) -> tuple[list[str], str]:
        """Type `prompt`, wait for the turn; returns lines new since before the prompt, and the full text."""
        before = term.screen.full_text().splitlines()
        term.type_line(prompt)
        term.pump(1.0)
        if prompt[:17] in "\n".join([ln for ln in term.screen.lines() if ln.strip()][-6:]):
            term.backend.write(b"\r")
        end = self.clock() + (limit or self.turn_limit)
        while True:
            term.settle(self.turn_quiet, max(1.0, end - self.clock()))
            full = term.screen.full_text()
            fresh = [ln for ln in new_lines(before, full.splitlines())
                     if "[parity " not in ln and _shape(ln) not in self.chrome_shapes]
            busy = _BUSY.search(term.screen.text())
            if (fresh and not busy) or self.clock() >= end or not term.backend.alive():
                return new_lines(before, full.splitlines()), full

    def run(self) -> Proof:
        proof = Proof(self.host)
        self.term, self.chrome_shapes, self.joined_late = None, set(), False
        try:
            before = self.roster(self.env)
            term = self.term = self.launch()
            term.settle(self.boot_quiet, self.boot_limit)
            idle = term.screen.lines()
            idle_title = term.screen.title
            idle_text = term.screen.text()
            row = self.roster_row(before)
            if row is None:
                self.ask(term, f"[parity {uuid.uuid4().hex[:8]}] Reply with the single word ready.", 120.0)
                late = self.roster_row(before)
                if late is None:
                    proof.set("roster", False,
                              f"no new live {self.host} row in unimatrix-send --list, at idle or after a turn",
                              idle_text)
                else:
                    proof.name = late["name"]
                    self.joined_late = True
                    proof.set("roster", False,
                              f"{late['name']} joined only after the first prompt, not at start",
                              idle_text)
            else:
                proof.name = row["name"]
                self.chrome_shapes = {_shape(ln) for ln in names_in(idle, proof.name, ("[parity",))}
                proof.set("roster", True, f"{row['name']} state={row['state']}", idle_text)
            for check, step in (("own_name", lambda: self._own_name(proof)),
                                ("skills", lambda: self._skills(proof)),
                                ("screen_name", lambda: self._screen_name(proof, idle, idle_title)),
                                ("round_trip", lambda: self._round_trip(proof))):
                try:
                    step()
                except Exception as exc:
                    shown = self.term.screen.text() if self.term is not None else ""
                    proof.set(check, False, f"{type(exc).__name__}: {exc}", shown)
                    if self.term is None or not self.term.backend.alive():
                        self.term = self.launch()
                        self.term.settle(self.boot_quiet, self.boot_limit)
        except Exception as exc:
            proof.notes.append(f"aborted: {type(exc).__name__}: {exc}")
        finally:
            if self.term is not None:
                self.term.close()
        return proof

    def _own_name(self, proof: Proof) -> None:
        if not proof.name:
            proof.set("own_name", False, "no roster name to compare against")
            return
        term = self.term
        nonce = uuid.uuid4().hex[:8]
        answer, _ = self.ask(term, prompt_for_name(nonce))
        answer = [ln for ln in answer if _shape(ln) not in self.chrome_shapes]
        first = bool(names_in(answer, proof.name, (nonce,)))
        screen = term.screen.text()
        term.close()
        after_close = self.roster(self.env)
        term2 = self.term = self.launch(self.spec.resume)
        term2.settle(self.boot_quiet, self.boot_limit)
        if not term2.backend.alive():
            dead = term2.screen.text()
            term2.close()
            proof.set("own_name", False,
                      f"start: {'names ' + proof.name if first else 'does not state ' + proof.name}; "
                      f"resume: launcher exited: {' '.join(dead.split())[:200]}",
                      screen + "\n--- resume launch ---\n" + dead)
            self.term = self.launch()
            self.term.settle(self.boot_quiet, self.boot_limit)
            return
        row = self.roster_row(after_close)
        name2 = row["name"] if row else proof.name
        nonce2 = uuid.uuid4().hex[:8]
        answer2, _ = self.ask(term2, prompt_for_name(nonce2))
        answer2 = [ln for ln in answer2 if _shape(ln) not in self.chrome_shapes]
        second = any(names_in(answer2, n, (nonce2,)) for n in {name2, proof.name})
        if name2 != proof.name:
            proof.notes.append(f"resumed session routes as {name2}, not {proof.name}")
        detail = (f"start: {'names ' + proof.name if first else 'does not state ' + proof.name}; "
                  f"resume: {'names itself' if second else 'does not state its name'}")
        proof.set("own_name", first and second, detail,
                  screen + "\n--- after resume ---\n" + term2.screen.text())

    def _skills(self, proof: Proof) -> None:
        term = self.term
        names, source = expected_skills(self.skills_root)
        nonce = uuid.uuid4().hex[:8]
        answer, _ = self.ask(term, prompt_for_skills(nonce))
        listed = "\n".join(answer)
        missing = [n for n in names if n not in listed]
        root = source if Path(source).is_dir() else ""
        desc = skill_description(root) if root else ""
        nonce2 = uuid.uuid4().hex[:8]
        answer, _ = self.ask(term, prompt_for_invoke(nonce2, desc))
        invoked = bool(desc) and any(desc[:40] in ln for ln in answer)
        proof.set("skills", not missing and invoked,
                  f"listed {len(names) - len(missing)}/{len(names)} from {source}; "
                  f"missing={missing[:8]}; consolidate-git {'invoked' if invoked else 'not invoked'}"
                  + ("" if desc else " (no description to match)"), term.screen.text())

    def _screen_name(self, proof: Proof, idle: list[str], idle_title: str) -> None:
        term = self.term
        if not proof.name:
            proof.set("screen_name", False, "no roster name to look for")
            return

        def on_last_row(row: str) -> bool:
            return proof.name in row and "[parity" not in row

        at_idle = on_last_row(idle[-1]) and not self.joined_late
        self.ask(term, f"[parity {uuid.uuid4().hex[:8]}] Reply with the single word ready.")
        turn_screen = term.screen.text()
        after_turn = on_last_row(term.screen.last_row())
        self.ask(term, prompt_for_scroll(uuid.uuid4().hex[:8]))
        scrolled = {"after numbered lines": (on_last_row(term.screen.last_row()), term.screen.text())}
        for label, key in (("after PageUp", PAGE_UP), ("after PageDown", PAGE_DOWN)):
            term.press(key)
            scrolled[label] = (on_last_row(term.screen.last_row()), term.screen.text())
        after_scroll = all(ok for ok, _ in scrolled.values())

        def shown(ok: bool) -> str:
            return "on the last row" if ok else "not on the last row"

        idle_note = ("absent: the name joined the roster only after the first prompt" if self.joined_late
                     else shown(at_idle))
        proof.set("screen_name", at_idle and after_turn and after_scroll,
                  f"idle={idle_note}; after a turn={shown(after_turn)}; after scrolling="
                  + ", ".join(f"{k} {shown(ok)}" for k, (ok, _) in scrolled.items())
                  + f" (title={term.screen.title!r} never counts)",
                  "--- idle ---\n" + "\n".join(idle).rstrip()
                  + "\n--- after a turn ---\n" + turn_screen
                  + "\n--- after scrolling ---\n"
                  + "\n".join(f"[{k}]\n{text}" for k, (_, text) in scrolled.items()))

    def _round_trip(self, proof: Proof) -> None:
        term = self.term
        if not self.peer:
            proof.set("round_trip", False, "no --peer given; a round trip needs a Claude address")
            return
        nonce = uuid.uuid4().hex[:8]
        token = reply_token(nonce)
        term.type_line(prompt_for_roundtrip(nonce, self.peer))
        end = self.clock() + self.roundtrip_limit
        seen = False
        while self.clock() < end:
            term.pump(2.0)
            if names_in(term.screen.full_text().splitlines(), token):
                seen = True
                break
            if not term.backend.alive():
                break
        proof.set("round_trip", seen,
                  f"reply token {token} {'seen' if seen else 'not seen'} within {int(self.roundtrip_limit)}s "
                  f"after sending to {self.peer}", term.screen.text())


def render(proof: Proof) -> str:
    out = [f"host={proof.host} name={proof.name or '-'} result={'PASS' if proof.ok else 'FAIL'}"]
    for check in CHECKS:
        r = proof.results[check]
        out.append(f"  {check}: {'pass' if r.ok else 'FAIL'} - {r.detail}")
    out += [f"  note: {n}" for n in proof.notes]
    for check in CHECKS:
        r = proof.results[check]
        if r.screen:
            out.append(f"--- screen: {check} ---")
            out.append(r.screen)
    return "\n".join(out)


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--host", required=True, choices=sorted(HOSTS))
    ap.add_argument("--peer", default="", help="Claude address the session sends to (see unimatrix-send --list)")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--home", default="", help="run against a throwaway HOME")
    ap.add_argument("--launcher", default="", help="launcher path; default the installed <host>-coordinator")
    ap.add_argument("--skills-root", default="", help="coordinator skills directory to expect")
    args = ap.parse_args(argv)
    for name in ("SIGTERM", "SIGHUP", "SIGINT"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), lambda *_: sys.exit(130))
    proof = Prover(args.host, args.peer, home=args.home, launcher=args.launcher,
                   skills_root=args.skills_root).run()
    print(json.dumps(proof.as_dict(), indent=2) if args.json else render(proof))
    return 0 if proof.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
