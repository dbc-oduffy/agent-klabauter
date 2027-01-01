"""Pytest plugin: route the suite's node runs to the shared node host and limit native node starts.

`install()` wraps `subprocess.run` and `subprocess.Popen.__init__`. An eligible `run` of node is served
by `node_host`; any other node start is counted against the test file that made it, and a file's second
one fails. A start with NODE_OPTIONS set cannot use the host, so it is counted and never fails.
COORDINATOR_NODE_HOST=native stops routing, `count` also stops failing.
COORDINATOR_NODE_HOST_REPORT=<dir> makes each worker write its counts there.
"""

from __future__ import annotations

import asyncio
import collections
import functools
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from coordinator_core.testing import node_host, spawn_depth

__all__ = ["LIMIT", "Recorder", "install", "register", "finish", "is_test_code"]

LIMIT = 1
MODE_VAR = "COORDINATOR_NODE_HOST"
REPORT_VAR = "COORDINATOR_NODE_HOST_REPORT"
_DEPTH_VAR = "COORDINATOR_NODE_HOST_REPORT_DEPTH"

_WHICH = shutil.which
_POPEN = subprocess.Popen
_ROUTE_FILES = frozenset({os.path.normcase(__file__), os.path.normcase(subprocess.__file__)})
_ASYNCIO_DIR = os.path.normcase(os.path.dirname(asyncio.__file__)) + os.sep
_HOST_FILE = os.path.normcase(node_host.__file__)
_HOST_SCRIPT = str(Path(node_host.__file__).with_name("node_host.js"))


class Recorder:
    """The node starts of one pytest process. `mode` is None (route and limit), "native" or "count"."""

    def __init__(self, mode: str | None, node: str, root: str | None = None) -> None:
        self.mode = mode if mode in ("native", "count") else None
        self.node = os.path.normcase(os.path.realpath(node))
        self.root = root or os.getcwd()
        self.current: str | None = None
        self.hosts = 0
        self.served = 0
        self.native_by_file: collections.Counter = collections.Counter()
        self.limited_by_file: collections.Counter = collections.Counter()
        self.native_by_product: collections.Counter = collections.Counter()
        self.scripts_by_test: collections.Counter = collections.Counter()
        self.outcomes: dict[str, str] = {}
        self.violations: list[str] = []

    def is_node(self, program) -> bool:
        try:
            program = os.fspath(program)
            if not isinstance(program, str) or Path(program).stem.lower() != "node":
                return False
            found = _WHICH(program)
        except (TypeError, ValueError, OSError):
            return False
        return found is not None and os.path.normcase(os.path.realpath(found)) == self.node

    def _relative(self, filename: str) -> str:
        try:
            relative = os.path.relpath(filename, self.root)
        except ValueError:
            return Path(filename).as_posix()
        return Path(filename if relative.startswith("..") else relative).as_posix()

    def script(self) -> None:
        if self.current is not None:
            self.scripts_by_test[self.current] += 1

    def native(self, filename: str, limited: bool = True) -> None:
        """Count one native node start whose calling frame is in `filename`; AssertionError past LIMIT.

        A start that is not `limited` neither fails nor uses up the file's allowance."""
        self.script()
        caller = self._relative(filename)
        if not is_test_code(caller):
            self.native_by_product[caller] += 1
            return
        tested = self.current.split("::", 1)[0] if self.current else caller
        self.native_by_file[tested] += 1
        self.limited_by_file[tested] += limited
        count = self.limited_by_file[tested]
        if self.mode == "count" or not limited or count <= LIMIT:
            return
        message = (
            f"{tested} started node natively {count} times in this worker (limit {LIMIT}); "
            "run its scripts through coordinator_core.testing.node_host so one host serves the file"
        )
        self.violations.append(message)
        raise AssertionError(message)

    def fail_swallowed(self) -> None:
        """Raise for every limit failure recorded since the last call, caught by the test or not."""
        if self.violations:
            messages, self.violations = self.violations, []
            raise AssertionError("\n".join(dict.fromkeys(messages)))

    def report(self) -> dict:
        return {
            "hosts": self.hosts,
            "native": sum(self.native_by_file.values()) + sum(self.native_by_product.values()),
            "served": self.served,
            "native_by_file": dict(self.native_by_file),
            "native_by_product": dict(self.native_by_product),
            "scripts_by_test": dict(self.scripts_by_test),
            "outcomes": dict(self.outcomes),
        }


def is_test_code(path: str) -> bool:
    """Whether `path` is a test_*.py file, a conftest or a module under a `tests` directory."""
    parts = Path(path).parts
    if not parts:
        return False
    name = parts[-1]
    return name == "conftest.py" or (name.startswith("test_") and name.endswith(".py")) or "tests" in parts[:-1]


_recorder: Recorder | None = None
_config = None


def _caller_file(popen, mode: str | None) -> str:
    """The first frame outside `subprocess`, the route, every `Popen.__init__` wrapper and a function a test
    put in place of `subprocess.Popen`: the code that called the stand-in made the start."""
    frame = sys._getframe(1)
    stand_in = getattr(subprocess.Popen, "__code__", None)
    while frame.f_back is not None:
        code = frame.f_code
        filename = os.path.normcase(code.co_filename)
        wraps_init = code.co_argcount and frame.f_locals.get(code.co_varnames[0]) is popen
        # `NodeHost.open` is part of the route only when the whole session has the host off.
        live_pipe = mode is not None and filename == _HOST_FILE and code.co_name == "open"
        if not (wraps_init or live_pipe or code is stand_in or filename in _ROUTE_FILES or filename.startswith(_ASYNCIO_DIR)):
            break
        frame = frame.f_back
    return frame.f_code.co_filename


def _count_start(popen, args, kwargs) -> None:
    recorder = _recorder
    argv = args[0] if args else kwargs.get("args")
    if recorder is None or not isinstance(argv, (list, tuple)) or not argv or not recorder.is_node(argv[0]):
        return
    if _HOST_SCRIPT in argv:
        recorder.hosts += 1
        return
    try:
        recorder.native(_caller_file(popen, recorder.mode), not node_host.has_node_options(kwargs.get("env")))
    except AssertionError:
        popen._child_created = False  # trap: Popen.__del__ reads it on the unstarted object
        raise


def _wrap_popen() -> None:
    original = _POPEN.__init__
    if getattr(original, "_node_starts", False):
        return

    @functools.wraps(original)
    def init(self, *args, **kwargs) -> None:
        _count_start(self, args, kwargs)
        original(self, *args, **kwargs)

    init._node_starts = True  # type: ignore[attr-defined]
    _POPEN.__init__ = init  # type: ignore[method-assign]


def _wrap_run() -> None:
    original = subprocess.run
    if getattr(original, "_node_starts", False):
        return

    @functools.wraps(original)
    def run(*popenargs, **kwargs) -> subprocess.CompletedProcess:
        recorder = _recorder
        if recorder is not None and recorder.mode is None and len(popenargs) == 1 and subprocess.Popen is _POPEN:
            argv = popenargs[0]
            if (
                isinstance(argv, (list, tuple))
                and argv
                and recorder.is_node(argv[0])
                and node_host.eligible(argv, kwargs)
            ):
                recorder.served += 1
                recorder.script()
                return node_host.host().run(argv, **kwargs)
        return original(*popenargs, **kwargs)

    run._node_starts = True  # type: ignore[attr-defined]
    subprocess.run = run


def _wrap_open() -> None:
    """Count a live-pipe script the host serves, as `run` does; `Popen` counts one that `open` starts itself."""
    original = node_host.NodeHost.open
    if getattr(original, "_node_starts", False):
        return

    @functools.wraps(original)
    def open_counted(self, argv, **kwargs) -> object:
        child = original(self, argv, **kwargs)
        recorder = _recorder
        if recorder is not None and recorder.mode is None and not isinstance(child, _POPEN):
            recorder.served += 1
            recorder.script()
        return child

    open_counted._node_starts = True  # type: ignore[attr-defined]
    node_host.NodeHost.open = open_counted  # type: ignore[method-assign]


def install() -> None:
    """Wrap `subprocess` once for this process; does nothing where node is not installed."""
    global _recorder
    node = _WHICH("node")
    if _recorder is not None or node is None:
        return
    if os.environ.get(REPORT_VAR):
        os.environ.setdefault(_DEPTH_VAR, str(spawn_depth.current_depth(os.environ)))
    _recorder = Recorder(os.environ.get(MODE_VAR), node)
    _wrap_popen()
    _wrap_run()
    _wrap_open()


def register(config) -> None:
    """Add this module's hooks to the session of `config`, once."""
    global _config
    manager = getattr(config, "pluginmanager", None)
    if manager is None or _recorder is None:
        return
    _config = config
    _recorder.root = str(config.rootpath)
    if not manager.is_registered(sys.modules[__name__]):
        manager.register(sys.modules[__name__], "coordinator-node-starts")


def _write_report(recorder: Recorder, config) -> None:
    directory = os.environ.get(REPORT_VAR)
    if not directory:
        return
    worker = getattr(config, "workerinput", None)
    if worker is None and getattr(config.option, "dist", "no") != "no":
        return  # an xdist controller runs no test
    depth = os.environ.get(_DEPTH_VAR)
    if depth is not None and spawn_depth.current_depth(os.environ) > int(depth):
        return  # a pytest that a test started
    target = Path(directory)
    target.mkdir(parents=True, exist_ok=True)
    name = f"node-starts-{worker['workerid'] if worker else 'main'}-{os.getpid()}.json"
    (target / name).write_text(json.dumps(recorder.report()), encoding="utf-8")


def finish(session) -> None:
    """Close the host and write the report, for the session that registered; once."""
    global _config
    if _recorder is None or _config is None or getattr(session, "config", None) is not _config:
        return
    config, _config = _config, None
    node_host.host().close()
    _write_report(_recorder, config)
    try:
        _recorder.fail_swallowed()  # a start during collection with no test left to fail
    except AssertionError as error:
        from coordinator_core.testing.fs_containment import force_exit_status

        if int(session.exitstatus) == 0:
            force_exit_status(session, pytest.ExitCode.TESTS_FAILED, str(error))


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item, nextitem) -> Iterator[None]:
    recorder = _recorder
    recorder.current = item.nodeid
    try:
        return (yield)
    finally:
        recorder.current = None


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item, nextitem) -> Iterator[object]:
    result = yield
    _recorder.fail_swallowed()
    return result


def pytest_runtest_logreport(report) -> None:
    rank = ("passed", "skipped", "failed")
    seen = _recorder.outcomes.get(report.nodeid)
    if seen is None or rank.index(report.outcome) > rank.index(seen):
        _recorder.outcomes[report.nodeid] = report.outcome
