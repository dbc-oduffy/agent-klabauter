"""Parity oracle: none (net-new section; covered by tests/test_sizings_and_workflow_runs_sections.py).

Section porter — WorkflowRun (envelope key: ``workflow_runs``).

One row per run record directory under ``state/warp/`` (or, for an in-flight run, ``scratch/warp/``) that carries ``run-stage.json`` and is
either non-terminal (``minted``/``staged``) or active within the last 7 days. ``sizing_rel``
comes from the run's ``run.json``; a run without ``run-stage.json`` (legacy) is skipped.
``outcome`` is the run's newest fire record outcome (``failed``/``clean``/``unknown``) once that fire exited, else null.
Emits nothing while the vendored schema pin lacks
``workflow-run.schema.json``, so emit never fails validation before the pin is re-vendored.
Ceremony runs under ``settings_home()/ceremony-runs`` follow the warp rows, ``outcome`` led by ``ceremony_verdict``
and ``scope`` ``machine``: they belong to no repo, and every repo's list carries the same ones. A warp row's ``scope`` is ``repo``.

Read cost is bounded by what moved, not by corpus size. A run-dir root whose ``st_mtime_ns`` is unchanged is not rescanned
(a create, rename or unlink of a run dir moves it); a live or recent run is ``_sig``-checked every call, so its row is never stale.
A dormant run (terminal, older than the recent window) is re-verified only in a rotating slice of ``_DORMANT_SLICE`` run dirs per call,
and in full whenever a root mtime moves. Stated latency bound: a dormant run revived by an in-place ``run-stage.json`` replace (no root
mtime move) shows within ceil(run dirs / ``_DORMANT_SLICE``) calls; the same bound covers a stage file that appears in a long-stale dir.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from pydantic import ValidationError

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.contract.cockpit_schema.entities.workflow_run import WorkflowRun
from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT, RUN_STAGE_FILE
from coordinator_core.ops.emit.context import EmitContext
from coordinator_core.ops.emit.validate import _entity_schema_path

ENTITY = "workflow-run"
# invariant: a cached row carries these as unverified claims; only ``_fill_receipts`` output is a verified identity.
_CLAIMED = ("fire_id", "parent_run_id")
_RECENT = timedelta(days=7)
_LIVE_STAGES = frozenset({"minted", "staged"})
_STATUS_BY_STAGE = {"landed": "closed", "halted": "halted"}


def _read_json(path: str) -> dict | None:
    try:
        with open(path, "rb") as f:
            data = json.loads(f.read())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _parse_ts(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def _sig(path: str) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


def _project(
    run_id: str, run_dir: str, root: Path, stage_rec: dict, run_sig: tuple[int, int] | None
) -> tuple[dict | None, dict | None]:
    """Build and validate one row; returns ``(row, None)`` or ``(None, malformed)``."""
    run_rec = _read_json(run_dir + os.sep + "run.json") if run_sig is not None else None
    sizing_rel = (run_rec or {}).get("sizing_rel")
    stage = stage_rec.get("stage")
    row = {
        "run_id": run_id,
        "stage": stage,
        "status": _STATUS_BY_STAGE.get(stage, "live"),
        "sizing_rel": sizing_rel if isinstance(sizing_rel, str) and sizing_rel else None,
        "session_id": stage_rec.get("session_id"),
        "started_at": stage_rec.get("started_at"),
        "last_activity_at": stage_rec.get("last_activity_at"),
        "steps_planned": stage_rec.get("steps_planned"),
        "outcome": None,
        "scope": "repo",
    }
    for name in _CLAIMED:
        claim = stage_rec.get(name)
        if isinstance(claim, str) and safe_id(claim):
            row[name] = claim
    try:
        WorkflowRun.model_validate(row)
    except ValidationError as exc:
        return None, {
            "path": (Path(run_dir) / RUN_STAGE_FILE).relative_to(root).as_posix(),
            "reason": f"fails WorkflowRun: {exc.error_count()} violation(s)",
            "frontmatter_keys": sorted(stage_rec.keys()),
        }
    return row, None


# root -> per-run memo. A warm entry is valid while the (mtime_ns, size) of run-stage.json (and of
# run.json, for a row built from it) is unchanged, so a warm engine re-reads only runs that moved.
# A cold engine adopts the on-disk snapshot instead: an entry whose run-dir mtime (free from the
# scandir) is unchanged is trusted with no file touched, because every writer replaces atomically
# and a replace moves the dir mtime. Such a ``pending`` entry gets its file sigs on the next call.
class _Entry:
    __slots__ = ("sig", "stage_rec", "last", "built", "run_sig", "row", "bad", "dm", "pending", "partial")

    def __init__(self, sig: tuple[int, int] | None, stage_rec: dict | None, dm: int = 0) -> None:
        self.sig = sig
        self.stage_rec = stage_rec
        self.last = _parse_ts(stage_rec.get("last_activity_at")) if stage_rec else None
        self.built = False
        self.run_sig: tuple[int, int] | None = None
        self.row: dict | None = None
        self.bad: dict | None = None
        self.dm = dm
        self.pending = False
        self.partial = False  # stage_rec holds only stage/last_activity_at (snapshot-adopted); re-read before projecting


class _RootMemo:
    __slots__ = ("entries", "absent", "snap", "dirty", "persisted_at", "ceremony", "roots", "run_dirs", "order", "cursor")

    def __init__(self) -> None:
        self.entries: dict[str, _Entry] = {}
        self.ceremony: dict[str, tuple] = {}
        self.absent: dict[str, int] = {}
        self.snap: dict = {}
        self.dirty = False
        self.persisted_at = 0.0
        self.roots: list[int] | None = None  # root mtimes the cached run_dirs was scanned under; None when unstable
        self.run_dirs: dict[str, tuple[str, int, str]] | None = None
        self.order: list[str] = []
        self.cursor = 0


_MEMO: dict[str, _RootMemo] = {}
_MEMO_MAX_ROOTS = 8
_SNAP_REL = (".coordinator-local", "workflow-runs-index.json")
_SNAP_VERSION = 4
_PERSIST_EVERY_S = 5.0
_RUN_ROOTS = (RECORD_DIR_ROOT, RUN_DIR_ROOT)
# How many dormant run dirs one call may re-verify: a slice of 512 is ~512 stats (a few ms warm), so the whole
# corpus (~11k) cycles in ~23 calls while the call stays far under the 500 ms bar.
_DORMANT_SLICE = 512
# A root mtime younger than this may share a coarse-clock tick with a dir created after our scan, so it is not trusted as a gate.
_RACY_NS = 2_000_000_000


def _fingerprint() -> list:
    sig = _sig(str(_entity_schema_path(ENTITY)))
    return [_SNAP_VERSION, sig[0] if sig else 0]


def _read_snapshot(root: Path) -> dict | None:
    """The snapshot document, or None when absent, unreadable, or built for another schema."""
    data = _read_json(str(root.joinpath(*_SNAP_REL)))
    if not data or data.get("f") != _fingerprint() or not isinstance(data.get("e"), dict):
        return None
    return data


def _load_snapshot(root: Path) -> dict:
    """Snapshot entries by run key, or ``{}`` when absent, unreadable, or built for another schema."""
    data = _read_snapshot(root)
    return data["e"] if data else {}


def _persist(root: Path, memo: _RootMemo, keyed: dict[str, str]) -> None:
    """Write the snapshot atomically when ``.coordinator-local`` exists; a failed write is silent."""
    if not root.joinpath(_SNAP_REL[0]).is_dir():
        return
    out: dict[str, list] = {k: [dm, 0] for k, dm in memo.absent.items()}
    for stage_path, ent in memo.entries.items():
        key = keyed.get(stage_path)
        if key is None:
            continue
        if ent.stage_rec is None:
            out[key] = [ent.dm, 0]  # unreadable stage file: keep the dir in the snapshot's run-dir map so the root gate still sees it
            continue
        sr = ent.stage_rec
        out[key] = [
            ent.dm, 1, sr.get("stage"), sr.get("last_activity_at"), ent.row, ent.bad,
            list(ent.sig) if ent.sig else None, list(ent.run_sig) if ent.run_sig else None,
        ]
    try:
        atomic_write_bytes(
            root.joinpath(*_SNAP_REL),
            json.dumps({"f": _fingerprint(), "r": memo.roots, "e": out}, separators=(",", ":")).encode("utf-8"),
        )
    except Exception:
        return
    memo.dirty = False
    memo.persisted_at = time.monotonic()


def _sig_of(value: object) -> tuple[int, int] | None:
    return (value[0], value[1]) if isinstance(value, list) and len(value) == 2 else None


def _from_snapshot(snap_row: list, dm: int) -> _Entry:
    ent = _Entry(_sig_of(snap_row[6]) if len(snap_row) > 6 else None, {"stage": snap_row[2], "last_activity_at": snap_row[3]}, dm)
    ent.row, ent.bad = snap_row[4], snap_row[5]
    ent.built = ent.row is not None or ent.bad is not None
    ent.run_sig = _sig_of(snap_row[7]) if len(snap_row) > 7 else None
    ent.pending = True
    ent.partial = True
    return ent


def _verify_pending(ent: _Entry, stage_path: str, run_dir: str) -> _Entry | None:
    """The snapshot-adopted entry made current when its recorded file sigs still hold, else None (re-read it)."""
    sig = _sig(stage_path)
    if sig is None or sig != ent.sig:
        return None
    if ent.built and _sig(run_dir + os.sep + "run.json") != ent.run_sig:
        return None
    ent.pending = False
    return ent


def _dormant(ent: _Entry, now: datetime) -> bool:
    """Terminal and older than the recent window: no row, so no per-call sig check."""
    stage = ent.stage_rec.get("stage") if ent.stage_rec else None
    return stage not in _LIVE_STAGES and (ent.last is None or now - ent.last > _RECENT)


def _root_mtimes(root: Path) -> list[int]:
    out: list[int] = []
    for rel in _RUN_ROOTS:
        try:
            out.append(os.stat(root / rel).st_mtime_ns)
        except OSError:
            out.append(-1)
    return out


def _dirs_from_snapshot(root: Path, entries: dict) -> dict[str, tuple[str, int, str]]:
    """The run_dirs map rebuilt from snapshot keys (``rel/name``); the first root in ``_RUN_ROOTS`` wins a shared name."""
    run_dirs: dict[str, tuple[str, int, str]] = {}
    for rel in _RUN_ROOTS:
        prefix = rel + "/"
        for key, srow in entries.items():
            if key.startswith(prefix):
                name = key[len(prefix):]
                if name not in run_dirs:
                    run_dirs[name] = (str(root / rel / name), srow[0], key)
    return run_dirs


_ROSTERS: dict[str, tuple[tuple[int, int] | None, tuple[str, str | None] | None]] = {}
_ROSTERS_MAX = 256


def _canonical_uuid(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return value if str(uuid.UUID(value)) == value else None
    except ValueError:
        return None


def _roster_worker(path: str, fire_id: str) -> tuple[str, str | None] | None:
    """``(parent_session_id, worker_uuid)`` from one fire's worker-bindings.json, memoised on its (mtime_ns, size).

    ``worker_uuid`` is None unless exactly one ready or ended worker carries a canonical native UUID distinct from the
    broker parent; ``None`` overall when the roster is absent or not this fire's."""
    sig = _sig(path)
    hit = _ROSTERS.get(path)
    if hit is not None and hit[0] == sig:
        return hit[1]
    result: tuple[str, str | None] | None = None
    roster = _read_json(path) if sig is not None else None
    parent = _canonical_uuid((roster or {}).get("parent_session_id"))
    workers = (roster or {}).get("workers")
    if roster and roster.get("schema_version") == 1 and roster.get("fire_id") == fire_id and parent and isinstance(workers, list):
        found = [
            _canonical_uuid(w.get("native_uuid"))
            for w in workers
            if isinstance(w, dict) and w.get("state") in ("ready", "ended")
        ]
        worker = found[0] if len(found) == 1 and found[0] and found[0] != parent else None
        result = (parent, worker)
    _ROSTERS.pop(path, None)
    _ROSTERS[path] = (sig, result)
    while len(_ROSTERS) > _ROSTERS_MAX:
        del _ROSTERS[next(iter(_ROSTERS))]
    return result


def _fill_receipts(root: Path, records: list[dict]) -> None:
    """Set each row's ``outcome`` and verified execution identity from the fire index and worker roster.

    Runs after the memo so a fire exit or a late roster never stales a cached row. ``fire_id`` stays only when the
    run's fire record names it; ``worker_session_id`` only when that fire's roster holds exactly one worker, owned by
    the fire's caller; ``parent_run_id`` only for a verified fire whose roster is not ambiguous."""
    if not records:
        return
    from coordinator_core.ops.workflow_fire import fire
    from coordinator_core.ops.workflow_fire.session_runs import fire_outcome, fire_records_by_run

    index = fire_records_by_run(root)
    try:
        registry = fire._registry_dir(str(root))
    except (OSError, RuntimeError):
        registry = None
    for row in records:
        ownership = index.get(row["run_id"])
        fire_record = ownership.record if ownership is not None and ownership.status == "unique" else None
        row["outcome"] = fire_outcome(fire_record) if fire_record else None
        claimed_fire, parent_run = row.pop("fire_id", None), row.pop("parent_run_id", None)
        fire_id = (fire_record or {}).get("fire_id")
        if not isinstance(fire_id, str) or not safe_id(fire_id) or claimed_fire not in (None, fire_id):
            continue
        row["fire_id"] = fire_id
        roster = _roster_worker(str(registry / "headless" / fire_id / "worker-bindings.json"), fire_id) if registry else None
        caller = fire_record.get("caller_session_id", row["session_id"])
        owned = roster is not None and roster[0] == caller
        if roster is not None and not owned:
            continue
        if owned and roster[1] is not None and roster[1] != row["session_id"]:
            row["worker_session_id"] = roster[1]
        if parent_run is None:
            parent_run = fire_record.get("parent_run_id")
        if isinstance(parent_run, str) and safe_id(parent_run) and (roster is None or roster[1] is not None):
            row["parent_run_id"] = parent_run


_CEREMONY_STAGE = {"completed": ("landed", "closed"), "failed": ("halted", "halted")}


def _iso(ns: int) -> str:
    return datetime.fromtimestamp(ns / 1e9, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ceremony_row(run_id: str, run_dir: str, res_sig: tuple[int, int] | None, req_sig: tuple[int, int]) -> dict | None:
    """One validated WorkflowRun row for a ceremony run dir, its outcome led by the ceremony verdict."""
    from coordinator_core.ops.session_ceremonies import ceremony_verdict

    request = _read_json(run_dir + os.sep + "request.json") or {}
    result = _read_json(run_dir + os.sep + "result.json") if res_sig is not None else None
    verdict, pending = ceremony_verdict(result or {"state": "running"})
    stage, status = _CEREMONY_STAGE.get(verdict, ("staged", "live"))
    last = res_sig[0] if res_sig is not None else req_sig[0]
    sid = request.get("session_id")
    row = {
        "run_id": run_id,
        "stage": stage,
        "status": status,
        "sizing_rel": None,
        "session_id": sid if isinstance(sid, str) and sid else None,
        "started_at": _iso(req_sig[0]),
        "last_activity_at": _iso(last),
        "steps_planned": None,
        "outcome": f"ceremony {request.get('ceremony')}/{request.get('phase')}: {verdict}"
        + (f" ({pending} pending)" if pending else ""),
        "scope": "machine",
    }
    try:
        WorkflowRun.model_validate(row)
    except ValidationError:
        return None
    return row


def _ceremony_rows(memo: _RootMemo, now: datetime) -> list[dict]:
    """Rows for ceremony runs under ``settings_home()/ceremony-runs``, memoised on the (mtime_ns, size) of result.json and request.json."""
    from coordinator_core.ops.session_ceremonies import _runs

    prev, fresh, rows = memo.ceremony, {}, []
    try:
        entries = list(os.scandir(_runs()))
    except OSError:
        memo.ceremony = fresh
        return rows
    for e in entries:
        run_dir = e.path
        res_sig = _sig(run_dir + os.sep + "result.json")
        req_sig = _sig(run_dir + os.sep + "request.json")
        if req_sig is None and res_sig is None:
            continue
        hit = prev.get(run_dir)
        if hit is not None and hit[0] == res_sig and hit[1] == req_sig:
            row = hit[2]
        else:
            newest = (res_sig or req_sig)[0]
            row = None if now - datetime.fromtimestamp(newest / 1e9, timezone.utc) > _RECENT else _ceremony_row(e.name, run_dir, res_sig, req_sig or res_sig)
        fresh[run_dir] = (res_sig, req_sig, row)
        last = _parse_ts(row["last_activity_at"]) if row else None
        if row is not None and last is not None and now - last <= _RECENT:
            rows.append(dict(row))
    memo.ceremony = fresh
    return rows


def newest_first(rows: list[dict]) -> list[dict]:
    """The repo's runs, most recent activity first, then the machine's runs in the same order."""
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    ordered = sorted(rows, key=lambda r: _parse_ts(r["last_activity_at"]) or epoch, reverse=True)
    return sorted(ordered, key=lambda r: r["scope"] == "machine")


def _unclaimed(row: dict | None) -> dict | None:
    return None if row is None else {k: v for k, v in row.items() if k not in _CLAIMED}


def run_snapshot(root: Path, run_id: str) -> tuple[dict | None, dict | None]:
    """``(row, stage_record)`` of one run through the warm memo; ``(None, None)`` with no readable run-stage.json.

    ``row`` is None when the run fails WorkflowRun validation; ``outcome`` and the execution identity are not filled here.
    """
    if not isinstance(run_id, str) or not safe_id(run_id):
        return None, None
    memo = _MEMO.get(str(root))
    for rel in (RECORD_DIR_ROOT, RUN_DIR_ROOT):
        run_dir = str(Path(root) / rel / run_id)
        stage_path = run_dir + os.sep + RUN_STAGE_FILE
        sig = _sig(stage_path)
        if sig is None:
            continue
        run_sig = _sig(run_dir + os.sep + "run.json")
        ent = memo.entries.get(stage_path) if memo is not None else None
        if ent is not None and not ent.pending and not ent.partial and ent.built and ent.sig == sig and ent.run_sig == run_sig:
            return _unclaimed(ent.row), ent.stage_rec
        stage_rec = _read_json(stage_path)
        if stage_rec is None:
            return None, None
        row, _ = _project(run_id, run_dir, Path(root), stage_rec, run_sig)
        return _unclaimed(row), stage_rec
    return None, None


def collect(ctx: EmitContext) -> tuple[list[dict], list[dict]]:
    if not _entity_schema_path(ENTITY).exists():
        return [], []
    root = ctx.subprocess_root if ctx.subprocess_root is not None else ctx.repo_root
    now = _parse_ts(ctx.observed_at) or datetime.now(timezone.utc)
    root_p = Path(root)
    rkey = str(root)
    memo = _MEMO.get(rkey)
    snap_doc = None
    if memo is None:
        memo = _RootMemo()
        if ctx.subprocess_root is None:
            snap_doc = _read_snapshot(root_p)
            memo.snap = snap_doc["e"] if snap_doc else {}
    # Stat each root BEFORE its scan and record that value: a dir created in between moves the mtime past it, so the next call rescans.
    mts = _root_mtimes(root_p)
    stable = all(m == -1 or time.time_ns() - m > _RACY_NS for m in mts)
    old_roots = memo.roots
    if memo.run_dirs is not None and old_roots == mts:
        run_dirs, order = memo.run_dirs, memo.order
    elif snap_doc is not None and snap_doc.get("r") == mts:
        run_dirs = _dirs_from_snapshot(root_p, snap_doc["e"])
        order = sorted(run_dirs)
    else:
        run_dirs = None
    rescan = run_dirs is None
    if rescan:
        run_dirs = {}
        # An in-flight run's record sits only under scratch/warp (ask_contract.record_dir); state wins.
        for rel in _RUN_ROOTS:
            try:
                for e in os.scandir(root_p / rel):
                    if e.name not in run_dirs and e.is_dir():
                        run_dirs[e.name] = (e.path, e.stat().st_mtime_ns, f"{rel}/{e.name}")
            except OSError:
                continue
        order = sorted(run_dirs)
    memo.run_dirs, memo.order, memo.roots = run_dirs, order, (mts if stable else None)

    prev, prev_absent, snap = memo.entries, memo.absent, memo.snap
    fresh: dict[str, _Entry] = {}
    absent: dict[str, int] = {}
    keyed: dict[str, str] = {}
    records: list[dict] = []
    malformed: list[dict] = []
    changed = False
    n = len(order)
    lo = memo.cursor % n if n else 0
    memo.cursor = (lo + _DORMANT_SLICE) % n if n else 0
    cutoff_ns = int((now - _RECENT).timestamp() * 1e9)
    for i, run_id in enumerate(order):
        run_dir, dm, key = run_dirs[run_id]
        stage_path = run_dir + os.sep + RUN_STAGE_FILE
        check = rescan or (i - lo) % n < _DORMANT_SLICE
        ent = prev.get(stage_path)
        if ent is None:
            known_absent = prev_absent.get(key) == dm
            srow = None if known_absent else snap.get(key)
            if srow is not None and srow[0] != dm:
                srow = None
            if known_absent or (srow is not None and srow[1] == 0):
                if rescan or (dm < cutoff_ns and not check) or _sig(stage_path) is None:
                    absent[key] = dm
                    continue
            elif srow is not None:
                ent = _from_snapshot(srow, dm)
        if ent is not None and ent.pending:
            if ent.dm != dm:
                ent = None
            elif check or not _dormant(ent, now):
                ent = _verify_pending(ent, stage_path, run_dir)
        elif ent is not None and (check or not _dormant(ent, now)) and _sig(stage_path) != ent.sig:
            ent = None
        if ent is None:
            sig = _sig(stage_path)
            if sig is None:
                absent[key] = dm
                changed = True
                continue
            ent = _Entry(sig, _read_json(stage_path), dm)
            changed = True
        ent.dm = dm
        fresh[stage_path] = ent
        keyed[stage_path] = key
        if ent.stage_rec is None or _dormant(ent, now):
            continue
        run_sig = _sig(run_dir + os.sep + "run.json")
        if not ent.built or ent.run_sig != run_sig:
            if ent.partial:
                ent.stage_rec, ent.partial = _read_json(stage_path), False
                if ent.stage_rec is None:
                    continue
            ent.row, ent.bad = _project(run_id, run_dir, root_p, ent.stage_rec, run_sig)
            ent.run_sig, ent.built = run_sig, True
            changed = True
        if ent.bad is not None:
            malformed.append(dict(ent.bad))
        elif ent.row is not None:
            records.append(dict(ent.row))
    _fill_receipts(Path(root), records)
    records.extend(_ceremony_rows(memo, now))
    memo.entries, memo.absent, memo.snap = fresh, absent, {}
    memo.dirty = memo.dirty or changed or memo.roots != old_roots or len(fresh) + len(absent) != len(prev) + len(prev_absent)
    if memo.dirty and ctx.subprocess_root is None and time.monotonic() - memo.persisted_at >= _PERSIST_EVERY_S:
        _persist(Path(root), memo, keyed)
    _MEMO.pop(rkey, None)
    _MEMO[rkey] = memo
    while len(_MEMO) > _MEMO_MAX_ROOTS:
        del _MEMO[next(iter(_MEMO))]
    return records, malformed
