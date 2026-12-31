"""grok writer: one `[folders.'<checkout>']` trust table per checkout in <grok home>/trusted_folders.toml.

apply() appends only the tables that are missing and never rewrites existing bytes, so a folder
Grok already decided (trusted or not) is left as it is. The write is taken under Grok's own
`trusted_folders.toml.lock` (O_EXCL create, released after); a held lock skips with a note and
writes nothing. A lock file this writer did not create is taken with an advisory lock and left in
place; no lock is ever removed by age.
A file that is unreadable or not valid TOML is reported malformed and left byte-identical.
Works with no grok CLI on the box: the home comes from host_registry.

reconcile_plugin() copies a plugin source, without its raw-tree parts, to <settings home>/unimatrix/grok-plugin/<name>
and registers that managed folder through the native `grok plugin` CLI: Grok copies again from the recorded
source_path, so the live source is never registered. The result is judged by the effective registry, managed and
installed bytes and `grok inspect`, not by the CLI's exit code.

refresh_managed_plugin() rebuilds that folder at session launch when the recorded grok source has changed; it
registers nothing. `<name>.refresh.json` beside the folder records the source state the copy was matched to.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Iterator, Mapping, Optional, Sequence

from coordinator_core.install import host_registry
from coordinator_core.install.host_install_agy import HostInstallRefused
from coordinator_core.install.write_surface import StaticClause, WriteSurfaceDeclaration, WriteSurfaceEntry

TRUSTED_FILE = "trusted_folders.toml"
LOCK_FILE = "trusted_folders.toml.lock"

#: mcp status values (field name mirrors host_install_agy.AgyApply so setup.py consumes both alike).
MCP_WRITTEN = "written"
MCP_CURRENT = "current"
MCP_WOULD_WRITE = "would-write"
MCP_MALFORMED = "malformed"
MCP_SKIPPED = "skipped"


@dataclass(frozen=True)
class GrokApply:
    """Outcome of one apply(): the status, the file it targets, and human-readable notes."""

    mcp: str
    config_path: Path
    notes: tuple[str, ...] = field(default_factory=tuple)


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def default_checkouts(agent_klabauter_root: Optional[Path] = None) -> list[Path]:
    """The install's registered clones (registry.toml `repos.*` paths, then unset keys found beside
    the agent-klabauter root) plus the agent-klabauter root itself; existing directories only, de-duplicated."""
    from coordinator_core.install import repo_discovery

    root = Path(agent_klabauter_root) if agent_klabauter_root else Path(__file__).resolve().parents[2]
    found: list[Path] = [root]
    try:
        keys = repo_discovery.declared_repo_keys()
        for clone in repo_discovery.find_clones([root.parent], repo_discovery.wanted_for_keys(keys))[0].values():
            found.append(clone)
        found.extend(_registry_repo_paths())
    except Exception:  # noqa: BLE001 - best-effort: a discovery fault is dropped silently (no note), the agent-klabauter root still stages
        pass
    return [p for p in found if p.is_dir()]


def _registry_repo_paths() -> list[Path]:
    from coordinator_core import _settings_home
    from coordinator_core._fleet_names import _flatten
    from coordinator_core.shared_read import read_bytes_shared

    try:
        data = tomllib.loads(read_bytes_shared(_settings_home.machine_local_dir() / "registry.toml").decode("utf-8"))
    except (OSError, ValueError):
        return []
    return [Path(v) for k, v in _flatten(data) if k.startswith("repos.") and isinstance(v, str) and v]


def _read_state(path: Path, notes: list[str]) -> Optional[tuple[bytes, set[str]]]:
    """(raw bytes, existing folder keys), or None (note appended) when the file cannot be trusted."""
    if not path.exists():
        return b"", set()
    try:
        raw = path.read_bytes()
        doc = tomllib.loads(raw.decode("utf-8")) if raw.strip() else {}
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        notes.append(f"{path}: unreadable or not valid TOML ({exc}); left untouched")
        return None
    folders = doc.get("folders", {})
    if not isinstance(folders, dict):
        notes.append(f"{path}: folders is not a table; left untouched")
        return None
    return raw, set(folders)


def _try_lock(fd: int) -> bool:
    """Take a non-blocking advisory lock on fd; False when another holder has it."""
    try:
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock(fd: int) -> None:
    try:
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


def _key(path: str) -> str:
    return os.path.normcase(path)


def _plan_tables(
    checkouts: Iterable[Path], existing: set[str], now: int, notes: list[str]
) -> list[str]:
    """Missing-table text per checkout."""
    seen = {_key(k) for k in existing}
    tables: list[str] = []
    for c in checkouts:
        try:
            p = str(Path(c).resolve())
        except OSError as exc:
            notes.append(f"{c}: cannot resolve ({exc}); skipped")
            continue
        if "'" in p or "\n" in p or "\r" in p:
            notes.append(f"{p}: path has a quote or newline a TOML literal key cannot carry; skipped")
            continue
        if _key(p) in seen:
            continue
        seen.add(_key(p))
        tables.append(f"[folders.'{p}']\ntrusted = true\ndecided_at = {now}\n")
    return tables


def apply(
    home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    check: bool = False,
    platform: Optional[str] = None,
    checkouts: Optional[Iterable[Path]] = None,
    now: Optional[int] = None,
) -> GrokApply:
    """Trust each checkout in Grok's trusted_folders.toml; check=True writes nothing.

    `home` is the user home (the Grok dir is <home>/.grok, or GROK_HOME in env), as host_install_agy.
    """
    env = os.environ if env is None else env
    plat = platform or sys.platform
    spec = host_registry.spec("grok")
    if home is not None and not (spec.home_env and env.get(spec.home_env)):
        grok_dir = Path(home) / spec.home_default
    else:
        grok_dir = host_registry.home(spec, env, plat)
    path = grok_dir / TRUSTED_FILE
    notes: list[str] = []
    wanted = list(default_checkouts() if checkouts is None else checkouts)

    state = _read_state(path, notes)
    if state is None:
        return GrokApply(MCP_MALFORMED, path, tuple(notes))
    stamp = int(time.time()) if now is None else now
    tables = _plan_tables(wanted, state[1], stamp, notes)
    if not tables:
        return GrokApply(MCP_CURRENT, path, tuple(notes))
    if check:
        return GrokApply(MCP_WOULD_WRITE, path, tuple(notes))

    from coordinator_core.install import substrate as _substrate_mod

    # Trap: Grok's own state dir, outside the install territory, so the machine-mutation switch
    # must reach it before the lock is created; temp paths are allowed (tests root home in tmp_path).
    blocked = _substrate_mod._refuse_machine_mutation(str(path), what="grok trusted_folders write", check_temp_path=False)
    if blocked:
        raise HostInstallRefused(blocked)
    grok_dir.mkdir(parents=True, exist_ok=True)
    lock = grok_dir / LOCK_FILE
    created = False
    try:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o644)
            created = True
        except FileExistsError:
            fd = os.open(lock, os.O_RDWR)
    except OSError as exc:
        notes.append(f"deferred: cannot take {lock} ({exc}); {TRUSTED_FILE} not written")
        return GrokApply(MCP_SKIPPED, path, tuple(notes))
    if not _try_lock(fd):
        os.close(fd)
        if created:
            lock.unlink(missing_ok=True)
        notes.append(f"deferred: {lock} is held; {TRUSTED_FILE} not written (rerun setup to retry)")
        return GrokApply(MCP_SKIPPED, path, tuple(notes))
    try:
        # Re-read under the lock: a writer that held it before us may have added tables.
        state = _read_state(path, notes)
        if state is None:
            return GrokApply(MCP_MALFORMED, path, tuple(notes))
        raw, existing = state
        tables = _plan_tables(wanted, existing, stamp, [])
        if not tables:
            return GrokApply(MCP_CURRENT, path, tuple(notes))
        sep = b"" if not raw or raw.endswith(b"\n") else b"\n"
        lead = b"\n" if raw.strip() else b""
        _atomic_write(path, raw + sep + lead + "\n".join(tables).encode("utf-8"))
    finally:
        _unlock(fd)
        os.close(fd)
        # Trap: unlinking a lock another process has already opened lets a third writer create a fresh
        # lock and enter alongside it; _atomic_write keeps the file whole, a lost table is re-staged next run.
        if created:
            lock.unlink(missing_ok=True)
    return GrokApply(MCP_WRITTEN, path, tuple(notes))


PLUGIN_CURRENT = "current"
PLUGIN_REGISTERED = "registered"
PLUGIN_WOULD_CHANGE = "would-change"
PLUGIN_FAILED = "failed"
PLUGIN_UNAVAILABLE = "unavailable"
PLUGIN_REFUSED = "refused"
PLUGIN_REFRESHED = "refreshed"

#: Written by unimatrix-install.py `_record_enrolled_source`; host name to enrolled source root.
ENROLLED_SOURCE_FILE = "enrolled-source.json"

REGISTRY_FILE = Path("installed-plugins") / "registry.json"
BACKUP_DIR = "coordinator-plugin-backup"
KEEP_BACKUPS = 3
BACKUP_MAX_BYTES = 20 * 1024 * 1024
_MANIFESTS = (".grok-plugin/plugin.json", "plugin.json", ".claude-plugin/plugin.json")

Runner = Callable[[Sequence[str], Mapping[str, str]], tuple[int, str]]


@dataclass(frozen=True)
class PluginApply:
    """Outcome of reconcile_plugin or refresh_managed_plugin: the status, the plugin, notes, and any personal rule Grok does not list."""

    status: str
    plugin: str
    notes: tuple[str, ...] = field(default_factory=tuple)
    rules_undiscovered: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        """True when the status is a success and no personal rule is undiscovered.

        A refresh success covers the managed copy only, not Grok's installed copy.
        """
        return self.status in (PLUGIN_CURRENT, PLUGIN_REGISTERED, PLUGIN_REFRESHED) and not self.rules_undiscovered


def _run_grok(argv: Sequence[str], env: Mapping[str, str]) -> tuple[int, str]:
    from coordinator_core.install.timeouts import HOST_PLUGIN_CLI_SECS
    from coordinator_core.win_portability import no_console_creationflags

    try:
        done = subprocess.run(
            list(argv), env=dict(env), capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=HOST_PLUGIN_CLI_SECS, **no_console_creationflags(),
        )
    except subprocess.TimeoutExpired:
        return 124, f"{argv[1:3]} timed out"
    except OSError as exc:
        return 127, str(exc)
    return done.returncode, (done.stdout or "") + (done.stderr or "")


def _grok_dir(home: Optional[Path], env: Mapping[str, str], platform: Optional[str]) -> Path:
    spec = host_registry.spec("grok")
    if home is not None and not (spec.home_env and env.get(spec.home_env)):
        return Path(home) / spec.home_default
    return host_registry.home(spec, env, platform or sys.platform)


LOCAL_ONLY_FILES = frozenset({".claude/settings.local.json"})
LEGACY_MARKETPLACE = "coordinator-claude"
#: Claude-only parts of the plugin tree that Grok's installed copy never keeps: directories by name, files by relative path.
RAW_TREE_DIRS = frozenset({".git", "tests", ".trash", BACKUP_DIR})
RAW_TREE_FILES = frozenset({"hooks/hooks.json"})


def raw_leftovers(root: Path) -> list[str]:
    """Relative paths that must be removed from a Grok plugin copy."""
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        base = Path(dirpath).relative_to(root)
        for d in list(dirnames):
            if d in RAW_TREE_DIRS:
                found.append((base / d).as_posix())
                dirnames.remove(d)
        found.extend(rel for f in filenames
                     if (rel := (base / f).as_posix()) in RAW_TREE_FILES or f == ".git")
    return sorted(found)


def _strip_raw(root: Path) -> None:
    """Delete the raw-tree-only parts from an installed copy."""
    for rel in raw_leftovers(root):
        target = root / rel
        if not target.is_symlink() and target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
        else:
            target.unlink(missing_ok=True)


def tree_digest(root: Path) -> Optional[str]:
    """sha256 over every file's relative path and bytes under root (`.git`, LOCAL_ONLY_FILES and the raw-tree-only parts skipped); None when root is no directory."""
    root = Path(root)
    if not root.is_dir():
        return None
    digest = hashlib.sha256()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in RAW_TREE_DIRS)
        for name in sorted(filenames):
            path = Path(dirpath) / name
            if name == ".git" or path.relative_to(root).as_posix() in LOCAL_ONLY_FILES | RAW_TREE_FILES:
                continue
            try:
                data = path.read_bytes()
            except OSError:
                data = b"\0unreadable"
            digest.update(path.relative_to(root).as_posix().encode("utf-8") + b"\0" + hashlib.sha256(data).digest())
    return digest.hexdigest()


def _manifest_name(source: Path) -> Optional[str]:
    for rel in _MANIFESTS:
        try:
            name = json.loads((source / rel).read_text(encoding="utf-8")).get("name")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(name, str) and name:
            return name
    return None


def _read_registry(grok_dir: Path) -> Optional[dict]:
    """Registry `repos` table ({} when absent); None when the file is unreadable or not the expected shape."""
    path = grok_dir / REGISTRY_FILE
    if not path.exists():
        return {}
    try:
        repos = json.loads(path.read_bytes()).get("repos", {})
    except (OSError, ValueError, AttributeError):
        return None
    ok = isinstance(repos, dict) and all(
        Path(key).parts == (key,) and key != ".."
        and isinstance(entry, dict) and isinstance(entry.get("plugins", {}), dict)
        for key, entry in repos.items()
    )
    return repos if ok else None


def _registered(grok_dir: Path, name: str) -> list[str]:
    return [key for key, entry in (_read_registry(grok_dir) or {}).items() if name in entry.get("plugins", {})]


def _clear(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    else:
        shutil.rmtree(path, ignore_errors=True)


def _legacy_stale(key: str, entry: dict) -> bool:
    """True for a pre-rename `coordinator-claude-*` registration whose local source directory is gone."""
    kind = entry.get("kind") if isinstance(entry.get("kind"), dict) else {}
    origin = kind.get("source_path")
    named = key.startswith(LEGACY_MARKETPLACE) or (isinstance(origin, str) and Path(origin).name == LEGACY_MARKETPLACE)
    return named and not (isinstance(origin, str) and Path(origin).is_dir())


def _real(path: object) -> str:
    return os.path.normcase(os.path.realpath(str(path)))


def managed_plugin_dir(name: str) -> Path:
    """The stripped copy Grok registers: <settings home>/unimatrix/grok-plugin/<manifest name>."""
    from coordinator_core._settings_home import settings_home

    return settings_home() / "unimatrix" / "grok-plugin" / name


def _managed_fault(managed: Path, want: Optional[str]) -> Optional[str]:
    """Why the managed copy is not the stripped copy of the source; None when it is."""
    got = tree_digest(managed)
    if got is None:
        return "is missing"
    if got != want:
        return "differs from the source"
    if leftovers := raw_leftovers(managed):
        return f"carries raw tree content: {', '.join(leftovers[:3])}"
    return None


@contextlib.contextmanager
def _managed_lock(managed: Path, wait: float) -> Iterator[None]:
    """Hold the managed copy's rebuild lock; raises OSError when another process keeps it for `wait` seconds."""
    managed.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(managed.with_name(f"{managed.name}.refresh.lock"), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        deadline = time.monotonic() + wait
        while not _try_lock(fd):
            if time.monotonic() >= deadline:
                raise OSError("another refresh still holds the lock")
            time.sleep(0.05)
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


def _sweep_work_dirs(managed: Path) -> None:
    """Remove the work folders of rebuilds that were killed. Call it under `_managed_lock`."""
    ours = re.compile(re.escape(f".{managed.name}.") + r"[a-z0-9_]{8}")  # the names tempfile.mkdtemp gives
    for entry in managed.parent.iterdir():
        if ours.fullmatch(entry.name) and entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry, ignore_errors=True)


def _build_managed(source: Path, managed: Path, want: Optional[str]) -> None:
    """Replace `managed` with a stripped copy of `source`; raises OSError and keeps the old copy on failure.

    invariant: `managed` only ever holds a complete stripped tree; it is absent only between the two renames.
    """
    def ignore(dirpath: str, names: list[str]) -> list[str]:
        base = Path(dirpath).relative_to(source)
        return [n for n in names
                if n == ".git" or (base / n).as_posix() in RAW_TREE_FILES | LOCAL_ONLY_FILES
                or (n in RAW_TREE_DIRS and os.path.isdir(os.path.join(dirpath, n)))]

    managed.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f".{managed.name}.", dir=managed.parent))
    new, old = work / "new", work / "old"
    had = False
    try:
        shutil.copytree(source, new, symlinks=True, ignore=ignore)
        if tree_digest(new) != want or raw_leftovers(new):
            raise OSError(f"{source} changed while it was copied")
        had = managed.exists() or managed.is_symlink()
        if had:
            os.rename(managed, old)
        try:
            os.rename(new, managed)
        except OSError:
            if had:
                try:
                    os.rename(old, managed)
                except OSError as exc:
                    raise OSError(f"{exc}; the previous copy is at {old}") from exc
            raise
    finally:
        # trap: when the old copy could not be put back, `work` holds the only one.
        if not (had and not managed.exists()):
            shutil.rmtree(work, ignore_errors=True)
        if managed.exists():
            _sweep_work_dirs(managed)


def _enrolled_grok_source() -> Optional[Path]:
    """The grok entry of <settings home>/unimatrix/enrolled-source.json; None when absent or unreadable."""
    from coordinator_core._settings_home import settings_home

    try:
        path = settings_home() / "unimatrix" / ENROLLED_SOURCE_FILE
        value = json.loads(path.read_text(encoding="utf-8")).get("grok")
    except (OSError, ValueError, AttributeError):
        return None
    return Path(value) if isinstance(value, str) and value else None


def _source_git(source: Path, *args: str) -> Optional[bytes]:
    from coordinator_core.git.run import run_git

    done = run_git(["--no-optional-locks", "-C", str(source), *args], binary=True)
    return done.stdout_bytes if done.returncode == 0 and not done.timed_out else None


def _source_fingerprint(source: Path) -> Optional[str]:
    """Digest of the source folder's committed tree plus each uncommitted path and its bytes; None when git cannot say.

    Reads only the uncommitted paths. Git-ignored files do not count.
    """
    if os.environ.keys() & {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"}:
        return None  # trap: these point git at another repo or index than the source's own
    head = _source_git(source, "rev-parse", "--show-toplevel", "HEAD:./")
    if head is None:
        return None
    status = _source_git(
        source, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all", "--", ".")
    if status is None:
        return None
    top, tree = head.split(b"\n")[:2]
    digest = hashlib.sha256(tree)
    for record in status.split(b"\0"):
        if not record:
            continue
        path = Path(os.fsdecode(top)) / os.fsdecode(record[3:])
        try:
            if path.is_symlink():
                data = os.fsencode(os.readlink(path))
            elif path.is_dir():
                return None  # a submodule or nested repo: its contents are not listed
            else:
                data = path.read_bytes()
        except FileNotFoundError:
            data = b""
        except OSError:
            return None
        digest.update(record + b"\0" + hashlib.sha256(data).digest())
    return digest.hexdigest()


def _refresh_state(source: Path, fingerprint: Optional[str], managed: Path) -> Optional[dict]:
    """What ties `managed` to the source state it was matched to; None when either side cannot be identified."""
    try:
        stat = os.stat(managed)
    except OSError:
        return None
    if fingerprint is None:
        return None
    # trap: the copy's identity is part of the record, so a rebuild by enrolment voids an older match.
    return {"source": str(source), "fingerprint": fingerprint, "copy": [stat.st_ino, stat.st_ctime_ns]}


def _matched(state_file: Path, state: Optional[dict]) -> bool:
    if state is None:
        return False
    try:
        return json.loads(state_file.read_bytes()) == state
    except (OSError, ValueError):
        return False


def _managed_registrations(repos: Mapping[str, dict]) -> set[str]:
    """Plugin names Grok holds as a Local registration from their managed folder."""
    names: set[str] = set()
    for entry in repos.values():
        kind = entry.get("kind") if isinstance(entry.get("kind"), dict) else {}
        origin = kind.get("source_path")
        if kind.get("type") != "Local" or not isinstance(origin, str):
            continue
        name = Path(origin).name
        if name in entry.get("plugins", {}) and _real(origin) == _real(managed_plugin_dir(name)):
            names.add(name)
    return names


def refresh_managed_plugin(
    *,
    home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    platform: Optional[str] = None,
    lock_wait: float = 30.0,
) -> Optional[PluginApply]:
    """Rebuild the managed copy Grok is registered from when the recorded grok source has moved on.

    None when there is nothing to do here: no recorded grok source, or Grok is not registered from the
    managed folder. Writes only under <settings home>/unimatrix/grok-plugin and runs no `grok` command.
    An unchanged git source costs two git calls and no `tree_digest`. A failure keeps the old copy and
    is returned with a status that is not `ok`.
    """
    source = _enrolled_grok_source()
    if source is None:
        return None
    grok_dir = _grok_dir(home, os.environ if env is None else env, platform)
    repos = _read_registry(grok_dir)
    if repos is None:
        return PluginApply(PLUGIN_REFUSED, source.name, (f"{grok_dir / REGISTRY_FILE}: unreadable or malformed",))
    registered = _managed_registrations(repos)
    if not registered:
        return None
    name = _manifest_name(source)
    if name is None:
        return PluginApply(
            PLUGIN_FAILED, source.name, (f"recorded grok source {source} is missing or has no plugin manifest",))
    if name not in registered:
        return PluginApply(PLUGIN_FAILED, name, (
            f"recorded grok source {source} is plugin {name}, but Grok is registered as {', '.join(sorted(registered))}",))
    managed = managed_plugin_dir(name)
    state_file = managed.with_name(f"{name}.refresh.json")
    if _matched(state_file, _refresh_state(source, _source_fingerprint(source), managed)):
        return PluginApply(PLUGIN_CURRENT, name)

    from coordinator_core.install import substrate as _substrate_mod

    blocked = _substrate_mod._refuse_machine_mutation(str(managed), what="grok plugin refresh", check_temp_path=False)
    if blocked:
        return PluginApply(PLUGIN_REFUSED, name, (blocked,))
    try:
        with _managed_lock(managed, lock_wait):
            # invariant: the fingerprint is taken before the copy, so the record is never newer than it.
            fingerprint = _source_fingerprint(source)
            if _matched(state_file, _refresh_state(source, fingerprint, managed)):
                return PluginApply(PLUGIN_CURRENT, name)
            want = tree_digest(source)
            fault = _managed_fault(managed, want)
            if fault:
                _build_managed(source, managed, want)
            state = _refresh_state(source, fingerprint, managed)
            if state is not None and _source_fingerprint(source) == fingerprint:
                _atomic_write(state_file, json.dumps(state).encode("utf-8"))
    except OSError as exc:
        return PluginApply(PLUGIN_FAILED, name, (f"managed copy {managed}: {exc}",))
    return PluginApply(PLUGIN_REFRESHED if fault else PLUGIN_CURRENT, name)


def _fault(entry: dict, source: Path, want: Optional[str]) -> Optional[str]:
    """Why this registry entry is not the effective registration of the managed copy `source`; None when it is."""
    kind = entry.get("kind") if isinstance(entry.get("kind"), dict) else {}
    origin = kind.get("source_path")
    if kind.get("type") != "Local" or not isinstance(origin, str):
        return f"registered from a non-local source ({kind.get('type')})"
    if _real(origin) != _real(source):
        gone = "" if Path(origin).is_dir() else " (that source is missing)"
        return f"registered from {origin}{gone}, not {source}"
    installed = Path(str(entry.get("path")))
    got = tree_digest(installed)
    if got is None or got != want:
        return "installed copy is missing or its bytes differ from the managed copy"
    if leftovers := raw_leftovers(installed):
        return f"installed copy still carries raw tree content: {', '.join(leftovers[:3])}"
    return None


def _config_outside_plugins(raw: Optional[bytes]) -> list[str]:
    """Stripped non-blank lines outside every `[plugins...]` table: the personal part Grok must leave alone."""
    if raw is None:
        return []
    kept: list[str] = []
    inside = False
    for line in raw.decode("utf-8", errors="replace").splitlines():
        text = line.strip()
        if text.startswith("["):
            inside = text.startswith("[plugins]") or text.startswith("[plugins.")
        if text and not inside:
            kept.append(text)
    return kept


def _data_outside_plugins(raw: Optional[bytes]) -> Optional[dict]:
    try:
        data = tomllib.loads((raw or b"").decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None
    data.pop("plugins", None)
    return data


_ENABLED_LINE = re.compile(r"^(\s*enabled\s*=\s*\[)(.*?)(\]\s*(?:#.*)?)$")


def _enable_in_config(raw: bytes, name: str) -> Optional[bytes]:
    """`raw` with `name` in `plugins.enabled` and every other byte kept; None when that cannot be done line-wise.

    trap: grok rewrites config.toml without its comments whenever it changes the enabled list, so the
    personal text is rebuilt from the saved bytes.
    """
    try:
        text = raw.decode("utf-8")
        plugins = tomllib.loads(text).get("plugins", {})
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None
    if not isinstance(plugins, dict) or not isinstance(plugins.get("enabled", []), list):
        return None
    if name in plugins.get("enabled", []):
        return raw
    item = json.dumps(name)
    lines = text.splitlines(keepends=True)
    header = None
    done = False
    for i, line in enumerate(lines):
        stripped = line.split("#")[0].strip()
        if stripped.startswith("["):
            if header is not None:
                break
            header = i if stripped == "[plugins]" else None
            continue
        match = _ENABLED_LINE.match(line.rstrip("\r\n")) if header is not None else None
        if match:
            inner = match.group(2).strip()
            newline = line[len(line.rstrip("\r\n")):]
            lines[i] = f"{match.group(1)}{inner + ', ' if inner else ''}{item}{match.group(3)}{newline}"
            done = True
            break
    if not done and header is not None:
        lines.insert(header + 1, f"enabled = [{item}]\n")
    elif not done:
        lines.append(("" if not text or text.endswith("\n") else "\n") + f"\n[plugins]\nenabled = [{item}]\n")
    merged = "".join(lines).encode("utf-8")
    try:
        ok = name in tomllib.loads(merged.decode("utf-8")).get("plugins", {}).get("enabled", [])
    except (tomllib.TOMLDecodeError, AttributeError):
        ok = False
    return merged if ok else None


def _read_opt(path: Path) -> Optional[bytes]:
    try:
        return path.read_bytes()
    except OSError:
        return None


def _personal(grok_dir: Path) -> tuple[Optional[str], Optional[str], Optional[bytes]]:
    return tree_digest(grok_dir / "skills"), tree_digest(grok_dir / "rules"), _read_opt(grok_dir / "config.toml")


def _snapshot(grok_dir: Path, keys: Iterable[str], dest: Path) -> None:
    """Copy registry.json, config.toml and each repo dir in `keys` under dest, byte for byte."""
    dest.mkdir(parents=True, exist_ok=True)
    for rel in (REGISTRY_FILE, Path("config.toml")):
        if (grok_dir / rel).is_file():
            shutil.copy2(grok_dir / rel, dest / rel.name)
    for key in keys:
        if (grok_dir / "installed-plugins" / key).is_dir():
            shutil.copytree(grok_dir / "installed-plugins" / key, dest / "repos" / key, symlinks=True)


def _restore(grok_dir: Path, dest: Path, keys_before: set[str]) -> None:
    """Undo a failed reconcile: drop repo dirs it created, put saved dirs, registry.json and config.toml back."""
    plugins = grok_dir / "installed-plugins"
    if plugins.is_dir():
        for child in plugins.iterdir():
            if child.is_dir() and child.name not in keys_before:
                _clear(child)
    saved = dest / "repos"
    if saved.is_dir():
        for child in saved.iterdir():
            _clear(plugins / child.name)
            shutil.copytree(child, plugins / child.name, symlinks=True)
    for rel in (REGISTRY_FILE, Path("config.toml")):
        target, copy = grok_dir / rel, dest / rel.name
        if copy.is_file():
            _atomic_write(target, copy.read_bytes())
        else:
            target.unlink(missing_ok=True)


def native_view(runner: Runner, env: Mapping[str, str], binary: str) -> Optional[dict]:
    """`grok inspect --json` for this home: the plugins, skills and instruction files Grok itself discovers; None on failure."""
    code, out = runner([binary, "inspect", "--json"], env)
    try:
        doc = json.loads(out[out.index("{"):]) if code == 0 and "{" in out else None
    except ValueError:
        return None
    return doc if isinstance(doc, dict) else None


def rules_undiscovered(view: dict, rules_dir: Path) -> tuple[str, ...]:
    """Files under rules_dir that Grok's own inspect does not list as global rules.

    trap: this proves interactive discovery only; print mode returned no marker for ordinary rules
    in the 146146a0 fixture and only an explicit `--rules` did, a separate control.
    """
    listed = {_real(row.get("path")) for row in view.get("projectInstructions") or []
              if isinstance(row, dict) and row.get("fileType") == "rules" and row.get("scope") == "global"}
    if not rules_dir.is_dir():
        return ()
    return tuple(sorted(str(p) for p in rules_dir.rglob("*.md") if p.is_file() and _real(p) not in listed))


def _native_fault(view: dict, name: str, installed: Path, source: Path) -> Optional[str]:
    rows = [r for r in view.get("plugins") or [] if isinstance(r, dict) and r.get("name") == name]
    if len(rows) != 1:
        return f"grok inspect lists {len(rows)} plugins named {name}, expected 1"
    row = rows[0]
    if row.get("enabled") is not True or row.get("trusted") is not True:
        return f"grok inspect shows {name} enabled={row.get('enabled')} trusted={row.get('trusted')}"
    if _real(row.get("path")) != _real(installed):
        return f"grok inspect loads {name} from {row.get('path')}, not {installed}"
    loaded = [s for s in view.get("skills") or [] if isinstance(s, dict)
              and isinstance(s.get("source"), dict) and s["source"].get("plugin_name") == name]
    # invariant: Grok loads one entry per name, so a command and a skill sharing a name count once.
    wanted = len({p.parent.name for p in source.glob("skills/*/SKILL.md")} | {p.stem for p in source.glob("commands/*.md")})
    if len(loaded) != wanted:
        return f"grok inspect loads {len(loaded)} of {wanted} skills from {name}"
    return None


def reconcile_plugin(
    source: Path,
    *,
    home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    check: bool = False,
    platform: Optional[str] = None,
    runner: Optional[Runner] = None,
    deep: bool = False,
    now: Optional[int] = None,
    lock_wait: float = 30.0,
) -> PluginApply:
    """Make one Grok registration of the managed copy of `source`, with managed and installed bytes matching it.

    Compares effective state (source against managed copy, registry source, managed against installed digest),
    never a CLI exit code: `grok plugin update` of a local plugin reports success while the installed copy is
    stale or its source is gone. A drifted managed copy is rebuilt first. A stale, moved or duplicate
    registration is saved under <grok home>/coordinator-plugin-backup, removed and installed fresh from the
    managed copy; the new copy is checked against the registry, the bytes and `grok inspect`,
    and any failed step restores registry.json, config.toml and the saved repo dirs byte for byte. Personal
    skills and rules are never written and are checked unchanged; config.toml may differ only inside
    `[plugins]`. check=True spawns and writes nothing; deep=True also runs `grok inspect` when current.
    """
    env = dict(os.environ if env is None else env)
    source = Path(source)
    grok_dir = _grok_dir(home, env, platform)
    name = _manifest_name(source)
    if name is None or name.startswith(".") or "\\" in name or Path(name).parts != (name,):
        return PluginApply(PLUGIN_REFUSED, source.name, (f"{source}: no plugin manifest with a usable name; nothing registered",))
    repos = _read_registry(grok_dir)
    if repos is None:
        return PluginApply(PLUGIN_REFUSED, name, (f"{grok_dir / REGISTRY_FILE}: unreadable or malformed; left untouched",))
    want = tree_digest(source)
    managed = managed_plugin_dir(name)
    notes: list[str] = []
    mine = {key: entry for key, entry in repos.items() if name in entry.get("plugins", {})}
    managed_fault = _managed_fault(managed, want)
    if managed_fault:
        notes.append(f"managed copy {managed} {managed_fault}")
    held = tree_digest(managed)
    faults = {key: _fault(entry, managed, held) for key, entry in mine.items()}
    good = [key for key, fault in faults.items() if fault is None]
    stale = [key for key, fault in faults.items() if fault is not None]
    notes.extend(f"{key}: {faults[key]}" for key in stale)
    if len(good) > 1:
        notes.append(f"{len(good)} registrations match {managed}; collapsing to one")
    current = len(good) == 1 and not stale and managed_fault is None
    if check or (current and not deep):
        return PluginApply(PLUGIN_CURRENT if current else PLUGIN_WOULD_CHANGE, name, tuple(notes))
    run = runner or _run_grok
    binary = "grok" if runner else next(
        (w for n in host_registry.spec("grok").binaries if (w := shutil.which(n, path=env.get("PATH")))), None)
    if binary is None:
        return PluginApply(PLUGIN_UNAVAILABLE, name, (*notes, "grok CLI absent; plugin not registered"))
    base = [binary, "plugin"]
    if current:
        view = native_view(run, env, binary)
        fault = "grok inspect failed" if view is None else _native_fault(view, name, Path(str(mine[good[0]].get("path"))), source)
        missing = () if view is None else rules_undiscovered(view, grok_dir / "rules")
        return PluginApply(PLUGIN_FAILED if fault else PLUGIN_CURRENT, name, (*notes, *([fault] if fault else [])), missing)

    from coordinator_core.install import substrate as _substrate_mod

    for target_path in (grok_dir, managed):
        blocked = _substrate_mod._refuse_machine_mutation(str(target_path), what="grok plugin registration", check_temp_path=False)
        if blocked:
            raise HostInstallRefused(blocked)
    stamp = int(time.time()) if now is None else now
    backup = grok_dir / BACKUP_DIR / f"{name}-{stamp}"
    keys_before = set(repos)
    before = _personal(grok_dir)
    if managed_fault is not None:
        try:
            with _managed_lock(managed, lock_wait):
                if _managed_fault(managed, want) is not None:
                    _build_managed(source, managed, want)
        except OSError as exc:
            return PluginApply(PLUGIN_FAILED, name, (*notes, f"managed copy not built ({exc}); Grok unchanged"))
    try:
        _snapshot(grok_dir, mine, backup)
    except OSError as exc:
        return PluginApply(PLUGIN_FAILED, name, (*notes, f"backup not written ({exc}); Grok unchanged"))
    failure: Optional[str] = None
    if any(_legacy_stale(key, mine[key]) for key in stale):
        code, out = run([*base, "marketplace", "remove", LEGACY_MARKETPLACE], env)
        notes.append(f"stale {LEGACY_MARKETPLACE} marketplace " + ("removed" if code == 0 else f"not removed (exit {code})"))
    for _ in range(len(mine) + 1):
        if not _registered(grok_dir, name):
            break
        code, out = run([*base, "uninstall", name, "--confirm"], env)
        if code != 0:
            failure = f"grok plugin uninstall {name} exited {code}: {out.strip()[:200]}"
            break
    else:
        failure = f"{name} still registered after {len(mine) + 1} uninstalls"
    if failure is None:
        code, out = run([*base, "install", str(managed), "--trust"], env)
        if code != 0:
            failure = f"grok plugin install exited {code}: {out.strip()[:200]}"
    missing: tuple[str, ...] = ()
    if failure is None:
        try:
            for key, installed in (_read_registry(grok_dir) or {}).items():
                if name in installed.get("plugins", {}) and isinstance(installed.get("path"), str):
                    target = Path(installed["path"])
                    if target.resolve() in (source.resolve(), managed.resolve()):
                        failure = "installed copy points to the source checkout or the managed copy"
                        break
                    plugins = grok_dir / "installed-plugins"
                    if target.is_symlink() or target.resolve() != plugins.resolve() / key:
                        failure = "installed copy is outside its managed registry directory"
                        break
                    _strip_raw(target)
        except OSError as exc:
            failure = f"installed copy could not be cleaned: {exc}"
        if failure is None:
            failure, missing = _verify(grok_dir, run, env, binary, name, managed, want, before)
    if failure is not None:
        try:
            _restore(grok_dir, backup, keys_before)
        except OSError as exc:
            failure += f"; rollback incomplete ({exc}); saved copy at {backup}"
        else:
            failure += f"; restored from {backup}"
        return PluginApply(PLUGIN_FAILED, name, (*notes, failure))
    _prune(grok_dir / BACKUP_DIR, name)
    published: tuple[str, ...] = ()
    plugins_dir = _real(grok_dir / "installed-plugins")
    earlier = [Path(e["path"]) for e in mine.values()
               if isinstance(e.get("path"), str) and os.path.dirname(_real(e["path"])) == plugins_dir]
    try:
        for _key, installed in (_read_registry(grok_dir) or {}).items():
            if name in installed.get("plugins", {}) and isinstance(installed.get("path"), str):
                published = publish_workflow_stubs(grok_dir, Path(installed["path"]), earlier)
                break
    except OSError as exc:
        published = (f"workflow stubs not published ({exc})",)
    return PluginApply(
        PLUGIN_REGISTERED, name,
        (*notes, *published, f"registered {name} from {managed} (copy of {source}); previous state saved at {backup}"),
        missing,
    )


def _links_into(link: Path, roots: Sequence[Path]) -> bool:
    if not link.is_symlink():
        return False
    target = Path(_real(os.path.join(link.parent, os.readlink(link))))
    return any(target.is_relative_to(_real(root)) for root in roots)


def publish_workflow_stubs(grok_dir: Path, plugin_root: Path, replaced: Sequence[Path] = ()) -> tuple[str, ...]:
    """Link each plugin ``workflows/*.js`` into ``<grok home>/workflows`` under its bare name.

    Grok names a workflow only from that directory or a repo ``.grok/workflows``, and it rejects a
    colon, so ``coordinator:bug-blitz`` never reaches PreToolUse. The hook already accepts the bare
    stub name. ``.mjs`` run scripts stay out: Grok would execute them, and they are fired by path
    after emit. A link into an earlier installed copy in ``replaced`` is moved to this one; any other
    file that is not already our symlink is left alone.
    """
    source = plugin_root / "workflows"
    dest = grok_dir / "workflows"
    notes: list[str] = []
    for link in sorted(dest.glob("*.js")):
        if _links_into(link, replaced) and not (source / link.name).is_file():
            link.unlink()
            notes.append(f"removed workflow link {link.name}")
    if not source.is_dir():
        return (*notes, "no plugin workflows directory")
    dest.mkdir(parents=True, exist_ok=True)
    for src in sorted(source.glob("*.js")):
        link = dest / src.name
        if link.is_symlink() and link.resolve() == src.resolve():
            notes.append(f"workflow {src.name} already linked")
            continue
        if _links_into(link, replaced):
            link.unlink()
        if link.exists() or link.is_symlink():
            notes.append(f"left existing workflow {src.name}")
            continue
        link.symlink_to(src)
        notes.append(f"linked workflow {src.name}")
    return tuple(notes)


def _verify(grok_dir: Path, run: Runner, env: Mapping[str, str], binary: str, name: str, source: Path,
            want: Optional[str], before: tuple) -> tuple[Optional[str], tuple[str, ...]]:
    """(failure, undiscovered rules) for a fresh registration; failure None when every effective artifact matches."""
    repos = _read_registry(grok_dir)
    if repos is None:
        return "registry.json unreadable after install", ()
    entries = {k: e for k, e in repos.items() if name in e.get("plugins", {})}
    if len(entries) != 1:
        return f"{len(entries)} registrations of {name} after install, expected 1", ()
    (key, entry), = entries.items()
    fault = _fault(entry, source, want)
    if fault:
        return f"installed copy is not the source: {fault}", ()
    after = _personal(grok_dir)
    if after[0] != before[0] or after[1] != before[1]:
        return "personal skills or rules changed during install", ()
    if before[2] is not None and _config_outside_plugins(after[2]) != _config_outside_plugins(before[2]):
        merged = _enable_in_config(before[2], name)
        if merged is None or _data_outside_plugins(before[2]) != _data_outside_plugins(after[2]):
            return "config.toml changed outside [plugins]", ()
        _atomic_write(grok_dir / "config.toml", merged)
        if _config_outside_plugins(merged) != _config_outside_plugins(before[2]):
            return "config.toml changed outside [plugins]", ()
    view = native_view(run, env, binary)
    if view is None:
        return "grok inspect failed after install", ()
    fault = _native_fault(view, name, Path(str(entry.get("path"))), source)
    return fault, rules_undiscovered(view, grok_dir / "rules")


def _tree_bytes(path: Path) -> int:
    total = 0
    for dirpath, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(dirpath, f)).st_size
            except OSError:
                pass
    return total


def _prune(root: Path, name: str) -> None:
    """After a verified reconcile: drop every saved repo tree (metadata only is kept), keep the newest KEEP_BACKUPS, and hold the backup dir under BACKUP_MAX_BYTES."""
    saved = sorted(p for p in root.glob(f"{name}-*") if p.is_dir())
    for old in saved[:-KEEP_BACKUPS]:
        shutil.rmtree(old, ignore_errors=True)
    kept = saved[-KEEP_BACKUPS:]
    for keep in kept:
        shutil.rmtree(keep / "repos", ignore_errors=True)
    while len(kept) > 1 and _tree_bytes(root) > BACKUP_MAX_BYTES:
        shutil.rmtree(kept.pop(0), ignore_errors=True)


WRITE_SURFACE = WriteSurfaceDeclaration(
    writer_id="host-install-grok",
    source_module="coordinator_core.install.host_install_grok",
    clauses=(
        StaticClause(
            entries=(
                WriteSurfaceEntry(kind="file-path", path="<settings-home>/unimatrix/grok-plugin/<plugin>", reason="reconcile_plugin: stripped copy of the plugin source that Grok registers; replaced by rename from a sibling staging folder"),
                WriteSurfaceEntry(kind="file-path", path="<settings-home>/unimatrix/grok-plugin/<plugin>.refresh.json", reason="refresh_managed_plugin: source state the managed copy was last matched to"),
                WriteSurfaceEntry(kind="file-path", path="<settings-home>/unimatrix/grok-plugin/<plugin>.refresh.lock", reason="refresh_managed_plugin and reconcile_plugin: advisory lock held across a rebuild; left in place"),
                WriteSurfaceEntry(kind="file-path", path="<home>/.grok/installed-plugins/registry.json", reason="reconcile_plugin: restored byte for byte when an install step fails"),
                WriteSurfaceEntry(kind="file-path", path="<home>/.grok/config.toml", reason="reconcile_plugin: restored byte for byte when an install step fails; Grok itself edits only [plugins]"),
                WriteSurfaceEntry(kind="file-path", path="<home>/.grok/coordinator-plugin-backup/<plugin>-<epoch>", reason="reconcile_plugin: saved registry, config and replaced repo dirs; repo dirs are dropped once verified, the newest three registry/config pairs are kept"),
                WriteSurfaceEntry(kind="file-path", path="<home>/.grok/trusted_folders.toml", reason="apply: (under $GROK_HOME when set) appends a trusted [folders.'<checkout>'] table per missing checkout"),
                WriteSurfaceEntry(kind="file-path", path="<home>/.grok/trusted_folders.toml.lock", reason="apply: advisory lock held across the write; the file is removed after only when apply created it"),
            ),
        ),
    ),
)
