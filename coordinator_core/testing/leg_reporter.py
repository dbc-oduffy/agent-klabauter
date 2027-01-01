"""pytest plugin for the reverify test leg: one JSON line per event, appended as it happens.

`--junitxml` is written only at pytest's exit, so a leg killed at its deadline loses every result.
This reporter flushes each event as it occurs, so the parent credits every test that finished.
Inert unless `TEST_LEG_RESULTS` names a file.

Lines: `{"k":"collected","ids":[...]}`, `{"k":"start","id","t"}`, `{"k":"done","id","outcome","dur","msg"}`
(`dur` sums setup, call and teardown; `outcome` is passed, failed or skipped),
`{"k":"missing","ids":[...]}` naming the requested node ids, as handed, that match no collected test,
`{"k":"deselected","ids":[...]}` naming tests collected but dropped before the run,
`{"k":"unchecked","ids":[...]}` naming the requested ids nobody compared because parallel workers collect elsewhere, and
`{"k":"touched","file","phase":"session"|"collect"|"run","paths":[...],"child":bool}`: what was opened or
listed under the repo or engine root (`paths` repo-relative, engine-only ones absolute), and whether a child
process started inside either. `file` is null outside a module's collection or a test.

The audit hook behind `touched` installs only when this file is loaded as `leg_reporter` (by path, as the
leg's runner does): a second import inside the tested process would report every read as session-level.
"""
from __future__ import annotations

import functools
import json
import os
import shutil
import sys
import tempfile
import threading
import time

RESULTS_ENV = "TEST_LEG_RESULTS"
ENGINE_ROOT_ENV = "COORDINATOR_ENGINE_ROOT"
#: (conftest path from its root, function): autouse guards that read live state only to compare it before and
#: after a test, handing nothing to the code under test. Their own reads are not reported.
GUARD_OBSERVERS = frozenset({
    ("coordinator_core/conftest.py", "_live_hub_session_dirs"),
    ("coordinator_core/conftest.py", "_dir_is_ours"),
    ("coordinator_core/conftest.py", "_preexisting_hub_litter_mtimes"),
    ("coordinator_core/conftest.py", "_no_live_inbox_writes_from_suite"),
})
#: The same, for an import-time resolver whose whole call tree (a registry lookup, child included) feeds its guard.
GUARD_OBSERVER_TREES = frozenset({
    ("coordinator_core/conftest.py", "_resolve_live_doe_lessons_outbox"),
})

_out = None
_state: dict[str, dict] = {}
_seen: list[str] = []
_uncollected: list[str] = []
_refused: list[str] = []
_session = None
_lock = threading.RLock()


def engine_root() -> str:
    """The engine whose modules a leg imports: the one the environment names, else the one this file is in."""
    named = os.environ.get(ENGINE_ROOT_ENV)
    return os.path.realpath(named or os.path.join(os.path.dirname(__file__), "..", ".."))


@functools.lru_cache(maxsize=None)
def _real(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def _at(base, node: str) -> tuple[str, str]:
    """`(real path, name after the first "::")` of `node`, its path read from `base`."""
    path, _, name = str(node).replace("\\", "/").partition("::")
    return _real(os.path.join(str(base), path)), name


def _missing(session) -> list[str]:
    """The requested ids pytest collected nothing for. pytest folds `T::gone T` into `T` without a word, so its
    exit code never says so. A file whose collection failed or was skipped answers for none of its ids."""
    config = session.config
    if config.pluginmanager.hasplugin("dsession"):
        return []
    here = config.invocation_params.dir
    asked = {a: _at(here, a) for a in map(str, config.args) if "::" in a}
    if _refused:
        gone = {_at(here, a) for a in _refused}
        return [a for a, key in asked.items() if key in gone]
    held: dict[str, list[str]] = {}
    for node in _seen if asked else ():
        path, name = _at(config.rootpath, node)
        held.setdefault(path, []).append(name)
    unread = {_at(config.rootpath, n)[0] for n in _uncollected}

    def found(path: str, name: str) -> bool:
        # Trap: an id cut inside its parameters by a shell space still names its function's cases.
        cut = "[" in name and not name.endswith("]")
        return any(n == name or n.startswith((name + "[", name + "::")) or (cut and n.startswith(name))
                   for n in held.get(path, ()))

    return [a for a, (path, name) in asked.items()
            if not found(path, name) and not any(path == u or path.startswith(u + os.sep) for u in unread)]


def pytest_sessionstart(session) -> None:
    global _session
    _session = session
    # Trap: with xdist this process collects nothing itself, so `pytest_collection_finish` never runs here.
    asked = [a for a in map(str, session.config.args) if "::" in a]
    if asked and session.config.pluginmanager.hasplugin("dsession"):
        _emit({"k": "unchecked", "ids": asked})


def pytest_itemcollected(item) -> None:
    _seen.append(item.nodeid)


def pytest_collection_finish(session) -> None:
    missing = _missing(session)
    if missing:
        _emit({"k": "missing", "ids": missing})
    # Trap: a conftest hook that drops items runs before `modifyitems` here, so only this sees the drop.
    kept = {i.nodeid for i in session.items}
    gone = [i for i in _seen if i not in kept]
    if gone:
        _emit({"k": "deselected", "ids": gone})


def pytest_collectreport(report) -> None:
    if _watch is not None:
        _watch.file = None
    if not report.passed:
        _uncollected.append(report.nodeid)
    # Trap: pytest raises its "not found" usage error right after this report and forgets the list.
    _refused.extend(str(arg) for arg, _ in getattr(_session, "_notfound", None) or () if not report.nodeid)


def _open_results() -> None:
    global _out
    path = os.environ.get(RESULTS_ENV)
    if _out is None and path:
        _out = open(path, "a", encoding="utf-8")


def _emit(rec: dict) -> None:
    with _lock:
        if _out is not None:
            _out.write(json.dumps(rec) + "\n")
            _out.flush()


def _editable_placeholder(path: str) -> bool:
    """An editable install's `sys.path` marker: never a file, yet metadata scans list and open it."""
    name = os.path.basename(path)
    return name.startswith("__editable__.") and name.endswith(".__path_hook__") and not os.path.lexists(path)


class _Watch:
    """What the running process has read, attributed to the module or test in hand; each fact is emitted once."""

    _EVENTS = frozenset({"open", "os.listdir", "os.scandir", "import", "subprocess.Popen", "os.system", "os.exec",
                         "os.posix_spawn", "os.spawn", "_winapi.CreateProcess", "os.fork", "os.forkpty",
                         "sqlite3.connect"})

    def __init__(self) -> None:
        self.phase, self.file, self.last, self.done = "session", None, False, False
        self.seen: set = set()
        self.busy = threading.local()
        root = os.getcwd()
        probe = root
        while os.path.dirname(probe) != probe:
            if os.path.exists(os.path.join(probe, ".git")):
                root = probe
                break
            probe = os.path.dirname(probe)
        self.repo = os.path.realpath(root)
        self.engine = engine_root()
        self.skip: list[str] = []
        user = os.environ.get("USER") or os.environ.get("USERNAME") or "unknown"
        self.add_skip(os.path.join(tempfile.gettempdir(), f"pytest-of-{user}"))

    def add_skip(self, path: str) -> None:
        real = os.path.realpath(path)
        if not (self.repo + os.sep).startswith(real + os.sep):
            self.skip.append(real)

    def names(self, path) -> set:
        """The report names of `path`, both as written and with its links resolved; empty outside both roots."""
        text = os.path.abspath(os.fsdecode(path))
        out = set()
        for full in (os.path.join(os.path.realpath(os.path.dirname(text)), os.path.basename(text)),
                     os.path.realpath(text)):
            name = self._name(full)
            if name is not None:
                out.add(name)
        return out

    def _name(self, full: str) -> str | None:
        if any(full == s or full.startswith(s + os.sep) for s in self.skip):
            return None
        for root in (self.repo, self.engine):
            if root and (full == root or full.startswith(root + os.sep)):
                break
        else:
            return None
        head, sep, tail = full.partition(os.sep + "__pycache__")
        if sep and (not tail or tail.startswith(os.sep)):
            source = os.path.join(head, os.path.basename(tail).split(".")[0] + ".py")
            if not tail or not os.path.isfile(source):
                return None
            full = source
        if full == self.repo:
            return ""
        if full.startswith(self.repo + os.sep):
            return full[len(self.repo) + 1:].replace(os.sep, "/")
        return full.replace(os.sep, "/")

    def report(self, paths, child: bool = False) -> None:
        with _lock:
            new = [p for p in sorted(paths) if (self.phase, self.file, p) not in self.seen]
            child = child and (self.phase, self.file, None) not in self.seen
            if not new and not child:
                return
            self.seen.update((self.phase, self.file, p) for p in new)
            if child:
                self.seen.add((self.phase, self.file, None))
            _emit({"k": "touched", "file": self.file, "phase": self.phase, "paths": new, "child": child})

    def _observer(self, frame) -> bool:
        code = frame.f_code
        if code.co_filename == shutil.__file__ and code.co_name.startswith("_rmtree"):
            return True
        if self._listed(code, GUARD_OBSERVERS):
            return True
        while self.phase != "run" and frame is not None:
            if self._listed(frame.f_code, GUARD_OBSERVER_TREES):
                return True
            frame = frame.f_back
        return False

    def _listed(self, code, observers: frozenset) -> bool:
        for conftest, function in observers:
            if code.co_name == function:
                full = os.path.realpath(code.co_filename)
                return any(root and full == os.path.join(root, *conftest.split("/"))
                           for root in (self.repo, self.engine))
        return False

    def _inside(self, value, cwd: str) -> bool:
        text = os.fsdecode(value)
        if any(root and root in text for root in (self.repo, self.engine)):
            return True
        if os.sep not in text and "/" not in text:
            return False
        return bool(self.names(os.path.join(cwd, text)))

    def _child_inside(self, event: str, args) -> bool:
        cwd = None
        if event == "subprocess.Popen":
            argv, cwd = [args[0], args[1]], args[3]
        elif event == "os.system":
            argv = [args[0]]
        elif event == "os.spawn":
            argv = [args[1], args[2]]
        elif event == "_winapi.CreateProcess":
            argv, cwd = [args[0], args[1]], args[2]
        else:
            argv = [args[0], args[1]]
        cwd = os.path.abspath(os.fsdecode(cwd) if cwd is not None else os.getcwd())
        if self.names(cwd):
            return True
        flat = []
        for item in argv:
            flat.extend(item if isinstance(item, (list, tuple)) else [item])
        return any(self._inside(v, cwd) for v in flat if v is not None)

    def _database(self, name) -> None:
        """SQLite opens its file in C. A `file:` URI is not resolved: it counts as an unseen reader."""
        text = os.fsdecode(name)
        if text.startswith("file:"):
            self.report((), child=":memory:" not in text and "mode=memory" not in text)
        elif text and text != ":memory:":
            self.report(self.names(text))

    def watch_fork_exec(self) -> None:
        """`multiprocessing` starts its children through this C call, which raises no audit event."""
        try:
            import _posixsubprocess
        except ImportError:
            return
        real = _posixsubprocess.fork_exec

        def fork_exec(*args):
            if not self.done:
                self.report((), child=True)
            return real(*args)

        _posixsubprocess.fork_exec = fork_exec

    def hook(self, event: str, args) -> None:
        if event not in self._EVENTS or self.done or _out is None or getattr(self.busy, "on", False):
            return
        self.busy.on = True
        try:
            frame = sys._getframe(1)
            if self._observer(frame):
                return
            if event in ("open", "os.listdir", "os.scandir", "import"):
                path = args[1] if event == "import" else args[0]
                if event in ("os.listdir", "os.scandir") and path is None:
                    path = "."
                if isinstance(path, (str, bytes, os.PathLike)) and not _editable_placeholder(os.fsdecode(path)):
                    self.report(self.names(path))
            elif event == "sqlite3.connect":
                self._database(args[0])
            elif event in ("os.fork", "os.forkpty") or self._child_inside(event, args):
                self.report((), child=True)
        except Exception:  # noqa: BLE001 -- never raise into a test; unresolved is unproven
            try:
                self.report((), child=True)
            except Exception:  # noqa: BLE001
                pass
        finally:
            self.busy.on = False


_watch = None
if __name__ == "leg_reporter" and os.environ.get(RESULTS_ENV):
    _open_results()
    _watch = _Watch()
    import subprocess  # noqa: F401 -- binds the unwrapped call first: its own children are judged by their audit event

    _watch.watch_fork_exec()
    sys.addaudithook(_watch.hook)


def pytest_configure(config) -> None:
    _open_results()
    _state.clear()
    _seen.clear()
    _uncollected.clear()
    _refused.clear()
    basetemp = getattr(getattr(config, "option", None), "basetemp", None)
    if _watch is not None and basetemp:
        _watch.add_skip(str(basetemp))


def pytest_unconfigure(config) -> None:
    global _out
    with _lock:
        if _out is not None:
            _out.close()
            _out = None


def pytest_collectstart(collector) -> None:
    if _watch is not None:
        _watch.phase = "collect"
        nodeid = getattr(collector, "nodeid", "")
        _watch.file = nodeid if nodeid.endswith(".py") else None


def pytest_collection_modifyitems(items) -> None:
    _emit({"k": "collected", "ids": [i.nodeid for i in items]})


def pytest_runtest_protocol(item, nextitem) -> None:
    if _watch is not None:
        _watch.last = nextitem is None


def pytest_runtest_logstart(nodeid, location) -> None:
    if _watch is not None:
        _watch.phase, _watch.file = "run", nodeid.split("::", 1)[0]
    _emit({"k": "start", "id": nodeid, "t": time.time()})


def pytest_runtest_logfinish(nodeid, location) -> None:
    if _watch is not None and _watch.last:
        _watch.done = True


def pytest_sessionfinish(session, exitstatus) -> None:
    if _watch is not None:
        _watch.done = True


def pytest_runtest_logreport(report) -> None:
    st = _state.setdefault(report.nodeid, {"dur": 0.0, "outcome": "passed", "msg": ""})
    st["dur"] += float(getattr(report, "duration", 0.0) or 0.0)
    if report.failed:
        st["outcome"] = "failed"
        crash = getattr(getattr(report, "longrepr", None), "reprcrash", None)
        st["msg"] = st["msg"] or str(getattr(crash, "message", "") or report.longreprtext[-300:])
    elif report.skipped and st["outcome"] == "passed":
        st["outcome"] = "skipped"
    if report.when == "teardown":
        done = _state.pop(report.nodeid)
        _emit({"k": "done", "id": report.nodeid, "outcome": done["outcome"], "dur": round(done["dur"], 4),
               "msg": done["msg"]})
