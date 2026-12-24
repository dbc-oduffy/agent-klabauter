"""`subprocess.run`-shaped seam that serves common test git-setup commands in process.

A command is modelled only when every flag and piece of repo state is understood; anything else
reaches `subprocess.run` unchanged, so failures keep git's own messages and exit codes. Modelled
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
import time
import zlib
from datetime import datetime
from pathlib import Path
from typing import Any

from coordinator_core.win_portability import no_console_creationflags

from coordinator_core.testing import git_template

_ENGINE_CHECKOUT = Path(__file__).resolve().parents[2]

_WRITE_VERBS = frozenset({"init", "config", "add", "commit", "remote", "branch", "checkout", "symbolic-ref"})
_KWARGS = frozenset(
    {"check", "text", "input", "env", "cwd", "capture_output", "stdout", "stderr", "stdin", "timeout",
     "encoding", "errors", "universal_newlines", "creationflags", "startupinfo"}
)
_ENV_OK = re.compile(
    r"^GIT_(DIR|WORK_TREE|INDEX_FILE|(AUTHOR|COMMITTER)_(NAME|EMAIL|DATE)|CONFIG_(GLOBAL|SYSTEM|NOSYSTEM|COUNT|KEY_\d+|VALUE_\d+)"
    r"|TERMINAL_PROMPT|OPTIONAL_LOCKS|CEILING_DIRECTORIES|PAGER|EDITOR|ASKPASS|SSH.*|TRACE.*|EXEC_PATH|LFS_.*|INSTALL_ROOT)$"
)
_REF_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._/-]*$")
_MAX_INDEX_ENTRIES = 2000


class EngineCheckoutWriteRefused(RuntimeError):
    """A setup write resolved into the engine checkout."""


class SetupWriteFailed(RuntimeError):
    """A modelled write failed part-way; running real git now could apply the command twice."""


class _Fallback(Exception):
    """The command or repo state is not modelled; real git must answer."""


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
    return subprocess.run(argv, **{**no_console_creationflags(), **kwargs})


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
            elif flag == "--no-pager":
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


def _discover(start: Path, env: Any) -> Path | None:
    """The nearest directory at or above `start` that holds a `.git`."""
    ceilings = {Path(c).resolve() for c in (env.get("GIT_CEILING_DIRECTORIES") or "").split(os.pathsep) if c}
    for directory in (start, *start.parents):
        if directory != start and directory in ceilings:
            return None
        if (directory / ".git").exists():
            return directory
    return None


def _refuse_engine_write(command: _Command) -> None:
    engine = _ENGINE_CHECKOUT.resolve()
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
            f"git {command.verb} refused: {target} resolves to the engine checkout {engine}; "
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
    try:
        _require_modelled_call(command, kwargs)
        stdout, stderr = _HANDLERS[command.verb](command)
    except (_Fallback, KeyError, OSError, ValueError, UnicodeError, zlib.error, struct.error) as exc:
        if command.wrote:
            raise SetupWriteFailed(f"git {command.verb} stopped part-way in {command.cwd}: {exc!r}") from exc
        return None
    return _completed(argv, kwargs, stdout, stderr)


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
    if any(k.startswith("GIT_") and not _ENV_OK.match(k) for k in command.env):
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


class _Repo:
    """A plain non-bare repo whose every relevant setting the seam understands."""

    def __init__(self, command: _Command) -> None:
        env, cwd = command.env, command.cwd.resolve()
        if env.get("GIT_DIR"):
            self.git_dir = (cwd / env["GIT_DIR"]).resolve()
            self.work_tree = (cwd / env["GIT_WORK_TREE"]).resolve() if env.get("GIT_WORK_TREE") else cwd
        else:
            root = _discover(cwd, env)
            if root is None or env.get("GIT_WORK_TREE"):
                raise _Fallback
            self.git_dir, self.work_tree = root / ".git", root
        if not (self.git_dir.is_dir() and (self.git_dir / "HEAD").is_file() and (self.git_dir / "objects").is_dir()):
            raise _Fallback
        if not cwd.is_relative_to(self.work_tree):
            raise _Fallback
        self.cwd = cwd
        self.command = command
        self.index_path = (cwd / env["GIT_INDEX_FILE"]).resolve() if env.get("GIT_INDEX_FILE") else self.git_dir / "index"
        self.local = [(n, v) for n, v, _ in _parse_config(_read_text(self.git_dir / "config")) if n[0] != "["]
        extra = []
        for number in range(int(env.get("GIT_CONFIG_COUNT") or 0)):
            extra.append((_canonical(env[f"GIT_CONFIG_KEY_{number}"]), env[f"GIT_CONFIG_VALUE_{number}"]))
        shared = git_template.effective_config(env, command.program)
        self.merged = [*shared, *self.local, *extra, *command.overrides]
        self.config = dict(self.merged)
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

    def read_commit_tree(self, sha: str) -> str:
        path = self.git_dir / "objects" / sha[:2] / sha[2:]
        if not path.is_file():
            raise _Fallback
        body = zlib.decompress(path.read_bytes()).partition(b"\0")[2]
        if not body.startswith(b"tree "):
            raise _Fallback
        return body[5:45].decode("ascii")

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
    iso = re.fullmatch(r"(\d{4}-\d\d-\d\d)[T ](\d\d:\d\d:\d\d) ?(Z|[+-]\d\d:?\d\d)", raw)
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


def _walk_worktree(repo: _Repo, start: Path) -> list[Path]:
    found: list[Path] = []
    pending = [start]
    while pending:
        directory = pending.pop()
        with os.scandir(directory) as listing:
            for item in listing:
                if item.name.lower() == ".git":
                    if directory != repo.work_tree:
                        raise _Fallback
                    continue
                if item.is_symlink() or item.name in (".gitignore", ".gitattributes"):
                    raise _Fallback
                if item.is_dir():
                    pending.append(Path(item.path))
                else:
                    found.append(Path(item.path))
        if len(found) > _MAX_INDEX_ENTRIES:
            raise _Fallback
    return found


def _require_no_rule_files(repo: _Repo, path: Path) -> None:
    """A path added by name is still subject to ignore and attribute files above it."""
    for directory in path.parents:
        if not directory.is_relative_to(repo.work_tree):
            return
        if (directory / ".gitignore").exists() or (directory / ".gitattributes").exists():
            raise _Fallback
        if directory != repo.work_tree and (directory / ".git").exists():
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
    if len(operands) > 1 or command.overrides or command.env.get("GIT_INDEX_FILE") or command.env.get("GIT_CONFIG_COUNT"):
        raise _Fallback
    env = command.env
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
    repo = _Repo(command)
    if len(args) == 1:
        values = [v for n, v in (repo.local if local else repo.merged) if n == name]
        if not values:
            raise _Fallback
        return values[-1] + "\n", ""
    value = args[1]
    path = repo.git_dir / "config"
    text = _read_text(path)
    if "\r" in text or (repo.git_dir / "config.lock").exists() or command.overrides:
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
        _require_no_rule_files(repo, path)
        prefix = b"" if path == repo.work_tree else _index_name(repo, path)
        if path.is_dir():
            present = _walk_worktree(repo, path)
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
    if _truthy(repo.config.get("commit.gpgsign")) or any(n == "user.signingkey" for n, _ in repo.local):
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
                _require_no_rule_files(repo, path)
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
    if len(command.args) != 3 or command.args[0] != "add" or command.overrides:
        raise _Fallback
    _, name, url = command.args
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]*", name) or url.startswith("-") or "\n" in url:
        raise _Fallback
    repo = _Repo(command)
    if any(n.startswith((f"remote.{name}.", "url.")) for n in repo.config):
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


def _verb_rev_parse(command: _Command) -> tuple[str, str]:
    args = command.args
    if args not in (["HEAD"], ["--show-toplevel"], ["--abbrev-ref", "HEAD"]):
        raise _Fallback
    repo = _Repo(command)
    if args == ["--show-toplevel"]:
        return repo.work_tree.as_posix() + "\n", ""
    sha = repo.head_sha()
    if sha is None:
        raise _Fallback
    if args == ["HEAD"]:
        return sha + "\n", ""
    ref = repo.head_ref()
    if ref is None:
        return "HEAD\n", ""
    if not ref.startswith("refs/heads/"):
        raise _Fallback
    return ref[len("refs/heads/") :] + "\n", ""


_HANDLERS = {
    "init": _verb_init,
    "config": _verb_config,
    "add": _verb_add,
    "commit": _verb_commit,
    "remote": _verb_remote,
    "branch": _verb_branch,
    "checkout": _verb_checkout,
    "symbolic-ref": _verb_symbolic_ref,
    "rev-parse": _verb_rev_parse,
}
