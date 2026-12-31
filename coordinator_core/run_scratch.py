"""Run-scratch contract: claim, finish and sweep directories under the box scratch or build root (docs/reference/run-scratch-contract.md)."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType

try:
    from coordinator_core._settings_home import settings_home
    from coordinator_core.shared_read import read_bytes_shared
except ImportError:  # publish loads this file by path before `coordinator_core` is importable
    import importlib.util

    def _sibling(name: str) -> ModuleType:
        spec = importlib.util.spec_from_file_location(f"_run_scratch{name}", Path(__file__).with_name(f"{name}.py"))
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module

    settings_home = _sibling("_settings_home").settings_home
    read_bytes_shared = _sibling("shared_read").read_bytes_shared

MARK_FILE = ".owner.json"
SCRATCH = "scratch"
BUILD = "build"
KEEP_DEFAULT = 2
CLAIM_SWEEP_CAP = 8
MARKLESS_MAX_AGE_S = 24 * 3600
_STAMP_FMT = "%Y%m%dT%H%M%SZ"
_NAME_RE = re.compile(r"^(?P<slug>.+)\.(?P<ts>\d{8}T\d{6}Z)\.(?P<pid>\d+)$")
_KEYS = {SCRATCH: "paths.scratch_root", BUILD: "paths.build_root"}
_BAD_SEGMENT_CHARS = frozenset('/\\:\0')


def _machine_resolver() -> ModuleType | None:
    """``coordinator_core.machine_resolver`` when importable, else None (a vendored copy)."""
    try:
        from coordinator_core import machine_resolver
    except ImportError:
        return None
    return machine_resolver


def _registry_dir() -> Path:
    override = os.environ.get("MACHINE_LOCAL_REGISTRY_DIR")
    if override:
        return Path(override)
    return settings_home() / "machine-local"


def _toml_get(key: str) -> str | None:
    """``key`` from registry.local.toml then registry.toml; nested table and flat dotted-key forms both read."""
    try:
        import tomllib
    except ImportError:
        return None
    section, _, leaf = key.partition(".")
    for name in ("registry.local.toml", "registry.toml"):
        try:
            data = tomllib.loads(read_bytes_shared(_registry_dir() / name).decode("utf-8"))
        except (OSError, ValueError):
            continue
        nested = data.get(section)
        value = data.get(key)
        if value is None and isinstance(nested, dict):
            value = nested.get(leaf)
        if isinstance(value, str) and value:
            return value
    return None


def _path_key(path) -> str:
    return os.path.normcase(os.path.abspath(os.path.expanduser(str(path)))).replace("\\", "/").rstrip("/")


def _protected_roots() -> list[str] | None:
    """``paths.protected_roots`` of both registries as comparison keys (a trailing ``/*`` names the folder too), or None
    when a registry is there but cannot be read: the caller then deletes nothing."""
    try:
        import tomllib
    except ImportError:
        return None
    found: list[str] = []
    for name in ("registry.local.toml", "registry.toml"):
        try:
            data = tomllib.loads(read_bytes_shared(_registry_dir() / name).decode("utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            return None
        nested = data.get("paths")
        for value in (data.get("paths.protected_roots"), nested.get("protected_roots") if isinstance(nested, dict) else None):
            if value is None:
                continue
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                return None
            found += [_path_key(v.replace("\\", "/").removesuffix("/*")) for v in value if v.strip()]
    return found


def _is_protected(path, protected: list[str]) -> bool:
    """True for a protected folder and everything inside it."""
    key = _path_key(path)
    return any(key == root or key.startswith(root + "/") for root in protected)


def _holds_protected(path, protected: list[str]) -> bool:
    """True when a protected folder is ``path``, holds it, or lies inside it."""
    key = _path_key(path)
    return _is_protected(path, protected) or any(root.startswith(key + "/") for root in protected)


def _is_plain_dir(entry: os.DirEntry) -> bool:
    """A real folder. trap: ``is_dir(follow_symlinks=False)`` is True for a Windows junction."""
    if not entry.is_dir(follow_symlinks=False):
        return False
    return not getattr(entry.stat(follow_symlinks=False), "st_reparse_tag", 0)


def env_name(key: str) -> str:
    """The env var that pins ``key`` (``MACHINE_LOCAL_<KEY>``)."""
    return "MACHINE_LOCAL_" + key.upper().replace(".", "_")


def root_env_name(root: str) -> str:
    """The env var that pins the ``SCRATCH`` or ``BUILD`` root."""
    return env_name(_KEYS[root])


def configured(key: str) -> str | None:
    """The machine-local value of ``key`` (env, then local registry, registry), or None when unset or empty."""
    env = os.environ.get(env_name(key))
    if env:
        return env
    resolver = _machine_resolver()
    if resolver is not None:
        return resolver.registry_get(key) or None
    return _toml_get(key)


SCRATCH_PIN_ENV = "COORDINATOR_SCRATCH_ROOT_PIN"
BUILD_PIN_ENV = "COORDINATOR_BUILD_ROOT_PIN"


def scratch_root(fallback=None) -> Path:
    """``paths.scratch_root`` (not created); ``SCRATCH_PIN_ENV`` wins before the resolver; unset yields ``fallback``,
    else ``<tempdir>/coordinator``."""
    value = os.environ.get(SCRATCH_PIN_ENV) or configured(_KEYS[SCRATCH])
    if value:
        return Path(value)
    return Path(fallback) if fallback is not None else Path(tempfile.gettempdir()) / "coordinator"


def build_root(fallback=None) -> Path:
    """``paths.build_root`` (not created); ``BUILD_PIN_ENV`` wins before the resolver; unset yields ``scratch_root(fallback)``."""
    value = os.environ.get(BUILD_PIN_ENV) or configured(_KEYS[BUILD])
    return Path(value) if value else scratch_root(fallback)


def _root_for(root: str) -> Path:
    if root == SCRATCH:
        return scratch_root()
    if root == BUILD:
        return build_root()
    raise ValueError(f"root must be 'scratch' or 'build': {root!r}")


def _segment(value, what: str) -> str:
    text = str(value)
    if not text or text in (".", "..") or _BAD_SEGMENT_CHARS & set(text):
        raise ValueError(f"{what} must be one path segment: {value!r}")
    return text


def _pid_alive_windows(pid: int) -> bool:
    """invariant: access denied (another user's pid) is doubt and reads alive."""
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    handle = k32.OpenProcess(0x1000, False, pid)
    if not handle:
        return ctypes.get_last_error() == 5
    try:
        code = wintypes.DWORD()
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return True
        return code.value == 259
    finally:
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle(handle)


def _pid_alive_posix(pid: int) -> bool:
    """trap: signal 0 only probes on POSIX; ``os.kill(pid, 0)`` terminates on Windows."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def pid_alive(pid) -> bool:
    """False for a non-numeric, non-positive or exited pid; True when the answer is doubtful."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        return _pid_alive_windows(pid) if os.name == "nt" else _pid_alive_posix(pid)
    except Exception:
        return True


SCHEMES = ("win-filetime", "posix-ns")


def proc_start_scheme() -> str:
    """The clock `proc_start` tokens are on here: ``win-filetime`` on win32, else ``posix-ns`` (integer epoch ns)."""
    return "win-filetime" if sys.platform == "win32" else "posix-ns"


def _proc_start_linux(pid: int) -> str:
    with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as fh:
        jiffies = int(fh.read().rpartition(")")[2].split()[19])
    btime = 0
    with open("/proc/stat", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if line.startswith("btime "):
                btime = int(line.split()[1])
                break
    return str(btime * 10**9 + jiffies * 10**9 // os.sysconf("SC_CLK_TCK"))


def _proc_start_windows(pid: int) -> str | None:
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    handle = k32.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        if not k32.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            return None
        return str((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime)
    finally:
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle(handle)


def _proc_start_darwin(pid: int) -> str | None:
    import ctypes
    import ctypes.util
    import struct

    libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    mib = (ctypes.c_int * 4)(1, 14, 1, pid)
    size = ctypes.c_size_t(0)
    if libc.sysctl(mib, 4, None, ctypes.byref(size), None, 0) != 0 or size.value < 16:
        return None
    buf = ctypes.create_string_buffer(size.value)
    if libc.sysctl(mib, 4, buf, ctypes.byref(size), None, 0) != 0 or size.value < 16:
        return None
    sec, usec = struct.unpack_from("@qi", buf.raw, 0)
    return str(sec * 10**9 + usec * 1000)


def proc_start(pid: int | str | None) -> str | None:
    """The process start token of ``pid`` on the `proc_start_scheme` clock, or None where it cannot be read (no subprocess)."""
    try:
        pid = int(pid or 0)
        if pid <= 0:
            return None
        if sys.platform == "win32":
            return _proc_start_windows(pid)
        if sys.platform.startswith("linux"):
            return _proc_start_linux(pid)
        if sys.platform == "darwin":
            return _proc_start_darwin(pid)
    except Exception:
        return None
    return None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _write_mark(directory: Path, mark: dict) -> None:
    tmp = directory / f"{MARK_FILE}.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(mark, sort_keys=True), encoding="utf-8")
    os.replace(tmp, directory / MARK_FILE)


def read_mark(directory) -> dict | None:
    """The parsed ``.owner.json`` of ``directory``, or None when absent, unreadable or not an object."""
    try:
        data = json.loads((Path(directory) / MARK_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


_read_mark = read_mark


def _configured_roots() -> list[Path]:
    out = []
    for pin, key in ((SCRATCH_PIN_ENV, _KEYS[SCRATCH]), (BUILD_PIN_ENV, _KEYS[BUILD]), (None, "paths.durable_root"),
                     (None, "paths.tools_root")):
        value = (os.environ.get(pin) if pin else None) or configured(key)
        if value:
            out.append(Path(value))
    return out


def _root_child(path: Path) -> tuple[Path, Path] | None:
    """``(root, direct child of it holding path)`` for the deepest configured root above ``path``, else None."""
    best: tuple[int, Path, Path] | None = None
    for root in _configured_roots():
        for norm in (os.path.abspath, os.path.realpath):
            base, target = Path(os.path.normcase(norm(root))), Path(os.path.normcase(norm(path)))
            if base not in target.parents:
                continue
            depth = len(base.parts)
            if best is None or depth > best[0]:
                best = (depth, root, root / Path(norm(path)).parts[depth])
            break
    return None if best is None else (best[1], best[2])


def _engine_mark(writer: str, process_bound: bool, pid: int) -> dict:
    """invariant: never carries ``complete``, so no sweep reads it as a claim."""
    mark = {
        "owner_kind": "engine",
        "owner_id": writer,
        "repo": None,
        "created": _now().isoformat(),
        "ttl_hours": None,
        "process_bound": process_bound,
    }
    if process_bound:
        mark.update(pid=pid, procStart=proc_start(pid), procStartScheme=proc_start_scheme())
    return mark


def _try_engine_mark(folder: Path, writer: str, process_bound: bool, pid: int) -> bool:
    try:
        _write_mark(folder, _engine_mark(writer, process_bound, pid))
    except Exception:
        return False
    return True


def ensure_root_entry(path, writer: str, process_bound: bool = False) -> Path:
    """``mkdir -p path``, marking the direct child of a configured root that holds it when this call's own mkdir made it.

    ``writer`` names the creating code; ``process_bound`` ties the mark to this process when ``path`` is that direct
    child itself, else the folder is standing. Outside every configured root it only creates. A failed mark never fails the creation.
    """
    target = Path(path)
    try:
        found = _root_child(target)
    except Exception:
        found = None
    if found is not None:
        root, child = found
        root.mkdir(parents=True, exist_ok=True)
        try:
            child.mkdir()
        except FileExistsError:
            pass
        else:
            # invariant: a shared ancestor of `target` is never process-bound; it outlives this process.
            own = os.path.normcase(os.path.realpath(child)) == os.path.normcase(os.path.realpath(target))
            _try_engine_mark(child, writer, process_bound and own, os.getpid())
    target.mkdir(parents=True, exist_ok=True)
    return target


def mark_root_child(folder, writer: str, process_bound: bool = False) -> bool:
    """Mark ``folder`` when its parent is a configured root; call only when your own mkdir made it. Never raises."""
    try:
        target = Path(folder)
        found = _root_child(target)
        if found is None or os.path.normcase(os.path.realpath(found[1])) != os.path.normcase(os.path.realpath(target)):
            return False
        return _try_engine_mark(target, writer, process_bound, os.getpid())
    except Exception:
        return False


def bind_root_mark(folder, pid: int) -> bool:
    """Rebind the engine mark of ``folder`` to the process ``pid``; False when it has no engine mark. Never raises."""
    target = Path(folder)
    mark = read_mark(target)
    if mark is None or mark.get("owner_kind") != "engine":
        return False
    # external-constraint: Windows refuses to replace a mark while another process reads it.
    for wait in (0.0, 0.01, 0.05):
        time.sleep(wait)
        if _try_engine_mark(target, str(mark.get("owner_id")), True, int(pid)):
            return True
    return False


def _is_claim_mark(mark: dict | None) -> bool:
    return mark is not None and "procStart" in mark and "complete" in mark


def _claim_mark(pid: int, root: str, complete: bool = False, started: str | None = None) -> dict:
    stamp = started or _now().isoformat()
    return {
        "pid": pid,
        "procStart": proc_start(pid),
        "procStartScheme": proc_start_scheme(),
        "startedAt": stamp,
        "complete": complete,
        "root": root,
        "owner_kind": "pid",
        "owner_id": str(pid),
        "created": stamp,
        "repo": None,
        "ttl_hours": None,
    }


def _clear_readonly_and_retry(func, path, _exc) -> None:
    os.chmod(path, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
    func(path)


def _remove(path: Path) -> bool:
    """Best-effort delete of one claim leaf; a path whose name is not a claim name (a kind dir, repo dir or root) is
    refused untouched. A dir that survives is re-marked dead so the next sweep retries it. Never raises."""
    if not _NAME_RE.match(path.name):
        return False
    before = read_mark(path)
    try:
        if sys.version_info >= (3, 12):
            shutil.rmtree(path, ignore_errors=False, onexc=_clear_readonly_and_retry)
        else:
            shutil.rmtree(path, ignore_errors=False, onerror=_clear_readonly_and_retry)
    except OSError:
        pass
    if not path.exists():
        return True
    try:
        if before is not None and before.get("pid") != os.getpid() and owner_verdict(before) != "dead":
            if read_mark(path) is None:
                _write_mark(path, before)
        else:
            _write_mark(path, _claim_mark(0, SCRATCH))
    except OSError:
        pass
    return False


def owner_verdict(mark: dict) -> str:
    """``dead`` for an exited pid or a same-scheme start token that differs; ``held`` for a live pid whose
    ``procStartScheme`` is missing, unknown or not `proc_start_scheme()` (tokens on different clocks are never compared);
    or whose current start token cannot be read or is not a decimal integer; else ``alive``."""
    pid = mark.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or not pid_alive(pid):
        return "dead"
    scheme = mark.get("procStartScheme")
    if scheme not in SCHEMES or scheme != proc_start_scheme():
        return "held"
    recorded = mark.get("procStart")
    if recorded:
        current = proc_start(pid)
        if current is None or not str(current).isdigit():
            return "held"
        if current != str(recorded):
            return "dead"
    return "alive"


def _name_pid_may_own(name: str) -> bool:
    """True when the pid in a claim ``name`` is alive and did not start after the name's stamp (a process younger than
    the claim is a reused pid, never its owner); an unreadable start token keeps the entry."""
    match = _NAME_RE.match(name)
    if not match or not pid_alive(match.group("pid")):
        return False
    token = proc_start(match.group("pid"))
    if token is None or not token.isdigit():
        return True
    seconds = int(token) / 1e9 if int(token) >= 10**18 else int(token) / 1e7 - 11644473600
    try:
        stamp = datetime.strptime(match.group("ts"), _STAMP_FMT).replace(tzinfo=timezone.utc).timestamp()
    except ValueError:  # digits that are no date: not a name `claim` makes
        return False
    return seconds <= stamp + 60


def owner_alive(mark: dict) -> bool:
    """False only when `owner_verdict` is ``dead``; a held mark reads alive."""
    return owner_verdict(mark) != "dead"


def _held(keep_if: Callable[[Path], bool] | None, path: Path) -> bool:
    """invariant: a ``keep_if`` that raises holds the entry."""
    if keep_if is None:
        return False
    try:
        return bool(keep_if(path))
    except Exception:
        return True


IDENTITY_LOG_CAP = 200


def identity(action: str, path, *, run_id: str = "", site: str = "") -> dict:
    """Who did ``action`` to ``path`` and when: run id, call site, this process's pid, start token and its scheme, plus a
    UTC stamp (one bounded record; ``runId`` and ``site`` are always present)."""
    pid = os.getpid()
    return {
        "action": action, "path": str(path), "runId": run_id, "site": site, "pid": pid,
        "procStart": proc_start(pid), "procStartScheme": proc_start_scheme(), "at": _now().isoformat(),
    }


def append_identity(log, record: dict, cap: int = IDENTITY_LOG_CAP) -> None:
    """Append ``record`` as one JSON line to ``log``, keeping only the newest ``cap`` lines. Never raises."""
    try:
        target = Path(log)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            lines = target.read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
        lines = [*lines[-(cap - 1):], json.dumps(record, sort_keys=True)]
        tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.replace(tmp, target)
    except (OSError, ValueError):
        pass


def identity_recorder(log, run_id: str = "", site: str = "") -> Callable[[dict], None]:
    """A ``record`` callback for `claim`, `finish` and `sweep_kind` that appends to the bounded ``log``; a non-empty
    ``run_id`` or ``site`` overrides the record's own."""
    def _record(rec: dict) -> None:
        if run_id:
            rec["runId"] = run_id
        if site:
            rec["site"] = site
        append_identity(log, rec)

    return _record


def holder_mark_ok(holder_dir) -> tuple[bool, str]:
    """``(True, "")`` when ``holder_dir`` exists and its mark carries this process's pid, start token and scheme; else
    ``(False, "missing")`` or ``(False, "foreign")``. Read-only: never recreates the dir."""
    target = Path(holder_dir)
    if not target.is_dir():
        return False, "missing"
    mark = read_mark(target)
    pid = os.getpid()
    if (
        mark is None or mark.get("pid") != pid or mark.get("procStartScheme") != proc_start_scheme()
        or mark.get("procStart") != proc_start(pid)
    ):
        return False, "foreign"
    return True, ""


def kind_dir_for(repo: str, kind: str, root: str = SCRATCH) -> Path:
    """The ``<root>/<repo>/<kind>/`` dir `claim` creates under."""
    return _root_for(root) / _segment(repo, "repo") / _segment(kind, "kind")


def _own_journal():
    """A settings-home deletion journal, or None where the engine is not importable."""
    try:
        from coordinator_core.ops.deletion_journal import DeletionJournal
    except ImportError:
        return None
    return DeletionJournal(None, "run_scratch")


def _run_list_keep(root: Path) -> Callable[[Path], bool] | None:
    """The keep-list question of one sweep, None in a repo's vendored copy, which has no engine to ask. A fault
    holds every entry; in the engine's own file a failed import is one (a roll replaces the package)."""
    try:
        from coordinator_core.ops import kept_runs
    except ImportError:
        return (lambda _path: True) if Path(__file__).parent.name == "coordinator_core" else None
    try:
        return kept_runs.open_pass(root, "run_scratch", box_wide=True).holds
    except Exception:  # noqa: BLE001
        return lambda _path: True


def sweep_kind(
    kind_dir, keep: int = KEEP_DEFAULT, cap: int | None = None, keep_if: Callable[[Path], bool] | None = None,
    record: Callable[[dict], None] | None = None,
    journal=None,
) -> list[str]:
    """`sweep` of one ``<root>/<repo>/<kind>/`` dir; an entry ``keep_if`` holds is live and never counts against ``keep``.
    ``record`` receives an `identity("sweep", path)` for each removed entry; ``journal`` is a `DeletionJournal`,
    one of its own when not given."""
    kind_dir = Path(kind_dir)
    try:
        entries = [e for e in os.scandir(kind_dir) if _NAME_RE.match(e.name) and _is_plain_dir(e)]
    except OSError:
        return []
    doomed: list[Path] = []
    complete: list[tuple[str, int, Path]] = []
    for entry in entries:
        path = Path(entry.path)
        mark = read_mark(path)
        if _held(keep_if, path):
            continue
        if mark is None:
            try:
                if time.time() - entry.stat().st_mtime > MARKLESS_MAX_AGE_S and not _name_pid_may_own(entry.name):
                    doomed.append(path)
            except OSError:
                pass
        elif not _is_claim_mark(mark):
            continue
        elif mark.get("complete") is True:
            head, _, pid = entry.name.rpartition(".")
            complete.append((head.rpartition(".")[2], int(pid), path))
        elif owner_verdict(mark) == "dead":
            doomed.append(path)
    complete.sort(reverse=True)
    doomed.extend(p for _, _, p in complete[max(keep, 0):])
    owned = None
    listed = _run_list_keep(kind_dir) if doomed else None
    doomed = [path for path in doomed if not _held(listed, path)]
    if doomed and journal is None:
        journal = owned = _own_journal()
    removed: list[str] = []
    for path in doomed[: cap if cap is not None else len(doomed)]:
        fresh = read_mark(path)
        if fresh is not None and _is_claim_mark(fresh) and fresh.get("complete") is not True and owner_verdict(fresh) != "dead":
            continue
        if journal is not None:
            journal.before([(path, None)])
        gone = _remove(path)
        if journal is not None:
            journal.after(path, error=None if gone else "still on disk after delete")
        if gone:
            removed.append(str(path))
            if record is not None:
                record(identity("sweep", path, site="sweep_kind"))
    if owned is not None:
        owned.finish()
    return removed


_sweep_kind = sweep_kind


def sweep(
    root, keep: int = KEEP_DEFAULT, cap: int | None = None, keep_if: Callable[[Path], bool] | None = None,
    journal=None,
) -> list[str]:
    """Delete dead, excess and stale-markless claims under ``<root>/<repo>/<kind>/``; return removed paths (spec doc).
    Links are not followed; a folder in ``paths.protected_roots`` is not entered, a claim holding one is kept."""
    removed: list[str] = []
    protected = _protected_roots()
    if protected is None:
        return removed

    def keep_entry(path: Path) -> bool:
        return _holds_protected(path, protected) or _held(keep_if, path)

    try:
        for repo in os.scandir(root):
            if not _is_plain_dir(repo) or _is_protected(repo.path, protected):
                continue
            for kind in os.scandir(repo.path):
                if not _is_plain_dir(kind) or _is_protected(kind.path, protected):
                    continue
                left = None if cap is None else cap - len(removed)
                if left is not None and left <= 0:
                    return removed
                removed += sweep_kind(kind.path, keep, left, keep_entry, journal=journal)
    except OSError:
        pass
    return removed


def sweep_boxes(keep: int = KEEP_DEFAULT, journal=None) -> list[str]:
    """`sweep` over the scratch and build roots (one pass when they coincide); returns removed paths.
    With no ``journal`` given, removals go to the settings-home deletion log where the engine is importable."""
    owned = None
    if journal is None:
        journal = owned = _own_journal()
    removed: list[str] = []
    for root in sorted({str(scratch_root()), str(build_root())}):
        removed += sweep(root, keep=keep, journal=journal)
    if owned is not None:
        owned.finish()
    return removed


def claim(
    repo: str, kind: str, slug: str, root: str = SCRATCH, pid: int | None = None,
    record: Callable[[dict], None] | None = None,
) -> Path:
    """Create ``<root>/<repo>/<kind>/<slug>.<UTC yyyymmddTHHMMSSZ>.<pid>`` owned by ``pid`` (default this process).
    ``record`` receives the sweep and claim identities."""
    kind_dir = kind_dir_for(repo, kind, root)
    slug = _segment(slug, "slug")
    ensure_root_entry(kind_dir, "run_scratch.claim")
    sweep_kind(kind_dir, KEEP_DEFAULT, CLAIM_SWEEP_CAP, record=record)
    owner = os.getpid() if pid is None else int(pid)
    start = _now()
    for bump in range(120):
        path = kind_dir / f"{slug}.{(start + timedelta(seconds=bump)).strftime(_STAMP_FMT)}.{owner}"
        try:
            path.mkdir()
        except FileExistsError:
            continue
        _write_mark(path, _claim_mark(owner, root, started=start.isoformat()))
        if record is not None:
            record(identity("claim", path, site="claim"))
        return path
    raise FileExistsError(f"no free claim name under {kind_dir}")


def ensure_claim(path, pid: int | None = None) -> Path:
    """Recreate a vanished claim dir in place (parents too) with a fresh claim mark owned by ``pid`` (default the pid in
    the name); the same path is kept because basetemp paths were already handed out. An existing dir keeps its mark.
    Raises ValueError when the name is not a claim name."""
    target = Path(path)
    match = _NAME_RE.match(target.name)
    if not match:
        raise ValueError(f"not a run_scratch claim: {target}")
    if not target.is_dir():
        owner = int(match.group("pid")) if pid is None else int(pid)
        ensure_root_entry(target, "run_scratch.ensure_claim")
        _write_mark(target, _claim_mark(owner, SCRATCH))
    return target


def finish(
    path, keep: int = KEEP_DEFAULT, keep_if: Callable[[Path], bool] | None = None,
    record: Callable[[dict], None] | None = None,
) -> dict:
    """End a claim: a scratch claim is deleted; a build claim is marked complete and its kind dir pruned to ``keep``.
    ``record`` receives an `identity("finish", path)`."""
    target = Path(path)
    if not _NAME_RE.match(target.name):
        raise ValueError(f"not a run_scratch claim: {target}")
    mark = read_mark(target)
    if record is not None:
        record(identity("finish", target, site="finish"))
    if mark is None or mark.get("root") != BUILD:
        return {"path": str(target), "action": "deleted", "removed": [str(target)] if _remove(target) else []}
    done = dict(mark)
    done["complete"] = True
    done["completedAt"] = _now().isoformat()
    _write_mark(target, done)
    return {"path": str(target), "action": "completed", "removed": sweep_kind(target.parent, keep, None, keep_if, record)}


def _emit(payload: dict) -> int:
    print(json.dumps(payload))
    return 0


def main(argv=None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="python -m coordinator_core.run_scratch")
    sub = parser.add_subparsers(dest="verb", required=True)
    sub.add_parser("root")
    p_claim = sub.add_parser("claim")
    p_claim.add_argument("repo")
    p_claim.add_argument("kind")
    p_claim.add_argument("slug")
    p_claim.add_argument("--root", choices=(SCRATCH, BUILD), default=SCRATCH)
    p_claim.add_argument("--pid", type=int, default=None, help="owner pid; default is the invoking parent process")
    p_finish = sub.add_parser("finish")
    p_finish.add_argument("path")
    p_finish.add_argument("--keep", type=int, default=KEEP_DEFAULT)
    p_sweep = sub.add_parser("sweep")
    p_sweep.add_argument("--root", choices=(SCRATCH, BUILD, "both"), default="both")
    p_sweep.add_argument("--keep", type=int, default=KEEP_DEFAULT)
    args = parser.parse_args(argv)
    try:
        if args.verb == "root":
            return _emit({SCRATCH: str(scratch_root()), BUILD: str(build_root())})
        if args.verb == "claim":
            owner = args.pid if args.pid is not None else os.getppid()
            return _emit({"path": str(claim(args.repo, args.kind, args.slug, args.root, pid=owner))})
        if args.verb == "finish":
            return _emit(finish(args.path, args.keep))
        names = (SCRATCH, BUILD) if args.root == "both" else (args.root,)
        roots = {str(_root_for(n)) for n in names}
        return _emit({"removed": [p for r in sorted(roots) for p in sweep(r, keep=args.keep)]})
    except (ValueError, OSError) as exc:
        print(json.dumps({"error": str(exc)}))
        return 2


if __name__ == "__main__":
    sys.exit(main())
