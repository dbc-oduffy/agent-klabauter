"""Count the processes one status line refresh starts, and who started the status line.

    python -m coordinator_core.benchmarks.statusline_spawn_census
    python -m coordinator_core.benchmarks.statusline_spawn_census --watch SECONDS

With no flag, runs the installed `statusLine` executable directly (no shell) on a fixture payload,
once as is and once with COORDINATOR_WARM=0, and prints one JSON object. With `--watch`, starts
nothing and reports the status line processes other sessions start; exit 2 when it saw none.

The process table is polled, so a process that lives shorter than one poll gap can be missed;
`--watch` prints the poll count and longest gap. A Python process whose parent is itself Python
(a launcher re-exec) is not counted as a second start.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable, Iterator

from coordinator_core.benchmarks import declare_benchmark_origin
from coordinator_core.benchmarks import statusline_render_full_path as full_path

_PRICE = re.compile(r"~\$\d+\.\d\d")
_PYTHON = re.compile(r"^(py|pyw|python(w)?(\d+(\.\d+)*)?)$")
_DOOR = "statusline"
_BASH = frozenset({"bash", "sh"})
_SHELLS = _BASH | {"cmd", "powershell", "pwsh", "zsh", "dash"}
_POLL_SLEEP_SEC = 0.001
_RENDERS = 20
_CHILD_TIMEOUT_SEC = 60


def _stem(image: str) -> str:
    name = image.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return name[:-4] if name.endswith(".exe") else name


def _is_python(image: str) -> bool:
    return bool(_PYTHON.match(_stem(image)))


def _is_python_start(observed: dict, pid: int) -> bool:
    ppid, image = observed[pid]
    return _is_python(image) and not (ppid in observed and _is_python(observed[ppid][1]))


def python_starts_beneath(baseline: set, observed: dict, root: int) -> list:
    """Pids of the Python starts among the descendants of `root`; `observed` maps pid -> (ppid, image)."""
    beneath = {root}
    grew = True
    while grew:
        found = {p for p, (pp, _) in observed.items() if pp in beneath and p not in beneath and p not in baseline}
        grew = bool(found)
        beneath |= found
    return sorted(p for p in beneath - {root} if _is_python_start(observed, p))


def count_watch(baseline: set, observed: dict) -> dict:
    """The `--watch` counts over every process seen; `baseline` pids were alive before the window."""
    doors = [p for p, (_, image) in observed.items() if p not in baseline and _stem(image) == _DOOR]
    parents: dict = {}
    bash_parented = 0
    for pid in doors:
        ppid = observed[pid][0]
        direct = observed[ppid][1] if ppid in observed else "unknown"
        parents[direct] = parents.get(direct, 0) + 1
        visited = {pid}
        while ppid in observed and ppid not in visited:
            visited.add(ppid)
            ancestor = _stem(observed[ppid][1])
            if ancestor in _BASH:
                bash_parented += 1
                break
            if ancestor not in _SHELLS:
                break
            ppid = observed[ppid][0]
    python_pids = sorted(
        p for p, (ppid, image) in observed.items()
        if p not in baseline and _is_python(image) and ppid in observed and _stem(observed[ppid][1]) == _DOOR
    )
    return {
        "statusline_starts": len(doors),
        "bash_parented": bash_parented,
        "python_starts": len(python_pids),
        "python_pids": python_pids,
        "parents": parents,
    }


def _windows_table() -> dict:
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG), ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    snapshot = kernel32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if snapshot == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    table = {}
    try:
        entry = Entry()
        entry.dwSize = ctypes.sizeof(Entry)
        more = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            table[entry.th32ProcessID] = (entry.th32ParentProcessID, entry.szExeFile)
            more = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    return table


def _proc_table() -> dict:
    table = {}
    for entry in os.scandir("/proc"):
        if not entry.name.isdigit():
            continue
        try:
            with open(f"/proc/{entry.name}/stat", "rb") as handle:
                stat = handle.read().decode("utf-8", "replace")
        except OSError:
            continue
        head, _, tail = stat.rpartition(")")
        table[int(entry.name)] = (int(tail.split()[1]), head.partition("(")[2])
    return table


def _ps_table() -> dict:
    done = subprocess.run(
        ["ps", "-axo", "pid=,ppid=,comm="], capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    table = {}
    for line in done.stdout.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3:
            table[int(parts[0])] = (int(parts[1]), parts[2].strip())
    return table


def process_table() -> dict:
    """pid -> (parent pid, image name) for every live process."""
    if os.name == "nt":
        return _windows_table()
    return _proc_table() if os.path.isdir("/proc") else _ps_table()


class _CpuMeter:
    """CPU seconds of watched pids: a handle held from first sight on Windows, last sample elsewhere."""

    def __init__(self) -> None:
        self._handles: dict = {}
        self._seconds: dict = {}

    def see(self, pid: int) -> None:
        if os.name == "nt":
            if pid not in self._handles:
                import ctypes
                from ctypes import wintypes

                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel32.OpenProcess.restype = wintypes.HANDLE
                # PROCESS_QUERY_LIMITED_INFORMATION
                self._handles[pid] = kernel32.OpenProcess(0x1000, False, pid)
            return
        try:
            with open(f"/proc/{pid}/stat", "rb") as handle:
                fields = handle.read().decode("utf-8", "replace").rpartition(")")[2].split()
            self._seconds[pid] = (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")
        except OSError:
            pass

    def total(self, pids: list) -> "float | None":
        if os.name != "nt":
            read = [self._seconds[p] for p in pids if p in self._seconds]
            return round(sum(read), 3) if read or not pids else None
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        total = 0.0
        unread = 0
        for pid, handle in self._handles.items():
            if not handle:
                unread += pid in pids
                continue
            times = [wintypes.FILETIME() for _ in range(4)]
            if pid in pids and kernel32.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
                total += sum((t.dwHighDateTime << 32 | t.dwLowDateTime) for t in times[2:]) / 1e7
            kernel32.CloseHandle(handle)
        self._handles.clear()
        return None if pids and unread == len(pids) else round(total, 3)


def watch(seconds: float, table: Callable[[], dict] = process_table) -> dict:
    """Observe for `seconds` without starting a status line."""
    observed = table()
    baseline = set(observed)
    meter = _CpuMeter()
    polls = 0
    longest_gap = 0.0
    last = time.monotonic()
    deadline = last + seconds
    while last < deadline:
        time.sleep(_POLL_SLEEP_SEC)
        current = table()
        now = time.monotonic()
        longest_gap = max(longest_gap, now - last)
        last = now
        polls += 1
        # A recycled pid takes the newest entry and stops being a baseline one.
        for pid, entry in current.items():
            if observed.get(pid) != entry:
                observed[pid] = entry
                baseline.discard(pid)
            if pid not in baseline and _is_python(entry[1]):
                parent = observed.get(entry[0])
                if parent is not None and _stem(parent[1]) == _DOOR:
                    meter.see(pid)
    counts = count_watch(baseline, observed)
    core_seconds = meter.total(counts.pop("python_pids"))
    return {
        **counts,
        "python_core_seconds": core_seconds,
        "polls": polls,
        "longest_gap_ms": round(longest_gap * 1000, 1),
    }


def statusline_argv(settings_path: Path) -> list:
    """The installed `statusLine` value as an argv list whose executable starts without a shell."""
    value = json.loads(settings_path.read_text(encoding="utf-8")).get("statusLine") or {}
    command = value.get("command")
    if not isinstance(command, str) or not command.strip():
        raise SystemExit(f"no statusLine command in {settings_path}")
    args = value.get("args")
    if isinstance(args, list):
        tokens = [command, *args]
    else:
        lexer = shlex.shlex(command, posix=True)
        lexer.whitespace_split = True
        if os.name == "nt":
            lexer.escape = ""
        tokens = list(lexer)
    tokens = [os.path.expandvars(os.path.expanduser(t)) for t in tokens]
    exe = shutil.which(tokens[0])
    if exe is None or (os.name == "nt" and exe.lower().endswith((".cmd", ".bat"))):
        raise SystemExit(f"statusLine executable cannot start without a shell: {tokens[0]}")
    return [exe, *tokens[1:]]


def run_once(argv: list, payload: bytes, env: dict, table: Callable[[], dict] = process_table) -> dict:
    """One direct start of the status line: its line, exit code, wall ms and Python starts beneath it."""
    observed = table()
    baseline = set(observed)
    with tempfile.TemporaryFile() as stdin, tempfile.TemporaryFile() as stdout:
        stdin.write(payload)
        stdin.seek(0)
        started = time.monotonic()
        child = subprocess.Popen(
            argv, stdin=stdin, stdout=stdout, stderr=subprocess.DEVNULL, env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        while True:
            for pid, entry in table().items():
                if observed.get(pid) != entry:
                    observed[pid] = entry
                    baseline.discard(pid)
            if child.poll() is not None:
                break
            if time.monotonic() - started > _CHILD_TIMEOUT_SEC:
                child.kill()
                child.wait()
                break
            time.sleep(_POLL_SLEEP_SEC)
        wall_ms = (time.monotonic() - started) * 1000
        stdout.seek(0)
        line = stdout.read().decode("utf-8", "replace")
    return {
        "line": line.rstrip("\r\n"),
        "exit_code": child.returncode,
        "wall_ms": round(wall_ms, 1),
        "python_starts": len(python_starts_beneath(baseline, observed, child.pid)),
    }


def warm_render_ms(payload: str, cwd: str) -> "float | None":
    """Process ms per in-process warm render, first call excluded; None when a render drops the price."""
    from coordinator_core.ops import invoke_from_argv

    def render() -> bool:
        result = invoke_from_argv._run_entrypoint("statusline", [], cwd, payload)
        return result["exit_code"] == 0 and bool(_PRICE.search(result["stdout"]))

    if not render():
        return None
    started = time.process_time()
    good = [render() for _ in range(_RENDERS)]
    spent = time.process_time() - started
    return round(spent * 1000 / _RENDERS, 2) if all(good) else None


@contextlib.contextmanager
def fixture_payload(workdir: Path) -> Iterator[str]:
    """The fixture session's payload, its converged cost cache placed in the live settings home.

    The warm engine refuses a caller whose settings home differs from its own, so the fixture
    cannot use a private one; the files written for the fixture session are removed on exit.
    """
    from coordinator_core._settings_home import settings_home

    previous = os.environ.get("COORDINATOR_SETTINGS_HOME")
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            full_path._prepare(workdir, None)
    finally:
        if previous is None:
            os.environ.pop("COORDINATOR_SETTINGS_HOME", None)
        else:
            os.environ["COORDINATOR_SETTINGS_HOME"] = previous
    transcript, _ = full_path._session_paths(workdir)
    state = Path(settings_home()) / "state"
    written = [state / kind / f"{full_path.SESSION_ID}.json"
               for kind in ("session-cost", "context-window", "peer-name")]
    written[0].parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(full_path._cache_path(workdir, full_path.SESSION_ID), written[0])
    try:
        yield json.dumps({
            "session_id": full_path.SESSION_ID,
            "transcript_path": str(transcript),
            "model": {"display_name": "Opus 5.5"},
            "context_window": {"used_percentage": 15, "context_window_size": 1000000},
        })
    finally:
        for path in written:
            path.unlink(missing_ok=True)


def census() -> dict:
    """The default run: one warm and one cold start of the installed command, compared."""
    config = os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
    argv = statusline_argv(Path(config) / "settings.json")
    with tempfile.TemporaryDirectory(prefix="statusline-census-") as scratch:
        with fixture_payload(Path(scratch)) as payload:
            env = {k: v for k, v in os.environ.items() if k != "COORDINATOR_WARM"}
            warm = run_once(argv, payload.encode("utf-8"), env)
            cold = run_once(argv, payload.encode("utf-8"), {**env, "COORDINATOR_WARM": "0"})
            render_ms = warm_render_ms(payload, scratch)
    return {
        "command": argv,
        "warm": warm,
        "cold": cold,
        "line_equal": warm["line"] == cold["line"],
        "price_present": all(_PRICE.search(run["line"]) is not None for run in (warm, cold)),
        "warm_render_ms": render_ms,
    }


def main(argv: "list[str] | None" = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--watch", type=float, metavar="SECONDS")
    args = parser.parse_args(argv)
    declare_benchmark_origin()
    if args.watch is None:
        print(json.dumps(census()))
        return 0
    result = watch(args.watch)
    print(json.dumps(result))
    return 0 if result["statusline_starts"] else 2


if __name__ == "__main__":
    sys.exit(main())
