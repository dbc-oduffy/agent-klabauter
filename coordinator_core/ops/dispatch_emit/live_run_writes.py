"""Which live warp run's write footprint intersects a set of writes? JSON reads only, no spawn.

A live run is a run-token record that `warp_live` reads as not ended. Its footprint is the staged
`manifest.json` in its run dir: every row's `writes`, `review_declared_paths` and `doc_writes`.
A run that has not staged has no manifest: its footprint is unknown (None), and `overlaps` never
reports it, so a submit-time caller does not refuse on a run it cannot read.
"""

from __future__ import annotations

import contextlib
import os
import time
from pathlib import Path, PurePosixPath
from typing import Iterable, Iterator, Mapping, Optional, Sequence

from coordinator_core import warp_live
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT


def _norm(path: str) -> PurePosixPath:
    return PurePosixPath(path.replace("\\", "/").strip("/"))


def _norm_s(path: str) -> str:
    """`str(_norm(path))`; the pathlib object is built only for a path it would normalize."""
    p = path.replace("\\", "/").strip("/")
    if not p or "//" in p or "/./" in p or p.startswith("./") or p.endswith("/."):
        return str(PurePosixPath(p))
    return p


def _ancestors_s(n: str) -> Iterator[str]:
    """`n`'s parents nearest first, ending in `.` (none for `.`): `PurePosixPath(n).parents` as strings."""
    while n != ".":
        n = n.rpartition("/")[0] or "."
        yield n


def _footprint(root: Path, run_id: str) -> Optional[frozenset[str]]:
    manifest = warp_live._read_json(root / RUN_DIR_ROOT / run_id / "manifest.json")
    if manifest is None:  # a run whose record moved to the state folder keeps its manifest there
        manifest = warp_live._read_json(root / RECORD_DIR_ROOT / run_id / "manifest.json")
    return None if manifest is None else manifest_footprint(manifest)


def manifest_footprint(manifest: Mapping) -> frozenset[str]:
    """Every row's `writes`, `review_declared_paths` and `doc_writes` of a staged manifest."""
    paths: set[str] = set()
    for row in manifest.get("rows") or ():
        if isinstance(row, dict):
            paths.update(w for w in row.get("writes") or () if isinstance(w, str))
    for key in ("review_declared_paths", "doc_writes"):
        paths.update(p for p in manifest.get(key) or () if isinstance(p, str))
    return frozenset(paths)


_INDEX_LOCK_SECONDS = 2.0


def _stable_lock_target(index: Path) -> Path:
    """A never-created sibling of `index` to key the lock on. `held_lock` keys its sidecar on
    `realpath(target)`, and on Windows the realpath of a file a peer is atomically replacing comes
    back `\\\\?\\`-prefixed: two peers then lock different sidecars and exclude nothing."""
    return index.with_name(index.name + ".rmw")


@contextlib.contextmanager
def _index_lock(root: Path) -> Iterator[bool]:
    """Cross-process exclusion for an index read-modify-write, so a peer's concurrent add or
    remove is never overwritten. Yields whether the lock is held; a lock that cannot be taken in
    time yields False and the caller decides (`_apply_indexed` re-checks the landed entry)."""
    from coordinator_core import locked_write
    from coordinator_core.ops.dispatch_emit import live_run_index

    path = live_run_index.index_path(root)
    stack = contextlib.ExitStack()
    held = False
    if path is not None:
        try:
            stack.enter_context(locked_write.held_lock(_stable_lock_target(path), timeout=_INDEX_LOCK_SECONDS))
            held = True
        except (locked_write.LockTimeout, locked_write.LockAnchorError, OSError):
            pass
    with stack:
        yield held


def _apply_indexed(root: Path, mutate, landed) -> None:
    """Run `mutate` under the index lock. An unlocked write can be overwritten by a peer's
    read-modify-write, so when the lock was not held and `landed()` finds the entry absent, redo
    it once under a fresh lock wait. A `mutate` returning False was refused; under the lock that
    then tries `live_run_index.repair`. Never raises."""
    from coordinator_core.ops.dispatch_emit import live_run_index

    for _ in range(2):
        try:
            with _index_lock(root) as held:
                if mutate() is False and held:
                    live_run_index.repair(root)
            if held:
                return
            path = live_run_index.index_path(root)
            if path is None or landed(live_run_index._load(root, path)):
                return
        except Exception:  # noqa: BLE001
            return


def index_mint(root: Path, run_id: str, minted_at: float) -> None:
    """Index a freshly minted run with an unknown footprint, replacing any entry a prior mint of
    the same run id left. Never raises: the index is a read cache of the token records."""
    from coordinator_core.ops.dispatch_emit import live_run_index

    def mutate() -> bool:
        removed = live_run_index.remove(root, run_id)
        if not removed:
            # invariant: the old entry may still be stored, so the fresh one replaces it.
            live_run_index.note_refused(root, run_id, None, minted_at, replace=True)
        added = live_run_index.add(root, run_id, minted_at)
        return removed and added

    _apply_indexed(root, mutate, lambda runs: run_id in runs)


def index_stage(root: Path, run_id: str, manifest: Mapping, minted_at: Optional[float] = None) -> None:
    """Record a run's staged footprint. Never raises."""
    from coordinator_core.ops.dispatch_emit import live_run_index

    footprint = sorted(manifest_footprint(manifest))

    def landed(runs: dict) -> bool:
        entry = runs.get(run_id)
        return isinstance(entry, dict) and entry.get("footprint") == footprint

    _apply_indexed(root, lambda: live_run_index.stage(root, run_id, footprint, minted_at), landed)


def index_remove(root: Path, run_id: str) -> None:
    """Drop a consumed or discarded run. Never raises."""
    from coordinator_core.ops.dispatch_emit import live_run_index

    _apply_indexed(root, lambda: live_run_index.remove(root, run_id), lambda runs: run_id not in runs)


def declared_in_index(root: Path, run_id: str, path: str) -> bool:
    """True when the live index lists exactly `path` in `run_id`'s footprint or a claim marker of `run_id` names it."""
    from coordinator_core.ops.dispatch_emit import live_run_index

    index = live_run_index.index_path(root)
    if index is None:
        return False
    return _declares(live_run_index._load(root, index), index, run_id, path)


def _declares(runs: Mapping, index: Path, run_id: str, path: str) -> bool:
    """`declared_in_index` over `runs` already read from `index`."""
    from coordinator_core.ops.dispatch_emit import live_run_index

    want = _norm_s(path)
    entry = runs.get(run_id)
    footprint = entry.get("footprint") if isinstance(entry, dict) else None
    if isinstance(footprint, list) and any(isinstance(p, str) and _norm_s(p) == want for p in footprint):
        return True
    held = live_run_index._read_marker(live_run_index._claims_dir(index) / live_run_index.marker_name(path))
    return held is not None and held[0] == run_id and _norm_s(held[1]) == want


def index_release_path(root: Path, run_id: str, path: str) -> bool:
    """Drop exactly `path` (and its claim marker) from `run_id`'s declared footprint; every other path of the run stays.
    True once `declared_in_index` no longer holds; False when the index cannot be read. Never raises."""
    from coordinator_core.ops.dispatch_emit import live_run_index

    want = _norm_s(path)

    def mutate() -> None:
        def apply(runs: dict) -> object:
            entry = runs.get(run_id)
            footprint = entry.get("footprint") if isinstance(entry, dict) else None
            if not isinstance(entry, dict) or not isinstance(footprint, list):
                return live_run_index._NO_STORE
            kept = [p for p in footprint if not (isinstance(p, str) and _norm_s(p) == want)]
            if len(kept) == len(footprint):
                return live_run_index._NO_STORE
            runs[run_id] = {**entry, "footprint": kept}
            return None

        live_run_index._mutate(root, apply)
        index = live_run_index.index_path(root)
        if index is not None:
            marker = live_run_index._claims_dir(index) / live_run_index.marker_name(path)
            held = live_run_index._read_marker(marker)
            if held is not None and held[0] == run_id:
                live_run_index._unlink_all([marker])

    _apply_indexed(root, mutate, lambda runs: True)
    try:
        index = live_run_index.index_path(root)
        if index is None:
            return True
        # trap: one read; a second one can stall and answer "no runs".
        runs = live_run_index._read_runs(root, index)
        if runs is None:
            return False
        live_run_index._overlay(runs, live_run_index._refused(index, live_run_index.WRITE_DEADLINE_MS))
        return not _declares(runs, index, run_id, path)
    except Exception:  # noqa: BLE001
        return False


def prune_index(root: Path, *, deep: bool = False, now: Optional[float] = None) -> list[str]:
    """Drop index entries whose run is over; return the dropped run ids. Background use only.

    An entry with no submission record goes once `warp_live.UNLAUNCHED_GRACE_SECONDS` have passed
    since `minted_at`; a launched entry (one with a submission record) goes on an ended or
    `resumed` marker (halted included) or once its owner session has exited, and otherwise stays
    until consume or discard. `deep` also walks the transcript-tail liveness
    (`warp_live._record_live`, which consumes on evidence and so removes the entry). A landing run
    (`run_token.landing_held`) is kept until `run_is_over` or `run_is_stale`."""
    from coordinator_core.ops.dispatch_emit import live_run_index, run_token

    root = Path(root)
    path = live_run_index.index_path(root)
    if path is None:
        return []
    now = time.time() if now is None else now
    dropped: list[str] = []
    runs = live_run_index._load(root, path)
    records = {r["run_id"]: r for r in warp_live._token_records(root)} if deep else {}
    dirs = warp_live._launch_dirs(None) if deep else []
    for run_id, entry in runs.items():
        minted = entry.get("minted_at") if isinstance(entry, dict) else None
        submission = warp_live._read_json(warp_live._submission_path(root, run_id))
        launched = submission is not None
        ended = over = warp_live.run_is_over(root, run_id)
        if not over and launched and isinstance(minted, (int, float)):
            owner = submission.get("session_id")
            over = isinstance(owner, str) and bool(owner) and warp_live._owner_exited(owner, float(minted))
        if not over and not launched:
            over = isinstance(minted, (int, float)) and now - minted > warp_live.UNLAUNCHED_GRACE_SECONDS
        if not over and deep and launched:
            record = records.get(run_id)
            over = record is None or not warp_live._record_live(root, record, None, None, dirs, records_only=True)
        if over and not ended and run_token.landing_held(root, run_id):
            over = live_run_index.run_is_stale(root, run_id)
        if over:
            dropped.append(run_id)
    for run_id in dropped:
        index_remove(root, run_id)
    return dropped


def live_footprints(root: Path, *, exclude_run_id: Optional[str]) -> dict[str, Optional[frozenset[str]]]:
    """One entry per live run (excluding `exclude_run_id`): its staged write paths, or None when
    it has not staged a manifest. A run is live when its token record is live and `live_runs.run_holds_paths`
    holds it (an ended marker, a terminal stage or a positively dead owner release it; an unknown owner
    holds). The predicate runs only for records that pass the token filter; owner reads share one
    process-table enumeration.

    A landing run holds a claimed record instead of a live one: it is listed while
    `run_token.landing_held`, unless `run_is_over` or `run_is_stale`."""
    from coordinator_core.ops.dispatch_emit import live_run_index, run_token
    from coordinator_core.warm import live_runs, owner_liveness

    root = Path(root)
    dirs = warp_live._launch_dirs(None)
    out: dict[str, Optional[frozenset[str]]] = {}
    with warp_live.listing_scope(), owner_liveness.process_table_batch():
        for record in warp_live._token_records(root):
            run_id = record["run_id"]
            if run_id == exclude_run_id or run_id in out:
                continue
            if warp_live._record_live(
                root, record, None, None, dirs, records_only=True,
            ) and live_runs.run_holds_paths(root, run_id)[0]:
                out[run_id] = _footprint(root, run_id)
        for record in run_token.held_records(root):
            run_id = record["run_id"]
            if run_id == exclude_run_id or run_id in out:
                continue
            if (
                run_token.landing_held(root, run_id)
                and not warp_live.run_is_over(root, run_id)
                and not live_run_index.run_is_stale(root, run_id)
            ):
                out[run_id] = _footprint(root, run_id)
    return out


def file_claims(root: Path, writes: Sequence[str]) -> list[str]:
    """`writes` without the entries that name a directory in the tree, or the tree root itself.
    Trap: `overlaps` reads a path as covering its descendants, so a declared directory (a gap-closing
    row's `tools/pkg`) would claim every peer file under it; a run's claim is its files, and the
    files it writes under a directory are declared by name."""
    root_s = str(Path(root))
    out: list[str] = []
    for w in writes:
        if not w:
            continue
        n = _norm_s(w)
        if n == "." or os.path.isdir(os.path.join(root_s, n)):
            continue
        out.append(w)
    return out


def without_withheld(writes: Sequence[str], withheld: Iterable[str]) -> list[str]:
    """`writes` minus the entries a run's withhold list names, or sits under one: a withheld path is never claimed."""
    out = {_norm_s(p) for p in withheld if p}
    if not out:
        return list(writes)
    return [w for w in writes if not (_norm_s(w) in out or any(a in out for a in _ancestors_s(_norm_s(w))))]


def live_held(root: Path, session_id: Optional[str], writes: Iterable[str]) -> dict[str, list[str]]:
    """`{path: [peer sessions]}` for the `writes` a live peer of `session_id` holds: one
    `scope.contested_by_live_peers` read over the whole set. A dead-held or unheld path is absent.
    Fails open (`{}`): no session id, a contest that cannot be established, or a read that raises."""
    paths = sorted({w for w in writes if isinstance(w, str) and w})
    if not session_id or not paths:
        return {}
    try:
        from coordinator_core.session import scope

        return scope.contested_by_live_peers(paths, session_id, cwd=str(Path(root))) or {}
    except Exception:  # noqa: BLE001
        return {}


def without_held(writes: Sequence[str], held: Mapping[str, object]) -> tuple[list[str], list[str]]:
    """`(kept, dropped)` over `writes`: `dropped` are the entries `held` names."""
    return [w for w in writes if not held.get(w)], [w for w in writes if held.get(w)]


def overlaps(writes: Sequence[str], footprints: Mapping[str, Optional[frozenset[str]]]) -> dict[str, list[str]]:
    """Run id -> the footprint paths that equal, contain or sit under one of `writes`. A None
    footprint, and a run with no overlap, are absent."""
    mine = {_norm_s(w) for w in writes if w}
    mine_ancestors = {a for w in mine for a in _ancestors_s(w)}
    cache: dict[str, bool] = {}

    def touches(p: str) -> bool:
        hit = cache.get(p)
        if hit is None:
            n = _norm_s(p)
            hit = n in mine or n in mine_ancestors or any(a in mine for a in _ancestors_s(n))
            cache[p] = hit
        return hit

    found: dict[str, list[str]] = {}
    for run_id, footprint in footprints.items():
        if footprint is None:
            continue
        hit = sorted(p for p in footprint if touches(p))
        if hit:
            found[run_id] = hit
    return found
