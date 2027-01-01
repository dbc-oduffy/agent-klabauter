"""The live-run index: one JSON file under the settings-home engine record dir mapping run_id -> footprint.
Reads fall back to the legacy in-`.git` file only while the new one is missing; writes go to the new one.

Replaces a per-submit walk of run-token records and launch dirs with a single bounded read. A run
that has not staged has a None footprint, which `overlaps` never reports (as `live_run_writes`).
Reads go through `halt_resume_record.bounded_read`; no git, and no directory listing unless a write
was refused.

A mutation that cannot read the index stores nothing. A refused mint or stage leaves one record per
run in `REFUSED_DIR`, which readers lay over the index until a later mutation stores it. `read` answers
MISSING or STALLED, without those records, when it has no readable index.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Mapping, Optional, Sequence, Union

from coordinator_core import warp_live
from coordinator_core.ops.dispatch_emit import live_run_writes
from coordinator_core.ops.dispatch_emit.halt_resume_record import (
    MISSING,
    STALLED,
    bounded_read,
    bounded_write,
    write_outstanding,
)
from coordinator_core.ops.dispatch_emit.engine_record_home import engine_record_dir, legacy_record_dir

INDEX_FILE = "coordinator-warp-live-run-index.json"
CLAIMS_DIR = "coordinator-warp-live-claims"
SCHEMA = "live-run-index/1"
REFUSED_DIR = "coordinator-warp-live-refused"
WRITE_DEADLINE_MS = 2000.0
STALLING_NOTE_DEADLINE_MS = 10.0  # a note's wait while the index write is itself still outstanding
# trap: `bounded_read` answers MISSING for a file that exists and cannot be opened.
UNREADABLE = object()
# Above this many paths a claim goes through the locked index alone: the locked `apply` already makes
# check-and-claim atomic against every claimer, markers only cover a failed lock, and one file per path
# is the per-row cost of a very large footprint.
MARKER_CLAIM_MAX_PATHS = 256

_write_lock = threading.Lock()


def index_path(root: Union[str, Path]) -> Optional[Path]:
    record_dir = engine_record_dir(Path(root))
    return None if record_dir is None else record_dir / INDEX_FILE


def _exists(path: Path) -> bool:
    """False only for a file that is positively absent."""
    try:
        os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    return True


def _bounded_read_with_fallback(root: Union[str, Path], path: Path, deadline_ms: float) -> object:
    """Read the settings-home index; only when it is absent, read the legacy in-`.git` file.
    MISSING means neither exists; a file that exists and cannot be opened is UNREADABLE."""
    raw = bounded_read(path, deadline_ms)
    if raw is not MISSING:
        return raw
    if _exists(path):
        return UNREADABLE
    legacy = legacy_record_dir(Path(root))
    if legacy is None:
        return raw
    raw = bounded_read(legacy / INDEX_FILE, deadline_ms)
    return UNREADABLE if raw is MISSING and _exists(legacy / INDEX_FILE) else raw


def _parse(raw: bytes) -> Optional[dict]:
    """The `runs` mapping of index bytes; None when they do not parse or do not match the schema."""
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    runs = data.get("runs") if isinstance(data, dict) and data.get("schema") == SCHEMA else None
    return dict(runs) if isinstance(runs, dict) else None


def _read_runs(root: Union[str, Path], path: Path) -> Optional[dict]:
    """The stored runs, `{}` when there is no index yet, None when it could not be read."""
    raw = _bounded_read_with_fallback(root, path, WRITE_DEADLINE_MS)
    if raw is MISSING:
        return {}
    return _parse(raw) if isinstance(raw, bytes) else None


def _load(root: Union[str, Path], path: Path) -> dict:
    """The known runs, refused writes included; an unreadable index contributes none. Never store this."""
    runs = _read_runs(root, path) or {}
    _overlay(runs, _refused(path, WRITE_DEADLINE_MS))
    return runs


def _refused_file(path: Path, run_id: str) -> Path:
    return path.parent / REFUSED_DIR / (hashlib.sha1(run_id.encode("utf-8")).hexdigest()[:32] + ".json")


def _refused(path: Path, deadline_ms: float) -> dict[str, dict]:
    """run_id -> refused-write record. One stat when none is outstanding. `deadline_ms` is shared by all
    the record reads; a record not read within it is left out."""
    directory = path.parent / REFUSED_DIR
    if not os.path.isdir(directory):
        return {}
    try:
        names = [n for n in os.listdir(directory) if n.endswith(".json")]
    except OSError:
        return {}
    out: dict[str, dict] = {}
    end = time.monotonic() + deadline_ms / 1000.0
    for name in names:
        remaining_ms = max((end - time.monotonic()) * 1000.0, 0.0)
        # trap: without `await_inflight` a concurrent reader of the same record gets STALLED at once.
        record = _refused_record(directory / name, remaining_ms)
        if record is not None:
            out[str(record["run"])] = record
    return out


def _refused_record(target: Path, deadline_ms: float) -> Optional[dict]:
    """One refused-write record; None when absent, unread within `deadline_ms` or unparseable."""
    raw = bounded_read(target, deadline_ms, await_inflight=True)
    if not isinstance(raw, bytes):
        return None
    try:
        record = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return record if isinstance(record, dict) and "run" in record else None


def _overlay(runs: dict, refused: Mapping[str, dict]) -> None:
    """Lay refused writes over `runs`: a `replace` record wins, any other only adds an absent run.
    A refused stage keeps the stored `minted_at`, as `stage` does; a refused mint brings its own, and a
    `reminted` record (a stage over a refused re-mint) keeps that mint's."""
    for run_id, record in refused.items():
        old = runs.get(run_id)
        if old is not None and not record.get("replace"):
            continue
        minted = record.get("minted_at")
        kept = old.get("minted_at") if isinstance(old, dict) else None
        if kept is not None and (minted is None or (record.get("footprint") is not None and not record.get("reminted"))):
            minted = kept
        runs[run_id] = {"footprint": record.get("footprint"), "minted_at": minted}


def note_refused(
    root: Union[str, Path], run_id: str, footprint: Optional[list], minted_at: Optional[float], *, replace: bool
) -> None:
    """Record a mint or stage the index did not take. A non-`replace` record never overwrites one
    already there. Best effort: a record write that outlives its deadline lands later or, if the
    process exits first, not at all; one `bounded_write` refuses unstarted is dropped. Never raises."""
    path = index_path(root)
    if path is None:
        return
    target = _refused_file(path, run_id)
    if not replace and _exists(target):
        return
    deadline = STALLING_NOTE_DEADLINE_MS if write_outstanding(path) else WRITE_DEADLINE_MS
    # Only a re-mint replaces with no footprint: the stored entry it could not remove is an older mint's.
    reminted = replace and footprint is None
    if footprint is not None:
        earlier = _refused_record(target, deadline)
        if earlier is not None and earlier.get("minted_at") is not None:
            minted_at = earlier["minted_at"]
            reminted = bool(earlier.get("reminted"))
    record = {"run": run_id, "footprint": footprint, "minted_at": minted_at, "replace": replace, "reminted": reminted}
    # trap: a peer may remove the emptied directory between the mkdir and the write, hence two tries.
    for _ in range(2):
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            bounded_write(target, json.dumps(record).encode("utf-8"), deadline)
            return
        except OSError:
            continue


def _forget_refused(path: Path, run_ids: Iterable[str]) -> None:
    directory = path.parent / REFUSED_DIR
    if not os.path.isdir(directory):
        return
    _unlink_all(_refused_file(path, rid) for rid in run_ids)
    try:
        directory.rmdir()
    except OSError:
        pass


def _forget_stored(path: Path, stored: Mapping[str, dict]) -> None:
    """Drop the records still equal to the ones just stored. `note_refused` takes no lock, so a peer
    may have rewritten one since it was read; that one stays."""
    current = _refused(path, WRITE_DEADLINE_MS)
    _forget_refused(path, [rid for rid, record in stored.items() if current.get(rid) == record])


def _store(path: Path, runs: dict) -> bool:
    """False when the write outlived `WRITE_DEADLINE_MS` (it may still land later)."""
    payload = {"schema": SCHEMA, "runs": runs}
    data = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    return bounded_write(path, data, WRITE_DEADLINE_MS) is not STALLED


_NO_STORE = object()


def _mutate(root: Union[str, Path], fn) -> bool:
    """Run `fn(runs)` under the index lock and store. `fn` returning `_NO_STORE` skips the store (True).
    False, with nothing stored, when the index cannot be read."""
    path = index_path(root)
    if path is None:
        return False
    with _write_lock:
        if write_outstanding(path):
            return False
        runs = _read_runs(root, path)
        if runs is None:
            return False
        refused = _refused(path, WRITE_DEADLINE_MS)
        _overlay(runs, refused)
        if fn(runs) is _NO_STORE:
            return True
        stored = _store(path, runs)
        if stored and refused:
            _forget_stored(path, refused)
        return stored


def _unparseable(raw: bytes) -> bool:
    """True for bytes no engine version reads. Another `live-run-index/N` schema is left alone."""
    if _parse(raw) is not None:
        return False
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return True
    schema = data.get("schema") if isinstance(data, dict) else None
    return schema == SCHEMA or not str(schema).startswith("live-run-index/")


def repair(root: Union[str, Path]) -> bool:
    """Replace an unparseable index with the runs the token records name; call under the index lock.
    False, file untouched, when the index is not unparseable, there are no records, or any record or
    staged manifest cannot be read."""
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

    path = index_path(root)
    if path is None:
        return False
    with _write_lock:
        if write_outstanding(path):
            return False
        raw = _bounded_read_with_fallback(root, path, WRITE_DEADLINE_MS)
        if not isinstance(raw, bytes) or not _unparseable(raw):
            return False
        try:
            records = run_token.held_records(Path(root), strict=True)
        except (OSError, ValueError):
            return False
        runs: dict = {}
        for record in records:
            run_id = record["run_id"]
            footprint = live_run_writes._footprint(Path(root), run_id)
            if footprint is None and _exists(Path(root) / RUN_DIR_ROOT / run_id / "manifest.json"):
                return False
            runs[run_id] = {
                "footprint": None if footprint is None else sorted(footprint),
                "minted_at": record["minted_at"],
            }
        if not runs:
            return False
        refused = _refused(path, WRITE_DEADLINE_MS)
        _overlay(runs, refused)
        stored = _store(path, runs)
        if stored and refused:
            _forget_stored(path, refused)
        return stored


def claim(
    root: Union[str, Path],
    run_id: str,
    writes: Iterable[str],
    ended: Optional[Callable[[str], bool]] = None,
) -> Optional[dict[str, list[str]]]:
    """Atomically claim `writes` as this run's footprint unless another indexed run's footprint overlaps.

    Overlapping runs for which `ended(run_id)` holds (default `warp_live.run_is_over`) are dropped from
    the hits, per hit only: the index is pruned in the background, so an ended run may still be listed.

    Returns `{}` when claimed, the overlap hits (run id -> paths, nothing written) when refused, and
    `None` when the claim could not be made atomically (no common dir, cross-process lock not taken,
    write outstanding, stalled store): the caller falls back to its read-only advisory check.
    Takes the cross-process index lock itself, so never call it inside `live_run_writes._index_lock`
    (held_lock is not re-entrant). A None footprint (minted, unstaged) never blocks."""
    from coordinator_core import locked_write

    path = index_path(root)
    if path is None:
        return None
    mine = sorted({w for w in writes if isinstance(w, str) and w})
    judge = ended if ended is not None else lambda rid: run_holds_no_claim(Path(root), rid)
    judged: dict[str, bool] = {}

    def over(rid: str) -> bool:
        # One verdict per holder per claim: a holder with many colliding paths is read once.
        if rid not in judged:
            judged[rid] = bool(judge(rid))
        return judged[rid]

    claims = _claims_dir(path)
    created: list[Path] = []
    hits: dict[str, list[str]] = {}
    if len(mine) <= MARKER_CLAIM_MAX_PATHS:
        try:
            hits = _claim_markers(claims, run_id, mine, over, created)
        except OSError:
            _unlink_all(created)
            return None
    if hits:
        _unlink_all(created)
        return hits

    def apply(runs: dict):
        others = {
            rid: frozenset(p for p in e["footprint"] if isinstance(p, str))
            for rid, e in runs.items()
            if rid != run_id and isinstance(e, dict) and isinstance(e.get("footprint"), list)
        }
        found = overlaps(mine, others)
        if found:
            hits.update({rid: p for rid, p in found.items() if not over(rid)})
        if hits:
            return _NO_STORE
        entry = runs.get(run_id)
        entry = dict(entry) if isinstance(entry, dict) else {"minted_at": None}
        entry["footprint"] = mine
        runs[run_id] = entry
        return None

    try:
        with locked_write.held_lock(path, timeout=live_run_writes._INDEX_LOCK_SECONDS):
            stored = _mutate(root, apply)
    except (locked_write.LockTimeout, locked_write.LockAnchorError, OSError):
        stored = False
    if not stored:
        _unlink_all(created)
        return None
    if hits:
        _unlink_all(created)
    else:
        _forget_superseded(root, run_id)
    return hits


STALE_RUN_SECONDS = 24 * 3600.0


def _epoch(stamp: object) -> Optional[float]:
    """Epoch seconds of an ISO-8601 `...Z` stamp; None when absent or malformed."""
    if not isinstance(stamp, str):
        return None
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _run_records(root: Path, run_id: str, shared: Optional[dict]) -> tuple[dict, dict]:
    """`(token record, submission)` for the run; read once per `shared` dict when the caller passes one."""
    from coordinator_core.ops.dispatch_emit import run_token

    if shared is not None and "recs" in shared:
        return shared["recs"]
    recs = (
        run_token._read_rec(root, run_id) or {},
        warp_live._read_json(warp_live._submission_path(root, run_id)) or {},
    )
    if shared is not None:
        shared["recs"] = recs
    return recs


def run_landed_by_hand(root: Union[str, Path], run_id: str) -> bool:
    """True when a `staged`, unhalted run with no live fire has every declared path (index footprint, else
    manifest paths) at a HEAD blob that differs from its blob at the manifest's `head_sha`: the work was
    committed outside the run, so the run claims nothing. A declared prefix, an unreadable record or tree, or
    one path still equal to its base answers False. In-process tree reads only (`read_commit`,
    `read_tree_spine`, `head_blobs`): no git spawn. Never raises."""
    try:
        from coordinator_core.git import git_state
        from coordinator_core.ops import warp_run_deliverable as wrd
        from coordinator_core.ops.dispatch_emit import halted_run

        root = Path(root)
        record_dir = warp_live._ask_record_dir(root, run_id)
        stage = warp_live._read_json(record_dir / "run-stage.json") or {}
        if stage.get("stage") != "staged" or (record_dir / warp_live._HALTED_FILE).exists():
            return False
        base = (warp_live._read_json(record_dir / "manifest.json") or {}).get("head_sha")
        if not (isinstance(base, str) and len(base) == 40):
            return False
        path = index_path(root)
        entry = _load(root, path).get(run_id) if path is not None else None
        paths = entry.get("footprint") if isinstance(entry, dict) else None
        if not paths:
            declared, prefixes, unreadable = wrd._manifest_declared(run_id, root)
            if prefixes or unreadable:
                return False
            paths = declared
        paths = sorted({p for p in paths if isinstance(p, str) and p})
        if not paths or any(p.endswith("/") for p in paths):
            return False
        if halted_run.fire_live(root, run_id):
            return False
        commit = git_state.read_commit(root, base)
        spine = git_state.read_tree_spine(root, paths, root_tree_sha=commit.tree) if commit else None
        if spine is None:
            return False
        head = git_state.head_blobs(root, paths)
        for p in paths:
            was = spine.get(p.rpartition("/")[0], {}).get(p.rpartition("/")[2])
            if (head.get(p) or None) == (was or None):
                return False
        return True
    except Exception:  # noqa: BLE001
        return False


def run_is_stale(
    root: Union[str, Path], run_id: str, now: Optional[float] = None, _shared: Optional[dict] = None
) -> bool:
    """True when the run's owner session has exited (`warp_live._owner_exited`) and its last activity
    (`run-stage.json` `last_activity_at`, else the token's or index entry's `minted_at`, else the stage's
    `started_at`/`staged_at`) is more than `STALE_RUN_SECONDS` old. The owner is the submission's, else the
    token's, else `run-stage.json`'s `session_id`. A run `run_landed_by_hand` also answers True, whatever its
    owner or age. An unknown owner or an unknown activity time answers False; never raises."""
    try:
        root = Path(root)
        if run_landed_by_hand(root, run_id):
            return True
        record, submission = _run_records(root, run_id, _shared)
        stage = warp_live._read_json(warp_live._ask_record_dir(root, run_id) / "run-stage.json") or {}
        if warp_live._run_token.is_unreadable(record):
            return False
        owner = submission.get("session_id") or record.get("session_id") or stage.get("session_id")
        if not (isinstance(owner, str) and owner):
            return False
        minted = record.get("minted_at")
        if not isinstance(minted, (int, float)):
            path = index_path(root)
            entry = _load(root, path).get(run_id) if path is not None else None
            minted = entry.get("minted_at") if isinstance(entry, dict) else None
        if not isinstance(minted, (int, float)):
            minted = _epoch(stage.get("started_at")) or _epoch(stage.get("staged_at"))
        active = _epoch(stage.get("last_activity_at"))
        if active is None:
            active = minted
        if active is None:
            return False
        now = time.time() if now is None else now
        return now - active > STALE_RUN_SECONDS and warp_live._owner_exited(owner, float(minted or active))
    except Exception:  # noqa: BLE001
        return False


def run_is_abandoned(root: Union[str, Path], run_id: str, _shared: Optional[dict] = None) -> bool:
    """True when the run's `run-stage.json` stage is `staged`, it holds no `halted.json` marker, and its
    owner session (submission, else token record, else `run-stage.json` `session_id`) has exited (`warp_live._owner_exited`); no age
    requirement. An unknown owner, a live owner, a halted or unstaged run answers False; never raises.
    Reads only this run's records, so call it for overlap hits, never across the index."""
    try:
        root = Path(root)
        record_dir = warp_live._ask_record_dir(root, run_id)
        stage = warp_live._read_json(record_dir / "run-stage.json") or {}
        if stage.get("stage") != "staged" or (record_dir / warp_live._HALTED_FILE).exists():
            return False
        record, submission = _run_records(root, run_id, _shared)
        if warp_live._run_token.is_unreadable(record):
            return False
        owner = submission.get("session_id") or record.get("session_id") or stage.get("session_id")
        if not (isinstance(owner, str) and owner):
            return False
        minted = record.get("minted_at")
        if not isinstance(minted, (int, float)):
            minted = _epoch(stage.get("staged_at")) or _epoch(stage.get("started_at")) or time.time()
        return warp_live._owner_exited(owner, float(minted))
    except Exception:  # noqa: BLE001
        return False


def run_holds_no_claim(root: Union[str, Path], run_id: str) -> bool:
    """`warp_live.run_is_over`, a run whose token is spent or retired (`ask_gate.token_retired`), an
    abandoned run (`run_is_abandoned`), or a stale run (`run_is_stale`): none blocks another run's footprint.
    A landing run (`run_token.landing_held`) is released only by `run_is_over` or `run_is_stale`: a warm
    server lands on past the claim deadline and after the owner session exits."""
    if warp_live.run_is_over(Path(root), run_id):
        return True
    from coordinator_core.ops.dispatch_emit import ask_gate, run_token

    if run_token.landing_held(Path(root), run_id):
        return run_is_stale(root, run_id)

    try:
        if ask_gate.token_retired(Path(root), run_id):
            return True
        # A claim that is not landing_held has a gone holder, whatever deadline it still carries.
        if run_token._read_rec(Path(root), run_id, claimed=True) is not None and not run_token.is_live(Path(root), run_id):
            return True
    except Exception:  # noqa: BLE001
        pass
    shared: dict = {}
    return run_is_abandoned(root, run_id, _shared=shared) or run_is_stale(root, run_id, _shared=shared)


def _claims_dir(index_file: Path) -> Path:
    return index_file.parent / CLAIMS_DIR


def _unlink_all(paths: Iterable[Path]) -> None:
    for p in paths:
        try:
            p.unlink()
        except OSError:
            pass


def _read_marker(p: Path) -> Optional[tuple[str, str]]:
    """(run_id, path) of a claim marker; None when gone or still unwritten after a short wait."""
    for _ in range(10):
        try:
            with open(p, "rb") as fh:
                data = json.loads(fh.read().decode("utf-8"))
            return str(data["run"]), str(data["path"])
        except FileNotFoundError:
            return None
        except (ValueError, KeyError, TypeError, UnicodeDecodeError, OSError):
            time.sleep(0.005)
    return None


ABANDONED_MARKER_SECONDS = 30.0


def _marker_is_abandoned(p: Path) -> bool:
    """A marker still unreadable this long after creation belongs to a claimer that died between
    create and write; left alone it would refuse its path forever."""
    try:
        return time.time() - p.stat().st_mtime > ABANDONED_MARKER_SECONDS
    except OSError:
        return False


def _claim_markers(
    claims: Path, run_id: str, mine: Sequence[str], over: Callable[[str], bool], created: list[Path]
) -> dict[str, list[str]]:
    """Create one O_EXCL marker per path of `mine`, then scan every other holder's markers.

    The exclusive create decides an identical path; creating before scanning means two overlapping
    claimers cannot both miss each other (at least one refuses). Markers of ended holders are
    removed. Appends the markers this call created to `created`; the caller unlinks them on a hit."""
    claims.mkdir(parents=True, exist_ok=True)
    wanted = {marker_name(w): w for w in mine}
    for name, rel in wanted.items():
        target = claims / name
        body = json.dumps({"run": run_id, "path": rel}).encode("utf-8")
        for attempt in (0, 1):
            try:
                fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            except FileExistsError:
                holder = _read_marker(target)
                dead = _marker_is_abandoned(target) if holder is None else holder[0] != run_id and over(holder[0])
                if attempt == 0 and dead:
                    _unlink_all([target])
                    continue
                break
            try:
                os.write(fd, body)
            finally:
                os.close(fd)
            created.append(target)
            break
    held: dict[str, set[str]] = {}
    markers: dict[Path, str] = {}
    just_written = {c.name for c in created}
    for p in claims.iterdir():
        if p.name in just_written:
            continue
        read_back = _read_marker(p)
        if read_back is None:
            if p.name in wanted and not p.exists():
                continue
            if _marker_is_abandoned(p):
                _unlink_all([p])
            elif p.name in wanted:
                held.setdefault("?", set()).add(wanted[p.name])
            continue
        rid, rel = read_back
        if rid == run_id:
            if p.name not in wanted:
                _unlink_all([p])
            continue
        held.setdefault(rid, set()).add(rel)
        markers[p] = rid
    found = overlaps(mine, {rid: frozenset(paths) for rid, paths in held.items()})
    hits: dict[str, list[str]] = {}
    for rid, paths in found.items():
        if rid != "?" and over(rid):
            _unlink_all(p for p, owner in markers.items() if owner == rid)
        else:
            hits[rid] = paths
    return hits


def marker_name(path: str) -> str:
    """Claim-marker file name for a path: a digest of its normalised form."""
    norm = live_run_writes._norm(path).as_posix()
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:32]


def release(root: Union[str, Path], run_id: str) -> int:
    """Unlink every claim marker held by `run_id`; returns how many were held. Never raises."""
    path = index_path(root)
    if path is None:
        return 0
    claims = _claims_dir(path)
    count = 0
    try:
        for p in claims.iterdir():
            held = _read_marker(p)
            if held is not None and held[0] == run_id:
                _unlink_all([p])
                count += 1
    except OSError:
        pass
    return count


def add(root: Union[str, Path], run_id: str, minted_at: float) -> bool:
    """Record a minted run with an unknown (None) footprint. False when there is no common dir or the
    index did not take the write (the run is then held as a refused record)."""
    stored = _mutate(root, lambda runs: runs.setdefault(run_id, {"footprint": None, "minted_at": minted_at}))
    if not stored:
        note_refused(root, run_id, None, minted_at, replace=False)
    return stored


def stage(root: Union[str, Path], run_id: str, footprint: Iterable[str], minted_at: Optional[float] = None) -> bool:
    """Set a run's staged footprint (sorted, deduplicated); creates the entry if absent. False when the
    index did not take the write (the footprint is then held as a refused record)."""
    paths = sorted(set(footprint))

    def apply(runs: dict) -> None:
        entry = runs.get(run_id) or {"minted_at": minted_at}
        entry["footprint"] = paths
        runs[run_id] = entry

    stored = _mutate(root, apply)
    if not stored:
        note_refused(root, run_id, paths, minted_at, replace=True)
    else:
        _forget_superseded(root, run_id)
    return stored


def _forget_superseded(root: Union[str, Path], run_id: str) -> None:
    """Drop `run_id`'s refused record after its footprint was stored: `_mutate` forgets only the records
    it managed to read, and a `replace` record left behind would override the newer footprint."""
    path = index_path(root)
    if path is not None:
        _forget_refused(path, [run_id])


def remove(root: Union[str, Path], run_id: str) -> bool:
    """Drop a run (consumed, released or ended) and the claim markers it holds."""
    release(root, run_id)
    path = index_path(root)
    if path is not None:
        _forget_refused(path, [run_id])
    return _mutate(root, lambda runs: runs.pop(run_id, None))


def read(root: Union[str, Path], deadline_ms: float, *, exclude_run_id: Optional[str] = None) -> object:
    """run_id -> frozenset footprint (None when unstaged), or `MISSING` / `STALLED`."""
    path = index_path(root)
    if path is None:
        return MISSING
    end = time.monotonic() + deadline_ms / 1000.0
    raw = _bounded_read_with_fallback(root, path, deadline_ms)
    if raw is STALLED:
        return raw
    runs = _parse(raw) if isinstance(raw, bytes) else None
    if runs is None:
        return MISSING
    _overlay(runs, _refused(path, max((end - time.monotonic()) * 1000.0, 0.0)))
    out: dict[str, Optional[frozenset]] = {}
    for run_id, entry in runs.items():
        if run_id == exclude_run_id or not isinstance(entry, dict):
            continue
        fp = entry.get("footprint")
        out[run_id] = frozenset(p for p in fp if isinstance(p, str)) if isinstance(fp, list) else None
    return out


def overlaps(writes: Sequence[str], index: Mapping[str, Optional[frozenset]]) -> dict[str, list[str]]:
    """Run id -> overlapping footprint paths; the same answer as `live_run_writes.overlaps`."""
    return live_run_writes.overlaps(writes, index)
