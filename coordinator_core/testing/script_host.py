"""Run a Python program inside this interpreter as if it had been started: its own arguments, folder, environment,
standard streams, `__main__` and first-party modules, all put back afterwards.

Standard-library and installed modules stay loaded and are shared with the caller; every other module is loaded
afresh, because its import may read the environment. What cannot be undone here (forking, a signal to this process or
to one that started it, its priority, limits or timers, a daemon thread left running) raises `NotInProcess`.
"""

from __future__ import annotations

import atexit
import codecs
import concurrent.futures.thread as _pool
import ctypes
import functools
import gc
import io
import linecache
import locale
import logging
import os
import queue
import runpy
import signal
import site
import socket
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
import types
import warnings
import weakref
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, NamedTuple

try:
    import resource
except ImportError:  # external-constraint: Windows has none
    resource = None  # type: ignore[assignment]

__all__ = ["NotInProcess", "Program", "parse", "run"]

_real_addaudithook = sys.addaudithook


class NotInProcess(BaseException):
    """The program needs a process of its own; BaseException, so its own `except Exception` does not hide it."""


class _HardExit(BaseException):
    """`os._exit` of the program."""

    def __init__(self, code: int) -> None:
        self.code = code


class Program(NamedTuple):
    kind: str  # "script", "module" or "code"
    target: str
    args: list[str]
    flags: frozenset[str]


# Interpreter options whose effect is modelled below; any other one needs an interpreter of its own.
_FLAGS = frozenset("BuIEsP")
# An environment that changes the interpreter in a way this one cannot follow.
_OWN_INTERPRETER = frozenset(
    {"PYTHONHOME", "PYTHONINSPECT", "PYTHONPROFILEIMPORTTIME", "PYTHONTRACEMALLOC", "PYTHONFAULTHANDLER",
     "PYTHONDEVMODE", "PYTHONOPTIMIZE", "PYTHONMALLOC", "PYTHONWARNINGS", "PYTHONPLATLIBDIR", "PYTHONDEBUG",
     "PYTHONVERBOSE", "PYTHONMALLOCSTATS", "PYTHONASYNCIODEBUG", "PYTHONEXECUTABLE"}
)
_ABSENT = object()

# trap: the first `weakref.finalize` registers the exit of ALL finalizers with atexit; it must not happen inside a run.
weakref.finalize(Program, int)


def parse(argv: list[str]) -> Program | None:
    """The program `[interpreter, *argv]` names, or None when it needs an interpreter of its own."""
    flags: set[str] = set()
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg in ("-c", "-m"):
            if index + 1 >= len(argv):
                return None
            return Program("code" if arg == "-c" else "module", argv[index + 1], argv[index + 2 :], frozenset(flags))
        if arg == "-X" and index + 1 < len(argv) and argv[index + 1] in ("utf8", "utf8=1"):
            flags.add("utf8")
            index += 2
            continue
        if not arg.startswith("-"):
            return Program("script", arg, argv[index + 1 :], frozenset(flags))
        if arg == "-" or not set(arg[1:]) <= _FLAGS:
            return None
        flags |= set(arg[1:])
        index += 1
    return None


# --- what a fresh interpreter would have -----------------------------------


def _own_dirs() -> set[str]:
    found = {sysconfig.get_path(name) for name in ("stdlib", "platstdlib", "purelib", "platlib")}
    return {os.path.realpath(p) for p in (*found, *site.getsitepackages(), site.getusersitepackages()) if p}


_OWN = _own_dirs()
_INSTALLED = tuple(sorted(_OWN | {os.path.realpath(p) for p in sys.path if p.endswith("-packages")}, key=len, reverse=True))
_INSTALLED_PREFIXES = tuple(p + os.sep for p in _INSTALLED)


def _base_path() -> list[str]:
    """`sys.path` of a fresh interpreter behind the program's own entry, `.pth` lines included."""
    path: list[str] = []
    zipped = f"python{sys.version_info[0]}{sys.version_info[1]}.zip"
    for entry in sys.path:
        real = os.path.realpath(entry) if entry else ""
        if entry and entry not in path and (
            real in _OWN or real.startswith(_INSTALLED_PREFIXES) or os.path.basename(entry) == zipped
        ):
            path.append(entry)
    for folder in list(path):
        if "-packages" not in folder:
            continue
        for pth in sorted(Path(folder).glob("*.pth")):
            try:
                lines = pth.read_text(encoding="utf-8-sig").splitlines()
            except (OSError, ValueError):
                continue
            for line in lines:
                line = line.strip()
                if not line or line.startswith(("#", "import ", "import\t")):
                    continue
                entry = os.path.abspath(os.path.join(folder, line))
                if entry not in path and os.path.exists(entry):
                    path.append(entry)
    return path


_BASE_PATH = _base_path()


@functools.lru_cache(maxsize=None)
def _is_installed_file(path: str) -> bool:
    try:
        real = os.path.realpath(path)
    except (ValueError, OSError):
        return False
    return real in _INSTALLED or real.startswith(_INSTALLED_PREFIXES)


def _is_installed(module: types.ModuleType) -> bool:
    spec = getattr(module, "__spec__", None)
    origin = getattr(module, "__file__", None) or getattr(spec, "origin", None)
    if origin in (None, "built-in", "frozen"):
        locations = list(getattr(module, "__path__", None) or ())
        if not locations:
            return spec is not None and origin is not None
        origin = str(locations[0])
    return isinstance(origin, str) and _is_installed_file(origin)


_installed_names: dict[str, tuple[int, bool]] = {}
# trap: product code asks `"pytest" in sys.modules` to learn whether it runs inside a test process.
_TEST_RUNNER = frozenset({"pytest", "_pytest", "xdist", "execnet", "pluggy", "pytest_timeout"})


def _own_modules() -> list[str]:
    """Names in `sys.modules` that a fresh interpreter would load again."""
    found = []
    for name, module in list(sys.modules.items()):
        if name in ("sys", "builtins"):
            continue
        known = _installed_names.get(name)
        if known is None or known[0] != id(module):
            shared = isinstance(module, types.ModuleType) and _is_installed(module)
            known = (id(module), shared and name.partition(".")[0] not in _TEST_RUNNER)
            _installed_names[name] = known
        if not known[1]:
            found.append(name)
    return found


# --- state that is put back ------------------------------------------------

_SHARED: tuple = (os, os.path, subprocess, signal, socket, time, tempfile, threading, io, logging, locale, warnings, atexit, gc)
if resource is not None:
    _SHARED += (resource,)
_SIGNALS = tuple(
    getattr(signal, name) for name in ("SIGINT", "SIGTERM", "SIGHUP", "SIGPIPE", "SIGCHLD", "SIGUSR1", "SIGUSR2", "SIGBREAK")
    if hasattr(signal, name)
)


class _Saved:
    """Everything a program may change in this interpreter; `restore` puts it back."""

    def __init__(self) -> None:
        import builtins

        self.shared = [(m, dict(vars(m))) for m in (*_SHARED, builtins)]
        own = set(_own_modules())
        # invariant: only what can be called: another value may be a cache, or a submodule that was imported.
        self.functions = [
            (vars(m), {n: v for n, v in vars(m).items() if callable(v)})
            for name, m in list(sys.modules.items())
            if name not in own and isinstance(m, types.ModuleType) and m not in _SHARED and m not in (sys, builtins)
        ]
        self.sys = dict(vars(sys))
        self.sys_lists: dict[str, list] = {n: list(getattr(sys, n)) for n in ("path", "meta_path", "path_hooks", "argv")}
        self.importers = dict(sys.path_importer_cache)
        self.modules = dict(sys.modules)
        self.environ = dict(os.environ)
        self.cwd = os.getcwd()
        self.umask = os.umask(0)
        os.umask(self.umask)
        self.signals = [(s, signal.getsignal(s)) for s in _SIGNALS]
        self.recursion = sys.getrecursionlimit()
        self.switch = sys.getswitchinterval()
        self.gc = gc.isenabled(), gc.get_threshold()
        self.locale = locale.setlocale(locale.LC_ALL)
        self.sock_timeout = socket.getdefaulttimeout()
        root = logging.getLogger()
        self.logging = root.level, list(root.handlers), root.manager.disable, root.manager.loggerDict
        self.warnings = list(warnings.filters)
        self.threads = set(threading.enumerate())
        self.finalizers = set(weakref.finalize._registry)  # type: ignore[attr-defined]
        self.priority = os.getpriority(os.PRIO_PROCESS, 0) if hasattr(os, "getpriority") else None

    def restore(self) -> None:
        for module, before in self.shared:
            now = vars(module)
            for name in [n for n in now if n not in before]:
                del now[name]
            for name, value in before.items():
                if now.get(name, _ABSENT) is not value:
                    now[name] = value
        for now, functions in self.functions:
            for name, value in functions.items():
                if now.get(name, _ABSENT) is not value:
                    now[name] = value
        for name in [n for n in vars(sys) if n not in self.sys]:
            delattr(sys, name)
        for name, value in self.sys.items():
            if getattr(sys, name, _ABSENT) is not value:
                setattr(sys, name, value)
        for name, items in self.sys_lists.items():
            getattr(sys, name)[:] = items
        for name in [n for n in sys.modules if n not in self.modules]:
            module = sys.modules[name]
            if not (isinstance(module, types.ModuleType) and _is_installed(module)):
                del sys.modules[name]
        sys.modules.update(self.modules)
        sys.path_importer_cache.clear()
        sys.path_importer_cache.update(self.importers)
        _set_environ(self.environ)
        os.chdir(self.cwd)
        os.umask(self.umask)
        for number, handler in self.signals:
            if handler is not None and signal.getsignal(number) is not handler:
                signal.signal(number, handler)
        sys.setrecursionlimit(self.recursion)
        sys.setswitchinterval(self.switch)
        (gc.enable if self.gc[0] else gc.disable)()
        gc.set_threshold(*self.gc[1])
        if locale.setlocale(locale.LC_ALL) != self.locale:
            locale.setlocale(locale.LC_ALL, self.locale)
        socket.setdefaulttimeout(self.sock_timeout)
        root = logging.getLogger()
        level, handlers, disabled, root.manager.loggerDict = self.logging
        root.setLevel(level)
        root.handlers[:] = handlers
        logging.disable(disabled)
        if warnings.filters != self.warnings:
            warnings.filters[:] = self.warnings
            warnings._filters_mutated()  # type: ignore[attr-defined]


def _set_environ(env: Mapping[str, str]) -> None:
    zone = os.environ.get("TZ")
    for name in [n for n in os.environ if n not in env]:
        del os.environ[name]
    for name, value in env.items():
        if os.environ.get(name) != value:
            os.environ[name] = value
    if os.environ.get("TZ") != zone and hasattr(time, "tzset"):
        time.tzset()


def _refuse(what: str) -> Callable[..., Any]:
    def refused(*args: Any, **kwargs: Any) -> Any:
        raise NotInProcess(what)

    return refused


# --- the run ---------------------------------------------------------------


def _streams(env: Mapping[str, str], flags: frozenset[str]) -> None:
    """`sys.stdin`, `stdout` and `stderr` over descriptors 0 to 2, encoded as a started interpreter would."""
    isolated = bool(flags & {"I", "E"})
    place = next((env[n] for n in ("LC_ALL", "LC_CTYPE", "LANG") if env.get(n)), "C")
    encoding = locale.getencoding() if hasattr(locale, "getencoding") else locale.getpreferredencoding(False)
    errors = "surrogateescape" if place in ("C.UTF-8", "C.utf8") else "strict"
    if (os.name != "nt" and place in ("C", "POSIX")) or "utf8" in flags or (not isolated and env.get("PYTHONUTF8") == "1"):
        encoding, errors = "utf-8", "surrogateescape"
    chosen = "" if isolated else env.get("PYTHONIOENCODING", "")
    if chosen:
        name, _, handler = chosen.partition(":")
        encoding, errors = name or encoding, handler or "strict"
    encoding = codecs.lookup(encoding).name
    newline = None if os.name == "nt" else "\n"
    direct = "u" in flags or (not isolated and bool(env.get("PYTHONUNBUFFERED")))

    def stream(fd: int, mode: str, handler: str) -> io.TextIOWrapper:
        unbuffered = direct and mode == "w"
        raw: Any = io.open(fd, mode + "b", buffering=0 if unbuffered else -1, closefd=False)
        return io.TextIOWrapper(
            raw, encoding=encoding, errors=handler, newline=newline,
            line_buffering=fd == 2 and not unbuffered, write_through=unbuffered,
        )

    sys.stdin = sys.__stdin__ = stream(0, "r", errors)  # type: ignore[misc]
    sys.stdout = sys.__stdout__ = stream(1, "w", errors)  # type: ignore[misc]
    sys.stderr = sys.__stderr__ = stream(2, "w", "backslashreplace")  # type: ignore[misc]


_compiled: dict[str, tuple[tuple[int, int], types.CodeType]] = {}


def _code_of(path: str) -> types.CodeType:
    info = os.stat(path)
    stamp = (info.st_mtime_ns, info.st_size)
    full = os.path.abspath(path)
    known = _compiled.get(full)
    if known is None or known[0] != stamp:
        with io.open_code(path) as handle:
            known = (stamp, compile(handle.read(), path, "exec", dont_inherit=True))
        _compiled[full] = known
    return known[1]


def _execute(program: Program, env: Mapping[str, str]) -> None:
    isolated = bool(program.flags & {"I", "E"})
    path: list[str] = []
    if not program.flags & {"I", "P"} and not (env.get("PYTHONSAFEPATH") and not isolated):
        if program.kind == "script":
            path.append(os.path.dirname(os.path.realpath(program.target)))
        else:
            path.append("" if program.kind == "code" else os.getcwd())
    if not isolated and env.get("PYTHONPATH"):
        path += [os.path.abspath(p) for p in env["PYTHONPATH"].split(os.pathsep) if p]
    base = _BASE_PATH
    if program.flags & {"I", "s"} or (env.get("PYTHONNOUSERSITE") and not isolated):
        user = os.path.realpath(site.getusersitepackages())
        base = [p for p in base if os.path.realpath(p) != user]
    sys.path[:] = [*path, *(p for p in base if p not in path)]
    main = types.ModuleType("__main__")
    main.__dict__["__builtins__"] = sys.modules["builtins"]
    if sys.version_info < (3, 14):
        main.__dict__["__annotations__"] = {}
    sys.modules["__main__"] = main
    if program.kind == "module":
        sys.argv[:] = [program.target, *program.args]
        runpy._run_module_as_main(program.target)  # type: ignore[attr-defined]
        return
    if program.kind == "code":
        sys.argv[:] = ["-c", *program.args]
        code = compile(program.target, "<string>", "exec", dont_inherit=True)
        if hasattr(linecache, "_register_code"):  # 3.13 shows the source line of `-c` in a traceback
            linecache._register_code(code, program.target, "<string>")
        exec(code, main.__dict__)
        return
    sys.argv[:] = [program.target, *program.args]
    main.__file__ = os.path.abspath(program.target)
    main.__dict__["__cached__"] = None
    exec(_code_of(program.target), main.__dict__)


def _exit_code(outcome: BaseException | None) -> int:
    """The exit status of a program that ended with `outcome`; reports it on stderr as the interpreter does."""
    if outcome is None:
        return 0
    if isinstance(outcome, _HardExit):
        return outcome.code & 0xFF if os.name != "nt" else outcome.code
    if isinstance(outcome, SystemExit):
        code = outcome.code
        if code is None:
            return 0
        if isinstance(code, int):
            return code & 0xFF if os.name != "nt" else code & 0xFFFFFFFF
        print(code, file=sys.stderr)
        return 1
    trace = outcome.__traceback__
    while trace is not None and trace.tb_frame.f_code.co_filename == __file__:
        trace = trace.tb_next
    sys.excepthook(type(outcome), outcome.with_traceback(trace), trace)
    return 1


def _leave(saved: _Saved, exits: list[tuple[Any, tuple, dict]]) -> None:
    """What an interpreter does on its way out: wait for threads, run exit functions, flush."""
    ours = [t for t in threading.enumerate() if t not in saved.threads and not t.daemon and t is not threading.current_thread()]
    queues = [_pool._threads_queues[t] for t in ours if t in _pool._threads_queues]
    if queues:
        # trap: an idle pool thread ends only while the module says that the interpreter is going down.
        _pool._shutdown = True
        for waiting in queues:
            waiting.put(None)
    for thread in ours:
        thread.join()
    if queues:
        _pool._shutdown = False
    for func, args, kwargs in reversed(exits):
        try:
            func(*args, **kwargs)
        except SystemExit:
            pass
        except Exception:  # noqa: BLE001 -- the interpreter reports it and goes on
            sys.excepthook(*sys.exc_info())
    for finalizer in [f for f in list(weakref.finalize._registry) if f not in saved.finalizers]:  # type: ignore[attr-defined]
        if finalizer.atexit:
            finalizer()


def _finder_home(finder: Any) -> str:
    return getattr(finder, "__module__", None) or type(finder).__module__


def _sparing_us(kill: Callable[[int, int], None], own: int) -> Callable[[int, int], None]:
    """`os.kill` or `os.killpg` for a program that shares its process with a test session."""

    def guarded(pid: int, number: int) -> None:
        if number and (pid <= 1 or pid == own or _is_above_us(pid)):
            raise NotInProcess(f"signal {number} to process {pid}, which is this test session or started it")
        kill(pid, number)

    return guarded


def _is_above_us(pid: int) -> bool:
    if os.name != "nt" and pid == os.getpgrp():
        return True
    try:
        import psutil

        return any(parent.pid == pid for parent in psutil.Process().parents())
    except Exception:  # noqa: BLE001 -- unknown is treated as ours
        return True


def _replace_process(path: Any, argv: Any, env: Any = None) -> None:
    """`os.execv(e)`: the other program takes over the descriptors, and its end is the end of this one."""
    words = [os.fsdecode(a) for a in argv]
    place = os.fsdecode(path)
    if os.name == "nt" or os.path.basename(words[0]) != os.path.basename(place):
        raise NotInProcess("os.exec under another name")
    code = subprocess.run([place, *words[1:]], env=env).returncode
    if code < 0:
        raise NotInProcess(f"the program it became ended by signal {-code}")
    raise _HardExit(code)


def _print_warning(message: Any) -> None:
    file = sys.stderr if message.file is None else message.file
    try:
        file.write(warnings._formatwarnmsg(message))  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        pass


_audit_hooks: list[Callable[[str, tuple], Any]] = []
_audits = False


def _add_audit_hook(hook: Callable[[str, tuple], Any]) -> None:
    """`sys.addaudithook` for a program that ends here: one permanent hook serves those of the running program."""
    global _audits
    if not _audits:
        _audits = True
        _real_addaudithook(lambda event, args: [hook(event, args) for hook in _audit_hooks] if _audit_hooks else None)
    _audit_hooks.append(hook)


def _end_daemon(thread: threading.Thread) -> None:
    """End a daemon thread that waits on a queue, event or condition, as the exit of a process would."""
    thread._started.wait(1)  # type: ignore[attr-defined]
    if thread.ident is None:
        return
    seen = None
    for look in range(80):
        at = _place(thread)
        if at != seen and look < 20:
            # trap: a thread at work may outlive the exception, and tell of it in the program's output.
            seen = at
            thread.join(0.001)
        else:
            ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(thread.ident), ctypes.py_object(SystemExit))
            _wake(thread)
            thread.join(0.05)
        if not thread.is_alive():
            return


def _place(thread: threading.Thread) -> "tuple[int, int] | None":
    """Where a thread is in its code: the same twice for one that waits."""
    frame = sys._current_frames().get(thread.ident)
    return (id(frame), frame.f_lasti) if frame is not None else None


def _wake(thread: threading.Thread) -> None:
    """Have a waiting thread go on, so that it meets the exception that was set for it."""
    frame = sys._current_frames().get(thread.ident)
    if frame is None:
        return
    target = getattr(thread, "_target", None)
    reached = [getattr(target, "__self__", None), *frame.f_locals.values(), *(frame.f_globals.get(name) for name in frame.f_code.co_names)]
    waits = []
    while frame is not None:
        owner = frame.f_locals.get("self")
        if isinstance(owner, threading.Condition):
            waits.append(owner)
        frame = frame.f_back
    for waited in reached:
        if isinstance(waited, queue.SimpleQueue):
            waited.put(None)  # The thread meets the exception before it can use the value.
    for condition in waits:
        if condition.acquire(timeout=0.2):
            try:
                condition.notify_all()
            finally:
                condition.release()


def run(
    program: Program, *, cwd: str | None, env: Mapping[str, str], stdin: int | None, stdout: int | None, stderr: int | None
) -> int:
    """Run `program`; `stdin`, `stdout` and `stderr` are descriptors (None: this process's own). Returns its exit code."""
    if threading.current_thread() is not threading.main_thread():
        raise NotInProcess("it was started from a thread")
    saved = _Saved()
    kept = [os.dup(fd) for fd in (0, 1, 2)]
    exits: list[tuple[Any, tuple, dict]] = []
    outcome: BaseException | None = None
    left = None
    hooked = len(_audit_hooks)
    for text in (sys.stdout, sys.stderr):
        try:
            text.flush()
        except (AttributeError, ValueError, OSError):
            pass

    def register(func: Any, /, *args: Any, **kwargs: Any) -> Any:
        exits.append((func, args, kwargs))
        return func

    def hard_exit(code: int) -> None:
        if threading.current_thread() is not threading.main_thread():
            raise NotInProcess("os._exit from a thread")
        raise _HardExit(code)

    try:
        for fd, target in ((0, stdin), (1, stdout), (2, stderr)):
            if target is not None:
                os.dup2(target, fd)
        dropped = {name for name in _own_modules() if sys.modules.pop(name, None) is not None}
        for folder in [p for p in sys.path_importer_cache if not _is_installed_file(p)]:
            del sys.path_importer_cache[folder]
        sys.meta_path[:] = [f for f in sys.meta_path if _finder_home(f) not in dropped]
        _set_environ(env)
        if cwd is not None:
            os.chdir(cwd)
        tempfile.tempdir = None
        # trap: inside pytest's own `catch_warnings` a warning is recorded, not printed.
        warnings.showwarning = warnings._showwarning_orig  # type: ignore[attr-defined]
        warnings._showwarnmsg_impl = _print_warning  # type: ignore[attr-defined]
        warnings.resetwarnings()
        warnings.filters[:] = _DEFAULT_WARNINGS
        warnings._filters_mutated()  # type: ignore[attr-defined]
        for number in _SIGNALS:
            handler = signal.default_int_handler if number == signal.SIGINT else signal.SIG_DFL
            if signal.getsignal(number) not in (handler, signal.SIG_IGN, None):
                signal.signal(number, handler)
        root = logging.getLogger()
        root.handlers[:] = []
        root.setLevel(logging.WARNING)
        root.manager.loggerDict = {}
        sys.dont_write_bytecode = "B" in program.flags or bool(
            env.get("PYTHONDONTWRITEBYTECODE") and not program.flags & {"I", "E"}
        )
        sys.pycache_prefix = None if program.flags & {"I", "E"} else env.get("PYTHONPYCACHEPREFIX") or None
        sys.orig_argv = [sys.executable, program.target, *program.args]
        sys.excepthook, sys.unraisablehook = sys.__excepthook__, sys.__unraisablehook__
        threading.excepthook = threading.__excepthook__
        atexit.register = register  # type: ignore[assignment]
        atexit.unregister = lambda func: exits.__setitem__(slice(None), [e for e in exits if e[0] != func])  # type: ignore[assignment]
        os._exit = hard_exit  # type: ignore[assignment]
        own, kill, kill_group = os.getpid(), os.kill, getattr(os, "killpg", None)
        os.getppid = lambda: own  # type: ignore[assignment]
        os.kill = _sparing_us(kill, own)  # type: ignore[assignment]
        if kill_group is not None:
            os.killpg = _sparing_us(kill_group, own)  # type: ignore[assignment]
        os.execv = _replace_process  # type: ignore[assignment]
        os.execve = _replace_process  # type: ignore[assignment]
        sys.addaudithook = _add_audit_hook
        for owner, name in _IRREVERSIBLE:
            if hasattr(owner, name):
                setattr(owner, name, _refuse(f"{owner.__name__}.{name}"))
        _streams(env, program.flags)
        try:
            _execute(program, env)
        except NotInProcess:
            raise
        except BaseException as error:  # noqa: BLE001 -- the end of a program is whatever ended it
            outcome = error
        code = _exit_code(outcome)
        if not isinstance(outcome, _HardExit):
            _leave(saved, exits)
            for text in (sys.stdout, sys.stderr):
                try:
                    text.flush()
                except (AttributeError, ValueError):
                    pass
                except OSError:
                    code = 120
        left = [t for t in threading.enumerate() if t not in saved.threads and t is not threading.current_thread()]
        for thread in left:
            _end_daemon(thread)
        left = [t for t in left if t.is_alive()]
    finally:
        outcome = None
        del _audit_hooks[hooked:]
        streams = [sys.stdin, sys.stdout, sys.stderr]
        saved.restore()
        for text in streams:
            try:
                text.detach()
            except (AttributeError, ValueError, OSError):
                pass
        for fd, copy in enumerate(kept):
            os.dup2(copy, fd)
            os.close(copy)
    if left:
        raise NotInProcess(f"it left the thread {left[0].name} running")
    return code


_DEFAULT_WARNINGS = [
    ("default", None, DeprecationWarning, "__main__", 0),
    ("ignore", None, DeprecationWarning, None, 0),
    ("ignore", None, PendingDeprecationWarning, None, 0),
    ("ignore", None, ImportWarning, None, 0),
    ("ignore", None, ResourceWarning, None, 0),
]
_IRREVERSIBLE = (
    (os, "nice"), (os, "setpriority"), (os, "setsid"), (os, "setpgid"), (os, "setpgrp"), (os, "setuid"), (os, "setgid"),
    (os, "abort"), (os, "sched_setaffinity"), (os, "chroot"), (os, "closerange"),
    (signal, "setitimer"), (signal, "alarm"), (signal, "raise_signal"),
    (sys, "settrace"), (sys, "setprofile"), (resource, "setrlimit"),
)
