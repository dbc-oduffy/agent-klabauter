"""`subprocess.run`-shaped seam that serves common test git-setup commands in process.

A command is modelled only when every flag and piece of repo state is understood; anything else
reaches `subprocess.run` unchanged, so failures keep git's own messages and exit codes. `process_starts`
gives the same answers to tests that call `subprocess` themselves. Modelled
writes to the engine checkout are refused. `AGENT_KLABAUTER_GIT_SETUP_REAL=1` sends every call to real git.

Invariant: a fallback starts from an unchanged repo. Planning writes nothing, each file is replaced
whole, and a failure after the first replaced file raises `SetupWriteFailed` instead of running git.
"""

from __future__ import annotations

import hashlib
import locale
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import zlib
from datetime import datetime
from pathlib import Path
from typing import Any

from coordinator_core.win_portability import no_console_creationflags

from coordinator_core.testing import git_template, hub_witness

_ENGINE_CHECKOUT = Path(__file__).resolve().parents[2]

_WRITE_VERBS = frozenset({"init", "config", "add", "commit", "remote", "branch", "checkout", "symbolic-ref"})
_KWARGS = frozenset(
    {"check", "text", "input", "env", "cwd", "capture_output", "stdout", "stderr", "stdin", "timeout",
     "encoding", "errors", "universal_newlines", "creationflags", "startupinfo"}
)
_ENV_OK = re.compile(
    r"^GIT_(DIR|WORK_TREE|INDEX_FILE|(AUTHOR|COMMITTER)_(NAME|EMAIL|DATE)|CONFIG_(GLOBAL|SYSTEM|NOSYSTEM|COUNT|KEY_\d+|VALUE_\d+)"
    r"|TERMINAL_PROMPT|OPTIONAL_LOCKS|CEILING_DIRECTORIES|PAGER|EDITOR|ASKPASS|SSH.*|SSL_.*|HTTP_.*|TRACE.*|EXEC_PATH|LFS_.*|INSTALL_ROOT)$"
)
# Settings that change no file `init` writes and no answer of `config`, given for one command.
_NO_EFFECT_ON_SETUP = re.compile(r"^(user|commit|tag|gc|maintenance|credential|url|advice|protocol|http|safe|color|push|pull|fetch)\.")
_REF_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._/-]*$")
_MAX_INDEX_ENTRIES = 2000
_SAYS_NO_REPOSITORY = frozenset({"rev-parse", "add", "commit", "branch", "symbolic-ref", "ls-tree", "rev-list", "ls-files", "grep"})
# Checkouts besides the engine's that no answer writes to: the repository whose tests run.
session_checkouts: set[Path] = set()
_asked_for_git = threading.local()  # `.now` while `real_git` runs


class EngineCheckoutWriteRefused(RuntimeError):
    """A setup write resolved into the engine checkout."""


class SetupWriteFailed(RuntimeError):
    """A modelled write failed part-way; running real git now could apply the command twice."""


class _Fallback(Exception):
    """The command or repo state is not modelled; real git must answer."""


class _NoRepository(_Fallback):
    """git finds no repository at or above the folder."""


# --- public surface --------------------------------------------------------


def run(argv: Any, **kwargs: Any) -> subprocess.CompletedProcess:
    """`subprocess.run` with the common git setup commands performed in process."""
    if os.environ.get("AGENT_KLABAUTER_GIT_SETUP_REAL") != "1":
        done = _modelled(argv, kwargs)
        if done is not None:
            return done
    return subprocess.run(argv, **{**no_console_creationflags(), **kwargs})


def check_output(argv: Any, **kwargs: Any) -> Any:
    """`subprocess.check_output` over `run`."""
    if "stdout" in kwargs:
        raise ValueError("stdout argument not allowed, it will be overridden.")
    return run(argv, stdout=subprocess.PIPE, check=True, **kwargs).stdout


def call(argv: Any, **kwargs: Any) -> int:
    """`subprocess.call` over `run`."""
    return run(argv, **kwargs).returncode


def check_call(argv: Any, **kwargs: Any) -> int:
    """`subprocess.check_call` over `run`."""
    run(argv, check=True, **kwargs)
    return 0


def real_git(argv: Any, *, reason: str, **kwargs: Any) -> subprocess.CompletedProcess:
    """Always spawn: for a test whose subject is the setup command itself; `reason` says which."""
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("real_git needs a non-empty reason naming the behaviour under test")
    _asked_for_git.now = True
    try:
        return subprocess.run(argv, **{**no_console_creationflags(), **kwargs})
    finally:
        _asked_for_git.now = False


# --- command parsing -------------------------------------------------------


class _Command:
    def __init__(self, argv: Any, kwargs: dict) -> None:
        if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
            raise _Fallback
        if not all(isinstance(a, (str, os.PathLike)) for a in argv):
            raise _Fallback
        parts = [os.fspath(a) for a in argv]
        if Path(parts[0]).name.lower() not in ("git", "git.exe"):
            raise _Fallback
        self.program = parts[0]
        self.env = os.environ if kwargs.get("env") is None else kwargs["env"]
        self.cwd = Path(os.fspath(kwargs["cwd"]) if kwargs.get("cwd") is not None else os.getcwd())
        self.overrides: list[tuple[str, str]] = []
        index = 1
        while index < len(parts) and parts[index].startswith("-"):
            flag = parts[index]
            if flag == "-C" and index + 1 < len(parts):
                self.cwd = self.cwd / parts[index + 1]
            elif flag == "-c" and index + 1 < len(parts):
                name, sep, value = parts[index + 1].partition("=")
                self.overrides.append((_canonical(name), value if sep else "true"))
            elif flag in ("--no-pager", "--no-optional-locks"):
                index += 1
                continue
            else:
                # An unknown global option hides the verb; the refusal below must still see it.
                index += 2 if flag in ("--git-dir", "--work-tree", "--namespace") else 1
                self.unknown_global = True
                continue
            index += 2
        if index >= len(parts):
            raise _Fallback
        self.verb = parts[index]
        self.args = parts[index + 1 :]

    unknown_global = False
    wrote = False  # set once a ref, index, config or log file changed


def _canonical(name: str) -> str:
    """Lower-case the section and key of a dotted config name; a subsection keeps its case."""
    pieces = name.split(".")
    if len(pieces) < 2:
        return name.lower()
    return ".".join([pieces[0].lower(), *pieces[1:-1], pieces[-1].lower()])


def _is_read(command: _Command) -> bool:
    verb, args = command.verb, command.args
    if verb == "config":
        plain = [a for a in args if a not in ("--local", "--global", "--system", "-z")]
        if any(a in ("--get", "--get-all", "--get-regexp", "--list", "-l") for a in plain):
            return True
        return len(plain) == 1 and not plain[0].startswith("-")
    if verb == "remote":
        return not args or args[0] in ("-v", "get-url", "show")
    if verb == "branch":
        return not args or args[0] in ("--show-current", "--list", "-a", "-r", "-v", "-vv", "--contains", "--merged")
    if verb == "symbolic-ref":
        return len([a for a in args if not a.startswith("-")]) == 1
    return False


# --- engine checkout refusal -----------------------------------------------


def _basetemps() -> set[Path]:
    found = git_template.registered_basetemps()
    for index, arg in enumerate(sys.argv):
        if arg.startswith("--basetemp="):
            found.add(Path(arg.split("=", 1)[1]).resolve())
        elif arg == "--basetemp" and index + 1 < len(sys.argv):
            found.add(Path(sys.argv[index + 1]).resolve())
    return found


def _speaks_english(env: Any) -> bool:
    language = next((env[n] for n in ("LC_ALL", "LC_MESSAGES", "LANG") if env.get(n)), "C")
    return not env.get("LANGUAGE") and language.startswith(("C", "POSIX", "en"))


def _is_git_dir(path: Path) -> bool:
    """Whether git takes the folder `path` for a repository; a `.git` file always counts."""
    return path.is_file() or (
        os.path.lexists(path / "HEAD") and (path / "objects").is_dir() and (path / "refs").is_dir()
    )


def _discover(start: Path, env: Any) -> Path | None:
    """The nearest directory at or above `start` whose `.git` is a repository."""
    ceilings = {Path(c).resolve() for c in (env.get("GIT_CEILING_DIRECTORIES") or "").split(os.pathsep) if c}
    for directory in (start, *start.parents):
        if directory != start and directory in ceilings:
            return None
        if (directory / ".git").exists() and _is_git_dir(directory / ".git"):
            return directory
    return None


def _refuse_engine_write(command: _Command) -> None:
    for checkout in {_ENGINE_CHECKOUT.resolve(), *session_checkouts}:
        _refuse_write_in(command, checkout)


def _refuse_write_in(command: _Command, engine: Path) -> None:
    private_roots = [engine / "scratch", *_basetemps()]

    def private(path: Path) -> bool:
        return any(path != root and path.is_relative_to(root) for root in private_roots) or path in _basetemps()

    def inside(path: Path) -> bool:
        return path.is_relative_to(engine)

    if command.verb == "config" and {"--global", "--system"} & set(command.args):
        return
    env, cwd = command.env, command.cwd.resolve()
    named = [(cwd / env[k]).resolve() for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE") if env.get(k)]
    targets: list[tuple[Path, Path | None]] = []
    if command.verb == "init":
        operands = _init_operands(command.args)
        dest = (cwd / operands[-1]).resolve() if operands else cwd
        targets.append((dest, dest))
        targets.extend((p, p.parent if p.name == ".git" else p) for p in named)
    else:
        if env.get("GIT_DIR"):
            git_dir = (cwd / env["GIT_DIR"]).resolve()
            repo = git_dir.parent if git_dir.name == ".git" else git_dir
        else:
            repo = _discover(cwd, env)
        targets.append((cwd, repo))
        targets.extend((p, repo) for p in named)
    for target, repo in targets:
        if not inside(target) and not (repo is not None and inside(repo)):
            continue
        if private(target) and repo is not None and private(repo):
            continue
        raise EngineCheckoutWriteRefused(
            f"git {command.verb} refused: {target} resolves to the checkout {engine}; "
            "a test repo lives under tmp_path, or under scratch/ with its own .git"
        )


def _init_operands(args: list[str]) -> list[str]:
    operands, skip = [], False
    for arg in args:
        if skip:
            skip = False
        elif arg in ("-b", "--initial-branch", "--template", "--separate-git-dir", "--object-format"):
            skip = True
        elif not arg.startswith("-"):
            operands.append(arg)
    return operands


# --- dispatch --------------------------------------------------------------


def _modelled(argv: Any, kwargs: dict) -> subprocess.CompletedProcess | None:
    try:
        command = _Command(argv, kwargs)
    except (_Fallback, OSError, ValueError):
        return None
    if command.verb in _WRITE_VERBS and not _is_read(command):
        _refuse_engine_write(command)
    done = _performed(command, kwargs)
    if done is None or done[0] != 0:
        return None
    return _completed(argv, kwargs, done[1], done[2])


def _performed(command: _Command, kwargs: dict) -> tuple[int, str, str] | None:
    """`(exit code, stdout, stderr)` of a modelled command after its writes, or None with nothing written."""
    try:
        _require_modelled_call(command, kwargs)
        stdout, stderr, *code = _HANDLERS[command.verb](command)
    except (_Fallback, KeyError, OSError, ValueError, UnicodeError, zlib.error, struct.error) as exc:
        if isinstance(exc, _NoRepository) and command.verb in _SAYS_NO_REPOSITORY and _speaks_english(command.env):
            return 128, "", "fatal: not a git repository (or any of the parent directories): .git\n"
        if command.wrote:
            raise SetupWriteFailed(f"git {command.verb} stopped part-way in {command.cwd}: {exc!r}") from exc
        return None
    return (code[0] if code else 0), stdout, stderr


def answer(argv: Any, *, cwd: Any = None, env: Any = None) -> tuple[int, bytes, bytes] | None:
    """What git would answer to `argv` without input, its writes done, or None for real git to answer.

    For a caller that did not choose this seam: a write to the engine checkout is left to git as well.
    """
    if os.environ.get("AGENT_KLABAUTER_GIT_SETUP_REAL") == "1" or getattr(_asked_for_git, "now", False):
        return None
    kwargs = {"cwd": cwd, "env": env}
    try:
        command = _Command(argv, kwargs)
        if command.verb in _WRITE_VERBS and not _is_read(command):
            _refuse_engine_write(command)
    except (_Fallback, EngineCheckoutWriteRefused, OSError, ValueError):
        return None
    done = _performed(command, kwargs)
    return None if done is None else (done[0], done[1].encode("utf-8"), done[2].encode("utf-8"))


def _require_modelled_call(command: _Command, kwargs: dict) -> None:
    if command.unknown_global or command.verb not in _HANDLERS or not set(kwargs) <= _KWARGS:
        raise _Fallback
    if kwargs.get("input") is not None or kwargs.get("stdin") not in (None, subprocess.DEVNULL):
        raise _Fallback
    if kwargs.get("stdout") not in (None, subprocess.PIPE, subprocess.DEVNULL):
        raise _Fallback
    if kwargs.get("stderr") not in (None, subprocess.PIPE, subprocess.DEVNULL, subprocess.STDOUT):
        raise _Fallback
    if kwargs.get("capture_output") and (kwargs.get("stdout") is not None or kwargs.get("stderr") is not None):
        raise _Fallback
    if not command.cwd.is_dir():
        raise _Fallback
    for name, value in command.env.items():
        if name.startswith("GIT_") and not _ENV_OK.match(name):
            raise _Fallback
        # The hub witness's journal records what a git child starts; an answer in process starts nothing.
        if name.startswith("GIT_TRACE") and _truthy(value) and value != os.environ.get(hub_witness.FILE_ENV):
            raise _Fallback


def _completed(argv: Any, kwargs: dict, out: str, err: str) -> subprocess.CompletedProcess:
    capture = bool(kwargs.get("capture_output"))
    out_to = subprocess.PIPE if capture else kwargs.get("stdout")
    err_to = subprocess.PIPE if capture else kwargs.get("stderr")
    text = any(kwargs.get(k) for k in ("text", "encoding", "errors", "universal_newlines"))
    encoding = kwargs.get("encoding") or locale.getpreferredencoding(False)

    def shaped(value: str) -> Any:
        data = value.encode("utf-8")
        return data.decode(encoding, kwargs.get("errors") or "strict") if text else data

    if err_to == subprocess.STDOUT:
        out, err = err + out, ""
    for target, value, fd in ((out_to, out, 1), (err_to, err, 2)):
        if target is None and value:
            os.write(fd, value.encode("utf-8"))
    return subprocess.CompletedProcess(
        argv,
        0,
        shaped(out) if out_to == subprocess.PIPE else None,
        shaped(err) if err_to == subprocess.PIPE else None,
    )


# --- config ----------------------------------------------------------------

_SECTION = re.compile(r'^\[\s*([A-Za-z0-9.-]+)(?:\s+"((?:[^"\\]|\\.)*)")?\s*\]\s*(?:[#;].*)?$')
_ENTRY = re.compile(r"^([A-Za-z][A-Za-z0-9-]*)\s*(?:=\s*(.*))?$")


def _unquote(raw: str) -> str:
    out, quoted, index, keep = [], False, 0, 0
    while index < len(raw):
        char = raw[index]
        if char == "\\":
            index += 1
            if index >= len(raw):
                raise _Fallback
            out.append({"n": "\n", "t": "\t", "b": "\b", '"': '"', "\\": "\\"}[raw[index]])
            keep = len(out)
        elif char == '"':
            quoted = not quoted
            keep = len(out)
        elif char in "#;" and not quoted:
            break
        else:
            out.append(char)
            if quoted or not char.isspace():
                keep = len(out)
        index += 1
    return "".join(out[:keep])


def _parse_config(text: str) -> list[tuple[str, str, int]]:
    """`(canonical name, value, line index)` for every entry; section headers yield name `[sect`."""
    entries: list[tuple[str, str, int]] = []
    prefix = None
    for number, line in enumerate(text.split("\n")):
        stripped = line.strip()
        if not stripped or stripped[0] in "#;":
            continue
        header = _SECTION.match(stripped)
        if header:
            prefix = header[1].lower()
            if header[2] is not None:
                prefix += "." + re.sub(r"\\(.)", r"\1", header[2])
            entries.append(("[" + prefix, "", number))
            continue
        entry = _ENTRY.match(stripped)
        if not entry or prefix is None:
            raise _Fallback
        value = "true" if entry[2] is None else _unquote(entry[2])
        entries.append((f"{prefix}.{entry[1].lower()}", value, number))
    return entries


def _read_text(path: Path) -> str:
    return path.read_bytes().decode("utf-8")


def _replace_file(command: _Command, path: Path, data: bytes) -> None:
    """Swap in `data` through git's own `<name>.lock`; a failure leaves `path` as it was and no lock."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_name(path.name + ".lock")
    with lock.open("xb") as handle:
        try:
            handle.write(data)
            handle.close()
            os.replace(lock, path)
        except BaseException:
            handle.close()
            lock.unlink(missing_ok=True)
            raise
    command.wrote = True


def _write_text(command: _Command, path: Path, text: str) -> None:
    _replace_file(command, path, text.encode("utf-8"))


def _format_value(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\t", "\\t")
    if value != value.strip() or any(c in value for c in "#;"):
        return f'"{escaped}"'
    return escaped


def _truthy(value: str | None) -> bool:
    return value is not None and value.lower() not in ("false", "no", "off", "0", "")


# --- repo state ------------------------------------------------------------


def _env_config(env: Any) -> list[tuple[str, str]]:
    return [
        (_canonical(env[f"GIT_CONFIG_KEY_{number}"]), env[f"GIT_CONFIG_VALUE_{number}"])
        for number in range(int(env.get("GIT_CONFIG_COUNT") or 0))
    ]


class _Repo:
    """A plain non-bare repo whose every relevant setting the seam understands."""

    def __init__(self, command: _Command) -> None:
        env, cwd = command.env, command.cwd.resolve()
        if env.get("GIT_DIR"):
            self.git_dir = (cwd / env["GIT_DIR"]).resolve()
            self.work_tree = (cwd / env["GIT_WORK_TREE"]).resolve() if env.get("GIT_WORK_TREE") else cwd
        else:
            root = _discover(cwd, env)
            if env.get("GIT_WORK_TREE") or env.get("GIT_CEILING_DIRECTORIES"):
                raise _Fallback
            if root is None:
                # git stops at another file system or a bare repository, and says so in other words.
                if any(os.stat(d).st_dev != os.stat(cwd).st_dev or _is_git_dir(d) for d in (cwd, *cwd.parents)):
                    raise _Fallback
                raise _NoRepository
            self.git_dir, self.work_tree = root / ".git", root
        if not (self.git_dir.is_dir() and (self.git_dir / "HEAD").is_file() and (self.git_dir / "objects").is_dir()):
            raise _Fallback
        if not cwd.is_relative_to(self.work_tree):
            raise _Fallback
        self.cwd = cwd
        self.command = command
        self.index_path = (cwd / env["GIT_INDEX_FILE"]).resolve() if env.get("GIT_INDEX_FILE") else self.git_dir / "index"
        self.local = [(n, v) for n, v, _ in _parse_config(_read_text(self.git_dir / "config")) if n[0] != "["]
        extra = _env_config(env)
        shared = git_template.effective_config(env, command.program)
        self.merged = [*shared, *self.local, *extra, *command.overrides]
        self.config = dict(self.merged)
        self.chosen = dict([*self.local, *extra, *command.overrides])  # what is not the box's own setting
        names = set(self.config)
        if any(n.startswith(("include.", "includeif.", "extensions.", "author.", "committer.")) for n in names):
            raise _Fallback
        if names & {"core.worktree", "core.sharedrepository"} or self.config.get("core.repositoryformatversion", "0") != "0":
            raise _Fallback
        if _truthy(self.config.get("core.bare")):
            raise _Fallback

    def require_plain_state(self) -> None:
        """Refuse to model a write when anything could rewrite content or run code."""
        config = self.config
        if set(config) & {"core.hookspath", "core.excludesfile", "core.attributesfile", "core.safecrlf"}:
            raise _Fallback
        if config.get("index.version", "2") != "2" or _truthy(config.get("core.splitindex")) or _truthy(config.get("feature.manyfiles")):
            raise _Fallback
        for name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply",
                     "index.lock", "info/attributes", "objects/info/alternates"):
            if (self.git_dir / name).exists():
                raise _Fallback
        hooks = self.git_dir / "hooks"
        if hooks.is_dir() and any(not p.name.endswith(".sample") for p in hooks.iterdir()):
            raise _Fallback
        exclude = self.git_dir / "info" / "exclude"
        if exclude.is_file() and any(
            line.strip() and not line.startswith("#") for line in _read_text(exclude).splitlines()
        ):
            raise _Fallback
        env = self.command.env
        home = env.get("HOME") or env.get("USERPROFILE") or ""
        xdg = env.get("XDG_CONFIG_HOME") or (os.path.join(home, ".config") if home else "")
        if xdg and any((Path(xdg) / "git" / name).is_file() for name in ("ignore", "attributes")):
            raise _Fallback

    # refs

    def head_ref(self) -> str | None:
        head = _read_text(self.git_dir / "HEAD").strip()
        return head[5:] if head.startswith("ref: ") else None

    def resolve_ref(self, ref: str) -> str | None:
        path = self.git_dir / ref
        if path.is_file():
            value = _read_text(path).strip()
            if not re.fullmatch(r"[0-9a-f]{40}", value):
                raise _Fallback
            return value
        packed = self.git_dir / "packed-refs"
        if packed.is_file():
            for line in _read_text(packed).splitlines():
                sha, _, name = line.partition(" ")
                if name == ref:
                    return sha
        return None

    def head_sha(self) -> str | None:
        ref = self.head_ref()
        if ref is not None:
            return self.resolve_ref(ref)
        value = _read_text(self.git_dir / "HEAD").strip()
        if not re.fullmatch(r"[0-9a-f]{40}", value):
            raise _Fallback
        return value

    def check_new_ref(self, ref: str) -> None:
        name = ref.split("/", 2)[-1]
        if not _REF_NAME.match(name) or ".." in name or "//" in name or name.endswith(("/", ".", ".lock")):
            raise _Fallback
        if any(piece.startswith(".") or piece.endswith(".lock") for piece in name.split("/")) or name == "HEAD":
            raise _Fallback
        packed = self.git_dir / "packed-refs"
        if packed.is_file():
            raise _Fallback
        path = self.git_dir / ref
        if path.exists() or any(p.is_file() for p in path.parents if p.is_relative_to(self.git_dir / "refs")):
            raise _Fallback

    def log_ref(self, names: list[str], old: str | None, new: str, ident: str, message: str) -> None:
        if not _truthy(self.config.get("core.logallrefupdates", "true")):
            return
        tail = f"\t{message}" if message else ""
        line = f"{old or '0' * 40} {new} {ident}{tail}\n".encode("utf-8")
        for name in names:
            path = self.git_dir / "logs" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("ab") as handle:
                handle.write(line)
            self.command.wrote = True

    # objects

    def write_object(self, kind: str, data: bytes) -> str:
        store = f"{kind} {len(data)}\0".encode() + data
        sha = hashlib.sha1(store).hexdigest()
        path = self.git_dir / "objects" / sha[:2] / sha[2:]
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            temp = path.parent / f"tmp_obj_{os.getpid()}_{sha[2:10]}"
            temp.write_bytes(zlib.compress(store, 1))
            os.chmod(temp, 0o444)
            os.replace(temp, path)
        return sha

    def read_object(self, sha: str) -> tuple[str, bytes]:
        """`(kind, content)` of a loose object; a packed or absent one is for git."""
        path = self.git_dir / "objects" / sha[:2] / sha[2:]
        if not path.is_file():
            raise _Fallback
        head, _, body = zlib.decompress(path.read_bytes()).partition(b"\0")
        return head.split(b" ")[0].decode("ascii"), body

    def read_commit_tree(self, sha: str) -> str:
        kind, body = self.read_object(sha)
        if kind != "commit" or not body.startswith(b"tree "):
            raise _Fallback
        return body[5:45].decode("ascii")

    def tree_entry(self, tree: str, path: str) -> tuple[int, str] | None:
        """`(mode, sha)` at `path` below `tree`, or None when there is none."""
        mode, sha = 0o40000, tree
        for part in path.split("/"):
            if mode != 0o40000:
                return None
            found = {name: (m, s) for m, name, s in _tree_rows(self.read_object(sha)[1])}.get(part.encode("utf-8"))
            if found is None:
                return None
            mode, sha = found
        return mode, sha

    def resolve(self, revision: str) -> str | None:
        """The object a simple revision names; None when it names nothing."""
        base, colon, path = revision.partition(":")
        if colon:
            if path.startswith("./") and self.cwd == self.work_tree:
                path = path[2:]
            if not base or not path or path.startswith((".", "/")) or path.endswith("/") or "//" in path:
                raise _Fallback
            commit = self.resolve(base)
            found = self.tree_entry(self.read_commit_tree(commit), path) if commit else None
            return found[1] if found else None
        match = re.fullmatch(r"([A-Za-z0-9_][A-Za-z0-9_./-]*?)((?:~\d*|\^)*)(\^\{(?:commit|tree)\})?", base)
        if match is None or ".." in base or "@" in base:
            raise _Fallback
        name, steps, peel = match.groups()
        sha = self._named(name)
        if sha is None:
            return None
        for step in re.findall(r"~\d*|\^", steps):
            for _ in range(1 if step in ("^", "~") else int(step[1:])):
                parent = re.match(rb"tree [0-9a-f]{40}\nparent ([0-9a-f]{40})\n", self.read_object(sha)[1])
                if parent is None:
                    return None
                sha = parent[1].decode("ascii")
        if peel == "^{tree}":
            return self.read_commit_tree(sha)
        # HEAD names a commit without a look at the object, which a clone may hold packed.
        if peel and base != "HEAD^{commit}" and self.read_object(sha)[0] != "commit":
            raise _Fallback
        return sha

    def _named(self, name: str) -> str | None:
        if name == "HEAD":
            return self.head_sha()
        if re.fullmatch(r"[0-9a-f]{40}", name):
            return name
        if re.fullmatch(r"[0-9a-f]{4,39}", name) or (self.git_dir / name).is_file():
            raise _Fallback  # an abbreviated object name, or a file such as FETCH_HEAD
        if name.startswith("refs/"):
            return self.resolve_ref(name)
        found = [f for f in map(self.resolve_ref, (f"refs/tags/{name}", f"refs/heads/{name}", f"refs/remotes/{name}")) if f]
        if len(found) > 1 or (found and self.resolve_ref(f"refs/tags/{name}")):
            raise _Fallback  # ambiguous, or a tag that may be an object of its own
        return found[0] if found else None

    # identity

    def identity(self, role: str) -> str:
        env = self.command.env
        name = env.get(f"GIT_{role}_NAME", self.config.get("user.name"))
        email = env.get(f"GIT_{role}_EMAIL", self.config.get("user.email"))
        for value in (name, email):
            if not value or any(c in value for c in "<>\n") or value != value.strip(" .,:;\"'\\\t"):
                raise _Fallback
        return f"{name} <{email}> {_git_date(env.get(f'GIT_{role}_DATE'))}"


def _git_date(raw: str | None) -> str:
    if raw is None:
        now = int(time.time())
        offset = time.localtime(now).tm_gmtoff // 60
        sign = "-" if offset < 0 else "+"
        return f"{now} {sign}{abs(offset) // 60:02d}{abs(offset) % 60:02d}"
    match = re.fullmatch(r"@?(\d{9,}) ([+-]\d{4})", raw)
    if match:
        return f"{match[1]} {match[2]}"
    iso = re.fullmatch(r"(\d{4}-\d\d-\d\d)[T ](\d{2}:\d{2}:\d{2}) ?(Z|[+-]\d{2}:?\d{2})", raw)
    if not iso:
        raise _Fallback
    zone = "+0000" if iso[3] == "Z" else iso[3].replace(":", "")
    stamp = datetime.strptime(f"{iso[1]} {iso[2]} {zone}", "%Y-%m-%d %H:%M:%S %z")
    return f"{int(stamp.timestamp())} {zone}"


# --- index -----------------------------------------------------------------


class _Entry:
    __slots__ = ("stat", "mode", "sha")

    def __init__(self, stat: tuple, mode: int, sha: str) -> None:
        self.stat, self.mode, self.sha = stat, mode, sha


def _read_index(repo: _Repo) -> dict[bytes, _Entry]:
    if not repo.index_path.exists():
        return {}
    data = repo.index_path.read_bytes()
    signature, version, count = struct.unpack(">4sII", data[:12])
    if signature != b"DIRC" or version != 2 or count > _MAX_INDEX_ENTRIES:
        raise _Fallback
    entries: dict[bytes, _Entry] = {}
    offset = 12
    for _ in range(count):
        fields = struct.unpack(">10I20sH", data[offset : offset + 62])
        flags = fields[11]
        if flags & 0xF000:
            raise _Fallback
        end = data.index(b"\0", offset + 62)
        name = data[offset + 62 : end]
        mode = fields[6]
        if mode not in (0o100644, 0o100755):
            raise _Fallback
        entries[name] = _Entry(fields[:6] + fields[7:10], mode, fields[10].hex())
        offset += (62 + len(name) + 8) // 8 * 8
    while offset < len(data) - 20:
        signature, size = struct.unpack(">4sI", data[offset : offset + 8])
        # Upper-case extensions are optional caches; `link` (split index) and `sdir` are required.
        if not b"A" <= signature[:1] <= b"Z":
            raise _Fallback
        offset += 8 + size
    return entries


def _write_index(repo: _Repo, entries: dict[bytes, _Entry]) -> None:
    out = [struct.pack(">4sII", b"DIRC", 2, len(entries))]
    for name in sorted(entries):
        entry = entries[name]
        stat = entry.stat
        head = struct.pack(
            ">10I20sH", *stat[:6], entry.mode, *stat[6:9], bytes.fromhex(entry.sha), min(len(name), 0xFFF)
        )
        out.append(head + name + b"\0" * (8 - (len(head) + len(name)) % 8))
    data = b"".join(out)
    _replace_file(repo.command, repo.index_path, data + hashlib.sha1(data).digest())


def _stat_fields(info: os.stat_result) -> tuple:
    """ctime s/ns, mtime s/ns, dev, ino, uid, gid, size as git records them."""
    windows = os.name == "nt"
    ctime = getattr(info, "st_birthtime_ns", info.st_ctime_ns) if windows else info.st_ctime_ns
    fields = (
        *divmod(ctime, 1_000_000_000),
        *divmod(info.st_mtime_ns, 1_000_000_000),
        0 if windows else info.st_dev,
        0 if windows else info.st_ino,
        0 if windows else info.st_uid,
        0 if windows else info.st_gid,
        info.st_size,
    )
    return tuple(value & 0xFFFFFFFF for value in fields)


_IGNORE_LINE = re.compile(r"(/?)((?:[A-Za-z0-9_.@+=~ -]|\*(?!\*)|\?)+)(/?)")


def _ignore_rules(repo: _Repo, directory: Path) -> list[tuple[bool, re.Pattern, bool]]:
    """`(only in this folder, name, only folders)` of each line of a `.gitignore` that names one path component."""
    path = directory / ".gitignore"
    if not os.path.lexists(path):
        return []
    rules = []
    case = re.IGNORECASE if _truthy(repo.config.get("core.ignorecase")) else 0
    for line in _read_text(path).splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        match = _IGNORE_LINE.fullmatch(line)
        if match is None or line != line.strip() or path.is_symlink():
            raise _Fallback
        name = re.escape(match[2]).replace(r"\*", ".*").replace(r"\?", ".")
        rules.append((bool(match[1]), re.compile(name, re.DOTALL | case), bool(match[3])))
    return rules


def _is_ignored(name: str, is_folder: bool, directory: Path, rules: list[tuple[Path, list]]) -> bool:
    return any(
        pattern.fullmatch(name) and (is_folder or not folders) and (directory == where or not here)
        for where, listed in rules
        for here, pattern, folders in listed
    )


def _walk_worktree(repo: _Repo, start: Path, entries: dict[bytes, _Entry]) -> list[Path]:
    """The files below `start` that git looks at: every tracked one, and the others that no rule ignores."""
    found: list[Path] = []
    above = [(d, _ignore_rules(repo, d)) for d in start.parents if d.is_relative_to(repo.work_tree)]
    pending = [(start, above, False)]
    seen = 0
    while pending:
        directory, rules, ignored = pending.pop()
        rules = [*rules, (directory, _ignore_rules(repo, directory))]
        with os.scandir(directory) as listing:
            for item in listing:
                if item.name.lower() == ".git":
                    if directory != repo.work_tree:
                        raise _Fallback
                    continue
                if item.is_symlink() or item.name == ".gitattributes":
                    raise _Fallback
                seen += 1
                folder = item.is_dir()
                skip = ignored or _is_ignored(item.name, folder, directory, rules)
                if folder:
                    pending.append((Path(item.path), rules, skip))
                elif not skip or _index_name(repo, Path(item.path)) in entries:
                    found.append(Path(item.path))
        if seen > _MAX_INDEX_ENTRIES:
            raise _Fallback
    return found


def _require_named_path_counts(repo: _Repo, path: Path, tracked: bool) -> None:
    """A path given by name is still subject to ignore and attribute files above it."""
    inside = [d for d in path.parents if d.is_relative_to(repo.work_tree)]
    if any((d / ".gitattributes").exists() or (d != repo.work_tree and (d / ".git").exists()) for d in inside):
        raise _Fallback
    if tracked:
        return
    rules = [(d, _ignore_rules(repo, d)) for d in inside]
    for part in [path, *path.parents]:
        if part == repo.work_tree or not part.is_relative_to(repo.work_tree):
            return
        reach = [(d, listed) for d, listed in rules if part.is_relative_to(d) and part != d]
        if _is_ignored(part.name, part.is_dir(), part.parent, reach):
            raise _Fallback


def _index_name(repo: _Repo, path: Path) -> bytes:
    name = path.relative_to(repo.work_tree).as_posix()
    if sys.platform == "darwin" and not name.isascii():
        raise _Fallback
    return name.encode("utf-8")


def _stage(repo: _Repo, entries: dict[bytes, _Entry], path: Path, blobs: list[bytes]) -> None:
    info = os.lstat(path)
    data = path.read_bytes()
    if b"\r" in data and repo.config.get("core.autocrlf", "false").lower() != "false":
        raise _Fallback
    if "core.eol" in repo.config and b"\r" in data:
        raise _Fallback
    name = _index_name(repo, path)
    if _truthy(repo.config.get("core.ignorecase")) and name not in entries:
        folded = name.lower()
        if any(other.lower() == folded for other in entries):
            raise _Fallback
    parts = name.split(b"/")
    if any(b"/".join(parts[:i]) in entries for i in range(1, len(parts))):
        raise _Fallback
    if name not in entries and any(other.startswith(name + b"/") for other in entries):
        raise _Fallback
    if _truthy(repo.config.get("core.filemode", "true")) and os.name != "nt":
        mode = 0o100755 if info.st_mode & 0o100 else 0o100644
    else:
        mode = entries[name].mode if name in entries else 0o100644
    sha = hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()
    blobs.append(data)
    entries[name] = _Entry(_stat_fields(info), mode, sha)


def _tree_rows(data: bytes) -> list[tuple[int, bytes, str]]:
    """`(mode, name, sha)` of each entry of a tree object."""
    rows = []
    while data:
        head, _, rest = data.partition(b"\0")
        mode, _, name = head.partition(b" ")
        rows.append((int(mode, 8), name, rest[:20].hex()))
        data = rest[20:]
    return rows


def _build_tree(entries: dict[bytes, _Entry], objects: list[tuple[str, bytes]]) -> str:
    root: dict = {}
    for name, entry in entries.items():
        node = root
        *folders, leaf = name.split(b"/")
        for folder in folders:
            node = node.setdefault(folder, {})
        node[leaf] = entry

    def emit(node: dict) -> str:
        rows = []
        for name, value in node.items():
            if isinstance(value, dict):
                rows.append((name + b"/", b"40000 " + name + b"\0" + bytes.fromhex(emit(value))))
            else:
                rows.append((name, f"{value.mode:o} ".encode() + name + b"\0" + bytes.fromhex(value.sha)))
        data = b"".join(row for _, row in sorted(rows))
        objects.append(("tree", data))
        return hashlib.sha1(f"tree {len(data)}\0".encode() + data).hexdigest()

    return emit(root)


# --- verbs: each returns (stdout, stderr) ----------------------------------


def _verb_init(command: _Command) -> tuple[str, str]:
    quiet = bare = False
    branch = None
    operands: list[str] = []
    args = iter(command.args)
    for arg in args:
        if arg in ("-q", "--quiet"):
            quiet = True
        elif arg == "--bare":
            bare = True
        elif arg in ("-b", "--initial-branch"):
            branch = next(args, None)
            if branch is None:
                raise _Fallback
        elif arg.startswith("--initial-branch="):
            branch = arg.split("=", 1)[1]
        elif arg.startswith("-"):
            raise _Fallback
        else:
            operands.append(arg)
    if len(operands) > 1 or command.env.get("GIT_INDEX_FILE"):
        raise _Fallback
    env = command.env
    for name, value in [*_env_config(env), *command.overrides]:
        if name == "init.defaultbranch":
            branch = branch if branch is not None else value
        elif not _NO_EFFECT_ON_SETUP.match(name):
            raise _Fallback
    cwd = command.cwd.resolve()
    dest = (cwd / operands[0]).resolve() if operands else cwd
    target = dest if bare else dest / ".git"
    if env.get("GIT_DIR"):
        if bare or (cwd / env["GIT_DIR"]).resolve() != target:
            raise _Fallback
    if env.get("GIT_WORK_TREE") and (bare or (cwd / env["GIT_WORK_TREE"]).resolve() != dest):
        raise _Fallback
    if (dest / ".git").exists() or (bare and dest.is_dir() and any(dest.iterdir())):
        raise _Fallback
    if branch is not None and (not _REF_NAME.match(branch) or ".." in branch or branch.endswith(("/", ".", ".lock"))):
        raise _Fallback
    if dest.exists() and not dest.is_dir():
        raise _Fallback
    template = git_template.template_for(env, command.program) / ("bare" if bare else "work")
    dest.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copytree(template if bare else template / ".git", target, dirs_exist_ok=True)
        if branch is not None:
            _write_text(command, target / "HEAD", f"ref: refs/heads/{branch}\n")
    except OSError:
        command.wrote = True
        # `target` was absent or empty before the copy, so all of it is ours to remove.
        for left in list(target.iterdir()) if target.is_dir() else []:
            shutil.rmtree(left) if left.is_dir() else left.unlink()
        if not bare and target.is_dir():
            target.rmdir()
        command.wrote = False
        raise
    message = "" if quiet else f"Initialized empty Git repository in {target.as_posix()}/\n"
    return message, ""


def _verb_config(command: _Command) -> tuple[str, str]:
    args = list(command.args)
    local = "--local" in args
    get = "--get" in args
    args = [a for a in args if a not in ("--local", "--get")]
    if not args or len(args) > 2 or any(a.startswith("-") for a in args[:1]) or (get and len(args) != 1):
        raise _Fallback
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]*(\.[^\n]+)?\.[A-Za-z][A-Za-z0-9-]*", args[0]):
        raise _Fallback
    name = _canonical(args[0])
    try:
        repo = _Repo(command)
    except _NoRepository:
        if len(args) != 1 or local:
            raise
        outside = [*git_template.effective_config(command.env, command.program), *_env_config(command.env), *command.overrides]
        if any(n.startswith(("include.", "includeif.")) for n, _ in outside):
            raise
        values = [v for n, v in outside if n == name]
        return (values[-1] + "\n", "") if values else ("", "", 1)
    if len(args) == 1:
        values = [v for n, v in (repo.local if local else repo.merged) if n == name]
        if not values:
            return "", "", 1
        return values[-1] + "\n", ""
    value = args[1]
    path = repo.git_dir / "config"
    text = _read_text(path)
    if "\r" in text or (repo.git_dir / "config.lock").exists():
        raise _Fallback
    entries = _parse_config(text)
    matches = [number for n, _, number in entries if n == name]
    if len(matches) > 1:
        raise _Fallback
    lines = text.split("\n")
    section, _, key = args[0].rpartition(".")
    line = f"\t{key} = {_format_value(value)}"
    if matches:
        if lines[matches[0]].lstrip().startswith("["):
            raise _Fallback
        lines[matches[0]] = line
    else:
        wanted = "[" + name.rpartition(".")[0]
        last = None
        current = None
        for n, _, number in entries:
            if n.startswith("["):
                current = n
            if current == wanted:
                last = number
        if last is not None:
            lines.insert(last + 1, line)
        else:
            head, _, sub = section.partition(".")
            quoted = sub.replace("\\", "\\\\").replace('"', '\\"')
            header = f'[{head} "{quoted}"]' if sub else f"[{head}]"
            if lines and lines[-1] == "":
                lines.pop()
            lines += [header, line, ""]
    _write_text(command, path, "\n".join(lines))
    return "", ""


def _verb_add(command: _Command) -> tuple[str, str]:
    every = False
    paths: list[str] = []
    literal = False
    for arg in command.args:
        if not literal and arg in ("-A", "--all"):
            every = True
        elif not literal and arg == "--":
            literal = True
        elif not literal and arg.startswith("-"):
            raise _Fallback
        elif not arg or arg.startswith(":") or any(c in arg for c in "*?[\\" if not (c == "\\" and os.name == "nt")):
            raise _Fallback
        else:
            paths.append(arg)
    if not paths and not every:
        raise _Fallback
    repo = _Repo(command)
    repo.require_plain_state()
    entries = _read_index(repo)
    blobs: list[bytes] = []
    for spec in paths or [str(repo.work_tree)]:
        path = Path(os.path.normpath(repo.cwd / spec))
        if not path.is_relative_to(repo.work_tree) or path.is_relative_to(repo.git_dir):
            raise _Fallback
        if path.exists() and path.resolve() != path:
            raise _Fallback
        prefix = b"" if path == repo.work_tree else _index_name(repo, path)
        _require_named_path_counts(repo, path, prefix in entries)
        if path.is_dir():
            present = _walk_worktree(repo, path, entries)
        elif path.is_file():
            if spec.endswith(("/", os.sep)):
                raise _Fallback
            present = [path]
        else:
            present = []
            if not any(n == prefix or n.startswith(prefix + b"/") for n in entries):
                raise _Fallback
        for name in [n for n in entries if not prefix or n == prefix or n.startswith(prefix + b"/")]:
            if not (repo.work_tree / name.decode("utf-8")).is_file():
                del entries[name]
        for file in present:
            _stage(repo, entries, file, blobs)
    for data in blobs:
        repo.write_object("blob", data)
    _write_index(repo, entries)
    return "", ""


def _cleanup_message(messages: list[str]) -> str:
    lines: list[str] = []
    for line in "\n\n".join(messages).split("\n"):
        line = line.rstrip()
        if line or (lines and lines[-1]):
            lines.append(line)
    while lines and not lines[-1]:
        lines.pop()
    if not lines:
        raise _Fallback
    return "\n".join(lines) + "\n"


def _verb_commit(command: _Command) -> tuple[str, str]:
    quiet = allow_empty = stage_tracked = False
    messages: list[str] = []
    args = iter(command.args)
    for arg in args:
        if arg in ("-q", "--quiet"):
            quiet = True
        elif arg == "--allow-empty":
            allow_empty = True
        elif arg in ("-a", "--all"):
            stage_tracked = True
        elif arg in ("-m", "--message", "-qm", "-am"):
            quiet = quiet or arg == "-qm"
            stage_tracked = stage_tracked or arg == "-am"
            value = next(args, None)
            if value is None:
                raise _Fallback
            messages.append(value)
        elif arg.startswith("--message="):
            messages.append(arg.split("=", 1)[1])
        else:
            raise _Fallback
    if not messages:
        raise _Fallback
    repo = _Repo(command)
    repo.require_plain_state()
    # A box that signs its owner's commits does not make a test's commit another one.
    if _truthy(repo.chosen.get("commit.gpgsign")) or "user.signingkey" in repo.chosen:
        raise _Fallback
    if set(repo.config) & {"commit.cleanup", "i18n.commitencoding"}:
        raise _Fallback
    message = _cleanup_message(messages)
    ref = repo.head_ref()
    if ref is not None and not ref.startswith("refs/heads/"):
        raise _Fallback
    parent = repo.head_sha()
    entries = _read_index(repo)
    blobs: list[bytes] = []
    if stage_tracked:
        for name in list(entries):
            path = repo.work_tree / name.decode("utf-8")
            if path.is_file():
                _require_named_path_counts(repo, path, True)
                _stage(repo, entries, path, blobs)
            else:
                del entries[name]
    objects: list[tuple[str, bytes]] = []
    tree = _build_tree(entries, objects)
    previous = repo.read_commit_tree(parent) if parent else None
    empty = tree == previous if parent else not entries
    if empty and not allow_empty:
        raise _Fallback
    author, committer = repo.identity("AUTHOR"), repo.identity("COMMITTER")
    header = f"tree {tree}\n" + (f"parent {parent}\n" if parent else "")
    body = f"{header}author {author}\ncommitter {committer}\n\n{message}".encode("utf-8")
    for data in blobs:
        repo.write_object("blob", data)
    for kind, data in objects:
        repo.write_object(kind, data)
    sha = repo.write_object("commit", body)
    if stage_tracked:
        _write_index(repo, entries)
    _write_text(command, repo.git_dir / (ref or "HEAD"), sha + "\n")
    subject = " ".join(message.rstrip("\n").split("\n\n")[0].split("\n"))
    action = "commit" if parent else "commit (initial)"
    repo.log_ref(["HEAD", ref] if ref else ["HEAD"], parent, sha, committer, f"{action}: {subject}")
    if quiet:
        return "", ""
    where = ref[len("refs/heads/") :] if ref else "detached HEAD"
    root = "" if parent else " (root-commit)"
    return f"[{where}{root} {sha[:7]}] {subject}\n", ""


def _verb_remote(command: _Command) -> tuple[str, str]:
    if len(command.args) != 3 or command.args[0] != "add":
        raise _Fallback
    _, name, url = command.args
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]*", name) or url.startswith("-") or "\n" in url:
        raise _Fallback
    repo = _Repo(command)
    if any(n.startswith(f"remote.{name}.") for n in repo.config):
        raise _Fallback
    path = repo.git_dir / "config"
    text = _read_text(path)
    if "\r" in text or f'[remote "{name}"]' in text:
        raise _Fallback
    block = f'[remote "{name}"]\n\turl = {_format_value(url)}\n\tfetch = +refs/heads/*:refs/remotes/{name}/*\n'
    _write_text(command, path, text + ("" if text.endswith("\n") else "\n") + block)
    return "", ""


def _create_branch(repo: _Repo, name: str) -> tuple[str, str]:
    """Point `refs/heads/<name>` at HEAD; returns `(ref, sha)`."""
    ref = f"refs/heads/{name}"
    repo.check_new_ref(ref)
    sha = repo.head_sha()
    if sha is None:
        raise _Fallback
    source = (repo.head_ref() or "HEAD").removeprefix("refs/heads/")
    ident = repo.identity("COMMITTER")
    _write_text(repo.command, repo.git_dir / ref, sha + "\n")
    repo.log_ref([ref], None, sha, ident, f"branch: Created from {source}")
    return ref, sha


def _verb_branch(command: _Command) -> tuple[str, str]:
    args = command.args
    if not (len(args) == 1 or (len(args) == 2 and args[1] == "HEAD")) or args[0].startswith("-"):
        raise _Fallback
    repo = _Repo(command)
    repo.require_plain_state()
    _create_branch(repo, args[0])
    return "", ""


def _is_clean(repo: _Repo, sha: str) -> bool:
    """True when index and tracked files equal HEAD, so a checkout has no local changes to list."""
    entries = _read_index(repo)
    if _build_tree(entries, []) != repo.read_commit_tree(sha):
        return False
    for name, entry in entries.items():
        path = repo.work_tree / name.decode("utf-8")
        if not path.is_file():
            return False
        data = path.read_bytes()
        if hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest() != entry.sha:
            return False
    return True


def _verb_checkout(command: _Command) -> tuple[str, str]:
    args = [a for a in command.args if a != "-q"]
    quiet = len(args) != len(command.args)
    if len(args) != 2 or args[0] != "-b" or args[1].startswith("-"):
        raise _Fallback
    repo = _Repo(command)
    repo.require_plain_state()
    sha = repo.head_sha()
    if sha is None or (not quiet and not _is_clean(repo, sha)):
        raise _Fallback
    before = (repo.head_ref() or sha).removeprefix("refs/heads/")
    ref, _ = _create_branch(repo, args[1])
    _write_text(command, repo.git_dir / "HEAD", f"ref: {ref}\n")
    repo.log_ref(["HEAD"], sha, sha, repo.identity("COMMITTER"), f"checkout: moving from {before} to {args[1]}")
    return "", "" if quiet else f"Switched to a new branch '{args[1]}'\n"


def _verb_symbolic_ref(command: _Command) -> tuple[str, str]:
    args = command.args
    if not 1 <= len(args) <= 2 or args[0] != "HEAD":
        raise _Fallback
    repo = _Repo(command)
    if len(args) == 1:
        ref = repo.head_ref()
        if ref is None:
            raise _Fallback
        return ref + "\n", ""
    ref = args[1]
    if not ref.startswith("refs/heads/") or not _REF_NAME.match(ref) or ".." in ref or ref.endswith(("/", ".lock")):
        raise _Fallback
    old, new = repo.head_sha(), repo.resolve_ref(ref)
    ident = repo.identity("COMMITTER") if old and new else ""
    _write_text(command, repo.git_dir / "HEAD", f"ref: {ref}\n")
    if old and new:
        repo.log_ref(["HEAD"], old, new, ident, "")
    return "", ""


def _verb_rev_parse(command: _Command) -> tuple:
    repo = _Repo(command)
    verify = quiet = abbrev = False
    lines: list[str] = []
    for arg in command.args:
        if arg == "--verify":
            verify = True
        elif arg in ("-q", "--quiet"):
            quiet = True
        elif arg == "--abbrev-ref":
            abbrev = True
        elif arg == "--show-toplevel":
            lines.append(repo.work_tree.as_posix())
        elif arg == "--show-prefix":
            inside = repo.cwd.relative_to(repo.work_tree).as_posix()
            lines.append("" if inside == "." else inside + "/")
        elif arg == "--is-inside-work-tree":
            lines.append("true")
        elif arg == "--absolute-git-dir":
            lines.append(repo.git_dir.as_posix())
        elif arg in ("--git-dir", "--git-common-dir") and repo.cwd == repo.work_tree and not command.env.get("GIT_DIR"):
            lines.append(".git")
        elif arg.startswith("-"):
            raise _Fallback
        elif abbrev:
            if arg != "HEAD" or len(command.args) != 2 or repo.head_sha() is None:
                raise _Fallback
            ref = repo.head_ref() or "refs/heads/HEAD"
            if not ref.startswith("refs/heads/"):
                raise _Fallback
            lines.append(ref[len("refs/heads/") :])
        else:
            found = repo.resolve(arg)
            if found is None:
                if verify and quiet and not lines:
                    return "", "", 1
                raise _Fallback
            lines.append(found)
    if not lines or (verify and len([a for a in command.args if not a.startswith("-")]) != 1):
        raise _Fallback
    return "".join(line + "\n" for line in lines), ""


def _split_reading(command: _Command, allowed: dict[str, str]) -> tuple[set[str], list[str]]:
    """The meanings of the options before `--`, and the operands; an option not in `allowed` is for git."""
    options: set[str] = set()
    operands: list[str] = []
    args = list(command.args)
    while args:
        arg = args.pop(0)
        if arg == "--":
            operands += args
            break
        if arg.startswith("-"):
            if arg not in allowed:
                raise _Fallback
            options.add(allowed[arg])
        else:
            operands.append(arg)
    return options, operands


def _under(repo: _Repo, operands: list[str], names: Any) -> list[bytes]:
    """The `names` that are an operand or lie below one, sorted; all of them without operands."""
    if repo.cwd != repo.work_tree:
        raise _Fallback
    wanted = []
    for operand in operands if "." not in operands else ():
        if not operand or set(operand) & set("*?[\\:") or operand.startswith(("-", "/", ".")) or "//" in operand:
            raise _Fallback
        wanted.append(operand.rstrip("/").encode("utf-8"))
    return sorted(n for n in names if not wanted or any(n == w or n.startswith(w + b"/") for w in wanted))


def _listed(names: list[str], zero: bool) -> str:
    if zero:
        return "".join(name + "\0" for name in names)
    if any(not name.isascii() or not name.isprintable() or set(name) & set('"\\') for name in names):
        raise _Fallback  # git quotes them
    return "".join(name + "\n" for name in names)


def _verb_ls_files(command: _Command) -> tuple[str, str]:
    options, operands = _split_reading(command, {"-z": "z", "-s": "s", "--stage": "s", "-c": "c", "--cached": "c"})
    repo = _Repo(command)
    entries = _read_index(repo)
    names = _under(repo, operands, entries)
    lines = [name.decode("utf-8") for name in names]
    if "s" in options:
        text = _listed(lines, "z" in options)  # judges the names alone; the tab before each is not quoted
        lines = [f"{entries[n].mode:06o} {entries[n].sha} 0\t{line}" for n, line in zip(names, lines)]
        end = "\0" if "z" in options else "\n"
        return "".join(line + end for line in lines) if text else "", ""
    return _listed(lines, "z" in options), ""


def _tree_entries(repo: _Repo, commit: str | None) -> dict[bytes, tuple[int, str]]:
    """`(mode, sha)` of every file of `commit`."""
    found: dict[bytes, tuple[int, str]] = {}
    pending = [(b"", repo.read_commit_tree(commit))] if commit else []
    while pending:
        prefix, tree = pending.pop()
        for mode, name, child in _tree_rows(repo.read_object(tree)[1]):
            if mode == 0o40000:
                pending.append((prefix + name + b"/", child))
            else:
                found[prefix + name] = (mode, child)
    return found


def _staged_changes(repo: _Repo, entries: dict[bytes, _Entry]) -> dict[bytes, str]:
    head = _tree_entries(repo, repo.head_sha())
    changes = {name: "D" for name in head if name not in entries}
    for name, entry in entries.items():
        if name not in head:
            changes[name] = "A"
        elif head[name] != (entry.mode, entry.sha):
            changes[name] = "M"
    return changes


def _verb_diff(command: _Command) -> tuple:
    options, operands = _split_reading(
        command,
        {"--cached": "cached", "--staged": "cached", "--name-only": "names", "--name-status": "status", "-z": "z",
         "--no-renames": "no renames", "--quiet": "quiet"},
    )
    if "cached" not in options or operands or len(options & {"names", "status", "quiet"}) != 1:
        raise _Fallback
    repo = _Repo(command)
    if repo.cwd != repo.work_tree or repo.head_sha() is None or any(n.startswith("diff.") for n in repo.config):
        raise _Fallback
    changes = _staged_changes(repo, _read_index(repo))
    if "quiet" in options:
        return "", "", int(bool(changes))
    if "no renames" not in options and {"A", "D"} <= set(changes.values()):
        raise _Fallback
    names = [name.decode("utf-8") for name in sorted(changes)]
    text = _listed(names, "z" in options)
    if "status" in options:
        between, end = ("\0", "\0") if "z" in options else ("\t", "\n")
        text = "".join(f"{changes[name.encode('utf-8')]}{between}{name}{end}" for name in names)
    return text, ""


def _verb_status(command: _Command) -> tuple[str, str]:
    options, operands = _split_reading(
        command,
        {"--porcelain": "porcelain", "--porcelain=v1": "porcelain", "-z": "z", "--no-renames": "no renames",
         "--untracked-files=all": "all", "-uall": "all", "--untracked-files=no": "none", "-uno": "none"},
    )
    if "porcelain" not in options or (operands and not options & {"all", "none"}):
        raise _Fallback
    repo = _Repo(command)
    if any(name.startswith("status.") for name in repo.config) or repo.cwd != repo.work_tree:
        raise _Fallback
    repo.require_plain_state()
    entries = _read_index(repo)
    staged = _staged_changes(repo, entries)
    if "no renames" not in options and {"A", "D"} <= set(staged.values()):
        raise _Fallback
    present = {_index_name(repo, path): path for path in _walk_worktree(repo, repo.work_tree, entries)}
    modes = _truthy(repo.config.get("core.filemode", "true")) and os.name != "nt"
    changed = {}
    for name, entry in entries.items():
        path = present.pop(name, None)
        if path is None:
            changed[name] = "D"
            continue
        data = path.read_bytes()
        if b"\r" in data and (repo.config.get("core.autocrlf", "false").lower() != "false" or "core.eol" in repo.config):
            raise _Fallback
        executable = bool(path.stat().st_mode & 0o100)
        # external-constraint: git calls a file changed whose size is not the recorded one (0 records none), also when
        # its content, once line ends are converted, is the recorded one.
        resized = entry.stat[-1] not in (0, len(data))
        if resized or hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest() != entry.sha or (
            modes and executable != (entry.mode == 0o100755)
        ):
            changed[name] = "M"
    untracked = set() if "none" in options else set(present)
    if "all" not in options:
        kept = {b"/".join(n.split(b"/")[:i]) for n in entries for i in range(1, n.count(b"/") + 1)}
        untracked = {_untracked_folder(name, kept) for name in untracked}
    rows = [(name, staged.get(name, " ") + changed.get(name, " ")) for name in sorted({*staged, *changed})]
    rows += [(name, "??") for name in sorted(untracked)]
    shown = set(_under(repo, operands, [name for name, _ in rows]))
    rows = [row for row in rows if row[0] in shown]
    names = [name.decode("utf-8") for name, _ in rows]
    _listed(names, "z" in options)
    if "z" not in options and any(" " in name for name in names):
        raise _Fallback
    end = "\0" if "z" in options else "\n"
    return "".join(f"{state} {name}{end}" for name, (_, state) in zip(names, rows)), ""


def _untracked_folder(name: bytes, kept: set[bytes]) -> bytes:
    """`name`, or the highest folder above it that holds nothing tracked, as `status` shows it."""
    parts = name.split(b"/")
    for depth in range(1, len(parts)):
        folder = b"/".join(parts[:depth])
        if folder not in kept:
            return folder + b"/"
    return name


def _verb_cat_file(command: _Command) -> tuple:
    if len(command.args) != 2 or command.args[0] not in ("-e", "-t", "-p", "-s", "blob"):
        raise _Fallback
    how, revision = command.args
    repo = _Repo(command)
    sha = repo.resolve(revision)
    if sha is None:
        raise _Fallback
    kind, body = repo.read_object(sha)
    if how == "-e":
        return "", ""
    if how in ("-t", "-s"):
        return f"{kind if how == '-t' else len(body)}\n", ""
    if kind == "tree" or (how == "blob" and kind != "blob") or b"\r" in body:
        raise _Fallback
    return body.decode("utf-8"), ""


def _verb_ls_tree(command: _Command) -> tuple[str, str]:
    options, operands = _split_reading(command, {"-r": "r", "-z": "z", "--name-only": "names"})
    if "r" not in options or not operands:
        raise _Fallback
    repo = _Repo(command)
    revision, *paths = operands
    commit = repo.resolve(revision)
    if commit is None:
        raise _Fallback
    entries = _tree_entries(repo, commit)
    if any(mode == 0o160000 for mode, _ in entries.values()):
        raise _Fallback
    names = _under(repo, paths, entries)
    lines = [name.decode("utf-8") for name in names]
    text = _listed(lines, "z" in options)
    if "names" in options:
        return text, ""
    end = "\0" if "z" in options else "\n"
    return "".join(f"{entries[n][0]:06o} blob {entries[n][1]}\t{line}{end}" for n, line in zip(names, lines)), ""


def _verb_show(command: _Command) -> tuple[str, str]:
    """`show REVISION:path` of a file."""
    if len(command.args) != 1 or ":" not in command.args[0]:
        raise _Fallback
    repo = _Repo(command)
    sha = repo.resolve(command.args[0])
    kind, body = repo.read_object(sha) if sha else ("", b"")
    if kind != "blob" or b"\r" in body:
        raise _Fallback
    return body.decode("utf-8"), ""


def _verb_hash_object(command: _Command) -> tuple[str, str]:
    options, operands = _split_reading(command, {"-w": "w"})
    repo = _Repo(command)
    repo.require_plain_state()
    lines = []
    for operand in operands:
        path = repo.cwd / operand
        if not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(repo.work_tree):
            raise _Fallback
        _require_named_path_counts(repo, path, True)
        data = path.read_bytes()
        if b"\r" in data and (repo.config.get("core.autocrlf", "false").lower() != "false" or "core.eol" in repo.config):
            raise _Fallback
        lines.append((data, hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()))
    if not lines:
        raise _Fallback
    for data, _sha in lines if "w" in options else ():
        repo.write_object("blob", data)
    return "".join(f"{sha}\n" for _, sha in lines), ""


def _verb_rev_list(command: _Command) -> tuple[str, str]:
    if len(command.args) != 2 or command.args[0] != "--count":
        raise _Fallback
    repo = _Repo(command)
    if (repo.git_dir / "shallow").exists():
        raise _Fallback
    start = repo.resolve(command.args[1])
    if start is None:
        raise _Fallback
    seen: set[str] = set()
    pending = [start]
    while pending:
        sha = pending.pop()
        if sha in seen:
            continue
        seen.add(sha)
        kind, body = repo.read_object(sha)
        if kind != "commit":
            raise _Fallback
        pending += [line[7:].decode() for line in body.partition(b"\n\n")[0].split(b"\n") if line.startswith(b"parent ")]
    return f"{len(seen)}\n", ""


def _verb_grep(command: _Command) -> tuple[str, str]:
    """Only that there is no repository to search."""
    _Repo(command)
    raise _Fallback


_HANDLERS = {
    "grep": _verb_grep,
    "init": _verb_init,
    "config": _verb_config,
    "add": _verb_add,
    "commit": _verb_commit,
    "remote": _verb_remote,
    "branch": _verb_branch,
    "checkout": _verb_checkout,
    "symbolic-ref": _verb_symbolic_ref,
    "rev-parse": _verb_rev_parse,
    "ls-files": _verb_ls_files,
    "diff": _verb_diff,
    "status": _verb_status,
    "cat-file": _verb_cat_file,
    "rev-list": _verb_rev_list,
    "ls-tree": _verb_ls_tree,
    "show": _verb_show,
    "hash-object": _verb_hash_object,
}
