"""Machine-local per-run index: what each run withholds, prints, declares and is bound to. One file per run.

Layout: `<repo>/.coordinator-local/halt-withheld/<run_id>.json` (git-ignored), keys `paths` (the paths a
still-halted run withholds), `sizing_rel`, `prints` (path -> blob id at the halt), `declared` (the run's
staged write footprint) and `at_ns` (when the entry was written), all repo-relative posix; the last four
are omitted when empty. Per-run files make a write or `remove_run` one atomic replace or unlink, so
concurrent peer sessions never lose each other's update. Not DoE's `state/withheld-paths` PM-hold
records. `entries` is the one reader: every run's entry from a single directory listing, running
`rebuild` once under the `.built-v3` sentinel so runs recorded before the fields existed enter it.
`<index>/by-path/<sha1(path)>/<run_id>` is one empty marker per (withheld path, run): `owners_for` lists
one such directory per wanted path instead of reading every run file. A marker is only a hint; the run
file must still name the path.
`<repo>/.coordinator-local/halt-withheld-cache.json` persists every parsed entry with the `(mtime_ns, size)` it
was parsed under, so a cold process reads one file and re-parses only the run files whose stat moved.
Stdlib plus the atomic writer; no subprocess, no git.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Iterable, Iterator, Mapping, NamedTuple, Optional

from coordinator_core import locked_write
from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.git import call_io_scope
from coordinator_core.git.git_objects import PACK_READ_DEADLINE_SECS as READ_DEADLINE_SECS
from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.ask_fanout_contract import STATUS_HALTED
from coordinator_core.ops.dispatch_emit.halted_run import HALTED_FILE, _with_sizing, _withheld_of

_LOG = logging.getLogger(__name__)

INDEX_DIR = ".coordinator-local/halt-withheld"
SENTINEL = ".built-v3"
CURSOR_FILE = ".rebuild-cursor"
BATCH = 256  # marker reads between `rebuild` checkpoints: the most progress a kill loses
STALE_AFTER_DAYS_KEY = "halted_withheld_index.stale_after_days"
STALE_AFTER_DAYS_DEFAULT = 14
REBUILD_COMMAND = "python -m coordinator_core.ops.dispatch_emit.halted_withheld_index --rebuild <repo>"
BY_PATH_DIR = "by-path"
COMPACT_FILE = ".coordinator-local/halt-withheld-compact.json"
MIGRATE_COMMAND = "python -m coordinator_core.ops.dispatch_emit.halted_withheld_index migrate-compact --repo <repo>"
_PRINTS_FILE = "withheld-prints.json"
_MANIFEST_FILE = "manifest.json"
PERSIST_DEADLINE_MS = 150.0
_clock = time.monotonic  # one in-flight read cannot be pre-empted; the bound is between files


class RunEntry(NamedTuple):
    """One run's index entry; every field is empty/None when the run never recorded it."""

    paths: tuple
    sizing_rel: Optional[str]
    prints: dict
    declared: tuple
    at_ns: int
    reasons: Optional[dict] = None  # path -> recorded reason; None = never recorded, distinct from {}


def _dir(repo_root: Path) -> Path:
    return Path(repo_root) / INDEX_DIR


def _norm(path: str) -> str:
    if not ("\\" in path or "//" in path or "/." in path or path.startswith(".") or path.endswith("/")):
        return path  # already canonical: skips the PurePosixPath build the hot loops would repeat
    posix = PurePosixPath(path.replace("\\", "/")).as_posix()
    return posix[2:] if posix.startswith("./") else posix


def _norm_all(paths: Iterable) -> tuple:
    return tuple(sorted({_norm(p) for p in paths if isinstance(p, str) and p}))


def _run_file(repo_root: Path, run_id: str) -> Path:
    if not safe_id(run_id):
        raise ValueError(f"unsafe run id: {run_id!r}")
    return _dir(repo_root) / f"{run_id}.json"


_PARSED = "halt-index-entry"
_FRESH = "halt-index-fresh"


_STAT_CACHE: dict = {}  # abs file path -> (st_mtime_ns, st_size, RunEntry | None); process-wide
# index dir path -> (dir st_mtime_ns, {run id: RunEntry}, unreadable run ids); process-wide. Valid while the dir mtime is
# unchanged: every writer replaces by rename or unlinks, which moves it. An in-place rewrite by a peer is
# not seen. A listing taken within the settle window of the dir mtime is not kept (coarse-clock race).
_SNAPSHOT: dict = {}
_SNAPSHOT_SETTLE_NS = 50_000_000


def _drop_snapshot(repo_root: Path) -> None:
    _SNAPSHOT.pop(os.fspath(_dir(repo_root)), None)


def _parse(file, st=None) -> Optional[RunEntry]:
    """The entry in `file`: parsed once per open `call_io_scope`, and across scopes while the file's
    (mtime_ns, size) is unchanged. `st` is a stat the caller already holds (a scandir entry's).
    `_store` and `remove_run` drop the path; a missing file reads None and is never cached."""
    key = os.fspath(file)
    return call_io_scope.memo(_PARSED, key, lambda: _parse_stat_keyed(file, key, st))


def _parse_stat_keyed(file, key: str, st) -> Optional[RunEntry]:
    try:
        st = st if st is not None else os.stat(key)
    except OSError:
        _STAT_CACHE.pop(key, None)
        return None
    sig = (st.st_mtime_ns, st.st_size)
    hit = _STAT_CACHE.get(key)
    if hit is not None and hit[:2] == sig:
        return hit[2]
    entry = _parse_file(file)
    _STAT_CACHE[key] = (*sig, entry)
    _PARSE_MISSES[0] += 1
    return entry


_CACHE_FILE = ".coordinator-local/halt-withheld-cache.json"
_PARSE_MISSES = [0]  # entries parsed from disk by this process; `entries` persists the cache when it moves
_PERSIST_DIRTY: set = set()
_LOADED: dict = {}  # repo root -> {index file name: [[mtime_ns, size], packed entry]}


def _cache_path(repo_root) -> str:
    return os.path.join(os.fspath(repo_root), _CACHE_FILE)


def _persisted(repo: str) -> dict:
    """The persisted cache rows, read once per process; empty when absent or malformed. Every use is gated
    by the index file's own `(mtime_ns, size)`, so a peer process's later write only costs a parse."""
    repo = str(Path(repo))
    held = _LOADED.get(repo)
    if held is None:
        held = {}
        try:
            with open(_cache_path(repo), "rb") as fh:
                data = json.loads(fh.read().decode("utf-8"))
            if isinstance(data, dict):
                held = data
        except (OSError, ValueError):
            pass
        _LOADED[repo] = held
    return held


def _pack(entry: RunEntry) -> list:
    return [list(entry.paths), entry.sizing_rel, entry.prints, list(entry.declared), entry.at_ns, entry.reasons]


def _unpack(row) -> RunEntry:
    paths, sizing, prints, declared, at_ns, *rest = row
    reasons = rest[0] if rest and isinstance(rest[0], dict) else None
    return RunEntry(tuple(paths), sizing, dict(prints), tuple(declared), at_ns, dict(reasons) if reasons is not None else None)


def _seed_from_persisted(root: str, index: str, listing: list) -> None:
    """Seed `_STAT_CACHE` from the persisted cache for each index file whose `(mtime_ns, size)` still
    matches, so a cold process opens one file instead of one per run. A missing or malformed cache seeds nothing."""
    try:
        rows = _persisted(root)
        for de in listing:
            row = rows.get(de.name)
            if row is None or not de.name.endswith(".json"):
                continue
            st = de.stat()
            if [st.st_mtime_ns, st.st_size] == row[0]:
                _STAT_CACHE.setdefault(os.path.join(index, de.name), (st.st_mtime_ns, st.st_size, _unpack(row[1])))
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        return


def _persist(root: str, index: str) -> None:
    """Write every cached, readable index entry with the stat it was parsed under. Best effort: a failed
    write only leaves the next cold process parsing."""
    rows: dict = {}
    for key, hit in list(_STAT_CACHE.items()):
        if os.path.dirname(key) == index and key.endswith(".json") and hit[2] is not None:
            rows[os.path.basename(key)] = [[hit[0], hit[1]], _pack(hit[2])]
    _LOADED[str(Path(root))] = rows
    from coordinator_core.ops.dispatch_emit import halt_resume_record

    try:
        outcome = halt_resume_record.bounded_write(
            _cache_path(root), json.dumps(rows, separators=(",", ":")).encode("utf-8"), PERSIST_DEADLINE_MS, preserve_mode=False
        )
    except OSError:
        return
    if outcome is halt_resume_record.STALLED:
        _PERSIST_DIRTY.add(str(Path(root)))
    else:
        _PERSIST_DIRTY.discard(str(Path(root)))


def _drop_cached(repo_root: Path, run_id: str) -> None:
    _STAT_CACHE.pop(os.fspath(_run_file(repo_root, run_id)), None)
    _drop_snapshot(repo_root)


def _parse_file(file) -> Optional[RunEntry]:
    try:
        data = json.loads(Path(file).read_bytes().decode("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    paths = data.get("paths")
    declared = data.get("declared")
    prints = data.get("prints")
    sizing = data.get("sizing_rel")
    at_ns = data.get("at_ns")
    reasons = data.get("reasons")
    return RunEntry(
        _norm_all(paths) if isinstance(paths, list) else (),
        sizing if isinstance(sizing, str) and sizing else None,
        {_norm(k): v for k, v in prints.items() if isinstance(k, str) and k and isinstance(v, str) and v}
        if isinstance(prints, dict)
        else {},
        _norm_all(declared) if isinstance(declared, list) else (),
        at_ns if isinstance(at_ns, int) and not isinstance(at_ns, bool) else 0,
        _clean_reasons(reasons) if isinstance(reasons, dict) else None,
    )


def _clean_reasons(reasons: Mapping) -> dict:
    return {_norm(k): v for k, v in reasons.items() if isinstance(k, str) and k and isinstance(v, str)}


def _marker_dir(repo_root: Path, path: str) -> Path:
    return _dir(repo_root) / BY_PATH_DIR / hashlib.sha1(_norm(path).encode("utf-8")).hexdigest()


def _post_markers(repo_root: Path, run_id: str, paths: Iterable[str]) -> None:
    """Create the (path, run) marker for each path: one create each, never a shared read-modify-write."""
    for path in paths:
        marker = _marker_dir(repo_root, path) / run_id
        for _ in range(3):  # trap: a concurrent unpost may remove the directory between mkdir and open
            try:
                marker.parent.mkdir(parents=True, exist_ok=True)
                os.close(os.open(marker, os.O_WRONLY | os.O_CREAT, 0o644))
                break
            except FileNotFoundError:
                continue


def _unpost_markers(repo_root: Path, run_id: str, paths: Iterable[str]) -> None:
    for path in paths:
        try:
            (_marker_dir(repo_root, path) / run_id).unlink()
        except OSError:
            pass


def _store(repo_root: Path, run_id: str, entry: RunEntry, *, bulk: bool = False) -> None:
    """Write `entry`, or drop the file when it holds neither paths nor declared. `bulk` (a `rebuild` of
    a directory made for it) creates the file by `_publish_bare` and seeds the parse cache with `entry`.
    The entry's by-path markers are created before the file is written; markers for paths a prior entry
    held and this one drops are unlinked after."""
    prior = None if bulk else _parse(_run_file(repo_root, run_id))
    if not bulk:  # `rebuild` drops the scope's parses once, and a replaced file's cached stat itself
        call_io_scope.invalidate(_PARSED)
        _drop_cached(repo_root, run_id)
        forget_fresh()
    if not entry.paths and not entry.declared:
        remove_run(repo_root, run_id)
        return
    if not bulk:  # `rebuild` banks the compact file once through `migrate_compact`, never per run
        _compact_put(repo_root, run_id, entry if entry.paths else None)
    _post_markers(repo_root, run_id, entry.paths)
    if prior is not None:
        _unpost_markers(repo_root, run_id, set(prior.paths) - set(entry.paths))
    body: dict = {"paths": list(entry.paths)}
    if entry.sizing_rel:
        body["sizing_rel"] = entry.sizing_rel
    if entry.prints:
        body["prints"] = dict(sorted(entry.prints.items()))
    if entry.declared:
        body["declared"] = list(entry.declared)
    if entry.reasons is not None:
        body["reasons"] = dict(sorted(entry.reasons.items()))
    body["at_ns"] = entry.at_ns
    data = (json.dumps(body, separators=(",", ":")) + "\n").encode("utf-8")  # no indent: the C encoder, not the Python one
    file = _run_file(repo_root, run_id)
    st = _publish_bare(os.fspath(file), data) if bulk else None
    if st is not None:
        _STAT_CACHE[os.fspath(file)] = (st.st_mtime_ns, st.st_size, entry)  # a drifted stamp only re-parses
        return
    if bulk:  # a peer created the file after `rebuild` listed the dir: keep its paths (add-only)
        prior = _parse(file)
        if prior is not None:
            merged = tuple(dict.fromkeys((*prior.paths, *entry.paths)))
            _store(repo_root, run_id, entry._replace(paths=merged))
            return
    atomic_write_bytes(file, data)


def _publish_bare(file: str, data: bytes) -> Optional[os.stat_result]:
    """Create `file` holding `data` by one exclusive open, with none of `atomic_write_bytes`' temp, sweep
    or rename; its flushed `fstat`. None when the file exists or the directory is absent: the caller replaces atomically.
    Trap: the file is briefly partial. Safe only for `rebuild`, which runs while the sentinel is absent
    (`fresh_entry` reads no entry then) and whose other readers take a partial file as unreadable, so the
    run's marker is read in its place (`sibling_claims._candidates_read`)."""
    try:
        fd = os.open(file, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o644)
    except OSError:  # exists, or the directory is absent: nothing of ours to remove
        return None
    try:
        view = memoryview(data)
        while view:  # `os.write` may write short
            view = view[os.write(fd, view):]
        return os.fstat(fd)
    except OSError:
        try:
            os.remove(file)  # our own partial file, never a peer's
        except OSError:
            pass
        return None
    finally:
        os.close(fd)


def _clean_sizing(sizing_rel: Optional[str]) -> Optional[str]:
    return _norm(sizing_rel) if isinstance(sizing_rel, str) and sizing_rel else None


def add_run(
    repo_root: Path,
    run_id: str,
    paths: Iterable[str],
    *,
    sizing_rel: Optional[str] = None,
    prints: Optional[Mapping[str, str]] = None,
    declared: Optional[Iterable[str]] = None,
    at_ns: Optional[int] = None,
    reasons: Optional[Mapping[str, str]] = None,
) -> None:
    """Replace the run's `paths` (never merged). `sizing_rel`, `prints`, `declared` and `reasons` replace the
    stored value when given and keep it when None; `prints` and `reasons` keep only keys in `paths`. `reasons`
    is `{path: recorded reason}`; an entry that never had it reads None, distinct from `{}`. The entry is
    removed when it ends with neither paths nor declared."""
    _add_run(repo_root, run_id, paths, sizing_rel, prints, declared, at_ns, reasons)


def _add_run(
    repo_root: Path, run_id: str, paths: Iterable[str], sizing_rel: Optional[str],
    prints: Optional[Mapping[str, str]], declared: Optional[Iterable[str]], at_ns: Optional[int],
    reasons: Optional[Mapping[str, str]] = None, bulk: bool = False,
) -> None:
    prior = _parse(_run_file(repo_root, run_id)) if None in (sizing_rel, prints, declared, reasons) else None
    normed = _norm_all(paths)
    if prints is None:
        kept = prior.prints if prior else {}
    else:
        kept = {_norm(k): v for k, v in prints.items() if isinstance(k, str) and k and isinstance(v, str) and v}
    if reasons is not None:
        kept_reasons: Optional[dict] = _clean_reasons(reasons)
    else:
        kept_reasons = prior.reasons if prior else None
    entry = RunEntry(
        normed,
        _clean_sizing(sizing_rel) if sizing_rel is not None else (prior.sizing_rel if prior else None),
        {k: v for k, v in kept.items() if k in normed},
        _norm_all(declared) if declared is not None else (prior.declared if prior else ()),
        at_ns if at_ns is not None else time.time_ns(),
        {k: v for k, v in kept_reasons.items() if k in normed} if kept_reasons is not None else None,
    )
    _store(repo_root, run_id, entry, bulk=bulk)


def record_declared(
    repo_root: Path, run_id: str, declared: Iterable[str], *, sizing_rel: Optional[str] = None
) -> None:
    """Set the run's `declared` footprint (and `sizing_rel` when given), keeping its paths and prints.
    An empty footprint on a run with no paths removes the entry."""
    file = _run_file(repo_root, run_id)
    prior = _parse(file)
    entry = RunEntry(
        prior.paths if prior else (),
        _clean_sizing(sizing_rel) if sizing_rel is not None else (prior.sizing_rel if prior else None),
        prior.prints if prior else {},
        _norm_all(declared),
        prior.at_ns if prior and prior.at_ns else time.time_ns(),
        prior.reasons if prior else None,
    )
    _store(repo_root, run_id, entry)


def remove_run(repo_root: Path, run_id: str) -> None:
    """Drop the run's entry, its by-path markers and its compact-file record; absent is a no-op."""
    _compact_put(repo_root, run_id, None)
    prior = _parse(_run_file(repo_root, run_id))
    if prior is not None:
        _unpost_markers(repo_root, run_id, prior.paths)
    call_io_scope.invalidate(_PARSED)
    _drop_cached(repo_root, run_id)
    forget_fresh()
    try:
        _run_file(repo_root, run_id).unlink()
    except OSError:
        pass


_COMPACT_MEMO: dict = {}  # compact file path -> ((st_mtime_ns, st_size), parsed dict | None); process-wide
_COMPACT_SAID: set = set()  # repo roots whose missing/incomplete compact file this process already named on stderr


def _compact_path(repo_root) -> str:
    return os.path.join(os.fspath(repo_root), COMPACT_FILE)


def _compact_parse(text: str) -> Optional[dict]:
    """`{"v", "complete", "runs": {run id: record dict}}` from file text, None when it is not that shape."""
    try:
        data = json.loads(text)
    except ValueError:
        return None
    runs = data.get("runs") if isinstance(data, dict) else None
    if not isinstance(runs, dict):
        return None
    return {"v": 1, "complete": data.get("complete") is True, "runs": {k: v for k, v in runs.items() if isinstance(v, dict)}}


def _compact_load(path: str) -> Optional[dict]:
    """The parsed compact file, read once per `(mtime_ns, size)`; None when absent or unreadable. One stat, no write."""
    try:
        st = os.stat(path)
    except OSError:
        _COMPACT_MEMO.pop(path, None)
        return None
    sig = (st.st_mtime_ns, st.st_size)
    hit = _COMPACT_MEMO.get(path)
    if hit is not None and hit[0] == sig:
        return hit[1]
    for attempt in range(3):  # a scanner may briefly hold a just-replaced file open; an unread file is never memoised
        try:
            with open(path, "rb") as fh:
                parsed = _compact_parse(fh.read().decode("utf-8"))
        except FileNotFoundError:
            return None
        except OSError:
            time.sleep(0.01 * (attempt + 1))
            continue
        except ValueError:
            parsed = None
        _COMPACT_MEMO[path] = (sig, parsed)
        return parsed
    return None


def _compact_record(entry: RunEntry) -> dict:
    rec: dict = {"paths": list(entry.paths)}
    if entry.sizing_rel:
        rec["sizing_rel"] = entry.sizing_rel
    if entry.prints:
        rec["prints"] = dict(sorted(entry.prints.items()))
    return rec


def _compact_put(repo_root: Path, run_id: str, entry: Optional[RunEntry]) -> None:
    """Set `run_id`'s record in the compact file to `entry`'s paths/sizing/prints, or drop it when `entry` is None.
    A no-op by an unlocked read takes no lock (`record_declared` reaches here on every emit stage). A put that
    creates the file writes `complete: false`: only `migrate_compact` vouches that every earlier run is in it.
    A lock timeout or write failure is named on stderr and never fails the caller (the run file and marker are truth)."""
    if not safe_id(run_id):
        raise ValueError(f"unsafe run id: {run_id!r}")
    path = _compact_path(repo_root)
    if not os.path.exists(os.path.join(os.fspath(repo_root), ".git")):
        return  # the lock anchors on the git common dir; a root that is no checkout keeps no compact file
    want = _compact_record(entry) if entry is not None else None
    seen = _compact_load(path)
    held = seen["runs"].get(run_id) if seen is not None else None
    if held == want and (seen is not None or not os.path.exists(path)):
        return

    def mutate(old: str) -> str:
        data: Optional[dict] = _compact_parse(old) if old.strip() else None
        if data is None and old.strip():
            print(f"halted_withheld_index: {COMPACT_FILE} is unparseable; starting it empty", file=sys.stderr)
        if data is None:
            if want is None:
                return old
            data = {"v": 1, "complete": False, "runs": {}}
        if want is None:
            data["runs"].pop(run_id, None)
        else:
            data["runs"][run_id] = want
        return json.dumps(data, separators=(",", ":"), sort_keys=True) + "\n"

    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        locked_write.locked_rmw(Path(path), mutate, repo_root=Path(repo_root), missing_ok=True)
    except Exception as exc:  # noqa: BLE001 -- a halt transition never fails on its compact record
        print(f"halted_withheld_index: {COMPACT_FILE} not updated for {run_id}: {type(exc).__name__}: {exc}", file=sys.stderr)


def migrate_compact(repo_root: Path) -> int:
    """Build the compact file from the `halted.json` markers under `state/warp`, off the emit path, and mark it
    `complete`. Withheld keys are read first: a run that is not halted, is stale (`stale_horizon`, by the same name
    and mtime tests `rebuild` applies) or withholds nothing is skipped without reading its prints; `manifest.json` is
    never opened. Records already in the file win (they were written at halt time). Returns the count of runs with
    withheld paths found."""
    root = Path(repo_root)
    warp = os.fspath(root / RECORD_DIR_ROOT)
    try:
        names = sorted(os.listdir(warp))
    except OSError:
        names = []
    cutoff_ns, note = stale_horizon()
    if note:
        _LOG.warning("%s", note)
    found: dict = {}
    for name in names:
        if not safe_id(name):
            continue
        stamp = _stamp_ns(name)
        if stamp is not None and stamp < cutoff_ns:
            continue
        record_dir = os.path.join(warp, name)
        marker, at_ns = _read_marker_raw(record_dir)
        if marker is None or marker.get("status") != STATUS_HALTED or (stamp is None and 0 < at_ns < cutoff_ns):
            continue
        withheld = _norm_all(_withheld_of(marker))
        if not withheld:
            continue
        sizing = _with_sizing(Path(record_dir), marker).get("sizing_rel")
        prints = {k: v for k, v in _read_prints(record_dir).items() if isinstance(k, str) and isinstance(v, str)}
        found[name] = _compact_record(RunEntry(
            withheld, _clean_sizing(sizing if isinstance(sizing, str) else None),
            {_norm(k): v for k, v in prints.items() if _norm(k) in withheld}, (), 0,
        ))
    path = _compact_path(root)

    def mutate(old: str) -> str:
        data = _compact_parse(old) if old.strip() else None
        runs = {**found, **(data["runs"] if data else {})}
        return json.dumps({"v": 1, "complete": True, "runs": runs}, separators=(",", ":"), sort_keys=True) + "\n"

    os.makedirs(os.path.dirname(path), exist_ok=True)
    locked_write.locked_rmw(Path(path), mutate, repo_root=root, missing_ok=True)
    _COMPACT_SAID.discard(os.fspath(root))
    return len(found)


def withheld_entries(repo_root: Path, paths: Iterable[str]) -> "WithheldRuns":
    """The fresh runs withholding any of `paths`, from the one compact file when `migrate_compact` completed it:
    one stat, one parse per `(mtime_ns, size)`, no listing of `state/warp` or the index dir, no file created. When the
    file is absent, unreadable or incomplete, the answer is `withheld_for_paths`' (never a rebuild), and a checkout
    whose per-run index was never built (no sentinel) names the file and `MIGRATE_COMMAND` once per process on
    stderr. `cold` and `notes` are those of the fallback; a complete file is never cold."""
    root = Path(repo_root)
    data = _compact_load(_compact_path(root))
    if data is None or not data["complete"]:
        out = withheld_for_paths(root, paths)
        key = os.fspath(root)
        if not (_dir(root) / SENTINEL).exists() and key not in _COMPACT_SAID:
            _COMPACT_SAID.add(key)
            print(
                f"halted_withheld_index: {COMPACT_FILE} is missing or incomplete; halted runs not yet in the "
                f"per-run index are not excluded. Run `{MIGRATE_COMMAND}` off the emit path", file=sys.stderr,
            )
        return out
    wanted = {_norm(p) for p in paths if isinstance(p, str) and p}
    out = WithheldRuns()
    cutoff_ns: Optional[int] = None
    note = None
    for run_id in sorted(data["runs"], reverse=True):
        rec = data["runs"][run_id]
        rec_paths = rec.get("paths")
        if not isinstance(rec_paths, list) or not safe_id(run_id) or not wanted.intersection(rec_paths):
            continue
        if cutoff_ns is None:
            cutoff_ns, note = stale_horizon()
        if _is_stale(run_id, 0, cutoff_ns):
            continue
        sizing = rec.get("sizing_rel")
        prints = rec.get("prints")
        out[run_id] = RunEntry(
            _norm_all(rec_paths), sizing if isinstance(sizing, str) and sizing else None,
            {_norm(k): v for k, v in prints.items() if isinstance(k, str) and k and isinstance(v, str) and v}
            if isinstance(prints, dict) else {},
            (), 0,
        )
    out.notes = (note,) if note else ()
    return out


def _read_prints(record_dir) -> dict:
    try:
        raw = call_io_scope.read_bytes(os.path.join(os.fspath(record_dir), _PRINTS_FILE))
        data = json.loads(raw.decode("utf-8")) if raw is not None else None
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _manifest_declared(record_dir) -> tuple:
    """The run's staged footprint from `manifest.json`, read through the open `call_io_scope` so the
    claim pass's own manifest read of the same file is a hit."""
    from coordinator_core.ops.dispatch_emit.live_run_writes import manifest_footprint

    try:
        raw = call_io_scope.read_bytes(os.path.join(os.fspath(record_dir), _MANIFEST_FILE))
        manifest = json.loads(raw.decode("utf-8")) if raw is not None else None
    except (OSError, ValueError):
        return ()
    return _norm_all(manifest_footprint(manifest)) if isinstance(manifest, dict) else ()


def _read_marker(record_dir: str) -> tuple:
    """`(marker dict | None, halted.json mtime_ns)` by one plain open: no thread, no `call_io_scope`
    entry. `(None, 0)` when the file is absent or is not a JSON object."""
    return _read_marker_raw(record_dir, repair=True)


def _read_marker_raw(record_dir: str, repair: bool = False) -> tuple:
    """`_read_marker`; `repair=False` leaves a missing `sizing_rel` unfilled, which spares the run's `run.json`
    and `manifest.json` reads (`_with_sizing`) for a caller that may discard the marker."""
    try:
        with open(os.path.join(record_dir, HALTED_FILE), "rb") as fh:
            at_ns = os.fstat(fh.fileno()).st_mtime_ns
            data = json.loads(fh.read().decode("utf-8"))
    except (OSError, ValueError):
        return None, 0
    if not isinstance(data, dict):
        return None, 0
    return (_with_sizing(Path(record_dir), data) if repair else data), at_ns


def _read_cursor(root: Path) -> Optional[str]:
    try:
        text = (_dir(root) / CURSOR_FILE).read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return None
    return text or None


def _checkpoint(root: Path, name: str) -> None:
    """Bank the scan so far: the parse cache, then the cursor (the cursor never runs ahead of a durable batch)."""
    call_io_scope.invalidate(_PARSED)
    forget_fresh()
    _persist(os.fspath(root), os.fspath(_dir(root)))
    atomic_write_bytes(_dir(root) / CURSOR_FILE, name.encode("utf-8"))


def _holds_withheld(marker: Optional[dict]) -> bool:
    """A marker whose withheld paths stay attributed to its run: `halted`, or `superseded` by a refire
    (`halted_run.mark_superseded_by_refire` keeps the entry until a successor lands)."""
    if marker is None:
        return False
    if marker.get("status") == STATUS_HALTED:
        return True
    from coordinator_core.ops.dispatch_emit import halted_run

    return marker.get("status") == halted_run.STATUS_SUPERSEDED and halted_run._refire_evidence(marker) is not None


def rebuild(repo_root: Path, budget_secs: Optional[float] = None) -> None:
    """One-time backfill of the index for runs that halted before it was written at halt time: index every
    fresh marker under `state/warp` that `_holds_withheld` admits and that carries withheld paths or a staged footprint (paths,
    sizing_rel, prints from `withheld-prints.json`, declared from `manifest.json`, `at_ns` the marker's
    mtime), then write the sentinel and drop the cursor.

    Resumable: every `BATCH` marker reads it banks the parse cache and `CURSOR_FILE` (the last run-dir name
    in sorted order), and a re-run skips names at or below the cursor. A name is skipped without a read when it
    already holds an index file, or is stale (`stale_horizon`). `budget_secs` stops cleanly between files with the
    cursor banked and no sentinel; None runs to the end. Never called from the stage path (`withheld_for_paths`
    answers it)."""
    root = Path(repo_root)
    warp = os.fspath(root / RECORD_DIR_ROOT)
    try:
        names = sorted(os.listdir(warp))
    except OSError:
        return
    try:
        existing = set(os.listdir(_dir(root)))  # names only
    except OSError:
        existing = set()
    cutoff_ns, note = stale_horizon()
    if note:
        _LOG.warning("%s", note)
    cursor = _read_cursor(root)
    deadline = None if budget_secs is None else _clock() + budget_secs
    reads = 0
    for name in names:
        # trap: a run dir created below the cursor's sorted position after the cursor passed it is never visited;
        # safe only because every post-index halt writes its own index file through `add_run`.
        if cursor is not None and name <= cursor:
            continue
        if not safe_id(name) or f"{name}.json" in existing:
            # trap: skipping a name that holds an index file drops the rebuild-time reconciliation (a `superseded`
            # marker -> `remove_run`, marker paths merged into the prior entry); safe only because
            # `halted_run_superseded` and `halted_run_rejected` call `remove_run` at the transition.
            continue
        stamp = _stamp_ns(name)
        if stamp is not None and stamp < cutoff_ns:
            continue  # stale by name: no stat, no read
        if deadline is not None and _clock() >= deadline:
            return
        record_dir = os.path.join(warp, name)
        marker, at_ns = _read_marker(record_dir)
        reads += 1
        if _holds_withheld(marker) and not (stamp is None and 0 < at_ns < cutoff_ns):
            withheld = _withheld_of(marker)
            declared = _manifest_declared(record_dir)
            if withheld or declared:
                sizing = marker.get("sizing_rel")
                _add_run(
                    root, name, withheld, sizing if isinstance(sizing, str) else "",
                    _read_prints(record_dir), declared, at_ns, withheld, bulk=True,
                )
        if reads % BATCH == 0:
            _checkpoint(root, name)
    call_io_scope.invalidate(_PARSED)
    forget_fresh()
    _drop_snapshot(root)
    try:
        held_files = sorted(os.listdir(_dir(root)))
    except OSError:
        held_files = []
    for file_name in held_files:
        if file_name.endswith(".json") and safe_id(file_name[:-5]):
            held = _parse(_run_file(root, file_name[:-5]))
            if held is not None:
                _post_markers(root, file_name[:-5], held.paths)
    atomic_write_bytes(_dir(root) / SENTINEL, b"")
    try:
        (_dir(root) / CURSOR_FILE).unlink()
    except OSError:
        pass
    for _ in _scan(_dir(root)):  # parses what the bulk write left unkeyed
        pass
    _persist(os.fspath(root), os.fspath(_dir(root)))
    held_compact = _compact_load(_compact_path(root))
    if (held_compact is None or not held_compact["complete"]) and os.path.exists(root / ".git"):
        try:
            migrate_compact(root)
        except Exception as exc:  # noqa: BLE001 -- the per-run index is built; the compact file waits for `migrate-compact`
            print(f"halted_withheld_index: {COMPACT_FILE} not migrated: {type(exc).__name__}: {exc}", file=sys.stderr)


def entries(repo_root: Path, unreadable: Optional[set] = None) -> dict:
    """`{run id: RunEntry}` over every readable run file, from one directory listing; a malformed file
    is skipped. Runs `rebuild` once when the sentinel is absent. Cost is one parse per run file, and a
    declared-only entry is dropped only by `record_declared([])`/`remove_run`, so callers must not assume
    the listing is bounded to live runs. `unreadable`, when given, receives the run ids of the files that
    did not parse."""
    root = Path(repo_root)
    index = _dir(root)
    key = os.fspath(index)
    snap = _SNAPSHOT.get(key)
    if snap is not None:
        try:
            if os.stat(key).st_mtime_ns == snap[0]:
                if unreadable is not None:
                    unreadable.update(snap[2])
                return dict(snap[1])  # the sentinel was present when this was kept; its removal moves the mtime
        except OSError:
            pass
        _SNAPSHOT.pop(key, None)
    if not (index / SENTINEL).exists():
        rebuild(root)
    try:
        dir_ns = os.stat(key).st_mtime_ns
    except OSError:
        return {}
    out: dict = {}
    bad: set = set()
    state: list = []
    misses = _PARSE_MISSES[0]
    for run_id, entry in _scan(index, state):
        if entry is not None:
            out[run_id] = entry
        else:
            bad.add(run_id)
    if unreadable is not None:
        unreadable.update(bad)
    # invariant: an index `rebuild` could not finish is never kept, or a run that halts later stays unlisted.
    if not state and time.time_ns() - dir_ns > _SNAPSHOT_SETTLE_NS and (index / SENTINEL).exists():
        _SNAPSHOT[key] = (dir_ns, dict(out), frozenset(bad))
    else:
        _SNAPSHOT.pop(key, None)
    persist_root = os.path.dirname(os.path.dirname(key))
    if _PARSE_MISSES[0] != misses or str(Path(persist_root)) in _PERSIST_DIRTY:
        _persist(persist_root, key)
    return out


def _scan(index: Path, state: Optional[list] = None) -> Iterator[tuple]:
    """`(run id, entry)` per `*.json` in `index`, from one scandir whose entries carry the stat the
    parse cache keys on; stops at the read deadline (a stalled disk: the rest read as unreadable),
    appending "truncated" to `state` when it does."""
    try:
        listing = list(os.scandir(index))
    except OSError:
        return
    root = os.fspath(index)
    live = {os.path.join(root, d.name) for d in listing}
    for stale in [k for k in _STAT_CACHE if os.path.dirname(k) == root and k not in live]:
        _STAT_CACHE.pop(stale, None)  # a file deleted out of band would otherwise stay cached forever
    repo = os.path.dirname(os.path.dirname(root))
    _seed_from_persisted(repo, root, listing)
    deadline = _clock() + READ_DEADLINE_SECS
    for de in sorted(listing, key=lambda d: d.name):
        name = de.name
        if name.endswith(".json"):
            if _clock() >= deadline:
                if state is not None:
                    state.append("truncated")
                return
            try:
                st = de.stat()
            except OSError:
                continue
            yield name[: -len(".json")], _parse(os.path.join(root, name), st)


def run_entry(repo_root: Path, run_id: str) -> Optional[RunEntry]:
    """The run's index entry (paths, prints, declared), or None when absent or unreadable."""
    return _parse(_run_file(repo_root, run_id))


def fresh_entry(repo_root: Path, run_id: str) -> Optional[RunEntry]:
    """The run's entry when it names withheld paths and `halted.json` has not been rewritten since the
    entry was written (marker mtime < `at_ns`), so the marker still reads `halted` with those paths.
    None on a missing sentinel, entry or marker, or a rewritten marker: the caller opens the marker.
    Trap: never proof a marker is readable by anything but its own parse; a corrupt marker with a
    fresh entry is answered from the entry."""
    if not safe_id(run_id):
        return None
    root = os.fspath(repo_root)
    return call_io_scope.memo(_FRESH, (root, run_id), lambda: _fresh_entry(root, run_id) or _row_entry(root, run_id))


def _row_entry(root: str, run_id: str) -> Optional[RunEntry]:
    """The entry a valid claim row stands for when the index file's own entry is stale or absent: the row proves
    the marker reads `halted` with its withheld set, as a fresh entry does. Carries `paths` and `declared` only
    (no sizing or prints). None without a valid halted row, a withheld path, or when a footprint file was
    unreadable."""
    row = claim_get(root, run_id)
    if row is None or not row["h"] or not row["w"] or row["u"]:
        return None
    return RunEntry(
        paths=_norm_all(row["w"]), sizing_rel=None, prints={}, declared=_norm_all((*row["p"], *row["x"], *row["e"])), at_ns=0,
    )


def forget_fresh() -> None:
    """Drop the scope's `fresh_entry` answers: a run's marker or index entry was just rewritten."""
    call_io_scope.invalidate(_FRESH)


def _fresh_entry(root: str, run_id: str) -> Optional[RunEntry]:
    index = os.fspath(_dir(Path(root)))  # same spelling as `entries`, so the memoised parse is shared
    try:
        if not call_io_scope.memo(_PARSED, "sentinel:" + index, lambda: os.path.exists(os.path.join(index, SENTINEL))):
            return None
        entry = _parse(os.path.join(index, run_id + ".json"))
        if entry is None or not entry.paths:
            return None
        if os.stat(os.path.join(root, RECORD_DIR_ROOT, run_id, HALTED_FILE)).st_mtime_ns >= entry.at_ns:
            return None
        return entry
    except (OSError, ValueError):
        return None


#: Persisted claim rows, one file for every run: `{run_id: {"g": stat signature of the record files the row was
#: computed from, "h": 1 when the marker reads `halted`, "w": withheld paths, "p"/"x": manifest and commit-request
#: paths and prefixes, "u": 1 when a footprint file is unreadable, "e": extra declared paths}}`. A row is valid only
#: while its signature equals the files' stats now, so a stale row is never wrong, only unused; a lost concurrent
#: write costs one re-derivation. `halted_run._write` records the row with the marker; a reader that finds none
#: derives it once and `claims_flush` persists it.
_CLAIMS_FILE = ".coordinator-local/halt-claims.json"
_CLAIMS_CAP = 16384
_CLAIM_ROW = "halt-claim-row"
_CLAIM_TABLE = "halt-claim-table"
_CLAIM_ROWS: dict = {}  # repo root -> [(mtime_ns, size) | None, {run id: row}]
_CLAIM_PENDING: dict = {}  # repo root -> {run id: row} derived here and not yet flushed
_STATE_SIG = ("halted.json", "manifest.json", "run.json", "run-outcome.json")
_SCRATCH_SIG = ("manifest.json", "commit-request.txt", "run.json", "run-outcome.json")


def claim_sig(root: str, run_id: str) -> list:
    """Stat signature of the files a claim row derives from: `[mtime_ns, size]`, or 0 for an absent file, in a fixed
    order over the `state/warp` and `scratch/warp` run dirs. Stats only, no open."""
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

    out: list = []
    for base, names in (
        (os.path.join(root, RECORD_DIR_ROOT, run_id), _STATE_SIG), (os.path.join(root, RUN_DIR_ROOT, run_id), _SCRATCH_SIG),
    ):
        for name in names:
            try:
                st = os.stat(os.path.join(base, name))
            except OSError:
                out.append(0)
                continue
            out.append([st.st_mtime_ns, st.st_size])
    return out


def _claim_table(root: str) -> dict:
    """The persisted rows, re-read only when the file's stat moved since this process last read or wrote it."""
    path = os.path.join(root, _CLAIMS_FILE)
    try:
        st = os.stat(path)
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        sig = None
    held = _CLAIM_ROWS.get(root)
    if held is not None and held[0] == sig:
        return held[1]
    rows: dict = {}
    if sig is not None:
        try:
            with open(path, "rb") as fh:
                data = json.loads(fh.read().decode("utf-8"))
            if isinstance(data, dict):
                rows = data
        except (OSError, ValueError):
            rows = {}
    _CLAIM_ROWS[root] = [sig, rows]
    return rows


def _derive_claim(root: str, run_id: str) -> Optional[dict]:
    """The claim row of `run_id` from its files, None when its marker is unreadable or the id is unsafe. Takes the
    signature before reading, so a write racing the read leaves a row that no longer validates."""
    if not safe_id(run_id):
        return None
    try:
        from coordinator_core.ops import warp_run_deliverable as wrd
        from coordinator_core.ops.dispatch_emit import halted_run, sibling_claims

        sig = claim_sig(root, run_id)
        marker = halted_run.read_strict_run(Path(root) / RECORD_DIR_ROOT / run_id) if sig[0] != 0 else None
        halted = marker is not None and marker.get("status") == STATUS_HALTED
        paths, prefixes, unreadable = wrd._manifest_declared(run_id, Path(root))
        extras = sibling_claims._extra_declared_read(Path(root), run_id)
        return {
            "g": sig, "h": int(halted), "w": sorted(_withheld_of(marker)) if halted else [], "p": list(paths),
            "x": list(prefixes), "u": int(bool(unreadable)), "e": sorted(extras),
        }
    except Exception:  # noqa: BLE001 -- no row: the caller reads the run's files
        return None


def claim_get(repo_root, run_id: str) -> Optional[dict]:
    """The valid claim row of `run_id`, else None. One signature check per run per `call_io_scope`."""
    root = str(Path(repo_root))

    def lookup() -> Optional[dict]:
        row = _CLAIM_PENDING.get(root, {}).get(run_id) or _claim_table(root).get(run_id)
        if isinstance(row, dict) and row.get("g") == claim_sig(root, run_id):
            return row
        return None

    return call_io_scope.memo(_CLAIM_ROW, f"{root}\0{run_id}", lookup)


def claim_footprint(repo_root, run_id: str, *, live: bool = False) -> Optional[dict]:
    """`claim_get`, deriving and holding the row (flushed by `claims_flush`) when none is valid. None when it cannot
    be derived: the caller reads the run's files. A run with no `halted.json` gets a row only with `live`, which a
    caller passes for a run that holds a token."""
    row = claim_get(repo_root, run_id)
    if row is None and call_io_scope.scope_open():  # outside a scope a derivation would parse the files twice
        root = str(Path(repo_root))
        if not live and not os.path.exists(os.path.join(root, RECORD_DIR_ROOT, run_id, HALTED_FILE)):
            return None
        row = _derive_claim(root, run_id)
        if row is not None:
            _CLAIM_PENDING.setdefault(root, {})[run_id] = row
            call_io_scope.invalidate(_CLAIM_ROW)
    return row


def marker_was_read(repo_root, run_id: str, st: os.stat_result) -> bool:
    """True when a claim row was derived from a strict read of the `halted.json` that `st` describes."""
    root = str(Path(repo_root))
    row = _CLAIM_PENDING.get(root, {}).get(run_id) or _claim_table(root).get(run_id)
    try:
        return row["g"][0] == [st.st_mtime_ns, st.st_size]
    except (KeyError, IndexError, TypeError):
        return False


def record_paths(repo_root, run_id: str) -> Optional[frozenset]:
    """The paths `run_id`'s own-edit journals (lineage included), write prints and kept blobs name, held on its
    claim row under its own signature. None when unknown (no valid claim row, an unreadable record or a lineage
    that cannot be signed): the caller reads the run's records."""
    root = str(Path(repo_root))
    row = claim_get(repo_root, run_id)
    if row is None:
        return None
    part = row.get("r")
    if not (isinstance(part, dict) and _record_part_valid(root, run_id, part)):
        part = _derive_record_part(root, run_id)
        if part is None:
            return None
        _CLAIM_PENDING.setdefault(root, {})[run_id] = {**row, "r": part}
        call_io_scope.invalidate(_CLAIM_ROW)
    return frozenset(part["p"])


def _file_sig(path: str) -> object:
    try:
        st = os.stat(path)
    except OSError:
        return 0
    return [st.st_mtime_ns, st.st_size]


def _earlier_tagged(root: str, run_id: str, tag: str) -> list:
    """Root-relative record dirs `own_edit_journal` may take as same-sizing predecessors of `run_id`."""
    from coordinator_core.ops.dispatch_emit import own_edit_journal as oej

    if not tag:
        return []
    mine = oej._stamp(run_id)
    return sorted(
        "/".join((*parts, name))
        for parts in oej._WARP_ROOTS
        for name in oej._tagged_listing(Path(root).joinpath(*parts), tag)
        if name != run_id and oej._stamp(name) < mine
    )


def _record_part_valid(root: str, run_id: str, part: dict) -> bool:
    try:
        return all(_file_sig(os.path.join(root, rel)) == sig for rel, sig in part["g"]) and (
            _earlier_tagged(root, run_id, part["t"]) == part["n"]
        )
    except (KeyError, TypeError, ValueError):
        return False


def _derive_record_part(root: str, run_id: str) -> Optional[dict]:
    """`record_paths`' stored form. Every file is stat'ed before it is read for paths."""
    try:
        from coordinator_core.ops.dispatch_emit import kept_work, own_edit_journal as oej, run_write_prints
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        directory = record_dir(Path(root), run_id)
        sizing = oej._run_json(directory).get("sizing_rel")
        tag = Path(sizing).stem.rsplit("-", 1)[-1] if isinstance(sizing, str) and sizing else ""
        tag = tag if oej._SIZING_TAG.fullmatch(tag) else ""
        lineage = oej._lineage(directory)
        names = {d.name for d in lineage}
        for rec in lineage:
            run = oej._run_json(rec)
            if any(isinstance(run.get(f), str) and run[f] not in names for f in oej._LINK_FIELDS):
                return None  # a link that resolves to no dir yet could appear later
        earlier = _earlier_tagged(root, directory.name, tag)
        files = [oej.journal_path(d) for d in lineage] + [d / "run.json" for d in lineage]
        files += [Path(root) / rel / "run.json" for rel in earlier]
        files += [directory / run_write_prints.PRINTS_FILE, directory / kept_work.KEPT_FILE]
        signed = [[os.path.relpath(f, root).replace(os.sep, "/"), _file_sig(str(f))] for f in files]
        journal = oej.entries(directory)
        prints = run_write_prints.read(Path(root), run_id)
        own_journal = _file_sig(str(oej.journal_path(directory)))
        if not journal and own_journal and own_journal[1]:
            return None
        if prints is None and (directory / run_write_prints.PRINTS_FILE).exists():
            return None
        paths = set(journal) | set(prints or ()) | set(kept_work.kept_fingerprints(directory))
        return {"g": signed, "t": tag, "n": earlier, "p": sorted(paths)}
    except Exception:  # noqa: BLE001 -- unknown: the caller reads the run's records
        return None


def claims_flush(repo_root) -> None:
    """Merge the rows derived since the last flush into the persisted file (one read, one atomic write). Best
    effort: a failed write leaves the rows to be derived again."""
    root = str(Path(repo_root))
    pending = _CLAIM_PENDING.pop(root, None)
    if not pending:
        return
    try:
        _CLAIM_ROWS.pop(root, None)
        rows = dict(_claim_table(root))
        rows.update(pending)
        _trim_claims(rows)
        atomic_write_bytes(os.path.join(root, _CLAIMS_FILE), json.dumps(rows, separators=(",", ":")).encode("utf-8"))
        _CLAIM_ROWS.pop(root, None)
    except OSError:
        _CLAIM_PENDING.setdefault(root, {}).update(pending)


def _trim_claims(rows: dict) -> None:
    """Bring `rows` toward `_CLAIMS_CAP`, oldest inserted first: runs whose id stamp is past the token TTL, then
    ids with no stamp. A run inside the TTL is never dropped, so the table may stay over the cap."""
    excess = len(rows) - _CLAIMS_CAP
    if excess <= 0:
        return
    from coordinator_core.ops.dispatch_emit.run_token import TTL_SECONDS

    cutoff_ns = time.time_ns() - TTL_SECONDS * 1_000_000_000
    past: list = []
    unstamped: list = []
    for run_id in rows:
        stamp = _stamp_ns(run_id)
        if stamp is None:
            unstamped.append(run_id)
        elif stamp < cutoff_ns:
            past.append(run_id)
    for run_id in (past + unstamped)[:excess]:
        del rows[run_id]


def record_claim(repo_root, run_id: str) -> None:
    """Derive and persist `run_id`'s claim row; called with every marker write. Never raises."""
    record_claims(repo_root, (run_id,))


def record_claims(repo_root, run_ids: Iterable[str]) -> None:
    """Derive the claim row of each of `run_ids`, live runs included, and persist them in one table write.
    Never raises."""
    try:
        root = str(Path(repo_root))
        call_io_scope.invalidate(_CLAIM_ROW)
        for run_id in run_ids:
            row = _derive_claim(root, run_id)
            if row is not None:
                _CLAIM_PENDING.setdefault(root, {})[run_id] = row
        claims_flush(root)
        forget_fresh()
    except Exception:  # noqa: BLE001 -- the row is derived again by the next reader
        pass


#: Append-only `[run id, run.json stat signature, sizing_rel]` lines for every run, landed and live included.
#: Outside `INDEX_DIR`: nothing that lists run entries sees it. The last line of a run wins.
_SIZING_FILE = ".coordinator-local/halt-sizing.jsonl"
_SIZING_SLACK = 1000  # superseded lines tolerated past one per run before a rewrite


def sizing_sig(run_json: str) -> Optional[list]:
    """`[mtime_ns, size, inode]` of a run.json, None when it cannot be stat'ed. No open."""
    try:
        st = os.stat(run_json)
    except OSError:
        return None
    return [st.st_mtime_ns, st.st_size, st.st_ino]


def sizing_rows(repo_root) -> dict:
    """`{run id: (signature, sizing_rel)}`, "" for a run bound to no sizing, from one read. A row speaks for a
    run only while its signature equals `sizing_sig` of that run.json now. A torn or unreadable line, or file,
    yields no row: the caller reads run.json."""
    file = os.path.join(os.fspath(repo_root), _SIZING_FILE)
    try:
        with open(file, "rb") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return {}
    out: dict = {}
    for line in lines:
        try:
            run_id, sig, sizing = json.loads(line)
            if isinstance(sizing, str):
                out[run_id] = (sig, sizing)
        except (ValueError, TypeError):
            continue
    if len(lines) > 2 * len(out) + _SIZING_SLACK:
        try:  # a line a peer appends meanwhile is lost, and its run is read once again
            atomic_write_bytes(file, _sizing_lines((k, *v) for k, v in out.items()))
        except OSError:
            pass
    return out


def _sizing_lines(rows: Iterable[tuple]) -> bytes:
    return "".join(json.dumps(list(r), separators=(",", ":")) + "\n" for r in rows).encode("utf-8")


def record_sizings(repo_root, rows: Iterable[tuple]) -> None:
    """Append `(run id, signature, sizing_rel)` rows. The signature is taken before the run.json it describes
    was read, or under its write lock, so a racing rewrite leaves a row that no longer matches. Never raises."""
    data = _sizing_lines(rows)
    if not data:
        return
    file = os.path.join(os.fspath(repo_root), _SIZING_FILE)
    try:
        os.makedirs(os.path.dirname(file), exist_ok=True)
        with open(file, "ab") as fh:
            fh.write(data)
    except OSError:
        _LOG.debug("sizing rows not recorded", exc_info=True)


def run_ids(repo_root: Path) -> list[str]:
    """Sorted run ids whose entry holds withheld paths; empty when the index is unreadable. A run
    indexed only for its declared footprint is not listed."""
    return [run_id for run_id, entry in _scan(_dir(Path(repo_root))) if entry is not None and entry.paths]


def owners_for(repo_root: Path, paths: Iterable[str]) -> dict[str, str]:
    """`{normalised path: run id}` for each of `paths` some indexed run withholds; a path held by two runs
    maps to the lexically last run id, as `withheld_by_path` does. Lists one by-path directory per path,
    and an owner counts only when its run file still names the path. Runs `rebuild` once when the sentinel
    is absent."""
    root = Path(repo_root)
    if not (_dir(root) / SENTINEL).exists():
        rebuild(root)
    out: dict[str, str] = {}
    for path in dict.fromkeys(_norm(p) for p in paths if isinstance(p, str) and p):
        try:
            owners = sorted(os.listdir(_marker_dir(root, path)), reverse=True)
        except OSError:
            continue
        for run_id in owners:
            if not safe_id(run_id):
                continue
            entry = _parse(_run_file(root, run_id))
            if entry is not None and path in entry.paths:
                out[path] = run_id
                break
    return out


_STAMP_TOKEN = re.compile(r"(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})")


def _stamp_ns(run_id: str) -> Optional[int]:
    """The run id's last `YYYYMMDDTHHMMSS` token as epoch ns (read as UTC), None when it has none. No file read."""
    found = _STAMP_TOKEN.findall(run_id)
    if not found:
        return None
    try:
        return int(datetime(*(int(p) for p in found[-1]), tzinfo=timezone.utc).timestamp()) * 1_000_000_000
    except (ValueError, OverflowError):
        return None


def _stale_after_days_raw() -> object:
    """The registry value of `STALE_AFTER_DAYS_KEY` (flat or nested key, `registry.local.toml` over `registry.toml`);
    None when unset or the settings home is unreadable."""
    import tomllib

    try:
        from coordinator_core._settings_home import settings_home
        from coordinator_core.shared_read import read_bytes_shared

        mdir = settings_home() / "machine-local"
    except Exception:  # noqa: BLE001 -- no settings home: the default horizon applies
        return None
    found: object = None
    section, _, leaf = STALE_AFTER_DAYS_KEY.partition(".")
    for fname in ("registry.toml", "registry.local.toml"):
        try:
            data = tomllib.loads(read_bytes_shared(mdir / fname).decode("utf-8"))
        except (OSError, ValueError):
            continue
        nested = data.get(section)
        value = data.get(STALE_AFTER_DAYS_KEY, nested.get(leaf) if isinstance(nested, dict) else None)
        if value is not None:
            found = value
    return found


def stale_horizon(now_ns: Optional[int] = None) -> tuple:
    """`(cutoff_ns, note)`: a halted run older than `cutoff_ns` is stale and ignored by the backfill and by
    `withheld_for_paths`. The age is `halted_withheld_index.stale_after_days` (default `STALE_AFTER_DAYS_DEFAULT`);
    a malformed value falls back to the default and `note` names the key (never a refusal). `note` is None otherwise."""
    raw = _stale_after_days_raw()
    days, note = STALE_AFTER_DAYS_DEFAULT, None
    if raw is not None:
        value = None
        if isinstance(raw, int) and not isinstance(raw, bool):
            value = raw
        elif isinstance(raw, str):
            try:
                value = int(raw.strip())
            except ValueError:
                value = None
        if value is None or value < 0:
            note = f"{STALE_AFTER_DAYS_KEY}={raw!r} is not a non-negative whole number of days; default {STALE_AFTER_DAYS_DEFAULT} used"
        else:
            days = value
    return (time.time_ns() if now_ns is None else now_ns) - days * 86_400 * 1_000_000_000, note


def _is_stale(run_id: str, at_ns: int, cutoff_ns: int) -> bool:
    """Stale when the run id's date stamp is older than the cutoff (the stamp decides alone), else when `at_ns`
    is. `at_ns` 0 is unknown, never the epoch; a run with neither is kept."""
    stamp = _stamp_ns(run_id)
    if stamp is not None:
        return stamp < cutoff_ns
    return 0 < at_ns < cutoff_ns


class WithheldRuns(dict):
    """`{run id: RunEntry}` from `withheld_for_paths`, plus `cold` (the index is incomplete: the sentinel is absent
    or an index file did not parse) and `notes` (loud messages the caller reports). Per-call values, never module state."""

    cold: bool = False
    notes: tuple = ()


def withheld_for_paths(repo_root: Path, paths: Iterable[str]) -> WithheldRuns:
    """The fresh runs whose index file names any of `paths`: one by-path directory listing per path, each owner
    confirmed by its run file naming that path. Never calls `rebuild`, never lists `state/warp`, never writes the
    sentinel; a stale run (`stale_horizon`) is not returned. `cold` is set when the sentinel is absent or an owner's
    index file is present but unparseable (a `rebuild` publishes files briefly partial): the result is then what the
    index files say, and the caller reports `notes` (which name `REBUILD_COMMAND`) and carries on."""
    root = Path(repo_root)
    cutoff_ns, horizon_note = stale_horizon()
    out = WithheldRuns()
    cold = not (_dir(root) / SENTINEL).exists()
    for path in dict.fromkeys(_norm(p) for p in paths if isinstance(p, str) and p):
        try:
            owners = os.listdir(_marker_dir(root, path))
        except OSError:
            continue
        for run_id in sorted(owners, reverse=True):
            if not safe_id(run_id):
                continue
            stamp = _stamp_ns(run_id)
            if stamp is not None and stamp < cutoff_ns:
                continue
            file = _run_file(root, run_id)
            entry = _parse(file)
            if entry is None:
                cold = cold or os.path.exists(file)
                continue
            if path in entry.paths and not _is_stale(run_id, entry.at_ns, cutoff_ns):
                out[run_id] = entry
    notes = []
    if cold:
        notes.append(f"index_cold: the halted-withheld index is incomplete; run `{REBUILD_COMMAND}` to backfill it")
    if horizon_note:
        notes.append(horizon_note)
    out.cold = cold
    out.notes = tuple(notes)
    return out


def main(argv: Optional[list] = None) -> int:
    """`--rebuild <repo>`: run the resumable backfill off the stage path; a kill resumes from its cursor.
    `migrate-compact --repo <repo>`: build the one compact withheld file from the halted markers and print
    `{"runs_with_withheld": n}`."""
    args_list = sys.argv[1:] if argv is None else list(argv)
    if args_list and args_list[0] == "migrate-compact":
        sub = argparse.ArgumentParser(prog="halted_withheld_index migrate-compact")
        sub.add_argument("--repo", required=True)
        sys.stdout.write(json.dumps({"runs_with_withheld": migrate_compact(Path(sub.parse_args(args_list[1:]).repo))}) + "\n")
        return 0
    parser = argparse.ArgumentParser(prog="halted_withheld_index", description=main.__doc__)
    parser.add_argument("--rebuild", metavar="REPO", required=True)
    args = parser.parse_args(args_list)
    root = Path(args.rebuild)
    rebuild(root)
    done = (_dir(root) / SENTINEL).exists()
    sys.stdout.write(json.dumps({"rebuilt": done, "index_files": len(run_ids_all(root))}) + "\n")
    return 0 if done else 1


def runs_naming(repo_root: Path, paths: Iterable[str]) -> dict[str, RunEntry]:
    """`{run id: entry}` for every indexed run whose file names any of `paths` (no staleness filter), in run-id
    order. Lists one by-path directory per path and parses only those owners, never the whole index; runs
    `rebuild` once when the sentinel is absent."""
    root = Path(repo_root)
    if not (_dir(root) / SENTINEL).exists():
        rebuild(root)
    found: dict[str, RunEntry] = {}
    for path in dict.fromkeys(_norm(p) for p in paths if isinstance(p, str) and p):
        try:
            owners = os.listdir(_marker_dir(root, path))
        except OSError:
            continue
        for run_id in owners:
            if run_id in found or not safe_id(run_id):
                continue
            entry = _parse(_run_file(root, run_id))
            if entry is not None and entry.paths and path in entry.paths:
                found[run_id] = entry
    return {run_id: found[run_id] for run_id in sorted(found)}


def run_ids_all(repo_root: Path) -> list:
    """Sorted run ids holding an index file (withheld paths or declared footprint)."""
    return [run_id for run_id, entry in _scan(_dir(Path(repo_root))) if entry is not None]


def withheld_by_path(repo_root: Path) -> dict[str, str]:
    """`{repo-relative posix path: run id}` over every indexed run's withheld paths; a path held by two
    runs maps to the lexically last run id. Runs `rebuild` once when the sentinel is absent."""
    out: dict[str, str] = {}
    for run_id, entry in entries(repo_root).items():
        for path in entry.paths:
            out[path] = run_id
    return out


if __name__ == "__main__":
    sys.exit(main())
