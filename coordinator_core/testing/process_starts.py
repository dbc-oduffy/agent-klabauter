"""Pytest plugin: a test starts no process.

What can be answered inside the session is: a git command that `git_setup` models, an `ssh-keygen` with a throwaway key
(`ssh_keygen`), and, for a test file proven to pass
both ways, one of our own Python programs (`script_host`). Any other start is counted against its test file, whose
row in `coordinator/tests/process-starts.tsv` holds the greatest number and what it goes to. One start more, or a file
without a row, fails the test. A session also fails when a process it started outlives it.

`python3 -m coordinator_core.testing.process_starts measure PYTEST-ARGUMENTS` runs the named tests twice, with our
programs started and answered, compares the outcomes and rewrites the rows of the files that ran.
Page: docs/reference/tests-start-no-process.md.
"""

from __future__ import annotations

import argparse
import collections
import functools
import inspect
import io
import itertools
import json
import locale
import multiprocessing.util
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any, NamedTuple

import pytest

# trap: the plugin's repository loads this file by path, and its tests decide themselves what is on `sys.path`.
sys.path.append(str(Path(__file__).resolve().parents[2]))
pytest.register_assert_rewrite("coordinator_core.testing.fs_containment")
try:
    from coordinator_core.testing import fs_containment, git_setup, git_template, orphan_reaper, script_host, ssh_keygen
finally:
    sys.path.pop()

LIST_PATH = "coordinator/tests/process-starts.tsv"
PAGE = "docs/reference/tests-start-no-process.md"
MODE_VAR = "COORDINATOR_TEST_STARTS"  # enforce (default), count
SCRIPTS_VAR = "COORDINATOR_TEST_SCRIPTS"  # listed (default), all, none
LOG_VAR = "COORDINATOR_TEST_STARTS_LOG"
SESSION_VAR = "COORDINATOR_TEST_SESSION"

REPORT_VAR = "COORDINATOR_TEST_STARTS_REPORT"

GIT, SCRIPTS, NOTHING = "git", "git+scripts", "nothing"
_HEADER = "# file\tstarts\tanswered in process\twhy\n"
_COUNTED_WHY = re.compile(r"[\w.+-]+ \d+(, [\w.+-]+ \d+)*")
# Marks that keep a test out of the fast tier, in either repository.
_SLOWER = ("cadence", "complete", "slow", "cross_repo", "pending_fix", "designed_red")


class ProcessStartRefused(AssertionError):
    """A test asked for a process its list row does not allow."""


# --- the list --------------------------------------------------------------


class Row(NamedTuple):
    starts: int
    answers: str = GIT
    why: str = ""
    fast_only: bool = False  # `12+`: 12 in the fast tier; the file's slower tests are not counted yet


class StartList:
    """The rows of `process-starts.tsv`: one per test file, and `folder/<TAB>?` for folders not counted yet.

    `folder/<TAB>+` says that only the fast tier below the folder is counted. In a folder not counted yet the fast
    tests of a file that git does not track may start nothing.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.rows: dict[str, Row] = {}
        self.uncounted: list[str] = []
        self.fast_counted: list[str] = []
        self.comments: list[str] = []
        self._new: dict[str, bool] = {}
        try:
            text = path.read_text(encoding="utf-8")
        except (FileNotFoundError, NotADirectoryError):
            text = ""
        for line in text.splitlines():
            if not line.strip() or line.startswith("#"):
                if line.strip() and line + "\n" != _HEADER:
                    self.comments.append(line)
                continue
            file, starts, *rest = line.split("\t")
            if starts in ("?", "+"):
                (self.uncounted if starts == "?" else self.fast_counted).append(file)
                continue
            answers, why = (rest + ["", ""])[:2]
            if answers not in (GIT, SCRIPTS, NOTHING):
                raise pytest.UsageError(f"{path.name}: {file}: {answers!r} is not one of {GIT}, {SCRIPTS}, {NOTHING}")
            self.rows[file] = Row(int(starts.rstrip("+")), answers, why, starts.endswith("+"))

    def limit(self, file: str, slower: bool = False) -> int | None:
        """The greatest number of starts of `file`; None when it, or its `slower` tests, are not counted yet."""
        row = self.rows.get(file)
        if row is not None:
            return None if row.fast_only and slower else row.starts
        if file.startswith(tuple(self.uncounted)):
            return 0 if not slower and self._is_new(file) else None
        return None if slower and file.startswith(tuple(self.fast_counted)) else 0

    def _is_new(self, file: str) -> bool:
        """Whether git does not track `file` yet, as while its author writes it; False when that cannot be told."""
        if file not in self._new:
            self._new[file] = _missing_in_index(self.path.parents[2] / ".git", file)
        return self._new[file]

    def answers(self, file: str) -> str:
        row = self.rows.get(file)
        return row.answers if row is not None else GIT

    def write(self) -> None:
        lines = [*(c + "\n" for c in self.comments), _HEADER]
        lines += [f"{prefix}\t?\n" for prefix in sorted(self.uncounted)]
        lines += [f"{prefix}\t+\n" for prefix in sorted(self.fast_counted)]
        for file, row in sorted(self.rows.items()):
            lines.append(f"{file}\t{row.starts}{'+' * row.fast_only}\t{row.answers}\t{row.why}".rstrip() + "\n")
        with self.path.open("w", encoding="utf-8", newline="\n") as handle:
            handle.writelines(lines)


def _missing_in_index(git_dir: Path, file: str) -> bool:
    """Whether git's index is one that holds every tracked file's whole name, and not that of `file`."""
    try:
        if git_dir.is_file():
            git_dir = git_dir.parent / git_dir.read_text(encoding="utf-8").removeprefix("gitdir:").strip()
        data = (git_dir / "index").read_bytes()
    except OSError:
        return False
    whole = data[:4] == b"DIRC" and data[4:8] in (b"\0\0\0\2", b"\0\0\0\3") and not any(git_dir.glob("sharedindex.*"))
    return whole and file.encode() + b"\0" not in data


# --- the session's account -------------------------------------------------


class Ledger:
    """The starts one pytest process made and answered, by test file."""

    def __init__(self, root: Path, mode: str = "enforce", scripts: str = "listed", log: str | None = None) -> None:
        self.root = root
        self.list = StartList(root / LIST_PATH)
        self.mode = mode
        self.scripts = scripts
        self.test: str | None = None
        self.file: str | None = None
        self.slower = False  # the running test is outside the fast tier
        self.started: collections.Counter = collections.Counter()  # (file, slower, program) -> starts
        self.answered: collections.Counter = collections.Counter()  # (file, "git" or "script") -> answers
        self.outside = 0
        self.refused: list[str] = []
        self.collected: collections.Counter = collections.Counter()
        self.outcomes: dict[str, str] = {}
        self.partly: set[str] = set()  # files with a fast test that was not selected
        self.fast_only: set[str] = set()  # files whose slower tests were not selected
        self.by_node: dict[Any, set[str]] = collections.defaultdict(set)  # xdist worker -> the files it reported on
        self.lost: set[str] = set()  # files with a test in a worker that died, whose counts are gone
        self._log = open(f"{log}.{os.getpid()}", "a", encoding="utf-8", buffering=1) if log else None  # noqa: SIM115

    def count(self, file: str, slower: bool | None = None) -> int:
        return sum(n for (f, s, _p), n in self.started.items() if f == file and slower in (None, s))

    def relative(self, path: str | os.PathLike) -> str:
        try:
            return Path(path).resolve().relative_to(self.root).as_posix()
        except ValueError:
            return Path(path).as_posix()

    def note(self, kind: str, argv: Sequence[str]) -> None:
        if self._log is not None:
            row = {"t": self.test or "<session>", "k": kind, "a": [str(a)[:160] for a in argv[:14]]}
            self._log.write(json.dumps(row) + "\n")

    def answer(self, kind: str, argv: Sequence[str]) -> None:
        self.answered[self.file or "", kind] += 1
        self.note("answered " + kind, argv)

    def start(self, argv: Sequence[str]) -> None:
        """Count one real start; ProcessStartRefused when the test's file may not make it."""
        self.note("start", argv)
        if self.file is None or _serves_the_session(argv):
            self.outside += 1
            return
        self.started[self.file, self.slower, os.path.basename(str(argv[0] if argv else "?")) or "?"] += 1
        if self.mode == "enforce" and self.over(self.file, self.slower):
            self.refuse(
                f"{self.test or self.file} started a process: {_shown(argv)}\n"
                f"A test starts no process ({self.list.limit(self.file)} allowed for {self.file}, {LIST_PATH}). Build a "
                f"repository with coordinator_core.testing.git_setup, call a script's entry function. {PAGE}"
            )

    def over(self, file: str, slower: bool = False) -> bool:
        """Whether `file` made more starts than its row, or its folder, allows."""
        limit = self.list.limit(file, slower)
        row = self.list.rows.get(file)
        return limit is not None and self.count(file, False if row is not None and row.fast_only else None) > limit

    def refuse(self, message: str) -> None:
        self.refused.append(message)
        raise ProcessStartRefused(message)

    def fail_swallowed(self) -> None:
        """Raise for each refusal since the last call, whether the code under test let it through or not."""
        if self.refused:
            messages, self.refused = self.refused, []
            raise ProcessStartRefused("\n".join(dict.fromkeys(messages)))

    def report(self) -> dict:
        return {
            "started": [[*key, n] for key, n in self.started.items()],
            "answered": [[*key, n] for key, n in self.answered.items()],
            "outside": self.outside, "collected": dict(self.collected),
            "partly": sorted(self.partly), "fast_only": sorted(self.fast_only),
        }

    def merge(self, other: dict) -> None:
        for *key, n in other["started"]:
            self.started[tuple(key)] += n
        for *key, n in other["answered"]:
            self.answered[tuple(key)] += n
        self.outside += other["outside"]
        self.collected = collections.Counter(other["collected"])  # each worker collects everything
        self.partly.update(other["partly"])
        self.fast_only.update(other["fast_only"])


def _shown(argv: Sequence[str]) -> str:
    text = " ".join(str(a) for a in argv)
    return text if len(text) <= 200 else text[:197] + "..."


def _serves_the_session(argv: Sequence[str]) -> bool:
    """A start no test asked for: the git template, the shared node host, a guard that looks at the checkout."""
    if getattr(git_template.building, "now", False) or any(str(a).endswith("node_host.js") for a in argv[:4]):
        return True
    frame = sys._getframe(1)
    while frame is not None:
        if os.path.basename(frame.f_code.co_filename) == "fs_containment.py":
            return True
        frame = frame.f_back
    return False


_ledger: Ledger | None = None
_config: Any = None
_local = threading.local()


class _Unseen:
    """Starts of this thread inside the block are neither answered nor counted by this module."""

    def __enter__(self) -> None:
        _local.unseen = getattr(_local, "unseen", 0) + 1

    def __exit__(self, *exc: object) -> None:
        _local.unseen -= 1


def _words(argv: Any) -> list[str]:
    if isinstance(argv, (str, bytes, os.PathLike)):
        argv = [argv]
    return [os.fsdecode(a) if isinstance(a, (str, bytes, os.PathLike)) else repr(a) for a in argv or ()]


# --- where processes begin -------------------------------------------------

_EVENTS = frozenset(
    {"subprocess.Popen", "os.system", "os.fork", "os.forkpty", "os.posix_spawn", "os.exec", "os.startfile",
     "_winapi.CreateProcess"}
)
_SUBPROCESS_FILE = subprocess.Popen.communicate.__code__.co_filename


def _part_of_popen() -> bool:
    """Whether the event comes from inside `subprocess`, whose own event was counted already."""
    frame = sys._getframe(2)
    for _ in range(4):
        if frame is None:
            return False
        if frame.f_code.co_filename == _SUBPROCESS_FILE:
            return True
        frame = frame.f_back
    return False


def _audit(event: str, args: tuple) -> None:
    if event not in _EVENTS or _ledger is None or getattr(_local, "unseen", 0):
        return
    if event in ("os.posix_spawn", "_winapi.CreateProcess") and _part_of_popen():
        return
    if event in ("os.fork", "os.forkpty") and getattr(_local, "hosting", 0):
        raise script_host.NotInProcess(event)
    if event == "subprocess.Popen":
        argv = _words(args[1])
    elif event in ("os.posix_spawn", "os.exec"):
        argv = _words(args[1])
    else:
        argv = [event, *_words([a for a in args[:2] if isinstance(a, (str, bytes, os.PathLike))])]
    _ledger.start(argv)


def _wrap_multiprocessing() -> None:
    """Its POSIX start calls the C function behind `subprocess` directly, which no audit event reports."""
    original = getattr(multiprocessing.util, "spawnv_passfds", None)
    if original is None or os.name == "nt" or getattr(original, "_process_starts", False):
        return

    @functools.wraps(original)
    def spawnv_passfds(path, args, passfds):
        if _ledger is not None and not getattr(_local, "unseen", 0):
            _ledger.start(_words(args))
        return original(path, args, passfds)

    spawnv_passfds._process_starts = True  # type: ignore[attr-defined]
    multiprocessing.util.spawnv_passfds = spawnv_passfds


# --- answers inside the session --------------------------------------------

_which = shutil.which
_GIT = os.path.realpath(_which("git") or "git")
_SSH_KEYGEN = os.path.realpath(_which("ssh-keygen") or "") if _which("ssh-keygen") else ""
_PYTHON = os.path.realpath(sys.executable)
_WAITING = {
    inspect.unwrap(subprocess.run).__code__, subprocess.call.__code__,
}
_PIDS = itertools.count(1 << 23)  # above every pid_max, so no live process is ever meant
# What a caller may ask of `Popen` without changing what a program that is not started would do.
_NEUTRAL = {
    "preexec_fn": (None,), "executable": (None,), "shell": (False, None, 0), "pass_fds": ((), None, []),
    "user": (None,), "group": (None,), "extra_groups": (None,), "umask": (-1,),
}


def _on_path(program: str, env: Any) -> str:
    search = (env if env is not None and os.name != "nt" else os.environ).get("PATH")
    found = _which(program, path=search)
    return os.path.realpath(found) if found else ""


def _waiting_caller(popen: Any) -> Any:
    """The frame of `subprocess.run` or `call` that makes `popen` and waits for it, else None."""
    frame = sys._getframe(2)
    while frame is not None:
        code = frame.f_code
        if code in _WAITING:
            return frame
        if not (code.co_argcount and frame.f_locals.get(code.co_varnames[0]) is popen):
            return None
        frame = frame.f_back
    return None


def _spool() -> int:
    if hasattr(os, "memfd_create"):
        return os.memfd_create("process-starts", os.MFD_CLOEXEC)
    handle, name = tempfile.mkstemp(prefix="process-starts-")
    if os.name != "nt":
        os.unlink(name)
        return handle
    os.close(handle)
    return os.open(name, os.O_RDWR | os.O_BINARY | os.O_TEMPORARY)  # type: ignore[attr-defined]


def _descriptor(target: Any) -> int | None:
    """The descriptor a child would write to: a spool for PIPE, None to inherit."""
    if target is None:
        return None
    if target == subprocess.PIPE:
        return _spool()
    if target == subprocess.DEVNULL:
        return os.open(os.devnull, os.O_RDWR)
    return os.dup(target if isinstance(target, int) else target.fileno())


def _given(popen: Any, kwargs: dict) -> bytes | None:
    """What the program would read from its standard input; None when that is not known before it runs."""
    stdin = kwargs.get("stdin")
    if stdin == subprocess.DEVNULL:
        return b""
    if stdin == subprocess.PIPE:
        caller = _waiting_caller(popen)
        given = caller.f_locals.get("input") if caller is not None else None
        if isinstance(given, str):
            encoding = kwargs.get("encoding") or locale.getpreferredencoding(False)
            given = given.encode(encoding, kwargs.get("errors") or "strict")
        return b"" if given is None and caller is not None else given
    if stdin is None:
        return None
    fd = stdin if isinstance(stdin, int) else stdin.fileno()
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        return None
    data = bytearray()
    while chunk := os.read(fd, 1 << 16):
        data += chunk
    return bytes(data)


def _write_out(done: tuple[int, bytes, bytes], kwargs: dict, out: int | None, err: int | None) -> int:
    code, stdout, stderr = done
    out = 1 if out is None else out
    err = out if kwargs.get("stderr") == subprocess.STDOUT else 2 if err is None else err
    for fd, data in ((err, stderr), (out, stdout)):
        while data:
            data = data[os.write(fd, data) :]
    return code


def _answer_git(argv: list[str], kwargs: dict, out: int | None, err: int | None) -> int | None:
    if _on_path(argv[0], kwargs.get("env")) != _GIT:
        return None
    with _Unseen():  # building the template starts git once per box
        done = git_setup.answer(argv, cwd=kwargs.get("cwd"), env=kwargs.get("env"))
    return None if done is None else _write_out(done, kwargs, out, err)


def _answer_ssh_keygen(popen: Any, argv: list[str], kwargs: dict, out: int | None, err: int | None) -> int | None:
    env = os.environ if kwargs.get("env") is None else kwargs["env"]
    if not _SSH_KEYGEN or _on_path(argv[0], kwargs.get("env")) != _SSH_KEYGEN:
        return None
    stdin = kwargs.get("stdin")
    start = stdin.tell() if hasattr(stdin, "tell") else None
    given = _given(popen, kwargs) if "-Y" in argv else b""
    done = ssh_keygen.answer(argv, cwd=os.fspath(kwargs.get("cwd") or os.getcwd()), env=env, given=given)
    if done is None:
        if start is not None:
            os.lseek(stdin.fileno(), start, os.SEEK_SET)
        return None
    return _write_out(done, kwargs, out, err)


def _hosts_scripts(ledger: Ledger) -> bool:
    """Whether the running test file has its Python programs answered."""
    if ledger.file is None or ledger.scripts == "none":
        return False
    return ledger.scripts == "all" or ledger.list.answers(ledger.file) == SCRIPTS


def _interpreter_arguments(argv: list[str], cwd: str, env: dict[str, str]) -> list[str] | None:
    """What this interpreter would be given to run `argv`: itself, or an executable file that names it on line one."""
    if _on_path(argv[0], env) == _PYTHON:
        return argv[1:]
    path = os.path.join(cwd, argv[0]) if os.path.dirname(argv[0]) else _which(argv[0], path=env.get("PATH"))
    if os.name == "nt" or not path or not os.access(path, os.X_OK) or not os.path.isfile(path):
        return None
    with open(path, "rb") as handle:
        first = handle.readline(256)
    if not first.startswith(b"#!"):
        return None
    words = os.fsdecode(first[2:]).split()
    if words[:1] == ["/usr/bin/env"]:
        words = words[1:]
    return [path, *argv[1:]] if len(words) == 1 and _on_path(words[0], env) == _PYTHON else None


def _answer_script(popen: Any, argv: list[str], kwargs: dict, out: int | None, err: int | None) -> int | None:
    ledger = _ledger
    if ledger is None or not _hosts_scripts(ledger):
        return None
    if threading.current_thread() is not threading.main_thread() or getattr(_local, "hosting", 0) > 3:
        return None
    env = kwargs.get("env")
    env = {os.fsdecode(k): os.fsdecode(v) for k, v in (os.environ if env is None else env).items()}
    cwd = os.path.abspath(os.fsdecode(kwargs["cwd"])) if kwargs.get("cwd") is not None else os.getcwd()
    arguments = _interpreter_arguments(argv, cwd, env)
    if arguments is None or any(env.get(n) for n in script_host._OWN_INTERPRETER):
        return None
    program = script_host.parse(arguments)
    if program is None or _waiting_caller(popen) is None:
        return None
    if not os.path.isdir(cwd) or (program.kind == "script" and not os.path.isfile(os.path.join(cwd, program.target))):
        return None
    if kwargs.get("stdin") == subprocess.PIPE:
        stdin = _spool()
        os.write(stdin, _given(popen, kwargs) or b"")
        os.lseek(stdin, 0, os.SEEK_SET)
    else:
        stdin = _descriptor(kwargs.get("stdin"))
    _local.hosting = getattr(_local, "hosting", 0) + 1
    try:
        return script_host.run(
            program, cwd=cwd, env=env, stdin=stdin, stdout=out, stderr=out if kwargs.get("stderr") == subprocess.STDOUT else err
        )
    except script_host.NotInProcess as error:
        ledger.refuse(f"{_shown(argv)}: {error}; {ledger.file} cannot be answered as {SCRIPTS!r} in {LIST_PATH}")
    finally:
        _local.hosting -= 1
        if stdin is not None:
            os.close(stdin)
    return None


def _answered(popen: Any, argv: Any, kwargs: dict) -> bool:
    """Answer the start `popen` asks for inside this process; False when it needs a process of its own."""
    ledger = _ledger
    if ledger is None or not isinstance(argv, (list, tuple)) or not argv:
        return False
    if not all(isinstance(a, (str, os.PathLike)) for a in argv):
        return False
    if any(kwargs.get(name, allowed[0]) not in allowed for name, allowed in _NEUTRAL.items()):
        return False
    if ledger.file is not None and ledger.list.answers(ledger.file) == NOTHING:
        return False
    words = [os.fspath(a) for a in argv]
    kind = os.path.basename(words[0]).lower().removesuffix(".exe")
    if kind not in ("git", "ssh-keygen"):
        kind = "script"
        if not _hosts_scripts(ledger):
            return False
    popen._child_created = False  # trap: Popen.__del__ reads it when the answer raises
    out = err = None
    try:
        out = _descriptor(kwargs.get("stdout"))
        err = None if kwargs.get("stderr") == subprocess.STDOUT else _descriptor(kwargs.get("stderr"))
        if kind == "git":
            code = _answer_git(words, kwargs, out, err)
        elif kind == "ssh-keygen":
            code = _answer_ssh_keygen(popen, words, kwargs, out, err)
        else:
            code = _answer_script(popen, words, kwargs, out, err)
        if code is None:
            return False
        ledger.answer(kind, words)
        with _Unseen():
            sys.audit("subprocess.Popen", words[0], argv, kwargs.get("cwd"), kwargs.get("env"))
        _settle(popen, argv, kwargs, code, out, err)
        out = err = None
        return True
    finally:
        for fd in (out, err):
            if fd is not None:
                os.close(fd)


def _settle(popen: Any, argv: Any, kwargs: dict, code: int, out: int | None, err: int | None) -> None:
    """Make `popen` the object of a program that ended with `code` and left its output to be read."""
    text = any(kwargs.get(k) for k in ("text", "encoding", "errors", "universal_newlines"))
    encoding, errors = kwargs.get("encoding"), kwargs.get("errors")

    def reader(fd: int | None, asked: Any) -> Any:
        if fd is None:
            return None
        if asked != subprocess.PIPE:
            os.close(fd)
            return None
        os.lseek(fd, 0, os.SEEK_SET)
        raw = io.open(fd, "rb", kwargs.get("bufsize", -1) if kwargs.get("bufsize", -1) != 1 else -1)
        return io.TextIOWrapper(raw, encoding=encoding, errors=errors) if text else raw

    popen._waitpid_lock = threading.Lock()
    popen._input = None
    popen._communication_started = False
    popen._closed_child_pipe_fds = True
    popen._child_created = False
    popen._sigint_wait_secs = 0.25
    popen._handle = 0
    popen.args = argv
    popen.pid = next(_PIDS)
    popen.returncode = code
    popen.encoding, popen.errors, popen.text_mode, popen.pipesize, popen.process_group = encoding, errors, text, -1, -1
    popen.stdin = None
    if kwargs.get("stdin") == subprocess.PIPE:
        popen.stdin = io.open(os.devnull, "wb")
        if text:
            popen.stdin = io.TextIOWrapper(popen.stdin, encoding=encoding, errors=errors, write_through=True)
    popen.stdout = reader(out, kwargs.get("stdout"))
    popen.stderr = reader(err, kwargs.get("stderr"))


def _wrap_popen() -> None:
    original = subprocess.Popen.__init__
    if getattr(original, "_process_starts", False):
        return

    @functools.wraps(original)
    def init(self, *args, **kwargs) -> None:
        if _ledger is not None and len(args) <= 1 and not getattr(_local, "unseen", 0):
            popen_args = {k: v for k, v in kwargs.items() if k != "args"}
            if _answered(self, args[0] if args else kwargs.get("args"), popen_args):
                return
        original(self, *args, **kwargs)

    init._process_starts = True  # type: ignore[attr-defined]
    subprocess.Popen.__init__ = init  # type: ignore[method-assign]


# --- the pytest session ----------------------------------------------------


def _repository(rootpath: Path) -> Path | None:
    for folder in (rootpath, rootpath.parent):
        if (folder / LIST_PATH).is_file():
            return folder.resolve()
    return None


_installed = False


def register(config: Any) -> None:
    """Watch the session of `config`; a session inside a test (pytester) belongs to the outer one."""
    global _ledger, _config, _installed
    if _ledger is not None:
        return
    root = _repository(Path(config.rootpath))
    if root is None:
        return
    if not _installed:
        _installed = True
        sys.addaudithook(_audit)
        _wrap_multiprocessing()
        _wrap_popen()
    if not hasattr(config, "workerinput"):
        os.environ[SESSION_VAR] = f"{os.getpid()}-{os.urandom(4).hex()}"
    _ledger = Ledger(
        root, os.environ.get(MODE_VAR, "enforce"), os.environ.get(SCRIPTS_VAR, "listed"), os.environ.get(LOG_VAR)
    )
    _config = config
    git_setup.session_checkouts.add(root)
    module = sys.modules.get(__name__)
    if module is not None and not config.pluginmanager.is_registered(module):
        config.pluginmanager.register(module, "coordinator-process-starts")


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config) -> None:
    register(config)


@pytest.hookimpl(wrapper=True)
def pytest_make_collect_report(collector) -> Iterator[Any]:
    ledger = _ledger
    if ledger is None or not isinstance(collector, pytest.Module):
        return (yield)
    ledger.file, ledger.test = ledger.relative(collector.path), None
    try:
        report = yield
    finally:
        ledger.file = None
    try:
        ledger.fail_swallowed()
    except ProcessStartRefused as error:
        report.outcome, report.longrepr, report.result = "failed", str(error), []
    return report


def _is_slower(item: Any) -> bool:
    return any(item.get_closest_marker(name) for name in _SLOWER)


@pytest.hookimpl
def pytest_deselected(items) -> None:
    if _ledger is not None:
        for item in items:
            (_ledger.fast_only if _is_slower(item) else _ledger.partly).add(_ledger.relative(item.path))


@pytest.hookimpl(trylast=True)
def pytest_collection_finish(session) -> None:
    if _ledger is not None:
        _ledger.collected = collections.Counter(_ledger.relative(item.path) for item in session.items)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item, nextitem) -> Iterator[Any]:
    ledger = _ledger
    if ledger is None:
        return (yield)
    ledger.file, ledger.test, ledger.slower = ledger.relative(item.path), item.nodeid, _is_slower(item)
    try:
        return (yield)
    finally:
        ledger.file, ledger.test, ledger.slower = None, None, False


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item, nextitem) -> Iterator[Any]:
    result = yield
    if _ledger is not None:
        _ledger.fail_swallowed()
    return result


def pytest_runtest_logreport(report) -> None:
    node = getattr(report, "node", None)
    if _ledger is not None and node is not None:
        _ledger.by_node[node].add(_ledger.relative(_config.rootpath / report.nodeid.split("::", 1)[0]))
    if _ledger is None or (report.when != "call" and report.outcome == "passed"):
        return
    if _ledger.outcomes.get(report.nodeid) != "failed":
        _ledger.outcomes[report.nodeid] = report.outcome


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node, error) -> None:
    if _ledger is None:
        return
    report = getattr(node, "workeroutput", {}).get("process_starts")
    if report is not None:
        _ledger.merge(json.loads(report))
    else:
        _ledger.lost |= _ledger.by_node[node]


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session, exitstatus) -> None:
    global _ledger, _config
    if _ledger is None or session.config is not _config:
        return
    ledger, config = _ledger, _config
    _ledger = _config = None
    if hasattr(config, "workeroutput"):
        config.workeroutput["process_starts"] = json.dumps(ledger.report())
        return
    for argument in config.args:
        if "::" in argument:
            ledger.partly.add(ledger.relative(Path(config.invocation_params.dir) / argument.split("::", 1)[0]))
    config._process_starts_ledger = ledger
    if os.environ.get(REPORT_VAR):
        with open(os.environ[REPORT_VAR], "w", encoding="utf-8") as handle:
            json.dump({**ledger.report(), "outcomes": ledger.outcomes, "lost": sorted(ledger.lost)}, handle)
    over = [
        f"{file} started {ledger.count(file)} processes, {LIST_PATH} allows {ledger.list.limit(file)}"
        for file in sorted({f for f, _s, _p in ledger.started})
        if ledger.mode == "enforce" and ledger.over(file)
    ]
    left = orphan_reaper.end_leftovers(session, (SESSION_VAR, os.environ.get(SESSION_VAR, "")))
    if (over or left) and int(session.exitstatus) in (0, 5):
        fs_containment.force_exit_status(session, pytest.ExitCode.TESTS_FAILED, "; ".join([*over, *left][:3]))


@pytest.hookimpl(trylast=True)
def pytest_terminal_summary(terminalreporter, config) -> None:
    ledger = getattr(config, "_process_starts_ledger", None)
    if ledger is None:
        return
    for line in summary(ledger):
        terminalreporter.write_line(line)


def summary(ledger: Ledger) -> list[str]:
    kinds: collections.Counter = collections.Counter()
    for (_file, kind), n in ledger.answered.items():
        kinds[kind] += n
    total = ledger.started.total()
    if not total and not kinds:
        return []
    lines = [
        f"processes: {total} started by {len({f for f, _s, _p in ledger.started})} test file(s), {ledger.outside} by "
        f"the session; answered in process: {', '.join(f'{n} {kind}' for kind, n in kinds.most_common()) or 'none'}"
    ]
    for file, row in sorted(ledger.list.rows.items()):
        needed = ledger.count(file, False if row.fast_only else None)
        ran = file in ledger.collected and file not in ledger.partly and (row.fast_only or file not in ledger.fast_only)
        if ran and needed < row.starts and "skipped" not in _outcomes_of(ledger.outcomes, file).values():
            lines.append(f"{LIST_PATH}: {file} needs {needed} start(s), its row says {row.starts}: lower it")
    return lines


def _outcomes_of(outcomes: dict[str, str], file: str) -> dict[str, str]:
    return {test: outcome for test, outcome in outcomes.items() if file.endswith(test.split("::", 1)[0])}


# --- counting and proving --------------------------------------------------


def _session(root: Path, arguments: Sequence[str], scripts: str) -> dict:
    """Run pytest on `arguments` with our own programs `all` answered or `none`, and return its report."""
    from coordinator_core.testing.nested_session_guard import guarded_child_env

    handle, name = tempfile.mkstemp(prefix="process-starts-", suffix=".json")
    os.close(handle)
    env = {**guarded_child_env(os.environ, root), MODE_VAR: "count", SCRIPTS_VAR: scripts, REPORT_VAR: name}
    # trap: tests hand these two on to sessions in trees of their own, where the engine's plugin cannot be imported.
    for variable in ("PYTEST_ADDOPTS", "PYTHONPATH"):
        env.pop(variable, None)
        if variable in os.environ:
            env[variable] = os.environ[variable]
    try:
        subprocess.run([sys.executable, "-m", "pytest", *arguments], cwd=root, env=env)
        return json.loads(Path(name).read_text(encoding="utf-8") or "null")
    finally:
        os.unlink(name)


def measured_rows(rows: dict[str, Row], started: dict, answered: dict) -> tuple[dict[str, Row], list[str]]:
    """The rows after a run with our programs started and one with them answered, and what cannot be answered."""
    ran = [_as_ledger(report) for report in (started, answered)]
    by_file: list[dict[str, dict]] = [collections.defaultdict(dict), collections.defaultdict(dict)]
    for tests, ledger in zip(by_file, ran):
        files = sorted(ledger.collected, key=len, reverse=True)
        for test, outcome in ledger.outcomes.items():
            where = test.split("::", 1)[0]
            tests[next((f for f in files if f == where or f.endswith("/" + where)), where)][test] = outcome
    rows, differ = dict(rows), []
    for file in sorted(set(ran[0].collected) - set(started["lost"])):
        old = rows.pop(file, Row(0))
        same = by_file[0][file] == by_file[1][file] and "passed" in by_file[0][file].values() and file not in answered["lost"]
        hosted = bool(ran[1].answered[file, "script"])
        if hosted and not same:
            differ.append(file)
        answers = NOTHING if old.answers == NOTHING else SCRIPTS if hosted and same else GIT
        ledger = ran[1] if answers == SCRIPTS else ran[0]
        fast_only = file in ledger.fast_only
        starts = ledger.count(file)
        if file in ledger.partly or "skipped" in by_file[0][file].values():
            starts = max(starts, old.starts)
            fast_only = fast_only or old.fast_only
        programs: collections.Counter = collections.Counter()
        for (f, _slower, program), n in ledger.started.items():
            if f == file:
                programs[program] += n
        why = old.why
        if not why or _COUNTED_WHY.fullmatch(why):
            why = ", ".join(f"{program} {n}" for program, n in programs.most_common(4))
        if starts or answers != GIT:
            rows[file] = Row(starts, answers, why, fast_only)
    return rows, differ


def _as_ledger(report: dict) -> Ledger:
    ledger = Ledger(Path(os.devnull))
    ledger.merge(report)
    ledger.outcomes = report["outcomes"]
    return ledger


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="process_starts", description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("action", choices=["measure", "check"], help="rewrite the rows, or only check the proven files")
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="the repository (default: this folder)")
    parser.add_argument("--whole", metavar="FOLDER/", action="append", default=[], help="every fast test below it runs: its `?` row goes")
    options, arguments = parser.parse_known_args(argv)
    path = options.root / LIST_PATH
    if not path.is_file():
        parser.error(f"{path} is missing")
    started, answered = (_session(options.root, arguments, scripts) for scripts in ("none", "all"))
    if started is None or answered is None:
        print("pytest gave no report; nothing is written", file=sys.stderr)
        return 2
    listed = StartList(path)  # read after the runs: another session may have written it
    rows, differ = measured_rows(listed.rows, started, answered)
    for name, report in (("our programs started", started), ("answered in process", answered)):
        print(f"{name}: {sum(row[-1] for row in report['started'])} starts by tests")
    for name, report in (("started", started), ("answered", answered)):
        if report["lost"]:
            print(f"a worker died while our programs were {name}; not counted: {', '.join(report['lost'])}")
    for file in differ:
        print(f"{file}: outcomes differ when its programs are answered in process; they stay started")
    if options.action == "check":
        wrong = [f for f in differ if listed.answers(f) == SCRIPTS]
        print("\n".join(f"{f} is listed as {SCRIPTS!r} and does not pass both ways" for f in wrong))
        return 1 if wrong else 0
    listed.rows = rows
    listed.uncounted = [folder for folder in listed.uncounted if folder not in options.whole]
    listed.fast_counted = [folder for folder in listed.fast_counted if folder not in options.whole]
    listed.fast_counted += [
        folder for folder in options.whole if any(file.startswith(folder) for file in started["fast_only"])
    ]
    listed.write()
    return 0


if __name__ == "__main__":
    sys.exit(main())
