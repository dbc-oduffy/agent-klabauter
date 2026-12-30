"""Preimage manifest for the Codex --reproject mode: capture, write, load, exact restore.

Stdlib-only and inert on import. Link reads and creates go through a LinkOps object so tests can run the
junction cases without NTFS.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Optional

MANAGED_SUFFIX = ".coordinator-managed"
MANIFEST_VERSION = 1
_NOTES = (b"<!-- unimatrix-install: created rules file -->", b"<!-- unimatrix-install: existing rules file -->")
_VERBATIM_PREFIX = "\\\\?\\"


class CaptureError(RuntimeError):
    """A preimage could not be recorded exactly; the caller refuses before any write."""


class SourceIncomplete(ValueError):
    """A skill the core list pins has no complete source tree; the message starts with `reproject-source-incomplete`."""


class InventoryStale(ValueError):
    """The skill source list or tree bytes differ from the inventory preflight bound; starts with `reproject-inventory-stale`."""


class RestoreFailed(RuntimeError):
    """One or more entries could not be restored; `paths` names them and `causes` holds the matching reasons."""

    def __init__(self, paths: list[str], causes: list[str]) -> None:
        self.paths = list(paths)
        self.causes = list(causes)
        super().__init__("restore failed for " + "; ".join(f"{p}: {c}" for p, c in zip(self.paths, self.causes)))


class LinkOps:
    """Real link primitives: NTFS junctions via _winapi on win32, POSIX symlinks elsewhere."""

    def is_junction(self, path) -> bool:
        probe = getattr(os.path, "isjunction", None)
        return bool(probe(path)) if probe else False

    def is_symlink(self, path) -> bool:
        return os.path.islink(path)

    def readlink(self, path) -> str:
        target = os.readlink(path)
        return target[len(_VERBATIM_PREFIX):] if target.startswith(_VERBATIM_PREFIX) else target

    def make_junction(self, link, target) -> None:
        if sys.platform != "win32":
            raise OSError("directory junctions exist only on win32")
        import _winapi
        _winapi.CreateJunction(str(target), str(link))

    def make_symlink(self, link, target, is_dir=None) -> None:
        if is_dir is None:
            is_dir = os.path.isdir(os.path.join(os.path.dirname(str(link)), str(target)))
        os.symlink(target, link, target_is_directory=is_dir)

    def remove_link(self, path) -> None:
        if self.is_junction(path):
            os.rmdir(path)
        else:
            os.unlink(path)


def default_link_ops() -> LinkOps:
    """The real LinkOps for this platform."""
    return LinkOps()


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.b64decode(text.encode("ascii"))


def marker_path(name: Path) -> Path:
    """The NAME.coordinator-managed marker beside `name`."""
    name = Path(name)
    return name.with_name(name.name + MANAGED_SUFFIX)


def _capture_file(path: Path) -> dict:
    if os.path.lexists(path) and not os.path.islink(path) and path.is_file():
        return {"path": str(path), "kind": "file", "bytes": _b64(path.read_bytes())}
    if os.path.lexists(path):
        raise CaptureError(f"{path} exists and is not a regular file")
    return {"path": str(path), "kind": "absent"}


def _capture_entry(path: Path, ops) -> dict:
    entry: dict = {"path": str(path)}
    if ops.is_junction(path):
        entry.update(kind="junction", target=ops.readlink(path))
    elif ops.is_symlink(path):
        target = ops.readlink(path)
        entry.update(kind="symlink", target=target, is_dir=os.path.isdir(path))
    elif not os.path.lexists(path):
        entry["kind"] = "absent"
    elif path.is_dir():
        files: dict[str, str] = {}
        dirs: list[str] = []
        for parent, subdirs, names in os.walk(path):
            for sub in list(subdirs):
                full = Path(parent) / sub
                if ops.is_junction(full) or ops.is_symlink(full):
                    raise CaptureError(f"{full} is a link inside the tree {path}; its preimage cannot be recorded")
                dirs.append(full.relative_to(path).as_posix())
            for fname in names:
                full = Path(parent) / fname
                if ops.is_symlink(full) or not full.is_file():
                    raise CaptureError(f"{full} is not a regular file inside the tree {path}")
                files[full.relative_to(path).as_posix()] = _b64(full.read_bytes())
        entry.update(kind="tree", files=files, dirs=sorted(dirs))
    elif path.is_file():
        entry.update(kind="file", bytes=_b64(path.read_bytes()))
    else:
        raise CaptureError(f"{path} is neither a link, directory nor regular file")
    entry["marker"] = _capture_file(marker_path(path))
    return entry


def _block_span(data: bytes, begin: bytes, end: bytes) -> Optional[tuple[int, int]]:
    """Byte span of one managed block: its owned preceding LF, the block through its end line, and a trailing note line."""
    start = data.find(begin)
    if start < 0:
        return None
    stop = data.find(end, start + len(begin))
    if stop < 0:
        return None
    stop += len(end)
    if data[stop:stop + 2] == b"\r\n":
        stop += 2
    elif data[stop:stop + 1] == b"\n":
        stop += 1
    for note in _NOTES:
        if data.startswith(note, stop):
            tail = stop + len(note)
            if data[tail:tail + 2] == b"\r\n":
                stop = tail + 2
            elif data[tail:tail + 1] == b"\n":
                stop = tail + 1
            break
    if start > 0 and data[start - 1:start] == b"\n":
        start -= 1
    return start, stop


def _outside(data: bytes, spans: list) -> bytes:
    out, cursor = [], 0
    for start, stop in sorted(s for s in spans if s):
        out.append(data[cursor:start])
        cursor = max(cursor, stop)
    out.append(data[cursor:])
    return b"".join(out)


def _capture_doctrine(doctrine: Path, blocks: list) -> dict:
    doctrine = Path(doctrine)
    if not os.path.lexists(doctrine):
        return {"path": str(doctrine), "kind": "absent", "block_spans": {begin: None for begin, _ in blocks}}
    if not doctrine.is_file():
        raise CaptureError(f"{doctrine} exists and is not a regular file")
    data = doctrine.read_bytes()
    spans = {}
    for begin, end in blocks:
        span = _block_span(data, begin.encode("utf-8"), end.encode("utf-8"))
        spans[begin] = list(span) if span else None
    return {"path": str(doctrine), "kind": "file", "bytes": _b64(data), "block_spans": spans}


def _file_identity(path: Path) -> Optional[list]:
    try:
        info = os.stat(path)
    except OSError:
        return None
    return [info.st_dev, info.st_ino] if info.st_ino else None


def _capture_lock(lock: Path) -> dict:
    lock = Path(lock)
    entry = _capture_file(lock)
    entry["identity"] = _file_identity(lock) if entry["kind"] == "file" else None
    return entry


def stamp_lock_identity(manifest: dict) -> None:
    """Record the file identity of a lock the apply created; call after apply, before write_manifest or a rollback."""
    lock = manifest.get("lock")
    if lock and lock["kind"] == "absent":
        lock["identity"] = _file_identity(Path(lock["path"]))


def lock_check_line(lock: Path) -> str:
    """The --check listing for the refresh lock: 'would create' when absent, else 'present, unchanged'."""
    if os.path.lexists(lock):
        return f"{lock}: present, unchanged"
    return f"{lock}: would create"


def capture(names: list, doctrine: Path, blocks: list, ops=None, lock: Optional[Path] = None) -> dict:
    """Record the preimage of each `names` entry (with its marker), the managed blocks of `doctrine`, and the refresh `lock`."""
    ops = ops or default_link_ops()
    return {
        "version": MANIFEST_VERSION,
        "entries": [_capture_entry(Path(n), ops) for n in names],
        "doctrine": _capture_doctrine(doctrine, blocks),
        "blocks": [list(b) for b in blocks],
        "lock": _capture_lock(lock) if lock is not None else None,
    }


def write_manifest(manifest: dict, root: Path) -> Path:
    """Atomically write `manifest` as <root>/<UTC ts>-<pid>.json and return its path."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    target = root / f"{stamp}-{os.getpid()}.json"
    counter = 0
    while target.exists():
        counter += 1
        target = root / f"{stamp}-{os.getpid()}-{counter}.json"
    _atomic_write(target, json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8"))
    return target


def load_manifest(path: Path) -> dict:
    """Read a manifest written by write_manifest; raises ValueError for an unreadable or foreign file."""
    try:
        manifest = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read manifest {path}: {exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("version") != MANIFEST_VERSION \
            or "entries" not in manifest or "doctrine" not in manifest:
        raise ValueError(f"{path} is not a version-{MANIFEST_VERSION} reproject manifest")
    return manifest


_RULES_NAMES = ("AGENTS.md", "AGENTS.override.md")


def validate_undo_scope(manifest: dict) -> None:
    """Refuse a manifest naming paths outside what --reproject owns: one directory named skills, its markers and lock, one Codex AGENTS rules file.

    Raises ValueError naming the offending path; call before restore on any manifest read from disk.
    """
    parents = {str(Path(e["path"]).parent) for e in manifest["entries"]}
    if len(parents) > 1:
        raise ValueError(f"manifest entries span more than one skills directory: {sorted(parents)}")
    for parent in parents:
        if Path(parent).name != "skills":
            raise ValueError(f"manifest entries are not in a skills directory: {parent}")
    for entry in manifest["entries"]:
        path = Path(entry["path"])
        if entry["kind"] == "tree":
            for rel in list(entry.get("files", {})) + list(entry.get("dirs", [])):
                if Path(rel).is_absolute() or ".." in Path(rel).parts:
                    raise ValueError(f"manifest tree member escapes {path}: {rel}")
        marker = entry.get("marker")
        if marker and Path(marker["path"]) != marker_path(path):
            raise ValueError(f"manifest marker {marker['path']} is not the marker of {path}")
    if Path(manifest["doctrine"]["path"]).name not in _RULES_NAMES:
        raise ValueError(f"manifest doctrine path is not a Codex rules file: {manifest['doctrine']['path']}")
    lock = manifest.get("lock")
    if lock and parents:
        skills = Path(next(iter(parents)))
        if Path(lock["path"]) != skills.with_name(f".{skills.name}.unimatrix-skill.lock"):
            raise ValueError(f"manifest lock path is not the skills refresh lock: {lock['path']}")


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write `data` to `path` through a temp file and os.replace; the temp file is removed on any failure."""
    _atomic_write(path, data)


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _clear(path: Path, ops) -> None:
    if ops.is_junction(path) or ops.is_symlink(path):
        ops.remove_link(path)
    elif path.is_dir():
        shutil.rmtree(path)
    elif os.path.lexists(path):
        path.unlink()


def _restore_entry(entry: dict, ops) -> None:
    path = Path(entry["path"])
    kind = entry["kind"]
    _clear(path, ops)
    if kind == "absent":
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    if kind == "junction":
        ops.make_junction(path, entry["target"])
    elif kind == "symlink":
        ops.make_symlink(path, entry["target"], entry.get("is_dir"))
    elif kind == "tree":
        path.mkdir()
        for rel in entry.get("dirs", []):
            (path / rel).mkdir(parents=True, exist_ok=True)
        for rel, blob in entry["files"].items():
            _atomic_write(path / rel, _unb64(blob))
    elif kind == "file":
        _atomic_write(path, _unb64(entry["bytes"]))
    else:
        raise ValueError(f"unknown entry kind {kind!r}")


def _restore_marker(marker: dict) -> None:
    path = Path(marker["path"])
    if marker["kind"] == "absent":
        if os.path.lexists(path):
            path.unlink()
    else:
        _atomic_write(path, _unb64(marker["bytes"]))


def _restore_doctrine(entry: dict, blocks: list) -> None:
    path = Path(entry["path"])
    current = path.read_bytes() if path.is_file() else None
    if entry["kind"] == "absent":
        if current is None:
            return
        spans = [_block_span(current, b.encode("utf-8"), e.encode("utf-8")) for b, e in blocks]
        if _outside(current, spans):
            raise RuntimeError(f"{path} has content outside the managed blocks that was not there at capture; left as found")
        path.unlink()
        return
    recorded = _unb64(entry["bytes"])
    if current is not None:
        cur_spans = [_block_span(current, b.encode("utf-8"), e.encode("utf-8")) for b, e in blocks]
        rec_spans = [tuple(entry["block_spans"][b]) if entry["block_spans"].get(b) else None for b, _ in blocks]
        if _outside(current, cur_spans) != _outside(recorded, rec_spans):
            raise RuntimeError(f"{path} was edited outside the managed blocks since capture; left as found")
    _atomic_write(path, recorded)


def _transport() -> object:
    import importlib
    try:
        return importlib.import_module(f"{__package__}.transport" if __package__ else "transport")
    except ImportError:
        return importlib.import_module("_unimatrix.transport")


def _holder_pid(path: Path) -> str:
    """Best-effort pid of a live lock owner: a pid written in the lock, else an in-process open-files read (a detached, abandoned lsof only if that is unavailable), else 'unknown'."""
    try:
        text = Path(path).read_text(encoding="ascii", errors="ignore").strip()
        if sys.platform != "win32" and text.isdigit() and int(text) != os.getpid():
            os.kill(int(text), 0)
            return text
    except (OSError, ValueError):
        pass
    if sys.platform == "win32":
        return "unknown"
    try:
        import lib  # noqa: F401 -- bootstraps coordinator/bin/lib onto sys.path
        from cc_invoke import ensure_engine_on_path

        ensure_engine_on_path(str(Path(__file__).resolve().parents[1] / "unimatrix-install.py"))
    except ImportError:
        pass
    try:
        from coordinator_core import proc_read
    except Exception:  # noqa: BLE001 - an engine that cannot be resolved is an unknown holder
        return "unknown"
    try:
        pids = [str(p) for p in proc_read.holders(str(path), 3) if p != os.getpid()]
    except proc_read.ProcReadUnavailable:
        out = proc_read.spawn_abandoned(["lsof", "-t", "--", str(path)], 3) if shutil.which("lsof") else None
        if out is None:
            return "unknown (lsof unavailable)"
        pids = [p for p in (out or "").split() if p.isdigit() and int(p) != os.getpid()]
    return pids[0] if pids else "unknown"


class _WinLockOps:
    """Windows lock-file operations behind one seam: open with DELETE access, mark the held handle for deletion."""

    BUSY_ERRORS = (5, 32)

    def open(self, path: Path) -> object:
        """CreateFileW OPEN_EXISTING with DELETE access, all share modes and no link following, wrapped as a binary file."""
        import ctypes
        import msvcrt
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.restype = wintypes.HANDLE
        kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                         wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        generic_read, generic_write, delete = 0x80000000, 0x40000000, 0x00010000
        share_all = 0x1 | 0x2 | 0x4
        open_existing, open_reparse_point = 3, 0x00200000
        handle = kernel32.CreateFileW(str(path), generic_read | generic_write | delete, share_all, None,
                                      open_existing, open_reparse_point, None)
        if handle in (None, wintypes.HANDLE(-1).value):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
        except BaseException:
            kernel32.CloseHandle(handle)
            raise
        return os.fdopen(fd, "r+b")

    def is_busy(self, exc: OSError) -> bool:
        """True when an open failed on a sharing violation or access denial (another holder, or delete-pending)."""
        return getattr(exc, "winerror", None) in self.BUSY_ERRORS

    def mark_delete(self, handle: object) -> None:
        """SetFileInformationByHandle(FileDispositionInfo, DeleteFile=TRUE) on the held handle; raises OSError on refusal."""
        import ctypes
        import msvcrt
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.SetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
        kernel32.SetFileInformationByHandle.restype = wintypes.BOOL
        file_disposition_info = 4
        flag = ctypes.c_ubyte(1)
        if not kernel32.SetFileInformationByHandle(msvcrt.get_osfhandle(handle.fileno()), file_disposition_info,
                                                   ctypes.byref(flag), ctypes.sizeof(flag)):
            raise ctypes.WinError(ctypes.get_last_error())


def _open_lock(path: Path, win_ops: Optional[_WinLockOps] = None) -> object:
    """Open the lock file without following links; with `win_ops` through its DELETE-capable open."""
    if win_ops is not None:
        return win_ops.open(path)
    flags = (os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    return os.fdopen(os.open(path, flags), "r+b")


def _delete_while_held(path: Path) -> None:
    """POSIX: unlink the lock path; the caller still holds the lock open. Raises OSError when it cannot."""
    os.unlink(path)


def _restore_lock(entry: dict, residuals: list, win_ops: Optional[_WinLockOps] = None) -> None:
    """Restore the lock preimage; never modifies a lock held by another owner, reporting a named residual instead.

    On Windows (or when `win_ops` is given) the removal marks the held handle for deletion before unlock and close;
    the lock is never closed and then unlinked.
    """
    if win_ops is None and sys.platform == "win32":
        win_ops = _WinLockOps()
    path = Path(entry["path"])
    exists = os.path.lexists(path)
    if entry["kind"] == "file":
        recorded = _unb64(entry["bytes"])
        if not exists:
            _atomic_write(path, recorded)
            return
        want = entry.get("identity")
        if os.path.islink(path) or (want is not None and _file_identity(path) != want):
            residuals.append(f"{path}: lock replaced, left in place")
            return
        if path.read_bytes() == recorded:
            return
    elif not exists:
        return
    if os.path.islink(path) or not path.is_file():
        residuals.append(f"{path}: lock replaced, left in place")
        return
    transport = _transport()
    windows = os.name == "nt"
    try:
        handle = _open_lock(path, win_ops)
    except FileNotFoundError:
        return
    except OSError as exc:
        if win_ops is not None and win_ops.is_busy(exc):
            residuals.append(f"{path}: lock busy: {path} is held or delete-pending, left in place")
            return
        raise
    try:
        if not transport.lock_file(handle, windows=windows):
            residuals.append(f"{path}: lock busy: lock held by {_holder_pid(path)}, left in place")
            return
        try:
            held = os.fstat(handle.fileno())
            if entry["kind"] == "file":
                want = entry.get("identity")
                if want is not None and want != [held.st_dev, held.st_ino]:
                    residuals.append(f"{path}: lock replaced, left in place")
                else:
                    residuals.append(f"{path}: lock changed, left in place")
                return
            if entry.get("identity") != [held.st_dev, held.st_ino] or _file_identity(path) != entry.get("identity"):
                residuals.append(f"{path}: lock replaced, left in place")
                return
            if held.st_size != 0:
                residuals.append(f"{path}: lock not empty, left in place")
                return
            try:
                if win_ops is not None:
                    win_ops.mark_delete(handle)
                else:
                    _delete_while_held(path)
            except OSError:
                residuals.append(f"{path}: lock delete refused, left in place")
        finally:
            transport.unlock_file(handle, windows=windows)
    finally:
        handle.close()


def restore(manifest: dict, ops=None, residuals: Optional[list] = None) -> list[str]:
    """Restore every recorded entry, its marker, the doctrine bytes and the lock; raise RestoreFailed if any one failed.

    A lock another owner holds, replaced or non-empty is left in place and named in `residuals` (appended to when given).
    """
    ops = ops or default_link_ops()
    residuals = residuals if residuals is not None else []
    blocks = [tuple(b) for b in manifest.get("blocks", [])]
    restored: list[str] = []
    bad_paths: list[str] = []
    causes: list[str] = []
    for entry in manifest["entries"]:
        try:
            _restore_entry(entry, ops)
            restored.append(entry["path"])
        except Exception as exc:
            bad_paths.append(entry["path"])
            causes.append(f"{type(exc).__name__}: {exc}")
            continue
        marker = entry.get("marker")
        if marker:
            try:
                _restore_marker(marker)
                restored.append(marker["path"])
            except Exception as exc:
                bad_paths.append(marker["path"])
                causes.append(f"{type(exc).__name__}: {exc}")
    doctrine = manifest["doctrine"]
    try:
        _restore_doctrine(doctrine, blocks)
        restored.append(doctrine["path"])
    except Exception as exc:
        bad_paths.append(doctrine["path"])
        causes.append(f"{type(exc).__name__}: {exc}")
    lock = manifest.get("lock")
    if lock:
        try:
            before = len(residuals)
            _restore_lock(lock, residuals)
            if len(residuals) == before:
                restored.append(lock["path"])
        except Exception as exc:
            bad_paths.append(lock["path"])
            causes.append(f"{type(exc).__name__}: {exc}")
    if bad_paths:
        raise RestoreFailed(bad_paths, causes)
    return restored


def tree_digest(source: Path) -> str:
    """SHA-256 over the sorted relative paths and bytes of every file and directory under `source`; an unreadable entry raises."""
    def unreadable(exc):
        raise exc

    digest = hashlib.sha256()
    entries = []
    for parent, subdirs, names in os.walk(source, onerror=unreadable):
        subdirs.sort()
        entries.extend((Path(parent) / n, True) for n in names)
        entries.extend((Path(parent) / n, False) for n in subdirs)
    for full, is_file in sorted(entries, key=lambda e: e[0].relative_to(source).as_posix()):
        rel = full.relative_to(source).as_posix().encode("utf-8") + (b"" if is_file else b"/")
        data = full.read_bytes() if is_file else b""
        digest.update(len(rel).to_bytes(8, "big") + rel + len(data).to_bytes(8, "big") + data)
    return digest.hexdigest()


def check_pinned_sources(skills_root, core: Optional[list]) -> None:
    """Raise SourceIncomplete naming each core-list skill whose tree is missing or lacks SKILL.md."""
    root = Path(skills_root)
    missing = [n for n in sorted(set(core or [])) if not (root / n / "SKILL.md").is_file()]
    if missing:
        raise SourceIncomplete("reproject-source-incomplete: pinned skill trees without a complete source (no SKILL.md): "
                               + ", ".join(str(root / n) for n in missing))


def bind_source_inventory(skills_root, core: Optional[list], sources: list, destinations: Optional[list] = None) -> dict:
    """Bind a reproject run to the exact source tree: refuse a pinned-but-incomplete skill, check destination parity.

    `core` is the core list (None when absent: every complete tree is selected), `sources` the seeder's selected
    source dirs, `destinations` the managed names the run will write (defaults to the source names). Returns
    {"names": [...], "trees": {name: digest}}. Raises SourceIncomplete naming each listed-but-incomplete tree
    (nothing is pruned on refusal); a name removed from the core list is not pinned, so it is not refused.
    """
    root = Path(skills_root)
    check_pinned_sources(root, core)
    names = sorted(Path(s).name for s in sources)
    if core is not None and names != sorted(set(core)):
        raise SourceIncomplete(f"reproject-source-incomplete: selected sources {names} differ from the listed set {sorted(set(core))}")
    dests = sorted(destinations) if destinations is not None else names
    if dests != names:
        raise SourceIncomplete(f"reproject-source-incomplete: destinations {dests} differ from the sources {names}")
    return {"names": names, "trees": {n: tree_digest(root / n) for n in names}}


def verify_source_inventory(bound: dict, skills_root, core: Optional[list], sources: list) -> None:
    """Raise InventoryStale before any mutation when the current source names or tree bytes differ from `bound`."""
    root = Path(skills_root)
    names = sorted(Path(s).name for s in sources)
    if names != list(bound["names"]):
        raise InventoryStale(f"reproject-inventory-stale: source list changed after capture: {list(bound['names'])} -> {names}")
    changed = [n for n in names if tree_digest(root / n) != bound["trees"].get(n)]
    if changed:
        raise InventoryStale("reproject-inventory-stale: source tree bytes changed after capture: " + ", ".join(changed))
