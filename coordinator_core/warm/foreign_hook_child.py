"""The foreign hook host process: runs one plugin or repo root's hook scripts, one at a time.

Started only by `foreign_hook_host`, run by path under the registration's own interpreter, so it
is stdlib-only (psutil is used off Windows when that interpreter has it). Configuration arrives as
one JSON object on stdin. It exits with its engine server, after `idle_secs` without a call, when
a script outlives its timeout or nobody asks for it, or after a call that left state it cannot
restore.

Trap: the plugin's code runs here and must never be imported into the engine.
Trap: host threads print into the running script's stderr, so none may let an exception escape.
"""

from __future__ import annotations

import atexit
import base64
import builtins
import contextlib
import hashlib
import hmac  # noqa: F401 - the handshake imports it lazily; load it before any script runs
import importlib
import importlib.machinery
import io
import json
import linecache
import locale
import logging
import os
import queue
import shutil
import signal
import socket
import sys
import tempfile
import threading
import time
import traceback
import types
import warnings
from collections.abc import Callable, Iterator
from multiprocessing.connection import Listener, answer_challenge, deliver_challenge

_BIRTH_TOLERANCE_S = 5.0
_POSIX_POLL_SECS = 0.5
_WATCH_SECS = 0.1
_ACK_SECS = 2.0
_KEEP_DONE_SECS = 600.0
#: A host holding more answered calls, or more memory, than this is replaced.
_MAX_JOBS = 200
_MAX_MEMORY_BYTES = 300 * 1024 * 1024
#: Standard-library modules whose functions the runner itself swaps or restores.
_PATCH_EXEMPT = frozenset({"sys", "builtins", "warnings", "logging", "atexit", "__main__"})
_THREAD_PREFIX = "fhh-"
#: A script folder never shadows these: the host's own threads import them while a script runs,
#: or a plain `python script.py` has them loaded before the script could shadow them.
_NEVER_SHADOWED = frozenset({
    "hmac", "hashlib", "json", "multiprocessing", "threading", "base64", "time",
    "os", "io", "abc", "codecs", "encodings", "site", "stat", "genericpath", "posixpath", "ntpath",
})
_FILETIME_EPOCH = 116444736000000000


class _Unheard(BaseException):
    """The caller is gone, so its script is not run."""


class _HardExit(BaseException):
    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code


def _kernel32() -> object:
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = ctypes.c_void_p
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.OpenProcess.restype = handle
    kernel32.WaitForSingleObject.argtypes = [handle, ctypes.c_uint32]
    kernel32.WaitForSingleObject.restype = ctypes.c_uint32
    kernel32.GetProcessTimes.argtypes = [handle] * 5
    kernel32.CreateJobObjectW.argtypes = [handle, handle]
    kernel32.CreateJobObjectW.restype = handle
    kernel32.SetInformationJobObject.argtypes = [handle, ctypes.c_int, handle, ctypes.c_uint32]
    kernel32.QueryInformationJobObject.argtypes = [handle, ctypes.c_int, handle, ctypes.c_uint32, handle]
    kernel32.AssignProcessToJobObject.argtypes = [handle, handle]
    kernel32.GetCurrentProcess.restype = handle
    kernel32.TerminateProcess.argtypes = [handle, ctypes.c_uint32]
    kernel32.CloseHandle.argtypes = [handle]
    return kernel32


def _creation_time(kernel32, handle) -> float | None:
    import ctypes

    times = [ctypes.c_ulonglong() for _ in range(4)]
    if not kernel32.GetProcessTimes(handle, *[ctypes.byref(t) for t in times]):
        return None
    return (times[0].value - _FILETIME_EPOCH) / 1e7


def _proc_stat(pid: int) -> tuple[str, float] | None:
    """(state, start time) from /proc; None where /proc cannot say."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as handle:
            fields = handle.read().rpartition(b")")[2].split()
        with open("/proc/stat", "rb") as handle:
            boot = next(int(line.split()[1]) for line in handle if line.startswith(b"btime"))
    except (OSError, StopIteration, IndexError, ValueError):
        return None
    return fields[0].decode(), boot + int(fields[19]) / os.sysconf("SC_CLK_TCK")


def _posix_server_wait(pid: int, birth: float) -> Callable | None:
    """A function that returns once the server is gone; None when there is no such server now."""
    try:
        import psutil
    except ImportError:
        psutil = None

    if psutil is not None:
        try:
            server = psutil.Process(pid)
            if abs(server.create_time() - birth) > _BIRTH_TOLERANCE_S:
                return None
        except psutil.Error:
            return None

        def wait() -> None:
            while True:
                try:
                    if not server.is_running() or server.status() == psutil.STATUS_ZOMBIE:
                        return
                except psutil.Error:
                    return
                time.sleep(_POSIX_POLL_SECS)

        return wait

    def gone() -> bool:
        stat = _proc_stat(pid)
        if stat is not None:
            return stat[0] == "Z" or abs(stat[1] - birth) > _BIRTH_TOLERANCE_S
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except OSError:
            pass
        return False

    if gone():
        return None

    def wait() -> None:
        import select

        if hasattr(select, "kqueue"):
            with contextlib.suppress(OSError):
                events = select.KQ_EV_ADD | select.KQ_EV_ONESHOT
                watched = select.kevent(pid, select.KQ_FILTER_PROC, events, select.KQ_NOTE_EXIT)
                select.kqueue().control([watched], 1, None)
                return
        while not gone():
            time.sleep(_POSIX_POLL_SECS)

    return wait


def watch_server(pid: int, birth: float) -> bool:
    """Start a thread that ends this process when the server goes. False: no such server now."""
    if os.name == "nt":
        kernel32 = _kernel32()
        handle = kernel32.OpenProcess(0x00100000 | 0x1000, False, pid)
        if not handle:
            return False
        created = _creation_time(kernel32, handle)
        if created is None or abs(created - birth) > _BIRTH_TOLERANCE_S:
            return False
        if kernel32.WaitForSingleObject(handle, 0) == 0:
            return False

        def wait() -> None:
            kernel32.WaitForSingleObject(handle, 0xFFFFFFFF)

    else:
        wait = _posix_server_wait(pid, birth)
        if wait is None:
            return False

    def end_with_server() -> None:
        wait()
        os._exit(0)

    threading.Thread(target=end_with_server, name=_THREAD_PREFIX + "server", daemon=True).start()
    return True


class ProcessTree:
    """Ends the processes a script started. Windows: a job object holds them; POSIX: the group."""

    def __init__(self) -> None:
        self._job = None
        if os.name != "nt":
            return
        import ctypes

        class Basic(ctypes.Structure):
            _fields_ = [
                ("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
                ("flags", ctypes.c_uint32), ("min_set", ctypes.c_size_t), ("max_set", ctypes.c_size_t),
                ("active", ctypes.c_uint32), ("affinity", ctypes.c_size_t),
                ("priority", ctypes.c_uint32), ("scheduling", ctypes.c_uint32),
            ]

        class Extended(ctypes.Structure):
            _fields_ = [("basic", Basic), ("io", ctypes.c_uint64 * 6), ("memory", ctypes.c_size_t * 4)]

        self._kernel32 = _kernel32()
        job = self._kernel32.CreateJobObjectW(None, None)
        limits = Extended()
        limits.basic.flags = 0x800  # JOB_OBJECT_LIMIT_BREAKAWAY_OK: a script may still detach
        if (
            job
            and self._kernel32.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
            and self._kernel32.AssignProcessToJobObject(job, self._kernel32.GetCurrentProcess())
        ):
            self._job = job

    def kill_since(self, since: float) -> None:
        """Kill what was started at or after `since`. On POSIX this kills this process too."""
        if os.name != "nt":
            if os.getpgrp() == os.getpid():
                os.killpg(os.getpid(), signal.SIGKILL)
            return
        if self._job is None:
            return
        import ctypes

        class Ids(ctypes.Structure):
            _fields_ = [("assigned", ctypes.c_uint32), ("listed", ctypes.c_uint32), ("ids", ctypes.c_size_t * 1024)]

        ids = Ids()
        self._kernel32.QueryInformationJobObject(self._job, 3, ctypes.byref(ids), ctypes.sizeof(ids), None)
        for pid in ids.ids[: ids.listed]:
            if pid == os.getpid():
                continue
            handle = self._kernel32.OpenProcess(0x0001 | 0x1000, False, pid)
            if not handle:
                continue
            created = _creation_time(self._kernel32, handle)
            if created is not None and created >= since - 0.5:
                self._kernel32.TerminateProcess(handle, 1)
            self._kernel32.CloseHandle(handle)


def _stream_encoding(env: dict) -> tuple[str, str]:
    """(encoding, errors) `python script.py` would give a piped stdin/stdout under `env`."""
    name, _, errors = env.get("PYTHONIOENCODING", "").partition(":")
    if not name:
        if env.get("PYTHONUTF8") == "1":
            name = "utf-8"
        else:
            getter = getattr(locale, "getencoding", None)
            name = getter() if getter else locale.getpreferredencoding(False)
    return name, errors or "strict"


def _exit_code(exc: SystemExit) -> int:
    if exc.code is None:
        return 0
    if isinstance(exc.code, int):
        return exc.code if os.name == "nt" else exc.code & 0xFF
    print(exc.code, file=sys.stderr)
    return 1


def _stdlib_dirs() -> tuple:
    dirs = [os.path.dirname(os.__file__), os.path.join(sys.base_exec_prefix, "DLLs")]
    compiled = getattr(socket.__dict__.get("_socket"), "__file__", None)
    if compiled:
        dirs.append(os.path.dirname(compiled))
    return tuple(os.path.normcase(os.path.realpath(d)) + os.sep for d in dirs)


def _foreign_extension(module, stdlib: tuple) -> bool:
    """True for a compiled extension module that is not the standard library's."""
    path = getattr(module, "__file__", None)
    if not isinstance(path, str) or not path.endswith(tuple(importlib.machinery.EXTENSION_SUFFIXES)):
        return False
    path = os.path.normcase(os.path.realpath(path))
    parts = path.split(os.sep)
    return "site-packages" in parts or "dist-packages" in parts or not path.startswith(stdlib)


def _shadowed_by(folder: str) -> dict:
    """Loaded modules a script in `folder` would import its own file for; removed, and returned."""
    try:
        with os.scandir(folder) as entries:
            names = {
                e.name[:-3] if e.name.endswith(".py") else e.name
                for e in entries
                if e.name.endswith(".py") or os.path.isfile(os.path.join(e.path, "__init__.py"))
            }
    except OSError:
        return {}
    names -= _NEVER_SHADOWED | set(sys.builtin_module_names) | {"__main__"}
    return {m: sys.modules.pop(m) for m in list(sys.modules) if m.partition(".")[0] in names}


@contextlib.contextmanager
def _process_state() -> Iterator[None]:
    """Restore what a script may change in this process and the host can put back."""
    saved_sys = dict(sys.__dict__)
    saved_lists = [(value, value[:]) for value in (sys.path, sys.meta_path, sys.path_hooks, sys.argv)]
    saved_builtins = dict(builtins.__dict__)
    recursion, trace, profile = sys.getrecursionlimit(), sys.gettrace(), sys.getprofile()
    thread_hook = threading.excepthook
    handlers = {number: signal.getsignal(number) for number in signal.valid_signals()}
    saved_locale = locale.setlocale(locale.LC_ALL)
    timeout = socket.getdefaulttimeout()
    mask = os.umask(0)
    os.umask(mask)
    manager = logging.root.manager
    loggers = dict(manager.loggerDict)
    logger_states = [
        (logger, logger.handlers[:], logger.filters[:], logger.level, logger.propagate, logger.disabled)
        for logger in [logging.root, *loggers.values()]
        if isinstance(logger, logging.Logger)
    ]
    disabled, last_resort, raising = manager.disable, logging.lastResort, logging.raiseExceptions
    logger_class = logging.getLoggerClass()
    try:
        with warnings.catch_warnings():
            yield
    finally:
        if hasattr(signal, "setitimer"):
            signal.setitimer(signal.ITIMER_REAL, 0)
        for number, handler in handlers.items():
            if handler is not None and signal.getsignal(number) is not handler:
                with contextlib.suppress(OSError, ValueError, TypeError):
                    signal.signal(number, handler)
        with contextlib.suppress(locale.Error):
            locale.setlocale(locale.LC_ALL, saved_locale)
        socket.setdefaulttimeout(timeout)
        os.umask(mask)
        for logger, own_handlers, filters, level, propagate, off in logger_states:
            logger.handlers[:], logger.filters[:] = own_handlers, filters
            logger.level, logger.propagate, logger.disabled = level, propagate, off
        manager.loggerDict.clear()
        manager.loggerDict.update(loggers)
        manager.disable, logging.lastResort, logging.raiseExceptions = disabled, last_resort, raising
        logging.setLoggerClass(logger_class)
        manager._clear_cache()
        sys.setrecursionlimit(recursion)
        sys.settrace(trace)
        sys.setprofile(profile)
        threading.excepthook = thread_hook
        for namespace, saved in ((sys.__dict__, saved_sys), (builtins.__dict__, saved_builtins)):
            for name in [n for n in namespace if n not in saved]:
                del namespace[name]
            for name, value in saved.items():
                if namespace.get(name) is not value:
                    namespace[name] = value
        for value, items in saved_lists:
            value[:] = items


class _Registry(dict):
    """The saved copy of a public module-level dict."""


def _is_stdlib(name: str, module, dirs: tuple) -> bool:
    top = name.partition(".")[0]
    names = getattr(sys, "stdlib_module_names", None)  # 3.10 on
    if names is not None:
        return top in names
    path = getattr(module, "__file__", None)
    if not isinstance(path, str):
        return top in sys.builtin_module_names or top.startswith("_frozen")
    path = os.path.normcase(os.path.realpath(path))
    parts = path.split(os.sep)
    return path.startswith(dirs) and "site-packages" not in parts and "dist-packages" not in parts


def _stdlib_callables() -> list:
    """What the loaded standard library holds now: each module's, class's and module-level
    instance's attributes, and each public module-level dict, list and set."""
    dirs = _stdlib_dirs()
    found: list = []
    # trap: on POSIX `posix.environ` is os.environ's own storage, which any script may write.
    seen: set = {id(getattr(os.environ, "_data", None))}
    for name, module in list(sys.modules.items()):
        if module is None or name.partition(".")[0] in _PATCH_EXEMPT - {"logging", "warnings", "atexit"}:
            continue
        namespace = getattr(module, "__dict__", None)
        if namespace is None or not _is_stdlib(name, module, dirs):
            continue
        found.append((namespace, dict(namespace)))
        for attr, value in list(namespace.items()):
            if attr.startswith("__") or id(value) in seen or isinstance(value, types.ModuleType):
                continue
            seen.add(id(value))
            if type(value) in (dict, list, set):
                if not attr.startswith("_") and name != "linecache":
                    found.append((value, _Registry(value) if type(value) is dict else value.copy()))
                continue
            if isinstance(value, type):
                if value.__module__ != name:
                    continue
            elif isinstance(value, types.FunctionType):
                continue
            scope = getattr(value, "__dict__", None)
            if isinstance(scope, (dict, types.MappingProxyType)):
                found.append((scope, dict(scope)))
    return found


def _entry_changed(live: dict, saved: dict) -> bool:
    """True if an entry a registry held is gone or replaced. A new entry is a registration an
    import makes."""
    return any(key not in live or live[key] is not value for key, value in list(saved.items()))


def _changed(live, saved) -> bool:
    """True if `live` gained, lost or rebound something. A value set for the first time (None to
    anything, False to True) and a private counter are a module's own work, not a change."""
    if isinstance(saved, (list, set)):
        return live != saved
    for key, value in list(live.items()):
        dunder = isinstance(key, str) and key.startswith("__")
        if dunder:
            continue
        if key not in saved:
            return True
        old = saved[key]
        if value is old or old is None or (old is False and value is True):
            continue
        if not (isinstance(key, str) and key.startswith("_") and type(old) is int and type(value) is int):
            return True
    return any(not (isinstance(k, str) and k.startswith("__")) and k not in live for k in saved)


def _patched(before: list) -> bool:
    """True if the standard library no longer holds what `before` saw."""
    return any(
        (_entry_changed if isinstance(saved, _Registry) else _changed)(live, saved) for live, saved in before
    )


def _memory_bytes() -> int:
    """This process's resident memory, or 0 where it cannot be read."""
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            class Counters(ctypes.Structure):
                _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
                    (name, ctypes.c_size_t)
                    for name in ("peak", "working", "a", "b", "c", "d", "pagefile", "peak_pagefile")
                ]

            counters = Counters(cb=ctypes.sizeof(Counters))
            kernel32 = ctypes.WinDLL("kernel32")
            kernel32.GetCurrentProcess.restype = wintypes.HANDLE
            query = kernel32.K32GetProcessMemoryInfo
            query.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
            return counters.working if query(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb) else 0
        if sys.platform == "darwin":
            import resource

            return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        with open("/proc/self/statm", encoding="ascii") as handle:
            return int(handle.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, IndexError, AttributeError):
        return 0


def _blocks(code: int, out: bytes) -> bool:
    """True if the hook's result blocks or denies: exit 2, or a deny or block answer."""
    if code == 2:
        return True
    try:
        answer = json.loads(out)
        specific = answer.get("hookSpecificOutput") or {}
        return (
            answer.get("decision") == "block"
            or answer.get("continue") is False
            or specific.get("permissionDecision") == "deny"
            or (specific.get("decision") or {}).get("behavior") == "deny"
        )
    except (ValueError, AttributeError):
        return False


class Runner:
    """Run scripts as `python script.py` would, restoring the process after each call."""

    def __init__(self) -> None:
        self._code: dict = {}
        self._stdlib = _stdlib_dirs()

    def _compiled(self, script: str) -> types.CodeType:
        stat = os.stat(script)
        key = (stat.st_mtime_ns, stat.st_size)
        cached = self._code.get(script)
        if cached is None or cached[0] != key:
            with open(script, "rb") as handle:
                cached = (key, compile(handle.read(), script, "exec", dont_inherit=True))
            self._code[script] = cached
        return cached[1]

    def _drop_loaded(self, loaded_before: set) -> bool:
        """Drop every module the call loaded. True if one was a non-stdlib compiled extension."""
        extension = False
        for name in [n for n in list(sys.modules) if n not in loaded_before]:
            module = sys.modules.pop(name, None)
            extension = extension or _foreign_extension(module, self._stdlib)
            parent, _, child = name.rpartition(".")
            package = sys.modules.get(parent) if parent in loaded_before else None
            if package is not None and package.__dict__.get(child) is module:
                delattr(package, child)
        return extension

    def _execute(self, script: str, exit_hooks: list) -> None:
        threads_before = set(threading.enumerate())
        main = types.ModuleType("__main__")
        main.__file__ = script
        main.__builtins__ = builtins
        sys.modules["__main__"] = main
        try:
            exec(self._compiled(script), main.__dict__)  # noqa: S102 - the registered hook
        finally:
            pool = sys.modules.get("concurrent.futures.thread")
            if pool is not None:
                pool._python_exit()  # as interpreter shutdown does, or the join below never ends
            for thread in set(threading.enumerate()) - threads_before:
                if not thread.daemon and not thread.name.startswith(_THREAD_PREFIX):
                    thread.join()
            while exit_hooks:
                func, args, kwargs = exit_hooks.pop()
                try:
                    func(*args, **kwargs)
                except Exception:  # noqa: BLE001 - atexit prints and carries on
                    traceback.print_exc()

    def run(
        self, script: str, args: list, event: bytes, env: dict, cwd: str, started: Callable = lambda: None
    ) -> tuple:
        """(exit code, stdout, stderr, dirty). `dirty`: this process must take no further call.

        `started` is called once, after all preparation and before the script's first line; what it
        raises leaves the script unrun."""
        files = [tempfile.TemporaryFile() for _ in range(3)]
        files[0].write(event)
        files[0].seek(0)

        saved_fds = [os.dup(fd) for fd in (0, 1, 2)]
        saved_streams = (sys.stdin, sys.stdout, sys.stderr)
        saved_env, saved_cwd = dict(os.environ), os.getcwd()
        saved_main = sys.modules.get("__main__")
        folder = os.path.dirname(script)
        shadowed = _shadowed_by(folder)
        saved_modules = set(sys.modules)
        stdlib_before = _stdlib_callables()
        saved_register, saved_hard_exit = atexit.register, os._exit
        threads_before = set(threading.enumerate())
        exit_hooks: list = []
        runner_thread = threading.current_thread()

        def register(func: object, *a: object, **kwargs: object) -> object:
            exit_hooks.append((func, a, kwargs))
            return func

        def hard_exit(status: int) -> None:
            if threading.current_thread() is runner_thread:
                raise _HardExit(status)
            saved_hard_exit(status)

        code = 0
        dirty = False
        streams: list = []
        try:
            for fd, handle in enumerate(files):
                os.dup2(handle.fileno(), fd)
            encoding, errors = _stream_encoding(env)
            streams = [
                io.TextIOWrapper(io.BufferedReader(io.FileIO(0, "r", closefd=False)), encoding, errors),
                io.TextIOWrapper(io.BufferedWriter(io.FileIO(1, "w", closefd=False)), encoding, errors),
                io.TextIOWrapper(
                    io.BufferedWriter(io.FileIO(2, "w", closefd=False)),
                    encoding,
                    "backslashreplace",
                    line_buffering=True,
                ),
            ]
            with _process_state():
                sys.stdin, sys.stdout, sys.stderr = streams
                os.environ.clear()
                os.environ.update(env)
                atexit.register, os._exit = register, hard_exit
                try:
                    os.chdir(cwd)
                    sys.argv = [script, *args]
                    sys.path.insert(0, folder)
                    importlib.invalidate_caches()
                    started()
                    try:
                        self._execute(script, exit_hooks)
                    except (SystemExit, _HardExit):
                        raise
                    except BaseException as exc:  # noqa: BLE001 - an uncaught exception is exit 1
                        code = 1
                        hook = sys.excepthook
                        show = traceback.print_exception if hook is sys.__excepthook__ else hook
                        try:
                            show(type(exc), exc, exc.__traceback__.tb_next.tb_next)
                        except Exception:  # noqa: BLE001 - the script's own hook may fail
                            traceback.print_exc()
                except SystemExit as exc:
                    code = _exit_code(exc)
                except _HardExit as exc:
                    code = exc.code
                finally:
                    atexit.register, os._exit = saved_register, saved_hard_exit
                    for stream in (sys.stdout, sys.stderr, *streams[1:]):
                        with contextlib.suppress(Exception):  # the script may have closed it
                            stream.flush()
        finally:
            dirty = any(
                t.is_alive() and not t.name.startswith(_THREAD_PREFIX)
                for t in set(threading.enumerate()) - threads_before
            )
            dirty = self._drop_loaded(saved_modules) or dirty
            dirty = _patched(stdlib_before) or dirty  # a patched stdlib is replaced, not undone
            sys.modules.update(shadowed)
            if saved_main is not None:
                sys.modules["__main__"] = saved_main
            for path in [p for p in sys.path_importer_cache if p.startswith(folder)]:
                del sys.path_importer_cache[path]
            importlib.invalidate_caches()
            linecache.clearcache()
            sys.stdin, sys.stdout, sys.stderr = saved_streams
            os.environ.clear()
            os.environ.update(saved_env)
            os.chdir(saved_cwd)
            for fd, saved in enumerate(saved_fds):
                os.dup2(saved, fd)
                os.close(saved)

        outputs = []
        for handle in files[1:]:
            handle.seek(0)
            outputs.append(handle.read())
        for handle in files:
            handle.close()
        return code, outputs[0], outputs[1], dirty


class Job:
    """One ticket. `state` is queued, started, done, withdrawn (never runs) or closing (never ran)."""

    def __init__(self, conn, request: dict) -> None:
        self.conn = conn
        self.request = request
        self.state = "queued"
        self.answer: dict = {}
        self.finished = threading.Event()
        self.delivered = False
        self.started_at = 0.0
        self.stamp: list | None = None
        self.asked = time.time()


class Host:
    """The serving loop: connections are read on their own threads, scripts run on the main thread."""

    def __init__(self, config: dict) -> None:
        self.runner = Runner()
        self.tree = ProcessTree()
        self.key = bytes.fromhex(config["key"])
        self.idle_secs = config["idle_secs"]
        self.abandon_secs = config["abandon_secs"]
        self.marks = config["marks"]
        self.root = config.get("root")
        self.overdue_rows = config.get("overdue_rows")
        self.queue: queue.Queue = queue.Queue()
        self.lock = threading.Lock()
        self.jobs: dict = {}
        self.closing = False
        self.last_used = time.time()
        self.running: Job | None = None

    def _abandon_after(self, job: Job) -> float:
        """Seconds `job` may go unasked: the caller's `abandon`, else the host's."""
        own = job.request.get("abandon")
        return self.abandon_secs if own is None else own

    def _busy(self) -> int:
        now = time.time()
        return sum(
            job.state in ("queued", "started")
            or (job.state == "done" and not job.delivered and now - job.asked < self._abandon_after(job))
            for job in self.jobs.values()
        )

    def _send(self, conn, message: dict) -> None:
        conn.send_bytes(json.dumps(message).encode())

    def _deliver(self, conn, job: Job) -> None:
        """Send a finished job's answer; it counts as delivered only when the caller says so."""
        self._send(conn, job.answer)
        if conn.poll(_ACK_SECS) and conn.recv_bytes() == b"ack":
            job.delivered = True

    def _withdraw(self, ticket: str) -> bool:
        """True: the ticket has not run and never will."""
        with self.lock:
            job = self.jobs.get(ticket)
            if job is None:
                job = self.jobs[ticket] = Job(None, {})
                job.state = "withdrawn"
            elif job.state == "queued":
                job.state = "withdrawn"
                job.finished.set()
            return job.state in ("withdrawn", "closing")

    def _result(self, conn, ticket: str) -> None:
        with self.lock:
            job = self.jobs.get(ticket)
            if job is not None:
                job.asked = time.time()
        if job is None:
            self._send(conn, {"state": "unknown"})
        elif job.state == "done":
            self._deliver(conn, job)
        elif job.state in ("queued", "started"):
            self._send(conn, {"state": "running"})
        else:
            self._send(conn, {"state": "refused"})

    def _submit(self, conn, request: dict) -> None:
        job = None
        with self.lock:
            if request["ticket"] in self.jobs:
                refusal = "refused"
            elif self.closing:
                refusal = "closing"
            else:
                job = self.jobs[request["ticket"]] = Job(conn, request)
                self.queue.put(job)
        if job is None:
            self._send(conn, {"type": refusal})
            return
        job.finished.wait()
        if job.state == "done":
            self._deliver(conn, job)
        elif job.state == "closing":
            self._send(conn, {"type": "closing"})

    def serve_connection(self, conn) -> None:
        try:
            deliver_challenge(conn, self.key)
            answer_challenge(conn, self.key)
            request = json.loads(conn.recv_bytes())
            op = request.get("op")
            if op == "run":
                self._submit(conn, request)
            elif op == "result":
                self._result(conn, request["ticket"])
            elif op == "withdraw":
                self._send(conn, {"withdrawn": self._withdraw(request["ticket"])})
            elif op == "status":
                with self.lock:
                    reply = {"busy": self._busy(), "last_used": self.last_used}
                self._send(conn, reply)
            elif op == "close":
                with self.lock:
                    self.closing = self.closing or self._busy() == 0
                self._send(conn, {"closing": self.closing})
                if self.closing:
                    self.queue.put(None)
        except BaseException:  # noqa: BLE001 - see the module trap
            pass
        finally:
            with contextlib.suppress(OSError):
                conn.close()

    def accept(self, listener) -> None:
        while True:
            try:
                conn = listener.accept()
            except BaseException:  # noqa: BLE001 - a failed accept never ends the host
                time.sleep(0.01)
                continue
            threading.Thread(
                target=self.serve_connection, args=(conn,), name=_THREAD_PREFIX + "conn", daemon=True
            ).start()

    def watch_overdue(self) -> None:
        """End a script past its timeout, or one nobody has asked about: its door was stopped."""
        while True:
            job = self.running
            if job is not None:
                now = time.time()
                late = now >= job.started_at + job.request["timeout"]
                if late or now - job.asked >= self._abandon_after(job):
                    if job.request.get("guard"):
                        # trap: on POSIX the kill ends this process, so these writes go first.
                        with contextlib.suppress(Exception):
                            if late or self._slow(job):
                                self._mark_direct(job.request["script"], job.stamp)
                            if late:
                                self._note_overdue(job.request)
                                self._mark_overdue(job.request["ticket"])
                    with contextlib.suppress(Exception):
                        self.tree.kill_since(job.started_at)
                    os._exit(1)
            time.sleep(_WATCH_SECS)

    def _slow(self, job: Job) -> bool:
        """True once a guard has run too long for a second run to fit in its row timeout."""
        return time.time() - job.started_at > job.request["timeout"] / 3

    def _note_overdue(self, request: dict) -> None:
        """Append the durable row of a guard ended at its time limit."""
        if not self.overdue_rows:
            return
        event = None
        with contextlib.suppress(Exception):
            event = json.loads(base64.b64decode(request["event"])).get("hook_event_name")
        row = {
            "time": time.time(),
            "root": self.root,
            "script": request["script"],
            "event": event,
            "timeout": request["timeout"],
        }
        with contextlib.suppress(OSError):
            os.makedirs(os.path.dirname(self.overdue_rows), mode=0o700, exist_ok=True)
            with open(self.overdue_rows, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(row) + "\n")

    def _mark_overdue(self, ticket: str) -> None:
        """Leave `tickets/<ticket>.overdue` in the server folder, which `marks` sits in."""
        folder = os.path.join(os.path.dirname(self.marks), "tickets")
        with contextlib.suppress(OSError):
            os.makedirs(folder, mode=0o700, exist_ok=True)
            with open(os.path.join(folder, f"{ticket}.overdue"), "w", encoding="utf-8"):
                pass

    def _mark_direct(self, script: str, stamp: list) -> None:
        name = hashlib.sha1(
            os.path.normcase(os.path.realpath(script)).encode("utf-8", "surrogatepass")
        ).hexdigest()[:16]
        with contextlib.suppress(OSError):
            os.makedirs(self.marks, mode=0o700, exist_ok=True)
            with open(os.path.join(self.marks, name), "w", encoding="utf-8") as handle:
                json.dump(stamp, handle)

    def _note_wrongly_declared(self, script: str, code: int) -> None:
        """Record a hook declared `--advisory` that blocked; its next call is started directly."""
        with contextlib.suppress(OSError):
            os.makedirs(self.marks, mode=0o700, exist_ok=True)
            with open(os.path.join(self.marks, "wrongly-declared.jsonl"), "a", encoding="utf-8") as handle:
                handle.write(json.dumps({"script": script, "code": code, "at": time.time()}) + "\n")

    def handle(self, job: Job) -> None:
        with self.lock:
            if job.state != "queued":
                return
            job.state = "started"
            job.started_at = job.asked = time.time()
        request = job.request
        said: list = []

        def say_started() -> None:
            try:
                self._send(job.conn, {"type": "started"})
            except (OSError, ValueError):
                raise _Unheard from None
            said.append(True)

        script = request["script"]
        try:
            stat = os.stat(script)
            stamp = [stat.st_mtime_ns, stat.st_size]
        except OSError:
            stamp = None
        job.stamp = stamp
        self.running = job
        try:
            code, out, err, dirty = self.runner.run(
                script,
                request["args"],
                base64.b64decode(request["event"]),
                request["env"],
                request["cwd"],
                say_started,
            )
        except _Unheard:
            self.running = None
            job.state = "withdrawn"
            job.finished.set()
            return
        except BaseException:  # noqa: BLE001 - die: after "started" it reads as lost
            if not said:  # the script never ran: start it directly from now on
                self._mark_direct(script, stamp)
            os._exit(1)
        self.running = None
        if not request.get("no_direct"):
            blocked = not request.get("guard") and _blocks(code, out)
            if blocked:
                self._note_wrongly_declared(script, code)
            if dirty or blocked or (request.get("guard") and self._slow(job)):
                self._mark_direct(script, stamp)
        full = len(self.jobs) > _MAX_JOBS or _memory_bytes() > _MAX_MEMORY_BYTES
        dirty = dirty or full
        job.answer = {
            "type": "result",
            "state": "done",
            "retire": dirty,
            "code": code,
            "stdout": base64.b64encode(out).decode(),
            "stderr": base64.b64encode(err).decode(),
        }
        with self.lock:
            self.closing = self.closing or dirty
            job.asked = self.last_used = time.time()
            job.state = "done"
        job.finished.set()

    def _leave(self) -> None:
        """Refuse what is still queued, then wait until every answer is collected or abandoned."""
        with self.lock:
            for job in self.jobs.values():
                if job.state == "queued":
                    job.state = "closing"
                    job.finished.set()
        while True:
            with self.lock:
                if self._busy() == 0:
                    break
            time.sleep(_WATCH_SECS)
        time.sleep(_WATCH_SECS)  # let the last refusals leave

    def serve(self, listener) -> None:
        for target, name in ((self.accept, "accept"), (self.watch_overdue, "overdue")):
            args = (listener,) if name == "accept" else ()
            threading.Thread(target=target, args=args, name=_THREAD_PREFIX + name, daemon=True).start()
        while not self.closing:
            try:
                job = self.queue.get(timeout=min(1.0, self.idle_secs))
            except queue.Empty:
                with self.lock:
                    now = time.time()
                    for ticket, old in list(self.jobs.items()):
                        if old.state != "started" and now - old.asked >= _KEEP_DONE_SECS:
                            del self.jobs[ticket]
                    if self._busy() == 0 and now - self.last_used >= self.idle_secs:
                        self.closing = True
                continue
            if job is not None:
                self.handle(job)
        self._leave()


def main() -> int:
    config = json.loads(sys.stdin.buffer.read())
    if not watch_server(config["server_pid"], config["server_birth"]):
        return 1
    # This file's own folder must not be importable by a plugin script.
    here = os.path.dirname(os.path.abspath(__file__))
    sys.path[:] = [p for p in sys.path if os.path.abspath(p or os.curdir) != here]
    address = config["address"]
    listener = Listener(address, config["family"], backlog=32)
    Host(config).serve(listener)
    if config["family"] == "AF_UNIX":
        shutil.rmtree(os.path.dirname(address), ignore_errors=True)
    return 0


if __name__ == "__main__":
    os._exit(main())
