"""No test writes below the settings home of the person whose box runs it. Part of `fs_containment`.

A write that this process makes is refused where it happens, as on a read-only disk, and the test fails when it ends,
also when the code under test took the refusal for an answer. A write by a program that the test started, or by the
resident engine that a test asked, is seen where every use of the engine leaves a trace: one folder per repository
below `machine-local/engine-records`. A new folder there that stands for a repository of the test fails the test.

`real_machine_mutation` marks a test that writes there on purpose. Writes outside a test, such as the turn a session
takes among the suites of the box, are the session's own.
"""

from __future__ import annotations

import os
import sys
import threading
from collections.abc import Iterator
from pathlib import Path

from coordinator_core._settings_home import LEGACY_SETTINGS_DIR_NAME, SETTINGS_DIR_NAME
from coordinator_core.ops.dispatch_emit.engine_record_home import RECORDS_DIR_NAME, engine_record_key

_WRITES = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
_ONE_PATH = frozenset({"os.mkdir", "os.remove", "os.rmdir", "os.truncate"})
_TWO_PATHS = frozenset({"os.rename", "os.link", "os.symlink"})
_LIBRARY = os.path.dirname(os.__file__)
_NO_REPOSITORIES = frozenset({"node_modules", "__pycache__", "site-packages"})


class RealSettingsHomeWrite(PermissionError):
    """A test's own process wrote below the real settings home."""


def real_homes() -> list[Path]:
    """The account's settings home under both names, and the one this session was given."""
    if os.name == "nt":
        account = os.environ.get("USERPROFILE", "")
    else:
        import pwd

        try:
            account = pwd.getpwuid(os.getuid()).pw_dir
        except KeyError:
            account = ""
    found = [Path(account) / name for name in (SETTINGS_DIR_NAME, LEGACY_SETTINGS_DIR_NAME)] if account else []
    # A session that a test started was given that test's own home.
    given = os.environ.get("COORDINATOR_SETTINGS_HOME")
    if given and "PYTEST_CURRENT_TEST" not in os.environ:
        found.append(Path(given))
    return found


class Guard:
    """What one pytest process sees of the real settings homes."""

    def __init__(self, homes: list[Path]) -> None:
        self.records = [home / "machine-local" / RECORDS_DIR_NAME for home in homes]
        self._below = tuple({os.path.normcase(form(home)) + os.sep for home in homes for form in (os.path.abspath, os.path.realpath)})
        self._known = {place: self._state(place) for place in self.records}
        self.watching = False
        self.refused: list[str] = []

    @staticmethod
    def _state(place: Path) -> tuple[int, frozenset[str]]:
        try:
            return os.stat(place).st_mtime_ns, frozenset(os.listdir(place))
        except OSError:
            return 0, frozenset()

    def audit(self, event: str, args: tuple) -> None:
        if not self.watching:
            return
        if event == "open":
            path, mode, flags = args
            written = [path] if (set(mode) & set("wax+") if isinstance(mode, str) else (flags or 0) & _WRITES) else []
        elif event in _ONE_PATH:
            written = [args[0]]
        elif event in _TWO_PATHS:
            written = list(args[:2])
        else:
            return
        for raw in written:
            if not isinstance(raw, (str, bytes, os.PathLike)):
                continue
            path = os.path.abspath(os.fsdecode(raw))
            if not os.path.normcase(path).startswith(self._below) or (event == "os.mkdir" and os.path.isdir(path)):
                continue
            self.refused.append(f"{path}, written by {_writer()}")
            raise RealSettingsHomeWrite(13, "a test may not write below the real settings home", path)

    def new_records(self, roots: list[Path]) -> list[str]:
        """The records that appeared since the last look and stand for a repository below `roots`."""
        gained: dict[str, Path] = {}
        for place in self.records:
            before = self._known[place]
            try:
                if os.stat(place).st_mtime_ns == before[0]:
                    continue
            except OSError:
                continue
            self._known[place] = after = self._state(place)
            gained.update({name: place / name for name in after[1] - before[1]})
        found = []
        for common in _repositories(roots) if gained else ():
            record = gained.pop(engine_record_key(common), None)
            if record is not None:
                found.append(f"{record} for {common}")
            if not gained:
                break
        return found


def _writer() -> str:
    """The first caller outside Python's own library, and its thread when that is not the test's."""
    frame = sys._getframe(2)
    while frame.f_back is not None and os.path.dirname(frame.f_code.co_filename).startswith((_LIBRARY, "<")):
        frame = frame.f_back
    thread = threading.current_thread()
    late = "" if thread is threading.main_thread() else f" in the thread {thread.name}, which an earlier test may have left"
    return f"{frame.f_code.co_filename}:{frame.f_lineno}{late}"


def _repositories(roots: list[Path]) -> Iterator[Path]:
    """The git folder of every repository below `roots`."""
    for root in roots:
        for folder, below, files in os.walk(root):
            if "HEAD" in files and "objects" in below:
                yield Path(folder)
                below[:] = []
            below[:] = [name for name in below if name not in _NO_REPOSITORIES]
