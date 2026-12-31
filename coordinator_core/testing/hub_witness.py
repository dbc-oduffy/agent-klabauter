"""Write witness for the live session hub: an audit hook that children inherit.

A test run sets the two environment variables below; children inherit them and peer
processes never have them. Each journal line is one JSON object: ``{entry, pid, test}``
for a hub write, ``{blind, test}`` / ``{spawn, test}`` for a child start,
``{installed, pid, test}`` when a child installs the witness, and git's own trace2
events (``GIT_TRACE2_EVENT`` names the journal) for what a git child starts.

Stdlib only. Nothing here raises into the process being watched.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
import threading

FILE_ENV = "COORDINATOR_HUB_WITNESS_FILE"
HUB_ENV = "COORDINATOR_HUB_WITNESS_HUB"
# git appends one event line per child it starts to the file this names.
TRACE_ENV = "GIT_TRACE2_EVENT"

_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT
# Event -> index of the path the event writes.
_PATH_EVENTS = {"os.mkdir": 0, "os.rename": 1, "os.link": 1, "os.symlink": 1, "shutil.copyfile": 1}
_SPAWN_EVENTS = frozenset(
    {"subprocess.Popen", "os.system", "os.exec", "os.spawn", "os.posix_spawn", "os.startfile"}
)
_PYTHON_PROGRAM = re.compile(r"^(python(w)?(\d+(\.\d+)*)?t?|py|pypy\d*)$")
_PHASE = re.compile(r" \((setup|call|teardown)\)$")
# The far end of a local or ssh transport: git itself under a dashed name.
_GIT_PLUMBING = frozenset({"git-receive-pack", "git-upload-pack", "git-upload-archive"})

_OPEN, _WRITE, _CLOSE = os.open, os.write, os.close

_STATE = {"installed": False, FILE_ENV: "", HUB_ENV: ""}
_LOCAL = threading.local()
_PREFIXES: "dict[str, tuple[str, ...]]" = {}


def current_test() -> str:
    """The inherited ``PYTEST_CURRENT_TEST`` node id, without its phase suffix."""
    return _PHASE.sub("", os.environ.get("PYTEST_CURRENT_TEST", ""))


def _setting(key: str) -> str:
    # The install-time value covers code that clears os.environ and then writes.
    return os.environ.get(key) or _STATE[key]


def _append(journal: str, record: dict) -> None:
    try:
        data = (json.dumps(record) + "\n").encode("utf-8")
        fd = _OPEN(journal, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            _WRITE(fd, data)
        finally:
            _CLOSE(fd)
    except Exception:  # noqa: BLE001 -- the journal directory may already be gone
        pass


def _hub_prefixes(hub: str) -> "tuple[str, ...]":
    found = _PREFIXES.get(hub)
    if found is None:
        spellings = {os.path.abspath(hub), os.path.realpath(hub)}
        found = _PREFIXES[hub] = tuple(os.path.normcase(p) + os.sep for p in spellings)
    return found


def _entry_of(target, hub: str) -> "str | None":
    """The top-level hub entry ``target`` sits under, or ``None`` outside the hub."""
    if not isinstance(target, (str, bytes, os.PathLike)):
        return None
    path = os.path.abspath(os.fsdecode(target))
    folded = os.path.normcase(path)
    for prefix in _hub_prefixes(hub):
        if folded.startswith(prefix):
            return path[len(prefix):].split(os.sep, 1)[0] or None
    return None


def _words(value) -> "list[str]":
    if isinstance(value, (str, bytes, os.PathLike)):
        return [os.fsdecode(value)]
    if isinstance(value, (list, tuple)):
        return [word for item in value for word in _words(item)]
    return []


def _program_of(command: str) -> str:
    try:
        parts = shlex.split(command, posix=os.name != "nt")
    except ValueError:
        parts = command.split()
    return parts[0].strip('"') if parts else ""


def _spawn_parts(event: str, args) -> "tuple[str, list[str], object, object]":
    """``(program, command words, env, cwd)`` of a spawn audit event."""
    env = cwd = None
    if event == "subprocess.Popen":
        executable, argv, cwd, env = args[:4]
        words = _words(argv)
    elif event == "os.system":
        words = _words(args[0])
        return "sh", words, None, None
    elif event == "os.spawn":
        executable, words, env = args[1], _words(args[2]), args[3]
    elif event == "os.startfile":
        executable, words = args[0], _words(args[0])
    else:  # os.exec, os.posix_spawn
        executable, words, env = args[0], _words(args[1]), args[2]
    if executable is None:
        executable = _program_of(words[0]) if words else ""
    return os.fsdecode(executable), words, env, cwd


def _program_kind(program: str) -> str:
    base = os.path.basename(program).lower()
    if base.endswith(".exe"):
        base = base[:-4]
    if base == "git":
        return "git"
    if _PYTHON_PROGRAM.match(base) or program == sys.executable:
        return "python"
    return "other"


def _record_spawn(event: str, args, journal: str, hub: str) -> None:
    program, words, env, cwd = _spawn_parts(event, args)
    # subprocess may itself call os.posix_spawn: count that child once.
    if event == "subprocess.Popen":
        _LOCAL.popen = words
    elif event == "os.posix_spawn" and getattr(_LOCAL, "popen", None) == words:
        _LOCAL.popen = None
        return
    environ = os.environ if env is None else env
    test = current_test()
    command = " ".join(words) or program
    try:
        inherited = environ.get(FILE_ENV) or environ.get(os.fsencode(FILE_ENV))
        traced = environ.get(TRACE_ENV) or environ.get(os.fsencode(TRACE_ENV))
    except (AttributeError, TypeError):
        inherited = traced = None
    witnessed = bool(inherited)
    kind = _program_kind(program)
    # A git child is trusted only while it reports its own children into the journal.
    if kind == "git" and traced != inherited:
        kind = "other"
    try:
        where = os.fsdecode(os.getcwd() if cwd is None else cwd)
    except OSError:  # a deleted cwd must not drop the child from the journal
        where = ""
    seen_in = command + "\n" + where
    named = bool(hub) and os.path.basename(hub) in seen_in
    if witnessed and kind == "python":
        _append(journal, {"spawn": command[:300], "test": test})
    if not witnessed or named or kind == "other":
        _append(journal, {"blind": command[:300], "test": test})


def _hook(event: str, args) -> None:
    if event == "open":
        if len(args) < 3 or not isinstance(args[2], int) or not args[2] & _WRITE_FLAGS:
            return
        position = 0
    elif event in _PATH_EVENTS:
        position = _PATH_EVENTS[event]
    elif event in _SPAWN_EVENTS:
        position = None
    else:
        return
    if getattr(_LOCAL, "busy", False):
        return
    _LOCAL.busy = True
    try:
        journal = _setting(FILE_ENV)
        if not journal:
            return
        hub = _setting(HUB_ENV)
        if position is None:
            _record_spawn(event, args, journal, hub)
            return
        if not hub:
            return
        entry = _entry_of(args[position], hub)
        if entry is not None:
            note_entry(journal, entry, current_test())
    except Exception:  # noqa: BLE001 -- an audit hook never raises into the watched code
        pass
    finally:
        _LOCAL.busy = False


def _record_process_start(process) -> None:
    journal = _setting(FILE_ENV)
    if not journal:
        return
    import multiprocessing

    method = (
        getattr(process, "_start_method", None)
        or multiprocessing.get_start_method(allow_none=True)
        or multiprocessing.get_all_start_methods()[0]
    )
    if method == "fork":  # a forked child carries the hook already
        return
    kind = "spawn" if os.environ.get(FILE_ENV) else "blind"
    target = getattr(getattr(process, "_target", None), "__qualname__", "") or type(process).__name__
    command = f"multiprocessing {method} child: {target}"
    _append(journal, {kind: command[:300], "test": current_test()})


def _watch_multiprocessing() -> None:
    """Journal spawn and forkserver starts, which raise no spawn audit event."""
    from multiprocessing.process import BaseProcess

    original = BaseProcess.start

    def start(self) -> None:
        try:
            _record_process_start(self)
        except Exception:  # noqa: BLE001 -- a test aid never breaks the watched code
            pass
        return original(self)

    BaseProcess.start = start


def install(report: bool = True) -> None:
    """Add the audit hook once per process; ``report`` journals that this child has it."""
    for key in (FILE_ENV, HUB_ENV):
        _STATE[key] = os.environ.get(key) or _STATE[key]
    if os.environ.get(FILE_ENV):
        os.environ[TRACE_ENV] = os.environ[FILE_ENV]
    if _STATE["installed"]:
        return
    _STATE["installed"] = True
    sys.addaudithook(_hook)
    _watch_multiprocessing()
    if report and _STATE[FILE_ENV]:
        _append(_STATE[FILE_ENV], {"installed": True, "pid": os.getpid(), "test": current_test()})


def note_entry(journal: str, entry: str, test: str) -> None:
    """Journal ``entry`` as written by this run."""
    _append(journal, {"entry": entry, "pid": os.getpid(), "test": test})


def journal_size(journal: str) -> int:
    """Byte offset marking the end of ``journal`` now; 0 when it does not exist yet."""
    try:
        return os.path.getsize(journal)
    except OSError:
        return 0


def read_journal(journal: str, offset: int = 0) -> "list[dict]":
    """The records of ``journal`` from byte ``offset``; unreadable lines are skipped."""
    try:
        with open(journal, "rb") as fh:
            fh.seek(offset)
            raw = fh.read()
    except OSError:
        return []
    records = []
    for line in raw.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _started_by_git(records: "list[dict]") -> "str | None":
    """The command of a non-git program a git child started, from its trace2 events."""
    # pid -1 marks a child that never started, such as git's probe for a `git-<alias>` program.
    never_ran = {
        (r.get("sid"), r.get("child_id"))
        for r in records
        if r.get("event") == "child_exit" and r.get("pid") == -1
    }
    for record in records:
        if record.get("event") != "child_start":
            continue
        if (record.get("sid"), record.get("child_id")) in never_ran:
            continue
        argv = _words(record.get("argv"))
        program = argv[0] if argv else ""
        if record.get("use_shell"):
            if any(mark in program for mark in ";&|<>$`\n"):
                return " ".join(argv)[:300]
            program = _program_of(program)
        if _program_kind(program) != "git" and os.path.basename(program) not in _GIT_PLUMBING:
            return " ".join(argv)[:300]
    return None


def unseen_child(records: "list[dict]") -> "str | None":
    """The command of a child among ``records`` whose writes the witness cannot see."""
    for record in records:
        if "blind" in record:
            return record["blind"]
    started = _started_by_git(records)
    if started is not None:
        return started
    installs: "dict[str, int]" = {}
    for record in records:
        if "installed" in record:
            test = record.get("test", "")
            installs[test] = installs.get(test, 0) + 1
    for record in records:
        if "spawn" in record:
            test = record.get("test", "")
            if not installs.get(test):
                return record["spawn"]
            installs[test] -= 1
    return None
