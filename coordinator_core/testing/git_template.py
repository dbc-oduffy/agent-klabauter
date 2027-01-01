"""Template git repo shared across pytest processes: a test copies it instead of spawning `git init`.

The template is keyed by the git version and the global/system config bytes, not by where either
lives, so tests that each write the same config under their own HOME share one template. It is built
once with a real `git init` and published by atomic rename under the platform temp dir. A template
that lost files there (a temp cleaner) is moved aside and built again. Its
own `.git/config` carries `gc.auto=0` and `maintenance.auto=false`, so a copy never starts
`git maintenance run --auto --detach`. The effective non-local git config is recorded beside it.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping
from pathlib import Path

import pytest

GC_PIN_CONFIG = "[gc]\n\tauto = 0\n[maintenance]\n\tauto = false\n"

# Part of the key: raise it when `_build` changes what a template holds.
_TEMPLATE_VERSION = "2"
_META = "template.json"
# The only GIT_* names a build sees: config sources are part of the key, the rest change no file.
_BUILD_ENV = re.compile(r"GIT_(CONFIG_(GLOBAL|SYSTEM|NOSYSTEM)|EXEC_PATH|TRACE.*)$", re.IGNORECASE)
_SECTION = re.compile(r'\s*\[\s*([\w.-]+)[^\]]*\]')
_MAX_INCLUDE_DEPTH = 10
# Names whose value, unless absolute, git resolves against the config file's directory, HOME or the git install.
_PATH_VALUE = re.compile(
    rb"(?:^|\])[ \t]*(?:path|hookspath|templatedir|excludesfile|attributesfile)[ \t]*=([^\r\n]*)",
    re.IGNORECASE | re.MULTILINE,
)
_ABSOLUTE = re.compile(rb'[ \t]*"?(?:[A-Za-z]:[\\/]|/|\\{4})')
_CONDITIONAL_INCLUDE = re.compile(rb"\[[ \t]*includeif\b", re.IGNORECASE)
_SHORT_RUN_TEMP = re.compile(r"cc-\d+-[0-9a-f]{8}")
# Read from the environment: `tempfile.tempdir` is redirected to a per-run managed dir under pytest, which would
# neither share the template across processes nor pass the leftover check. Bound at import: a test may move its Temp.
_TEMP = next((os.environ[k] for k in ("TMPDIR", "TEMP", "TMP") if os.environ.get(k)), None)
_loaded: dict[str, list[tuple[str, str]]] = {}
_which: dict[tuple[str, str], str | None] = {}
_versions: dict[str, str] = {}
_basetemps: set[Path] = set()
building = threading.local()  # `.now` while a template build starts git: once per box, for no test in particular
# Bound at import: tests patch these globals, and a build inside such a test must not reach the fake.
_real_which = shutil.which
_real_popen = subprocess.Popen


def registered_basetemps() -> set[Path]:
    """The pytest basetemps of this process that `git_template_session` recorded."""
    return set(_basetemps)


@pytest.fixture(scope="session", autouse=True)
def git_template_session(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """Records the session basetemp for the seam's engine-checkout rule; yields the template parent.

    A test module imports this name into its namespace to activate it.
    """
    _basetemps.add(tmp_path_factory.getbasetemp().resolve())
    yield _parent()


def _parent() -> Path:
    base = _TEMP or (tempfile.gettempdir() if os.name == "nt" else "/tmp")
    owner = f"-{os.getuid()}" if hasattr(os, "getuid") else ""
    return _outside_run_temp(Path(base)) / f"agent-klabauter-git-template{owner}"


def _outside_run_temp(base: Path) -> Path:
    """`base`, or the Temp root above a run's Temp (either layout of `fs_containment`) when `base` sits in one."""
    for path in (base, *base.parents):
        if _SHORT_RUN_TEMP.fullmatch(path.parent.name):
            return _outside_run_temp(path.parents[1])
        if path.parent.name == "run-temp" and path.parent.parent.parent.name == "coordinator":
            return _outside_run_temp(path.parents[3])
    return base


def _git(git_exe: str, args: list[str], env: Mapping[str, str], cwd: Path | None = None) -> str:
    argv = ["git", *args]
    building.now = True
    try:
        proc = _real_popen(
            argv,
            cwd=cwd,
            env={k: v for k, v in env.items() if not k.upper().startswith("GIT_") or _BUILD_ENV.match(k)},
            executable=git_exe,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    finally:
        building.now = False
    with proc:
        out, err = proc.communicate()
    if proc.returncode:
        raise subprocess.CalledProcessError(proc.returncode, argv, out, err)
    return out.decode("utf-8", errors="replace")


def _which_git(program: str, env: Mapping[str, str]) -> str | None:
    search = env.get("PATH") or os.environ.get("PATH", "")
    key = (program, search)
    if key not in _which:
        _which[key] = _real_which(program, path=search)
    return _which[key]


def _config_files(git_exe: str, env: Mapping[str, str]) -> list[Path]:
    """Every global or system config file git may read for `env`."""
    files: list[Path] = []
    home = env.get("HOME") or env.get("USERPROFILE") or ""
    if env.get("GIT_CONFIG_GLOBAL") is not None:
        files.append(Path(env["GIT_CONFIG_GLOBAL"]))
    else:
        xdg = env.get("XDG_CONFIG_HOME") or (os.path.join(home, ".config") if home else "")
        if xdg:
            files.append(Path(xdg) / "git" / "config")
        if home:
            files.append(Path(home) / ".gitconfig")
    if env.get("GIT_CONFIG_SYSTEM") is not None:
        files.append(Path(env["GIT_CONFIG_SYSTEM"]))
    else:
        exe = Path(git_exe).resolve()
        files.extend(parent / "etc" / "gitconfig" for parent in exe.parents[:3])
        files.append(Path("/etc/gitconfig"))
        if env.get("PROGRAMDATA"):
            files.append(Path(env["PROGRAMDATA"]) / "Git" / "config")
    return files


def _git_version(git_exe: str, env: Mapping[str, str]) -> str:
    """`git --version` of `git_exe`, spawned once per installed binary and recorded beside the templates."""
    info = os.stat(git_exe)
    identity = hashlib.sha256(f"{git_exe}\0{info.st_size}\0{info.st_mtime_ns}".encode()).hexdigest()[:24]
    if identity in _versions:
        return _versions[identity]
    record = _parent() / f"git-version-{identity}"
    try:
        version = record.read_text(encoding="utf-8")
    except OSError:
        version = _git(git_exe, ["--version"], env).strip()
        record.parent.mkdir(parents=True, exist_ok=True)
        handle, staged = tempfile.mkstemp(prefix="staging-version-", dir=record.parent)
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            out.write(version)
        try:
            os.replace(staged, record)
        except OSError:  # another process holds the record open; it wrote the same text
            os.unlink(staged)
    _versions[identity] = version
    return version


def _is_placed(data: bytes) -> bool:
    """True when the meaning of a config file depends on where it lies."""
    if _CONDITIONAL_INCLUDE.search(data):
        return True
    return any(not _ABSOLUTE.match(value) for value in _PATH_VALUE.findall(data))


def _named_files(text: str) -> Iterator[tuple[str, str]]:
    """`(kind, raw value)` for each included config file and each `init.templateDir`."""
    section = ""
    for line in text.splitlines():
        header = _SECTION.match(line)
        if header:
            section, line = header[1].lower(), line[header.end() :]
        name, _, value = line.partition("=")
        name = name.strip().lower()
        if section in ("include", "includeif") and name == "path":
            yield "include", value
        elif section == "init" and name == "templatedir":
            yield "template", value


def _digest_config(digest, path: Path, git_exe: str, env: Mapping[str, str], depth: int = 0) -> None:
    """Adds a config file, the files it includes and its template directory to `digest`."""
    try:
        data = path.read_bytes()
    except OSError:
        return
    digest.update(f"{len(data)}\0".encode() + data)
    home = env.get("HOME") or env.get("USERPROFILE") or ""
    if _is_placed(data):
        digest.update(f"{path}\0{home}\0{git_exe}\0".encode())
    for kind, raw in _named_files(data.decode("utf-8", errors="replace")):
        value = raw.strip().strip('"').replace("\\\\", "\\")
        if value.startswith("~/"):
            value = home + value[1:]
        if kind == "include":
            if depth < _MAX_INCLUDE_DEPTH:
                _digest_config(digest, path.parent / value, git_exe, env, depth + 1)
            continue
        for file in sorted(p for p in Path(value).rglob("*") if p.is_file()):
            content = file.read_bytes()
            digest.update(f"{file.relative_to(value).as_posix()}\0{len(content)}\0".encode() + content)


def _key(git_exe: str, env: Mapping[str, str]) -> str:
    digest = hashlib.sha256()
    digest.update(f"{_TEMPLATE_VERSION}\0{_git_version(git_exe, env)}\0".encode())
    digest.update(f"{env.get('GIT_CONFIG_NOSYSTEM', '')}\0".encode())
    for path in _config_files(git_exe, env):
        _digest_config(digest, path, git_exe, env)
    return digest.hexdigest()[:24]


def _build(git_exe: str, env: Mapping[str, str], staging: Path) -> None:
    for name, extra in (("work", []), ("bare", ["--bare"])):
        root = staging / name
        root.mkdir()
        _git(git_exe, ["init", "-q", *extra, str(root)], env)
        config = (root / "config") if name == "bare" else (root / ".git" / "config")
        with config.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(GC_PIN_CONFIG)
    listing = _git(git_exe, ["config", "--list", "--show-scope", "-z"], env, staging / "work")
    fields = listing.split("\0")
    effective = []
    for scope, entry in zip(fields[0::2], fields[1::2]):
        if scope == "local":
            continue
        name, sep, value = entry.partition("\n")
        effective.append((name, value if sep else "true"))
    paths = {
        p.relative_to(staging).as_posix(): None if p.is_dir() else p.stat().st_size for p in staging.rglob("*")
    }
    (staging / _META).write_text(json.dumps({"config": effective, "paths": paths}), encoding="utf-8")


def _is_complete(template: Path) -> bool:
    """True when every file (by size) and directory recorded at build time is still there."""
    try:
        paths = json.loads((template / _META).read_text(encoding="utf-8"))["paths"]
        for name, size in paths.items():
            info = os.stat(template / name)
            if stat.S_ISDIR(info.st_mode) if size is not None else not stat.S_ISDIR(info.st_mode):
                return False
            if size is not None and info.st_size != size:
                return False
    except (OSError, ValueError, KeyError):
        return False
    return True


def _publish(staging: Path, final: Path) -> None:
    """Rename `staging` to `final`; a complete template already there wins, a damaged one moves aside."""
    for _ in range(3):
        try:
            os.rename(staging, final)
            return
        except OSError:
            if _is_complete(final):
                return
        try:
            os.rename(final, final.with_name(f"damaged-{final.name}-{os.getpid()}-{os.urandom(3).hex()}"))
        except OSError:  # another process moved it first, or holds it open
            time.sleep(0.05)
    raise RuntimeError(f"git template {final} is damaged and could not be replaced")


def template_for(env: Mapping[str, str] | None = None, program: str = "git") -> Path:
    """Directory holding `work/`, `bare/` and the recorded config for `program` under `env`.

    Spawns git only when no complete published template matches. Raises `FileNotFoundError` without git.
    """
    env = os.environ if env is None else env
    git_exe = _which_git(program, env)
    if git_exe is None:
        raise FileNotFoundError(program)
    final = _parent() / _key(git_exe, env)
    if not _is_complete(final):
        final.parent.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix="staging-", dir=final.parent))
        try:
            _build(git_exe, env, staging)
            _publish(staging, final)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    return final


def effective_config(env: Mapping[str, str] | None = None, program: str = "git") -> list[tuple[str, str]]:
    """The system and global `(key, value)` pairs git reports for `env`, in precedence order."""
    directory = template_for(env, program)
    key = str(directory)
    if key not in _loaded:
        data = json.loads((directory / _META).read_text(encoding="utf-8"))["config"]
        _loaded[key] = [(name, value) for name, value in data]
    return _loaded[key]


def _template(bare: bool, env: Mapping[str, str] | None = None) -> Path:
    return template_for(env) / ("bare" if bare else "work")


def _config_text(config: dict[str, str]) -> str:
    sections: dict[str, list[str]] = {}
    for dotted, value in config.items():
        section, _, key = dotted.partition(".")
        sections.setdefault(section, []).append(f"\t{key} = {value}\n")
    return "".join(f"[{name}]\n{''.join(lines)}" for name, lines in sections.items())


def seed_commit(dest: Path, files: tuple[str, ...] = ()) -> str:
    """The sha HEAD names at `dest`, making a repo and one commit there when absent; spawns no process.

    `files` (repo-relative, forward slashes) adds a commit on top of HEAD whose tree holds exactly
    those files as they are on disk; the index is not written.
    """
    from coordinator_core.git.git_objects import build_tree, write_object

    gitdir = Path(dest) / ".git"
    if not gitdir.is_dir():
        init_repo_from_template(dest)
    head = (gitdir / "HEAD").read_text(encoding="utf-8").strip()
    ref = gitdir / head.removeprefix("ref: ") if head.startswith("ref: ") else gitdir / "HEAD"
    parent = ref.read_text(encoding="utf-8").strip() if ref.is_file() else ""
    if parent.startswith("ref: "):
        parent = ""
    if parent and not files:
        return parent
    if files:
        entries = {
            rel: (0o100644, write_object(gitdir, b"blob", (Path(dest) / rel).read_bytes())) for rel in files
        }
        tree = build_tree(gitdir, entries)
    else:
        tree = write_object(gitdir, b"tree", b"")
    who = "t <t@example.invalid> 0 +0000"
    parents = f"parent {parent}\n" if parent else ""
    body = f"tree {tree}\n{parents}author {who}\ncommitter {who}\n\nseed\n"
    sha = write_object(gitdir, b"commit", body.encode("utf-8"))
    ref.parent.mkdir(parents=True, exist_ok=True)
    ref.write_text(sha + "\n", encoding="utf-8", newline="\n")
    return sha


def init_repo_from_template(
    dest: Path,
    *,
    branch: str | None = None,
    bare: bool = False,
    config: dict[str, str] | None = None,
) -> Path:
    """Materialize an empty repo at `dest` by copying the shared template.

    `branch` rewrites HEAD to an unborn branch of that name (the template keeps git's default
    otherwise). `config` is `{"section.key": value}` appended to the repo's own config.
    """
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    source = _template(bare)
    target = dest if bare else dest / ".git"
    shutil.copytree(source if bare else source / ".git", target, dirs_exist_ok=True)
    if branch is not None:
        (target / "HEAD").write_text(f"ref: refs/heads/{branch}\n", encoding="utf-8", newline="\n")
    if config:
        with (target / "config").open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(_config_text(config))
    return dest
