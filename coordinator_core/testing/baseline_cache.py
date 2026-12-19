"""baseline-cache: one persistent read-only cloned tree, moved to each new commit, shared by every baseline run.

Entry: <toplevel>/scratch/baseline-cache/<sha40>/, published by `os.replace` from
<sha40>.partial-<pid> (a lost race discards the partial). Names avoid `test-base-`, so the export
reapers never touch the cache; it is NOT counted by `export_lifecycle.check_export_cap`.
A miss takes the most recent unleased entry aside as the partial and moves it to the new sha with
two git spawns (`diff --name-only`, `checkout --detach`): only files in the diff are unsealed,
rewritten and resealed. A tree that cannot be moved (no donor, a leased donor, git failure) falls
back to the injected extractor's two spawns (`clone`, `checkout`). A hit costs no git spawn. After
a publish every unleased entry but the new one is retired, so one tree remains unless a live
lease pins an older one. A run holds `<sha40>.lease-<pid>` for its whole life; an entry with a
live lease is never moved or evicted. The entry's top-level `.git` is neither sealed nor drift-checked.

Traps:
- DATA_DIRS links point at the LIVE tree. Every walk here stops at a link (`_is_link`); following
  one would mark live files read-only or delete them.
- Windows ignores the read-only attribute on directories and POSIX leaves them writable, so a
  runner can still CREATE a file in the entry. `check_drift` compares every directory's
  `st_mtime_ns` to the value recorded at publish; any new or removed file changes its parent's.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import stat
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

from coordinator_core.testing.baseline_export import (
    DATA_DIRS,
    ExportError,
    _git_checked,
    _git_popen,
    _head_is,
    _is_link,
    _make_writable,
    _unlink_link,
    link,
    remove,
)

CACHE_DIRNAME = "baseline-cache"
_SHA_RE = re.compile(r"[0-9a-f]{40}")
_STALE_RE = re.compile(r"([0-9a-f]{40})\.(?:partial|evicting|dirs\.tmp)-(\d+)")
_MANIFEST_WAIT_S = 3.0
_NO_WRITE = ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)
_REPLACE_RETRY_S = 10.0
_WINDOWS = os.name == "nt"

_lease_lock = threading.Lock()
_leases_held: dict[Path, int] = {}
_last_touch_ns = 0


def _replace_retry(src: Path, dst: Path) -> None:
    """trap: Windows denies a directory rename (PermissionError) while a scanner or exiting child holds a handle inside it."""
    deadline = time.monotonic() + _REPLACE_RETRY_S
    delay = 0.05
    while True:
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if not _WINDOWS or time.monotonic() >= deadline:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 1.0)


def cache_root(toplevel: os.PathLike[str] | str) -> Path:
    """<toplevel>/scratch/baseline-cache."""
    return Path(toplevel) / "scratch" / CACHE_DIRNAME


def entry_path(toplevel: os.PathLike[str] | str, sha40: str) -> Path:
    return cache_root(toplevel) / sha40


def _pid_alive(pid: int) -> bool | None:
    from coordinator_core.testing import suite_mutex

    return suite_mutex._pid_alive(pid)


def _touch_used(entry: Path) -> None:
    """Stamp the entry's recency; strictly increasing so LRU order survives coarse filesystem clocks."""
    global _last_touch_ns
    used = entry.parent / f"{entry.name}.used"
    with _lease_lock:
        _last_touch_ns = max(time.time_ns(), _last_touch_ns + 1)
        stamp = _last_touch_ns
    with contextlib.suppress(OSError):
        if not used.exists():
            used.touch()
        os.utime(used, ns=(stamp, stamp))


def _used_ns(root: Path, sha: str) -> int:
    try:
        return os.stat(root / f"{sha}.used").st_mtime_ns
    except OSError:
        return 0


def _walk(tree: Path, *, with_git: bool = False) -> Iterator[tuple[str, list[str]]]:
    """(directory, regular-file paths) for `tree`, never descending or yielding a link.

    The top-level `.git` is skipped unless `with_git`: a runner's index refresh must not read as drift.
    """
    for cur, dirnames, filenames in os.walk(tree, topdown=True, followlinks=False):
        dirnames[:] = [
            d for d in dirnames
            if not _is_link(os.path.join(cur, d)) and (with_git or d != ".git" or cur != os.fspath(tree))
        ]
        yield cur, [os.path.join(cur, f) for f in filenames if not _is_link(os.path.join(cur, f))]


def _seal(tree: Path) -> None:
    """Mark every regular file read-only."""
    for _cur, files in _walk(tree):
        for path in files:
            with contextlib.suppress(OSError):
                os.chmod(path, os.stat(path).st_mode & _NO_WRITE)


def _unseal_and_remove(path: Path) -> bool:
    for cur, files in _walk(path, with_git=True):
        _make_writable(cur)
        for f in files:
            _make_writable(f)
    return remove(path)


def _dir_mtimes(entry: Path) -> dict[str, int]:
    out: dict[str, int] = {}
    for cur, _files in _walk(entry):
        out[Path(os.path.relpath(cur, entry)).as_posix()] = os.stat(cur).st_mtime_ns
    return out


def _manifest(entry: Path) -> Path:
    return entry.parent / f"{entry.name}.dirs"


def _write_manifest(entry: Path) -> None:
    tmp = entry.parent / f"{entry.name}.dirs.tmp-{os.getpid()}"
    tmp.write_text(json.dumps(_dir_mtimes(entry)), encoding="utf-8")
    os.replace(tmp, _manifest(entry))


def check_drift(entry: os.PathLike[str] | str) -> bool:
    """True when the entry no longer matches what was published (or cannot be verified)."""
    entry = Path(entry)
    try:
        recorded = json.loads(_manifest(entry).read_text(encoding="utf-8"))
        return _dir_mtimes(entry) != recorded
    except (OSError, ValueError):
        return True


@contextlib.contextmanager
def lease(entry: os.PathLike[str] | str) -> Iterator[Path]:
    """Hold <entry>.lease-<pid>; take it BEFORE `ensure_entry` so an evictor cannot slip between hit and lease."""
    entry = Path(entry)
    path = entry.parent / f"{entry.name}.lease-{os.getpid()}"
    entry.parent.mkdir(parents=True, exist_ok=True)
    with _lease_lock:
        if _leases_held.get(path, 0) == 0:
            path.touch()
        _leases_held[path] = _leases_held.get(path, 0) + 1
    try:
        yield path
    finally:
        with _lease_lock:
            _leases_held[path] -= 1
            if _leases_held[path] == 0:
                del _leases_held[path]
                with contextlib.suppress(OSError):
                    path.unlink()


def _live_leases(root: Path, sha: str, ignore_pid: int | None = None) -> list[Path]:
    """Lease files of `sha` whose pid may be alive; dead-pid leases are deleted."""
    live: list[Path] = []
    prefix = f"{sha}.lease-"
    for name in _listdir(root):
        if not name.startswith(prefix) or not name[len(prefix):].isdigit():
            continue
        if int(name[len(prefix):]) == ignore_pid:
            continue
        if _pid_alive(int(name[len(prefix):])) is False:
            with contextlib.suppress(OSError):
                (root / name).unlink()
        else:
            live.append(root / name)
    return live


def _listdir(root: Path) -> list[str]:
    try:
        return os.listdir(root)
    except OSError:
        return []


def _sweep_dead(root: Path) -> None:
    """Remove `.partial-`/`.evicting-`/`.dirs.tmp-` leftovers of dead pids."""
    for name in _listdir(root):
        m = _STALE_RE.fullmatch(name)
        if m and int(m.group(2)) != os.getpid() and _pid_alive(int(m.group(2))) is False:
            if (root / name).is_dir():
                _unseal_and_remove(root / name)
            else:
                with contextlib.suppress(OSError):
                    (root / name).unlink()


_SUPERVISOR_STOP_DEADLINE_SECS = 5.0


def _read_supervisor_record(entry: Path) -> dict | None:
    """The warm supervisor discovery record for `entry`; it is keyed by root path, so read it BEFORE the rename."""
    try:
        from coordinator_core.warm import supervisor

        return supervisor.read_discovery(entry)
    except Exception:  # noqa: BLE001 -- eviction never fails on a missing or unreadable record
        return None


def _stop_supervisor(record: dict | None) -> None:
    """Stop the record's process through pair_stop's pid-identity and terminate ladder; best-effort."""
    try:
        from coordinator_core.warm import pair_stop

        identity = pair_stop._record_pid(record)
        if identity is None or identity[0] == os.getpid():
            return
        pid, epoch = identity
        pair_stop._terminate_pid(pid)
        pair_stop._wait_for_pid_gone(pid, epoch, deadline_secs=_SUPERVISOR_STOP_DEADLINE_SECS)
    except Exception:  # noqa: BLE001 -- eviction never fails on a supervisor that will not stop
        return


def _evict_one(root: Path, sha: str, ignore_pid: int | None = None, *, into: Path | None = None) -> bool:
    """Rename the entry aside, then re-check leases: a run that leased after the first check wins.

    With `into`, the unleased tree is left there intact (its side files dropped) for the caller to reuse.
    """
    entry = root / sha
    aside = into if into is not None else root / f"{sha}.evicting-{os.getpid()}"
    supervisor_record = _read_supervisor_record(entry)
    try:
        _replace_retry(entry, aside)
    except OSError:
        return False
    if _live_leases(root, sha, ignore_pid):
        try:
            os.rename(aside, entry)
        except OSError:
            _unseal_and_remove(aside)
        return False
    _stop_supervisor(supervisor_record)
    if into is None:
        _unseal_and_remove(aside)
    # The supervisor outlives the rename, so a write by its old path can recreate the entry; a real entry has .git.
    if supervisor_record is not None and entry.is_dir() and not (entry / ".git").exists():
        _unseal_and_remove(entry)
    for suffix in (".used", ".dirs"):
        with contextlib.suppress(OSError):
            (root / f"{sha}{suffix}").unlink()
    return True


def evict(toplevel: os.PathLike[str] | str, keep: str) -> list[str]:
    """Retire every unleased entry but `keep` (one tree is the bound); returns shas removed."""
    root = cache_root(toplevel)
    removed: list[str] = []
    for sha in sorted(n for n in _listdir(root) if _SHA_RE.fullmatch(n) and n != keep and (root / n).is_dir()):
        if not _live_leases(root, sha) and _evict_one(root, sha):
            removed.append(sha)
    return removed


def _changed_paths(tree: Path, old: str, new: str) -> list[str]:
    """Repo-relative files that differ between `old` and `new`, one git spawn; DATA_DIRS paths excluded.

    Renames are not detected so both sides of a rename appear.
    """
    with _git_popen(["diff", "--name-only", "-z", "--no-renames", old, new], tree) as proc:
        out = proc.stdout.read()
        rc = proc.wait()
    if rc != 0:
        raise ExportError(f"diff {old[:8]}..{new[:8]} failed: git exited {rc}")
    names = [n for n in out.decode("utf-8", "surrogateescape").split("\0") if n]
    return [n for n in names if n.split("/", 1)[0] not in DATA_DIRS]


def _detach_data_links(tree: Path) -> list[str]:
    """Unlink the tree's DATA_DIRS links and return their targets: while linked, git reads the live files as local edits.

    Trap: with the links gone git still writes a changed DATA_DIRS file into a real directory; the
    caller removes that directory before relinking.
    """
    targets: list[str] = []
    for name in DATA_DIRS:
        path = os.path.join(tree, name)
        if _is_link(path):
            target = os.readlink(path)
            targets.append(target[4:] if target.startswith("\\\\?\\") else target)
            _unlink_link(path)
    return targets


def _move_tree(tree: Path, old: str, new: str) -> None:
    """Rewrite `tree` from `old` to `new`: unseal, check out and reseal only the diff's files; two git spawns."""
    if not _head_is(tree, old):
        raise ExportError(f"tree is not at {old[:8]}")
    names = _changed_paths(tree, old, new)
    for rel in names:
        path = os.path.join(tree, *rel.split("/"))
        if not _is_link(path):
            _make_writable(path)
    links = _detach_data_links(tree)
    try:
        _git_checked(["checkout", "-q", "--detach", new], tree, f"checkout of {new}")
    finally:
        for target in links:
            stray = tree / os.path.basename(target)
            if os.path.lexists(stray):
                _unseal_and_remove(stray)
            link(os.path.dirname(target), tree, (os.path.basename(target),))
    for rel in names:
        path = os.path.join(tree, *rel.split("/"))
        if os.path.isfile(path) and not _is_link(path):
            with contextlib.suppress(OSError):
                os.chmod(path, os.stat(path).st_mode & _NO_WRITE)


def _take_donor(root: Path, sha40: str, partial: Path) -> bool:
    """Move the most recent unleased published entry into `partial` at `sha40`; False leaves no donor tree behind."""
    donors = sorted(
        (n for n in _listdir(root) if _SHA_RE.fullmatch(n) and n != sha40 and (root / n).is_dir()),
        key=lambda s: (_used_ns(root, s), s),
        reverse=True,
    )
    for donor in donors:
        if not _manifest(root / donor).exists() or _live_leases(root, donor):
            continue
        if not _evict_one(root, donor, into=partial):
            continue
        try:
            _move_tree(partial, donor, sha40)
        except (ExportError, OSError):
            _unseal_and_remove(partial)
            return False
        return True
    return False


def _published(entry: Path) -> bool:
    """The entry exists with its manifest; a bare entry is a publisher mid-step, awaited briefly, else broken."""
    deadline = time.monotonic() + _MANIFEST_WAIT_S
    while True:
        if not entry.is_dir():
            return False
        if _manifest(entry).exists():
            return True
        if time.monotonic() >= deadline:
            _evict_one(entry.parent, entry.name, ignore_pid=os.getpid())
            return False
        time.sleep(0.05)


def ensure_entry(
    toplevel: os.PathLike[str] | str, sha40: str, extract: Callable[[Path], None]
) -> tuple[Path, bool]:
    """(entry, built_now): the read-only tree for `sha40`.

    A miss first tries to move an unleased donor tree to `sha40`; only when that is impossible does it
    call `extract(partial_dir)`. `built_now` is True only when `extract` ran.
    """
    root = cache_root(toplevel)
    root.mkdir(parents=True, exist_ok=True)
    _sweep_dead(root)
    entry = root / sha40
    if _published(entry):
        _touch_used(entry)
        evict(toplevel, keep=sha40)
        return entry, False
    partial = root / f"{sha40}.partial-{os.getpid()}"
    if os.path.lexists(partial):
        _unseal_and_remove(partial)
    moved = _take_donor(root, sha40, partial)
    if not moved:
        partial.mkdir()
        try:
            extract(partial)
            _seal(partial)
        except BaseException:
            _unseal_and_remove(partial)
            raise
    try:
        _replace_retry(partial, entry)
    except OSError:
        _unseal_and_remove(partial)
        if entry.is_dir():
            _touch_used(entry)
            return entry, False
        raise
    _write_manifest(entry)
    _touch_used(entry)
    evict(toplevel, keep=sha40)
    return entry, not moved
