"""When a halted (or resumed) run stops holding its declared write paths against another run's commit.

`release_reason` answers "does this run still hold against the run now committing?"; `release_calls`
names the acts that would free a hold; `mark_plan_origins_landed` rewrites the halted runs a plan
landing just finished. Stdlib only at module top (land_run and terminal_commit cold-import pins);
the one git spawn is `_kept_at_head`'s batched `cat-file`, reached only when no cheaper release applied.

Invariants: a run with no halt marker (a live fresh-token peer) is never released here. A `resumed`
marker can be a run executing again, so only supersession and a landed successor release it, never
a shared sizing or deliverable alone. The recorded releases (criterion-met, phantom) are only read
from a `released` record on a `halted` marker; whoever shows the condition writes the record, never
this module.
"""

from __future__ import annotations

import calendar
import contextlib
import contextvars
import os
import re
import time
from pathlib import Path
from typing import Mapping, Optional

RELEASE_OWN_LINEAGE = "own-lineage"
RELEASE_SUPERSEDED = "sizing-superseded"
RELEASE_MARKER_SUPERSEDED = "marker-superseded"
RELEASE_SUCCESSOR = "successor-run"
RELEASE_PLAN_LANDING = "plan-landing"
RELEASE_SUCCESSOR_LANDED = "successor-landed"
RELEASE_SUCCESSOR_PARKED = "successor-parked-behind-committer"
RELEASE_RECORDED_LANDED = "recorded-landed"
RELEASE_SIZING_SHIPPED = "sizing-shipped"
RELEASE_KEPT_AT_HEAD = "kept-at-head"
RELEASE_CRITERION_MET = "criterion-met-at-head"
RELEASE_OWNER_NOT_LIVE = "owner-not-live"
_LEGACY_RELEASE_PHANTOM = "phantom-no-own-hunk-owner-gone"
RELEASE_WITHHELD_CLEAN = "withheld-clean-at-head"
RELEASE_STALE_NOT_LIVE = "stale-not-live"
RELEASE_TWIN_LANDED = "twin-of-landed-ask"
_RECORDED_RELEASES = frozenset({RELEASE_CRITERION_MET, RELEASE_OWNER_NOT_LIVE, _LEGACY_RELEASE_PHANTOM})
#: Releases that hold for every committer, so the run can leave the withheld index. The successor and
#: plan-landing releases are absent: they free the run for one committer only.
_RUN_INDEPENDENT_RELEASES = _RECORDED_RELEASES | frozenset({
    RELEASE_RECORDED_LANDED, RELEASE_MARKER_SUPERSEDED, RELEASE_SUPERSEDED, RELEASE_SIZING_SHIPPED,
    RELEASE_KEPT_AT_HEAD, RELEASE_WITHHELD_CLEAN, RELEASE_STALE_NOT_LIVE, RELEASE_TWIN_LANDED,
})

#: A halted run that is neither live nor being refired cannot hold a path longer than this, counted from its
#: run-id mint stamp (`run_id_mint_epoch`); `halted.json` mtime is only the fallback for an unparseable id.
STALE_HOLD_BOUND_SECONDS = 2 * 3600

_MINT_STAMP = re.compile(r"(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})-[0-9a-f]{6}$")


def run_id_mint_epoch(run_id: str) -> Optional[float]:
    """UTC epoch the run id was minted at (its `YYYYMMDDTHHMMSS-xxxxxx` suffix), or None when the id does not parse."""
    match = _MINT_STAMP.search(str(run_id))
    if match is None:
        return None
    try:
        y, mo, d, h, mi, s = (int(g) for g in match.groups())
        return float(calendar.timegm((y, mo, d, h, mi, s, 0, 0, 0)))
    except (ValueError, OverflowError):
        return None

#: Marker field `{path: {reason, at}}`: the halted run no longer holds those paths. Written by
#: `declared_hold_release._release_path` and `release_halted_path.release_path`; read by
#: `released_path_reasons` and its consumers.
RELEASED_PATHS_FIELD = "released_paths"


def released_path_reasons(root: Path, run_id: str) -> dict:
    """`{path: reason}` the halted run's marker releases per path; empty when none or the marker is unreadable."""
    try:
        from coordinator_core.ops.dispatch_emit import halted_run

        marker = halted_run._read(_record(Path(root), run_id)) or {}
        raw = marker.get(RELEASED_PATHS_FIELD)
        if not isinstance(raw, dict):
            return {}
        return {
            str(p).replace("\\", "/").removeprefix("./"): str(v.get("reason"))
            for p, v in raw.items() if isinstance(v, dict) and v.get("reason")
        }
    except Exception:  # noqa: BLE001 -- unreadable: nothing is released
        return {}


def without_released_paths(root: Path, holds) -> list:
    """`holds` (`(path, holder_run_id)` pairs) minus those whose holder released that path per path."""
    from coordinator_core.ops.dispatch_emit import land_deadline

    land_deadline.check("halted_hold_release.without_released_paths")
    memo: dict = {}
    out = []
    for path, holder in holds:
        if holder not in memo:
            memo[holder] = released_path_reasons(root, holder)
        if str(path).replace("\\", "/").removeprefix("./") not in memo[holder]:
            out.append((path, holder))
    return out


def _halted_sizing(root: Path, run_id: str, marker: dict) -> str:
    from coordinator_core.ops import warp_run_deliverable as wrd

    sizing = wrd.record_sizing_rel(root, run_id)
    if sizing:
        return sizing
    value = marker.get("sizing_rel")
    return wrd._norm(value) if isinstance(value, str) else ""


def _marker_superseded(marker: Optional[dict]) -> bool:
    from coordinator_core.ops.dispatch_emit import halted_run

    if not marker or marker.get("status") != halted_run.STATUS_SUPERSEDED:
        return False
    evidence = marker.get(halted_run.SUPERSEDED_EVIDENCE_FIELD)
    return not (isinstance(evidence, dict) and evidence.get("kind") == halted_run.SUPERSEDED_BY_REFIRE)


def _sizing_superseded(root: Path, run_id: str, marker: dict) -> bool:
    from coordinator_core.ops import warp_run_deliverable as wrd

    sizing = _halted_sizing(root, run_id, marker)
    return bool(sizing) and wrd.sizing_scalar(root, sizing, "status") == "superseded"


def supersession_reason(root: Path, run_id: str) -> Optional[str]:
    """`RELEASE_MARKER_SUPERSEDED` or `RELEASE_SUPERSEDED` when `run_id` is superseded, else None. The one
    supersession test: `_release_reason` and `kept_work.held_paths` both decide through its two halves. A
    sizing supersedes only a halted/resumed marker. Marker and sizing reads only, no spawn; never raises
    (an unreadable record is not superseded)."""
    try:
        from coordinator_core.ops.dispatch_emit import halted_run
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        marker = halted_run._read(record_dir(Path(root), run_id))
        if _marker_superseded(marker):
            return RELEASE_MARKER_SUPERSEDED
        if marker and marker.get("status") in (halted_run.STATUS_HALTED, halted_run.STATUS_RESUMED):
            if _sizing_superseded(Path(root), run_id, marker):
                return RELEASE_SUPERSEDED
    except Exception:  # noqa: BLE001 -- unknown: not superseded, the hold stands
        return None
    return None


def record_stamps(root: Path) -> list:
    """`[(run id, minted epoch or None)]` for every record dir, sorted by name: one directory scan and one stamp
    parse per dir, shared by every reader inside a `release_scope` (a dir minted mid-scope is not listed). Empty when the record
    root is unreadable."""
    from coordinator_core.ops.dispatch_emit import landing_halted_view
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    state = _SCOPE.get()
    key = str(root)
    if state is not None and key in state.setdefault("stamps", {}):
        return state["stamps"][key]
    try:
        with os.scandir(Path(root) / RECORD_DIR_ROOT) as entries:
            names = sorted(e.name for e in entries if e.is_dir())
    except OSError:
        return []
    out = [(n, landing_halted_view.stamp(n)) for n in names]
    if state is not None:
        state["stamps"][key] = out
    return out


SIZING_RUNS_FILE = ".coordinator-local/halt-sizing-runs/sizing-runs.json"


def _load_sizing_runs(root: Path) -> dict:
    import json

    try:
        data = json.loads((Path(root) / SIZING_RUNS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str) and v} if isinstance(data, dict) else {}


def _fill_sizings(root: Path, names: list, memo_sizing: dict) -> set:
    """Fill `memo_sizing[name]` (normalized `run.json` sizing, "" when none) for each of `names`. A name bound to a
    sizing once is answered from the persistent `SIZING_RUNS_FILE`; any other from `halted_withheld_index.sizing_rows`
    while its row matches the run.json stat (a later binding moves the stat), so only an unstored or rewritten
    run.json is opened. Returns the names answered from `SIZING_RUNS_FILE`: a caller that acts on one confirms it
    against the ledger. Never raises: an unwritable file costs a re-read."""
    from coordinator_core.ops import warp_run_deliverable as wrd
    from coordinator_core.ops.dispatch_emit import halted_withheld_index

    missing = [n for n in names if n not in memo_sizing]
    if not missing:
        return set()
    import json

    from coordinator_core.atomic_replace import atomic_write_bytes

    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    base = Path(root) / RECORD_DIR_ROOT
    known = _load_sizing_runs(root)
    from_file: set = set()
    grown = False
    rows = None
    fresh: list = []
    for name in missing:
        value = known.get(name)
        if value:
            memo_sizing[name] = value
            from_file.add(name)
            continue
        if rows is None:
            rows = halted_withheld_index.sizing_rows(root)
        run_json = os.path.join(base, name, "run.json")  # `name` is a scanned record dir: no per-dir containment resolve
        sig = halted_withheld_index.sizing_sig(run_json)  # before the read, so a racing rewrite misses the row
        row = rows.get(name)
        if sig is None:
            value = ""
        elif row is not None and row[0] == sig:
            value = wrd._norm(row[1]) if row[1] else ""
        else:
            data = wrd._read_json(Path(run_json))
            value = wrd._norm(str(data.get("sizing_rel") or ""))
            if data:  # an unreadable run.json gets no row
                fresh.append((name, sig, value))
        memo_sizing[name] = value
        if value:
            known[name] = value
            grown = True
    halted_withheld_index.record_sizings(root, fresh)
    if grown:
        try:
            target = Path(root) / SIZING_RUNS_FILE
            target.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_bytes(target, json.dumps(known, sort_keys=True).encode("utf-8"), preserve_mode=False)
        except OSError:
            pass
    return from_file


def rebuild_sizing_runs(root: Path) -> None:
    """Bind every record dir to its sizing in `SIZING_RUNS_FILE`, so the first release leg after it opens no `run.json`."""
    _fill_sizings(root, [name for name, _ in record_stamps(root)], {})


def _successor_landed(root: Path, run_id: str, sizing: str, *, any_stamp: bool = False) -> bool:
    """A later-stamped record dir binding `sizing` reads `landed`, or its spent token record carries a `landed` dict.
    `any_stamp` weighs every other record dir of the sizing, earlier-minted twins included.
    Inside a `release_scope` the record-dir listing, each dir's `sizing_rel` and landed answer are read once, shared
    by every halted run weighed."""
    from coordinator_core.ops import warp_run_deliverable as wrd
    from coordinator_core.ops.dispatch_emit import halted_run, landing_halted_view, run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    own = landing_halted_view.stamp(run_id)
    if not sizing or (own is None and not any_stamp):
        return False
    base = Path(root) / RECORD_DIR_ROOT
    state = _SCOPE.get()
    memo = state.setdefault("successors", {}).setdefault(str(root), {}) if state is not None else {}
    if "sizing" not in memo:
        memo["sizing"], memo["landed"] = {}, {}
    stamped = record_stamps(root)
    if not stamped:
        return False
    candidates = [
        name for name, stamp in stamped
        if name != run_id and (any_stamp or (stamp is not None and stamp > own))
    ]
    cached = _fill_sizings(root, candidates, memo["sizing"])
    for name in candidates:
        if memo["sizing"][name] != sizing:
            continue
        if name in cached and wrd.record_sizing_rel(root, name) != sizing:
            memo["sizing"][name] = ""  # a cached binding the ledger no longer shows
            continue
        if name not in memo["landed"]:
            marker = halted_run._read(base / name)
            receipt = run_token._read(run_token._record_path(root, name, spent=True))
            memo["landed"][name] = (
                (marker is not None and marker.get("status") == halted_run.STATUS_LANDED)
                or (receipt is not None and isinstance(receipt.get("landed"), dict))
            )
        if memo["landed"][name]:
            return True
    return False


_SCOPE: contextvars.ContextVar = contextvars.ContextVar("halted_hold_release_scope", default=None)


@contextlib.contextmanager
def release_scope():
    """One terminal commit's release computation: `release_reason` is evaluated once per (halted run, committing
    run, committing plan) and `prefetch_kept_at_head` blobs are shared. Nested entry reuses the outer scope.
    The state dies with the scope: nothing is cached across commits. Within one commit HEAD moves only at the
    landing, so an answer read after it is stale toward holding longer, never toward freeing a run."""
    if _SCOPE.get() is not None:
        yield _SCOPE.get()
        return
    from coordinator_core.git import call_io_scope

    token = _SCOPE.set({"memo": {}, "blobs": None, "specs": set(), "prefetched": False, "seen_root": None, "seen": {}, "scope_seen": {}, "interest": None, "stats": {}})
    try:
        if call_io_scope.scope_open():
            yield _SCOPE.get()
        else:
            with call_io_scope.call_io_scope():
                yield _SCOPE.get()
    finally:
        _SCOPE.reset(token)


def record_literal_stat(root: Path, rel: str, st) -> None:
    """Remember ``os.stat(root/rel)`` (None when it failed) in this release scope; no-op outside one.
    The landing's dirty scan is the writer and refreshes every literal it scans."""
    state = _SCOPE.get()
    if state is not None:
        state["stats"][(str(root), rel)] = st


def literal_known_absent(root: Path, rel: str) -> bool:
    """True only when this scope's dirty scan stat'd ``rel`` and it was not there; an unscanned literal is unknown."""
    state = _SCOPE.get()
    return state is not None and state["stats"].get((str(root), rel), True) is None


@contextlib.contextmanager
def blob_scope(root: Path, interest=None):
    """A `release_scope()` that also memoises `_blob_batch` reads for `root`, so a claim lookup over many
    halted runs reads each git object once. Trap: HEAD is frozen for the block. `interest`, the landing's
    wanted paths, lets the scope's owner skip every halted run that provably claims none of them
    (`irrelevant`); a nested entry keeps the owner's interest."""
    with release_scope() as state:
        owns = state["seen_root"] is None
        if owns:
            state["seen_root"] = str(root)
            state["interest"] = frozenset(interest) if interest else None
            state["seen"] = _carried_blobs(root, state)
        try:
            yield state
        finally:
            if owns:
                _carry_blobs(root, state)
                state["seen_root"] = None
                state["seen"] = {}
                state["interest"] = None


def _head_of(root: Path) -> Optional[str]:
    from coordinator_core.git import git_state

    try:
        return git_state.head_sha(root)
    except Exception:  # noqa: BLE001 -- no head: nothing carries
        return None


def _carried_blobs(root: Path, state: dict) -> dict:
    """The blobs an earlier `blob_scope` of this release scope read, while HEAD is still the commit they were
    read at: the landing's legs open one scope each and share one `cat-file` read of the kept blobs."""
    head = _head_of(root)
    kept = state.setdefault("carried_blobs", {}).get(str(root))
    return dict(kept[1]) if head is not None and kept is not None and kept[0] == head else {}


def _carry_blobs(root: Path, state: dict) -> None:
    head = _head_of(root)
    if head is not None:
        state.setdefault("carried_blobs", {})[str(root)] = (head, dict(state["seen"]))


def irrelevant(root: Path, record: Path, marker: Optional[dict]) -> bool:
    """True when the live scope has an `interest` and the halted run at `record` cannot claim any of it:
    its withheld set, manifest declaration and extra records all miss it, and its manifest declares
    something (a run with no manifest declaration is read through its plan spine, so stays relevant).
    Fail-open: any unreadable input makes the run relevant."""
    state = _SCOPE.get()
    interest = state.get("interest") if state is not None else None
    if not interest or not marker:
        return False
    from coordinator_core.ops.dispatch_emit import landing_halted_view

    return landing_halted_view.shared(
        "irrelevant", (str(record), interest), lambda: _irrelevant(root, record, marker, interest),
    )


def _irrelevant_by_row(root: Path, run_id: str) -> bool:
    """`irrelevant` for a run whose valid claim row says halted, answered without opening its marker (the row
    carries the withheld set `irrelevant` reads) or resolving its record dir (only its name and root are read).
    False when no row validates: the caller reads the marker."""
    state = _SCOPE.get()
    if state is None or not state.get("interest"):
        return False
    from coordinator_core.ops.dispatch_emit import sibling_claims
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    record = root / RECORD_DIR_ROOT / run_id
    standin = sibling_claims._indexed_halt_marker(record)
    return standin is not None and irrelevant(root, record, standin)


def _irrelevant(root: Path, record: Path, marker: dict, interest) -> bool:
    try:
        from coordinator_core.ops import warp_run_deliverable as wrd
        from coordinator_core.ops.dispatch_emit import halted_run, halted_withheld_index, run_ownership, sibling_claims

        if any(run_ownership._covers(w, c) for w in halted_run._withheld_of(marker) for c in interest):
            return False
        run_id = record.name
        row = halted_withheld_index.claim_footprint(root, run_id)
        if row is not None:
            paths, prefixes, unreadable, extras = row["p"], row["x"], row["u"], frozenset(row["e"])
        else:
            paths, prefixes, unreadable = wrd._manifest_declared(run_id, Path(root))
            extras = None
        if unreadable or not (paths or prefixes):
            return False
        declared = set(paths)
        if any(c in declared or any(c == p or c.startswith(p + "/") for p in prefixes) for c in interest):
            return False
        if extras is None:
            extras = sibling_claims._extra_declared(Path(root), run_id)
        return not (extras & interest)
    except Exception:  # noqa: BLE001 -- unknown: the run is weighed
        return False


def _blob_batch(root: Path, specs: list) -> Optional[dict]:
    """`{spec: bytes | None}` for each git object spec; None when git fails. One `git cat-file --batch`
    spawn for the specs a live `blob_scope` has not already read, none when it holds them all."""
    state = _SCOPE.get()
    if state is None:
        return _blob_fetch(root, specs)
    if state["seen_root"] != str(root):
        if state["seen_root"] is not None:
            return _blob_fetch(root, specs)
        seen = state["scope_seen"].setdefault(str(root), {})
    else:
        seen = state["seen"]
    missing = [s for s in dict.fromkeys(specs) if s not in seen]
    if missing:
        fetched = _blob_fetch(root, missing)
        if fetched is None:
            return None
        seen.update(fetched)
    return {s: seen[s] for s in specs}


def prefetch_kept_blobs(root: Path, runs: list) -> None:
    """Read the blobs every `(record, marker)` in `runs` needs in one spawn, into the live `blob_scope`
    (a no-op outside one). Never raises: a run that cannot be planned is read on demand later."""
    state = _SCOPE.get()
    if state is None or state["seen_root"] != str(root):
        return
    union: set = set()
    specs: list = []
    planned: list = []
    for record, marker in runs:
        if irrelevant(root, record, marker):
            continue
        with contextlib.suppress(Exception):  # unreadable: that run is checked on its own
            union.update(_withheld_keys(record))
        try:
            plan = _kept_plan(record)
            if plan is not None:
                specs.extend(_kept_specs(plan[0], plan[1], ""))
                planned.append((plan, _base_sha(marker)))
        except Exception:  # noqa: BLE001 -- planned again, and held, by kept_at_head_paths
            continue
    state["memo"][("withheld-union", str(root))] = frozenset(union)
    state["memo"].pop(("dirty-withheld", str(root)), None)
    if union:
        from coordinator_core.ops.dispatch_emit import landing_halted_view

        landing_halted_view.hint_index(root, union)
    if specs:
        blobs = _blob_batch(root, specs)
        if blobs is not None:
            with contextlib.suppress(Exception):  # unread: each run reads its own base blobs
                _prefetch_base_blobs(root, state, planned, blobs)


def _checkin_form(root: Path, rel: str, keep_spec: str, keep: bytes) -> Optional[bytes]:
    """`kept_work.checkin_form`, memoised per release scope on the kept blob spec: the prefetch and the
    per-run kept-at-head check ask for the same conversion."""
    state = _SCOPE.get()
    if state is None:
        return _checkin_of(root, rel, keep)
    key = ("checkin", str(root), rel, keep_spec)
    if key not in state["memo"]:
        state["memo"][key] = _checkin_of(root, rel, keep)
    return state["memo"][key]


def _checkin_of(root: Path, rel: str, data: bytes) -> Optional[bytes]:
    """`kept_work.checkin_form`, answered without importing `git.commit` when `data` has no CR byte and
    no clean filter or unresolved attribute macro governs `rel`: `_checkin_bytes` returns such data unchanged."""
    if b"\r" not in data:
        from coordinator_core.git import checkin_attrs

        if checkin_attrs.clean_filter_may_apply(Path(root), rel) is None and \
                checkin_attrs.checkin_disposition(Path(root), rel) != checkin_attrs.UNRESOLVED:
            return data
    from coordinator_core.ops.dispatch_emit import kept_work

    return kept_work.checkin_form(root, rel, data)


def _prefetch_base_blobs(root: Path, state: dict, planned: list, blobs: dict) -> None:
    """One read of the run-base blobs of every planned path whose kept bytes differ from HEAD, into
    `state["base_blobs"]`, so `_kept_at_head_paths` starts no object-read wall per run."""
    wanted: list = []
    for (paths, kept), base_sha in planned:
        if not base_sha:
            continue
        for p in paths:
            head, keep = blobs.get(f"HEAD:{p}"), blobs.get(kept[p])
            if head is None or keep is None or head == keep or _checkin_form(root, p, kept[p], keep) == head:
                continue
            wanted.append(f"{base_sha}:{p}")
    if wanted:
        fetched = _blob_fetch(root, wanted)
        if fetched is not None:
            state.setdefault("base_blobs", {}).update({(str(root), s): b for s, b in fetched.items()})


def _scoped_base_blobs(root: Path, specs: list) -> Optional[dict]:
    """The prefetched run-base blobs when every spec was read by `_prefetch_base_blobs`, else None."""
    state = _SCOPE.get()
    have = state.get("base_blobs") if state is not None else None
    if not have or any((str(root), s) not in have for s in specs):
        return None
    return {s: have[(str(root), s)] for s in specs}


def _withheld_keys(record: Path) -> set:
    from coordinator_core.ops.dispatch_emit import halted_run, landing_halted_view
    from coordinator_core.session.claim_index import _normalize_key

    return set(landing_halted_view.shared(
        "withheld_keys", str(record),
        lambda: frozenset(_normalize_key(p) for p in _withheld_strict(record)),
    ))


def _seed_withheld_union(root: Path, state: dict) -> frozenset:
    """The union of every indexed run's declared withheld paths, memoised as the scope's union when no
    `prefetch_kept_blobs` ran, so the one `dirty_withheld` walk covers all runs. Empty when the index is
    unreadable: each run is then tested alone."""
    from coordinator_core.ops.dispatch_emit import halted_withheld_index, landing_halted_view

    union: frozenset = frozenset()
    with contextlib.suppress(Exception):
        union = frozenset(halted_withheld_index.withheld_by_path(root))
    state["memo"][("withheld-union", str(root))] = union
    if union:
        landing_halted_view.hint_index(root, union)
    return union


def _dirty_withheld(root: Path, state: dict) -> Optional[frozenset]:
    """Dirty paths among every prefetched halted run's withheld paths, from ONE index walk shared by all
    runs of the scope (`own_left_behind` over the union; its dirtiness and sibling-claim filter are per
    path). None when no union was prefetched or the walk failed: the caller tests the run alone."""
    key = ("dirty-withheld", str(root))
    if key not in state["memo"]:
        union = state["memo"].get(("withheld-union", str(root)))
        if union is None:
            union = _seed_withheld_union(root, state)
        dirty = None
        if union:
            from coordinator_core.ops.dispatch_emit import landing_halted_view

            with contextlib.suppress(Exception):  # unreadable index: each run holds
                dirty = landing_halted_view.dirty_withheld(root, union)
        state["memo"][key] = dirty
    return state["memo"][key]


def _halted_marker(record: Path) -> Optional[dict]:
    """`halted_run._read(record)`, parsed once per release scope (`landing_halted_view`); callers never mutate it."""
    from coordinator_core.ops.dispatch_emit import halted_run, landing_halted_view

    return landing_halted_view.shared("marker", str(record), lambda: halted_run._read(record))


def _withheld_strict(record: Path) -> dict:
    """`halted_run.halted_withheld_strict(record)`, computed once per release scope; an unreadable record
    raises each time (exceptions are not cached)."""
    from coordinator_core.ops.dispatch_emit import halted_run, landing_halted_view

    return landing_halted_view.shared("withheld_strict", str(record), lambda: halted_run.halted_withheld_strict(record))


def _record(root: Path, run_id: str) -> Path:
    """`ask_contract.record_dir`, memoised per release scope: its symlink-safe resolve costs ~0.2ms and
    a hold computation asks for the same run's record dozens of times."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    state = _SCOPE.get()
    if state is None:
        return record_dir(Path(root), run_id)
    key = ("record", str(root), run_id)
    if key not in state["memo"]:
        state["memo"][key] = record_dir(Path(root), run_id)
    return state["memo"][key]


def _held_run_records(root: Path) -> list:
    """`run_token.held_records(root)`, read once per release scope (each call lists two directories)."""
    from coordinator_core.ops.dispatch_emit import run_token

    state = _SCOPE.get()
    if state is None:
        return run_token.held_records(root)
    memo = state.setdefault("held_run_records", {})
    key = str(root)
    if key not in memo:
        memo[key] = run_token.held_records(root)
    return memo[key]


def stale_release(root: Path, run_id: str, now: Optional[float] = None) -> Optional[str]:
    """`RELEASE_STALE_NOT_LIVE` when `run_id` is a halted/resumed run with no held run-token record of its
    own (not live, not mid-commit), none for a run of the same sizing (a refire pending), and a
    run-id mint stamp older than `STALE_HOLD_BOUND_SECONDS`; else None. A `refire` next_action alone is not a
    pending refire. The mint stamp is the clock because any rewrite of `halted.json` (re-arm, checkout) resets
    its mtime; only an id that does not parse falls back to one `os.stat` of that mtime. Plus the scope-shared
    token listing, no spawn; never raises (the hold stands)."""
    try:
        from coordinator_core.ops.dispatch_emit import halted_run

        root = Path(root)
        record = _record(root, run_id)
        marker = _halted_marker(record)
        if not marker or marker.get("status") not in (halted_run.STATUS_HALTED, halted_run.STATUS_RESUMED):
            return None
        clock = run_id_mint_epoch(run_id)
        if clock is None:
            clock = os.stat(record / halted_run.HALTED_FILE).st_mtime
        age = (time.time() if now is None else now) - clock
        if age <= STALE_HOLD_BOUND_SECONDS:
            return None
        if not _no_token_or_refire(root, run_id, _halted_sizing(root, run_id, marker)):
            return None
        return RELEASE_STALE_NOT_LIVE
    except Exception:  # noqa: BLE001 -- unknown: the hold stands
        return None


def _no_token_or_refire(root: Path, run_id: str, sizing: str) -> bool:
    """True when no held run-token record is `run_id`'s own or a run of its `sizing` (not live, no refire pending)."""
    from coordinator_core.ops import warp_run_deliverable as wrd

    for held in _held_run_records(root):
        if held.get("run_id") == run_id:
            return False
        other = held.get("sizing_rel")
        if sizing and isinstance(other, str) and wrd._norm(other) == sizing:
            return False
    return True


def moved_past_base_paths(root: Path, run_id: str, marker: dict, held) -> frozenset:
    """The `held` paths a halt holds by its record alone (`kept_work.HALT_RECORD_ONLY`, no kept blob) whose HEAD blob is no
    longer the blob at the halt's `run_base_sha`: HEAD moved on, so the dirt left on the path is a later
    session's, and a not-live run with no refire pending protects nothing there. The halt record is untouched.
    One batched blob read; no base, an unfetchable blob, or a live token or pending refire keeps the hold."""
    from coordinator_core.ops import warp_run_deliverable as wrd
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.kept_work import HALT_RECORD_ONLY

    base = _base_sha(marker)
    if not held or not base or marker.get("status") not in (halted_run.STATUS_HALTED, halted_run.STATUS_RESUMED):
        return frozenset()
    record = _record(root, run_id)
    by_record_only = {wrd._norm(k) for k, r in _withheld_strict(record).items() if r == HALT_RECORD_ONLY}
    plan = _kept_plan(record)  # a path with a kept blob is resumable work the kept-at-head rules weigh
    kept = {wrd._norm(p) for p in plan[1]} if plan else set()
    wanted = sorted(p for p in held if p in by_record_only and p not in kept)
    if not wanted or not _no_token_or_refire(root, run_id, _halted_sizing(root, run_id, marker)):
        return frozenset()
    blobs = _blob_batch(root, [f"HEAD:{p}" for p in wanted] + [f"{base}:{p}" for p in wanted])
    if not blobs:
        return frozenset()
    return frozenset(p for p in wanted if blobs.get(f"HEAD:{p}") != blobs.get(f"{base}:{p}"))


def release_reason(
    root: Path, halted_run_id: str, committing_run_id: Optional[str], committing_plan: Optional[str] = None,
) -> Optional[str]:
    """Why `halted_run_id` no longer holds against `committing_run_id`'s commit, else None (it holds).

    A `landed` marker always releases; `halted`/`resumed` release per the rules above, and a shipped
    sizing frees either. Any other marker state (none) is None. Never raises: an unreadable record holds.
    Inside `release_scope()` the answer, None from the except arm included, is memoised per key.
    """
    state = _SCOPE.get()
    if state is None:
        return _release_reason(root, halted_run_id, committing_run_id, committing_plan)
    key = ("release", str(root), halted_run_id, committing_run_id, committing_plan)
    if key not in state["memo"]:
        state["memo"][key] = _release_reason(root, halted_run_id, committing_run_id, committing_plan)
    return state["memo"][key]


def _release_reason(
    root: Path, halted_run_id: str, committing_run_id: Optional[str], committing_plan: Optional[str],
) -> Optional[str]:
    """The release rules in order. The rules before and after the two committer-dependent ones (successor,
    plan landing) do not read `committing_run_id`/`committing_plan`, so each is weighed once per halted run
    per scope (`landing_halted_view.shared`) and every committer variant of the question reuses it."""
    try:
        from coordinator_core.ops import warp_run_deliverable as wrd
        from coordinator_core.ops.dispatch_emit import halted_run, landing_halted_view
        from coordinator_core.ops.dispatch_emit.ask_contract import HALT_PLAN_FIELD

        root = Path(root)
        # A run on the committer's `resumed_from` chain is its own dead predecessor, whatever its marker says.
        if committing_run_id and halted_run_id in _lineage(root, committing_run_id):
            return RELEASE_OWN_LINEAGE
        head = landing_halted_view.shared(
            "release_head", (str(root), halted_run_id), lambda: _release_head(root, halted_run_id),
        )
        if head[0] is not None:
            return head[0]
        marker, sizing, status = head[1], head[2], head[3]
        if status not in (halted_run.STATUS_HALTED, halted_run.STATUS_RESUMED):
            return None
        if status == halted_run.STATUS_RESUMED:
            if head[4]:
                return RELEASE_SUCCESSOR_LANDED
            return RELEASE_SUCCESSOR_PARKED if _successor_parked(root, halted_run_id, sizing, committing_run_id) else None
        if committing_run_id and sizing:
            other = wrd.record_sizing_rel(root, committing_run_id)
            if other and other == sizing:
                return RELEASE_SUCCESSOR
            deliverable = wrd.sizing_scalar(root, sizing, "deliverable_id")
            if other and deliverable and wrd.sizing_scalar(root, other, "deliverable_id") == deliverable:
                return RELEASE_SUCCESSOR
        plan = marker.get(HALT_PLAN_FIELD)
        if committing_plan and isinstance(plan, str) and wrd._norm(plan) == wrd._norm(committing_plan):
            return RELEASE_PLAN_LANDING
        if _successor_parked(root, halted_run_id, sizing, committing_run_id):
            return RELEASE_SUCCESSOR_PARKED
        return landing_halted_view.shared(
            "release_tail", (str(root), halted_run_id), lambda: _release_tail(root, halted_run_id, marker),
        )
    except Exception:
        return None


PARK_ROWS_FILE = ".coordinator-local/halt-park-rows.json"


def _park_rows(root: Path, wait_dir: Path, names: list) -> list:
    """`[(blockers, run id)]` of the unstarted wait records among `names`. A stored row speaks for its record only
    while the record's (mtime_ns, size, inode) matches, so only a new or rewritten record is opened. The stat is
    taken before the read and the file is replaced whole, so a reader sees an old row (ignored once the record
    moved) or a whole new one. An unreadable record gets no row. Never raises."""
    import json

    from coordinator_core.atomic_replace import atomic_write_bytes
    from coordinator_core.ops.dispatch_emit import halted_withheld_index, stage_wait

    target = os.path.join(root, PARK_ROWS_FILE)
    try:
        with open(target, "rb") as fh:
            stored = json.loads(fh.read().decode("utf-8"))
    except (OSError, ValueError):
        stored = {}
    if not isinstance(stored, dict):
        stored = {}
    kept: dict = {}
    out: list = []
    for name in names:
        sig = halted_withheld_index.sizing_sig(os.path.join(wait_dir, name))  # a plain stat signature
        row = stored.get(name)
        if not (sig is not None and isinstance(row, list) and len(row) == 4 and row[0] == sig):
            record = stage_wait.read(Path(root), name[: -len(".json")])
            if not record:
                continue
            row = [
                sig, list(record.get("blockers") or ()), bool(record.get("started")),
                record.get("run_id") or name[: -len(".json")],
            ]
        if row[0] is not None:
            kept[name] = row
        if not row[2]:
            out.append((row[1], row[3]))
    if kept != stored:
        try:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            atomic_write_bytes(target, json.dumps(kept, separators=(",", ":")).encode("utf-8"), preserve_mode=False)
        except (OSError, TypeError, ValueError):
            pass
    return out


def _parked_behind(root: Path, blocker: str) -> list:
    """Run ids whose unstarted stage-wait record names `blocker`. One listing of the wait directory per
    `release_scope`, records answered by `_park_rows`; empty when the directory is absent or unreadable."""
    state = _SCOPE.get()
    key = ("parked-waiters", str(root))
    if state is not None and key in state["memo"]:
        return state["memo"][key].get(blocker, [])
    from coordinator_core.ops.dispatch_emit import stage_wait

    by_blocker: dict = {}
    try:
        wait_dir = stage_wait._wait_dir(Path(root))
        names = sorted(n for n in os.listdir(wait_dir) if n.endswith(".json")) if wait_dir is not None else []
    except OSError:
        names = []
    for blockers, run_id in _park_rows(Path(root), wait_dir, names) if names else ():
        for b in blockers:
            by_blocker.setdefault(b, []).append(run_id)
    if state is not None:
        state["memo"][key] = by_blocker
    return by_blocker.get(blocker, [])


def _successor_parked(root: Path, halted_run_id: str, sizing: str, committing_run_id: Optional[str]) -> bool:
    """True when the halted run, or a run of its sizing, is parked (stage-wait) behind the committing run:
    the halt then holds nothing against that commit, and holding would make each wait on the other."""
    if not committing_run_id:
        return False
    from coordinator_core.ops import warp_run_deliverable as wrd

    for waiter in _parked_behind(root, committing_run_id):
        if waiter == halted_run_id:
            return True
        if sizing and waiter != committing_run_id and wrd.record_sizing_rel(Path(root), waiter) == sizing:
            return True
    return False


def _release_head(root: Path, halted_run_id: str) -> tuple:
    """`(reason or None, marker, sizing, status, successor_landed)`: the rules that precede the committer-dependent
    ones. A non-None reason is final."""
    from coordinator_core.ops import warp_run_deliverable as wrd
    from coordinator_core.ops.dispatch_emit import halted_run

    marker = _halted_marker(_record(root, halted_run_id))
    status = marker.get("status") if marker else None
    if status == halted_run.STATUS_LANDED:
        return (RELEASE_RECORDED_LANDED, marker, "", status, False)
    if _marker_superseded(marker):
        return (RELEASE_MARKER_SUPERSEDED, marker, "", status, False)
    if status not in (halted_run.STATUS_HALTED, halted_run.STATUS_RESUMED):
        return (None, marker, "", status, False)
    if stale_release(root, halted_run_id) is not None:
        return (RELEASE_STALE_NOT_LIVE, marker, "", status, False)
    released = marker.get(halted_run.HALT_RELEASED_FIELD)
    if status == halted_run.STATUS_HALTED and isinstance(released, dict):
        reason = released.get("reason")
        if reason in _RECORDED_RELEASES:
            return (reason, marker, "", status, False)
    sizing = _halted_sizing(root, halted_run_id, marker)
    sizing_status = wrd.sizing_scalar(root, sizing, "status") if sizing else ""
    if sizing_status == "superseded":
        return (RELEASE_SUPERSEDED, marker, sizing, status, False)
    if sizing_status == "shipped":
        return (RELEASE_SIZING_SHIPPED, marker, sizing, status, False)
    if status == halted_run.STATUS_HALTED and _successor_landed(root, halted_run_id, sizing, any_stamp=True):
        return (RELEASE_TWIN_LANDED, marker, sizing, status, False)
    landed = status == halted_run.STATUS_RESUMED and _successor_landed(root, halted_run_id, sizing)
    return (None, marker, sizing, status, landed)


def _lineage(root: Path, run_id: str) -> frozenset:
    """`run_id`'s `resumed_from` predecessors, transitively; cycle-safe and hop-capped (`landing_integrity._resumed_chain`)."""
    from coordinator_core.ops.dispatch_emit.landing_integrity import _resumed_chain

    return frozenset(_resumed_chain(root, run_id))


def _release_tail(root: Path, halted_run_id: str, marker: dict) -> Optional[str]:
    if _kept_at_head(root, _record(root, halted_run_id), marker):
        return RELEASE_KEPT_AT_HEAD
    if _withheld_clean(root, _record(root, halted_run_id)):
        return RELEASE_WITHHELD_CLEAN
    return None


def _withheld_clean(root: Path, record: Path) -> bool:
    """True when the halt withholds something and none of its withheld paths is dirty in the worktree.
    Dirtiness is `commit_companion.own_left_behind`'s index-identity test (zero spawn), the one
    `terminal_commit._dirty_held_by_halted_run` applies. Fail-closed: an unreadable record or index holds."""
    from coordinator_core.ops.dispatch_emit import halted_run

    try:
        withheld = list(_withheld_strict(record))
        if not withheld:
            return False
        state = _SCOPE.get()
        if state is not None and state["seen_root"] == str(root):
            dirty = _dirty_withheld(root, state)
            keys = _withheld_keys(record)
            if dirty is not None and keys <= state["memo"][("withheld-union", str(root))]:
                return not (keys & dirty) and not _staged_among(root, frozenset(keys))
        from coordinator_core.ops.dispatch_emit import landing_halted_view

        return not landing_halted_view.dirty_withheld(root, withheld) and not _staged_among(
            root, frozenset(_withheld_keys(record)),
        )
    except Exception:  # noqa: BLE001 -- unreadable: the hold stands
        return False


def held_paths(
    root: Path, halted_run_id: str, committing_run_id: Optional[str], committing_plan: Optional[str] = None,
) -> frozenset:
    """The normalized paths `halted_run_id` still holds against `committing_run_id`'s commit.

    Empty when `release_reason` frees the run; otherwise the paths its halt record withholds. A held
    path lands whole or not at all (DR-462): this names no hunk subset. Fail-closed: an error computing the
    release or the normalized set falls back to the raw halt-record withheld set, never to empty; only an
    unreadable halt record itself propagates. Spawns what `release_reason` spawns (its `_kept_at_head`
    batched `cat-file`, when no cheaper release applied). Inside `release_scope()` the answer is memoised
    per key; an unreadable halt record is not memoised.
    """
    state = _SCOPE.get()
    if state is None:
        with release_scope():
            return _held_paths_scoped(root, halted_run_id, committing_run_id, committing_plan)
    key = ("held", str(root), halted_run_id, committing_run_id, committing_plan)
    if key not in state["memo"]:
        state["memo"][key] = _held_paths_scoped(root, halted_run_id, committing_run_id, committing_plan)
    return state["memo"][key]


def _held_paths_scoped(
    root: Path, halted_run_id: str, committing_run_id: Optional[str], committing_plan: Optional[str],
) -> frozenset:
    try:
        from coordinator_core.ops import warp_run_deliverable as wrd

        if _irrelevant_by_row(Path(root), halted_run_id):
            return frozenset(wrd.halted_withheld_paths(Path(root), halted_run_id))
        record = _record(Path(root), halted_run_id)
        if irrelevant(Path(root), record, _halted_marker(record)):  # claims none of the scope's interest: skip the weighing
            return frozenset(wrd.halted_withheld_paths(Path(root), halted_run_id))
    except Exception:  # noqa: BLE001 -- weighed in full below
        pass
    try:
        if release_reason(root, halted_run_id, committing_run_id, committing_plan) is not None:
            return frozenset()
    except Exception:  # noqa: BLE001 -- release unknown: the run still holds
        pass
    try:
        from coordinator_core.ops.dispatch_emit import landing_halted_view

        return landing_halted_view.shared(
            "held_tail", (str(root), halted_run_id), lambda: _held_tail(Path(root), halted_run_id),
        )
    except Exception as exc:  # noqa: BLE001 -- normalizer unavailable: the raw record still holds
        from coordinator_core.ops.dispatch_emit import halted_run

        if isinstance(exc, halted_run.UnreadableHaltRecord):
            raise
        return frozenset(
            p.replace("\\", "/").removeprefix("./")
            for p in halted_run.halted_withheld_strict(_record(Path(root), halted_run_id))
        )


def _held_tail(root: Path, halted_run_id: str) -> frozenset:
    """What the run's record still withholds once the release rules found no reason: its withheld paths minus
    the per-path releases and those whose kept hunks are at HEAD. Independent of the committing run."""
    from coordinator_core.ops import warp_run_deliverable as wrd
    from coordinator_core.ops.dispatch_emit import halted_run

    record = _record(root, halted_run_id)
    held = frozenset(wrd.halted_withheld_paths(root, halted_run_id)) - set(released_path_reasons(root, halted_run_id))
    marker = _halted_marker(record)
    if held and marker:
        with contextlib.suppress(Exception):  # unknown: the hold stands
            held -= {wrd._norm(p) for p in kept_at_head_paths(root, record, marker)}
        with contextlib.suppress(Exception):  # unknown: the hold stands
            held -= moved_past_base_paths(root, halted_run_id, marker, held)
    if held:
        with contextlib.suppress(Exception):  # unknown: the hold stands
            held -= _prints_at_head(root, halted_run_id, held)
            dirty = _dirty_among(root, held)
            if dirty is not None:
                clean = held - dirty
                held = frozenset(dirty | _staged_among(root, clean) if clean else dirty)
                with contextlib.suppress(Exception):  # comparison failed: the dirty hold stands
                    held -= _foreign_dirty(root, record, dirty)
    return held


def _foreign_dirty(root: Path, record: Path, dirty: frozenset) -> frozenset:
    """The `dirty` withheld paths whose current bytes differ from the print the halt recorded for them
    (`withheld-prints.json`, raw blob id at the halt): another session's edit, not the halted run's.
    A path with no recorded print, or absent/unreadable now, is not foreign (dirty-means-held).
    In process, one file read per dirty path, no git spawn."""
    from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx
    from coordinator_core.ops.dispatch_emit.kept_work import fingerprint

    prints = {idx._norm(k): v for k, v in idx._read_prints(record).items() if isinstance(v, str) and v}
    if not prints:
        return frozenset()
    from coordinator_core.ops.dispatch_emit.hunk_provenance import recorded_own_delta

    own_delta = {idx._norm(k): v for k, v in recorded_own_delta(root, record.name).items()}
    foreign = set()
    for path in dirty:
        want = prints.get(idx._norm(path))
        if want is None or literal_known_absent(root, path):
            continue
        if own_delta.get(idx._norm(path)) == want:  # the print is the run's own-hunk blob: a differing tree is a co-tenant's hunks
            continue
        current = fingerprint(root, path)
        if current is not None and current != want:
            foreign.add(path)
    return frozenset(foreign)


def _staged_among(root: Path, paths: frozenset) -> frozenset:
    """The subset of `paths` whose index entry (mode or blob) differs from HEAD (staged, uncommitted): clean in the worktree
    yet still unlanded work. In process (index parse against HEAD's tree, no git spawn); an unreadable
    index holds them all."""
    from coordinator_core.git import git_state

    try:
        index = git_state.read_index(root)
        head = git_state.head_blobs(root, sorted(paths))
    except Exception:  # noqa: BLE001 -- unreadable: the hold stands
        return paths
    return frozenset(
        p for p in paths
        if ((index[p].mode, index[p].sha) if p in index else None) != (head[p] if p in head else None)
    )


def _dirty_among(root: Path, held: frozenset) -> Optional[frozenset]:
    """The subset of `held` still dirty in the worktree (real unlanded bytes); a clean path holds nothing.
    Inside a prefetched scope the scope's one shared index walk answers, else one walk over `held`: no
    git spawn per path. None when the walk failed."""
    from coordinator_core.ops.dispatch_emit import landing_halted_view
    from coordinator_core.session.claim_index import _normalize_key

    state = _SCOPE.get()
    if state is not None and state["seen_root"] == str(root):
        dirty = _dirty_withheld(root, state)
        union = state["memo"].get(("withheld-union", str(root)))
        if dirty is not None and union and {_normalize_key(p) for p in held} <= union:
            return frozenset(p for p in held if _normalize_key(p) in dirty)
    dirty = landing_halted_view.dirty_withheld(root, held)
    return frozenset(p for p in held if _normalize_key(p) in dirty)


def _prints_at_head(root: Path, halted_run_id: str, paths) -> frozenset:
    """The `paths` whose HEAD blob is the blob the holder's index entry printed at its halt: HEAD already
    carries the withheld content (hand-landed), so nothing is left to hold even when the path is dirty and
    the record has no kept blob. One batched read for the paths with a print."""
    from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx
    from coordinator_core.ops.dispatch_emit.kept_work import blob_sha

    entry = idx.run_entry(root, halted_run_id)
    if entry is None or not entry.prints:
        return frozenset()
    wanted = [p for p in sorted(paths) if p in entry.prints]
    blobs = _blob_batch(root, [f"HEAD:{p}" for p in wanted]) if wanted else None
    if not blobs:
        return frozenset()
    return frozenset(
        p for p in wanted if blobs[f"HEAD:{p}"] is not None and blob_sha(blobs[f"HEAD:{p}"]) == entry.prints[p]
    )


def still_held_by_index(
    root: Path, holders: Mapping, committing_run_id: Optional[str], committing_plan: Optional[str] = None,
) -> dict:
    """`{path: run id}` of `holders` (the halted withhold index's map) that still hold against the committing
    run: a run whose record dir is gone holds nothing, and a path `held_paths` frees (release rules, kept or
    printed content at HEAD) is dropped. Never raises: an unreadable answer keeps the hold."""
    out: dict = {}
    by_run: dict = {}
    for path, run in holders.items():
        by_run.setdefault(run, []).append(path)
    for run, paths in by_run.items():
        try:
            if not _record(Path(root), run).exists():
                continue
            held = held_paths(Path(root), run, committing_run_id, committing_plan)
        except Exception:  # noqa: BLE001 -- unknown: the hold stands
            held = frozenset(paths)
        out.update({p: run for p in paths if p in held})
    return out


def _own_paths(root: Path, run_id: str) -> Optional[tuple]:
    """`(declared, prefixes)` of the run's manifest, or None when the manifest is unreadable or declares nothing."""
    from coordinator_core.ops import warp_run_deliverable as wrd

    declared, prefixes, unreadable = wrd._manifest_declared(run_id, Path(root))
    if unreadable or (not declared and not prefixes):
        return None
    return tuple(declared), tuple(prefixes)


def _is_halted_holder(root: Path, owner: str, run_id: str) -> Optional[bool]:
    """True when `owner` is a halted/resumed run that still holds against `run_id`; False when its hold is
    released; None when its marker is missing, unreadable or in any other state (treated as live)."""
    from coordinator_core.ops.dispatch_emit import halted_run

    marker = halted_run._read(_record(Path(root), owner))
    if not marker or marker.get("status") not in (halted_run.STATUS_HALTED, halted_run.STATUS_RESUMED):
        return False if release_reason(root, owner, run_id, None) is not None else None
    return release_reason(root, owner, run_id, None) is None


def _review_green(root: Path, run_id: str) -> bool:
    """The run's outcome record carries an inline review with no incomplete chunk and its review sidecar resolves."""
    from coordinator_core.ops.dispatch_emit import ask_contract
    from coordinator_core.ops.dispatch_emit.halted_run_landed import _review_record

    outcome = ask_contract.read_run_outcome(Path(root), run_id)
    if not outcome or outcome.get("incomplete_chunks"):
        return False
    return _review_record(Path(root), run_id, None) is not None


def _covers(path: str, declared: tuple, prefixes: tuple) -> bool:
    return path in declared or any(path == pre or path.startswith(pre + "/") for pre in prefixes)


def halted_only_withholders(root: Path, run_id: str) -> Optional[list]:
    """Sorted ids of the other runs withholding `run_id`'s declared paths, when every one is a halted/resumed
    run still holding and `run_id` is reviewed-green; else None.

    None for: a review that is not green, an unreadable or empty manifest, a holder with no halted marker
    (live or unreadable), or no halted withholder at all. In process, no spawn. Never raises.
    """
    try:
        own = _own_paths(root, run_id)
        if own is None or not _review_green(root, run_id):
            return None
        from coordinator_core.ops.dispatch_emit.halted_withheld_index import withheld_by_path

        owners = {o for p, o in withheld_by_path(Path(root)).items() if o != run_id and _covers(p, *own)}
        holders = []
        for owner in sorted(owners):
            holds = _is_halted_holder(root, owner, run_id)
            if holds is None:
                return None
            if holds:
                holders.append(owner)
        return holders or None
    except Exception:  # noqa: BLE001 -- unknown claim: the refusal stands
        return None


def _withheld_owners(root: Path, wanted: set) -> dict:
    """`{path: run id}` for the `wanted` paths only, as `withheld_by_path` would map them (lexically last run
    wins), through the index's by-path markers: one directory listing per wanted path, no scan of the index."""
    from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx

    return idx.owners_for(Path(root), wanted)


def residue_paths(root: Path, run_id: str, paths=None) -> frozenset:
    """Paths other halted runs withhold that are not `run_id`'s own declared paths: residue a tree-wide
    invariant should not charge to `run_id`. `paths`, when given, narrows the answer to those paths and
    the weighing to the runs withholding one of them. Empty on any error (nothing is excused unread).
    Blobs are read in process, git only for what cannot be; a `land_deadline` check per run (its exception is a
    `BaseException` and propagates). A run released for every committer leaves the withheld index."""
    try:
        from coordinator_core.ops.dispatch_emit import land_deadline
        from coordinator_core.ops.dispatch_emit.halted_withheld_index import remove_run, withheld_by_path

        own = _own_paths(root, run_id) or ((), ())
        wanted = None if paths is None else {str(p).replace("\\", "/").removeprefix("./") for p in paths}
        by_owner: dict = {}
        owners = withheld_by_path(Path(root)) if wanted is None else _withheld_owners(Path(root), wanted)
        for path, owner in owners.items():
            if owner != run_id and not _covers(path, *own):
                by_owner.setdefault(owner, []).append(path)
        out = set()
        with release_scope():  # no prefetch: it forces the scope's blob reads onto a `git cat-file` spawn
            for owner, owned in by_owner.items():
                land_deadline.check("land_run._integrity.halted_residue")
                reason = release_reason(root, owner, run_id, None)
                if _is_halted_holder(root, owner, run_id):
                    out.update(owned)
                elif reason in _RUN_INDEPENDENT_RELEASES:
                    remove_run(Path(root), owner)
        return frozenset(out)
    except Exception:  # noqa: BLE001
        return frozenset()


def _squash(text: str) -> str:
    return "".join(text.split())


_SHA40 = re.compile(r"^[0-9a-f]{40}$")


def _blob_fetch_local(root: Path, specs: list) -> Optional[dict]:
    """`{spec: bytes | None}` read in process from the object store (`<sha>`, `HEAD:<path>`, `<commit>:<path>`);
    None when any spec or tree cannot be resolved here, so the caller asks `git cat-file` for the whole batch."""
    from coordinator_core.git import git_state
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import _read_object
    from coordinator_core.ops.dispatch_emit import landing_halted_view

    common = resolve_git_common_dir(root)

    def blob(sha: str) -> Optional[bytes]:
        found = _read_object(common, sha)
        return found[1] if found is not None and found[0] == "blob" else None

    data: dict = {}
    by_rev: dict = {}
    for spec in specs:
        rev, sep, path = spec.partition(":")
        if not sep:
            if not _SHA40.match(spec):
                return None
            data[spec] = blob(spec)
        else:
            by_rev.setdefault(rev, []).append((spec, path))
    for rev, items in by_rev.items():
        commit_sha = git_state.head_sha(root) if rev == "HEAD" else rev
        if not commit_sha or not _SHA40.match(commit_sha):
            return None
        found = landing_halted_view.tree_entries(root, commit_sha, [p for _s, p in items])
        if found is None:
            return None
        for spec, path in items:
            entry = found.get(path)
            data[spec] = None if entry is None or entry[0] == 0o160000 else blob(entry[1])
    return data


def _one_read_wall(root: Path, token: str, fn):
    """`fn()` under ONE object-read wall: the reads nested in it run inline on one worker, where each
    outermost read would otherwise start a thread of its own. The wall covers the whole body, so keep
    bodies to one record's reads; a stall raises `PackReadDeadline` to the caller (`_blob_fetch` suppresses it
    and falls back to a git spawn)."""
    import threading

    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import _under_read_wall

    return _under_read_wall("object-read", resolve_git_common_dir(root), f"{token}:{threading.get_ident()}", fn)


def _blob_fetch(root: Path, specs: list) -> Optional[dict]:
    """`{spec: bytes | None}`, or None when git fails. Reads in process first unless the active `release_scope()`
    is `git_reads_only` (set by `prefetch_kept_at_head`): the stage path never inflates packs in pure Python."""
    from coordinator_core.git.run import run_git

    specs = list(dict.fromkeys(specs))
    scope = _SCOPE.get()
    if not (scope is not None and scope.get("git_reads_only")):
        with contextlib.suppress(Exception):  # unresolvable here: git reads the batch
            local = _one_read_wall(root, "blobs", lambda: _blob_fetch_local(root, specs))
            if local is not None:
                return local
    proc = run_git(["cat-file", "--batch"], cwd=str(root), input="".join(s + "\n" for s in specs).encode())
    if proc.returncode != 0:
        return None
    out, data, pos = proc.stdout_bytes, {}, 0
    for spec in specs:
        end = out.find(b"\n", pos)
        if end < 0:
            return None
        header = out[pos:end].split()
        pos = end + 1
        if len(header) == 3 and header[1] == b"blob":
            size = int(header[2])
            data[spec] = out[pos:pos + size]
            pos += size + 1
        else:
            data[spec] = None
    return data


def _hunks_present(base: str, kept: str, head: str) -> bool:
    """Every block the kept text adds over `base` sits in `head` (whitespace-insensitive, so a reflow still
    matches), and every block it removes is gone from `head`."""
    state = _SCOPE.get()
    if state is None:
        return _hunks_present_uncached(base, kept, head)
    key = ("hunks", base, kept, head)
    if key not in state["memo"]:
        state["memo"][key] = _hunks_present_uncached(base, kept, head)
    return state["memo"][key]


def _anchored_opcodes(base_b: list, kept_b: list) -> Optional[list]:
    """Changed opcodes of `base_b` against `kept_b` in whole-file coordinates, or None when a changed span is
    past the diff bound. A changed middle past `run_hunk_claims.MAX_MATCHED_MIDDLE` (edits near both ends of
    a long file) is split at the lines unique to both sides that keep their order (patience anchors), so each
    hunk is matched alone: linear in the file, never one coarse span. Trap: `changed_opcodes` returns a coarse
    span without signalling past its bound, so `exceeds_match_bound` is checked per segment and holds."""
    from coordinator_core.ops.dispatch_emit.run_hunk_claims import anchored_opcodes, changed_opcodes, exceeds_match_bound

    if not exceeds_match_bound(base_b, kept_b):
        return changed_opcodes(base_b, kept_b)
    ops, coarse = anchored_opcodes(base_b, kept_b)
    return None if coarse else [op for op in ops if op[0] != "equal"]


def _hunks_present_uncached(base: str, kept: str, head: str) -> bool:
    """The bounded diff is `_anchored_opcodes` (`run_hunk_claims.changed_opcodes` per anchored segment)."""
    base_lines, kept_lines = base.splitlines(), kept.splitlines()
    squashed_head = _squash(head)
    base_b = [line.encode("utf-8", "replace") for line in base_lines]
    kept_b = [line.encode("utf-8", "replace") for line in kept_lines]
    opcodes = _anchored_opcodes(base_b, kept_b)
    if opcodes is None:
        return False
    for tag, i1, i2, j1, j2 in opcodes:
        if tag in ("insert", "replace"):
            added = _squash("\n".join(kept_lines[j1:j2]))
            if added and added not in squashed_head:
                return False
        if tag in ("delete", "replace"):
            removed = _squash("\n".join(base_lines[i1:i2]))
            if removed and removed in squashed_head and removed not in _squash("\n".join(kept_lines[j1:j2])):
                return False
    return True


def _base_sha(marker: dict) -> str:
    value = marker.get("run_base_sha")
    return value if isinstance(value, str) and value else ""


def _kept_specs(paths: list, kept: dict, base_sha: str) -> list:
    specs = [f"HEAD:{p}" for p in paths] + [kept[p] for p in paths]
    return specs + ([f"{base_sha}:{p}" for p in paths] if base_sha else [])


def _kept_plan(record: Path):
    """`(paths, kept)` for the halt at `record`, or None when nothing is withheld, the record is unreadable, or no
    withheld path has a kept blob. Read once per `release_scope` (`landing_halted_view`)."""
    from coordinator_core.ops.dispatch_emit import landing_halted_view

    return landing_halted_view.shared("kept_plan", str(record), lambda: _kept_plan_read(record))


def _kept_plan_read(record: Path):
    from coordinator_core.ops.dispatch_emit import halted_run, kept_work

    try:
        withheld = _withheld_strict(record)
    except halted_run.UnreadableHaltRecord:
        return None
    if not withheld:
        return None
    kept: dict = {}
    record_kept = kept_work.read(record)
    for chunk in record_kept["chunks"].values():
        paths = chunk.get("paths") if isinstance(chunk, dict) else None
        if isinstance(paths, dict):
            kept.update({p: b for p, b in paths.items() if isinstance(b, str) and b})
    # Trap: kept_fingerprints is keyed by normalised path and unions chunk and post_checkpoint blobs;
    # only a path with no chunk entry here and exactly one union blob has a single kept content to
    # compare against HEAD, otherwise it stays held.
    for p, blobs in kept_work.fingerprints_of(record_kept).items():  # the record read above, not a second read
        if p not in kept and len(blobs) == 1:
            kept[p] = next(iter(blobs))
    paths = sorted(p for p in withheld if p in kept)
    return (paths, kept) if paths else None


def _head_equals_kept(root: Path, specs: list, kept_of: dict) -> dict:
    """`{"HEAD:<path>": kept sha}` for each `HEAD:<path>` spec whose HEAD tree entry already equals the kept sha,
    answered only from a spine `landing_halted_view` has already loaded. Trap: a cold `tree_entries` reads the
    tree through the pure-Python pack reader, so an uncovered path is left to `git cat-file`; empty then."""
    from coordinator_core.git import git_state
    from coordinator_core.ops.dispatch_emit import landing_halted_view

    paths = [s[5:] for s in specs if s.startswith("HEAD:")]
    head = git_state.head_sha(root)
    spine = landing_halted_view._SPINES.get((str(root), head)) if head else None
    if not spine or not paths or not all(landing_halted_view._spine_covers(spine, p) for p in paths):
        return {}
    found = landing_halted_view.tree_entries(root, head, paths)
    if not found:
        return {}
    return {f"HEAD:{p}": kept_of[p] for p, entry in found.items() if kept_of.get(p) == entry[1]}


def _batch_with_aliases(root: Path, specs: list, aliases: dict) -> Optional[dict]:
    """`_blob_batch` over `specs` minus the alias keys, each alias answered with the blob of the sha it names."""
    aliases = {spec: sha for spec, sha in aliases.items() if spec in specs and sha in specs}
    fetched = _blob_batch(root, [s for s in specs if s not in aliases])
    if fetched is None:
        return None
    return {**fetched, **{spec: fetched.get(sha) for spec, sha in aliases.items()}}


def prefetch_kept_at_head(root: Path, run_ids) -> None:
    """Read every halted run's kept/HEAD/base blobs in one `git cat-file --batch` and stash them in the active
    `release_scope()`, so `kept_at_head_paths` spawns nothing for those runs. No scope: no-op. A failed batch
    holds every run's kept-at-head check for the rest of the scope, prefetched or not (`_scoped_blobs`). Never
    raises."""
    state = _SCOPE.get()
    if state is None:
        return
    state["git_reads_only"] = True
    try:
        from coordinator_core.ops.dispatch_emit import halted_run

        specs: list = []
        kept_of: dict = {}
        for run_id in run_ids:
            if _irrelevant_by_row(Path(root), run_id):
                continue
            record = _record(Path(root), run_id)
            marker = _halted_marker(record)
            if not marker or marker.get("status") != halted_run.STATUS_HALTED or irrelevant(Path(root), record, marker):
                continue
            plan = _kept_plan(record)
            if plan is not None:
                specs += _kept_specs(plan[0], plan[1], "")
                kept_of.update(plan[1])
        if not specs:
            return
        specs = list(dict.fromkeys(specs))
        aliases = _head_equals_kept(Path(root), specs, kept_of)
        if state["prefetched"]:  # additive: an outer prefetch's blobs survive a nested one
            if state["blobs"] is None:
                return
            specs = [s for s in specs if s not in state["specs"]]
            if not specs:
                return
            fetched = _batch_with_aliases(Path(root), specs, aliases)
            if fetched is None:
                state["blobs"], state["specs"] = None, set()
            else:
                state["blobs"] = {**state["blobs"], **fetched}
                state["specs"] |= set(specs)
            return
        blobs = _batch_with_aliases(Path(root), specs, aliases)
        state["prefetched"] = True
        state["blobs"] = blobs
        state["specs"] = set(specs) if blobs is not None else set()
    except Exception:  # noqa: BLE001 -- no prefetch: each run falls back to its own batch
        return


_PREFETCH_FAILED = object()


def _scoped_blobs(specs: list):
    """The prefetched blobs when every spec was prefetched; `_PREFETCH_FAILED` when the prefetch batch failed
    (the run stays held); None when the caller must batch for itself."""
    state = _SCOPE.get()
    if state is None or not state.get("prefetched"):
        return None
    if state["blobs"] is None:
        return _PREFETCH_FAILED
    if all(s in state["specs"] for s in specs):
        return state["blobs"]
    return None


def kept_at_head_paths(root: Path, record: Path, marker: dict) -> set:
    """The withheld paths of the halt at `record` whose kept content is already at HEAD: blob-equal, or the
    kept diff against `run_base_sha` already present. A path with no kept blob, a missing object, or an
    unreadable record is absent (still held). One git spawn for the whole run, none when nothing is withheld
    or the run's blobs were prefetched in the active `release_scope()`. Inside a scope the answer is memoised per
    record: `release_reason` and `warp_run_deliverable.halted_run_write_claims` both ask, and the hunk differ
    behind it costs process time."""
    state = _SCOPE.get()
    key = ("kept-paths", str(root), str(record))
    if state is None:
        return _kept_at_head_paths(root, record, marker)
    if key not in state["memo"]:
        state["memo"][key] = frozenset(_kept_at_head_paths(root, record, marker))
    return set(state["memo"][key])


def _kept_at_head_paths(root: Path, record: Path, marker: dict) -> set:
    plan = _kept_plan(record)
    if plan is None:
        return set()
    paths, kept = plan
    base_sha = _base_sha(marker)
    specs = _kept_specs(paths, kept, "")
    blobs = _scoped_blobs(specs)
    if blobs is _PREFETCH_FAILED:
        return set()
    if blobs is None:
        blobs = _blob_batch(root, specs)
    if blobs is None:
        return set()
    released: set = set()
    pending: dict = {}
    differing: list = []
    for p in paths:
        head, keep = blobs[f"HEAD:{p}"], blobs[kept[p]]
        if head is None or keep is None:
            continue
        if head == keep or _checkin_form(root, p, kept[p], keep) == head:
            released.add(p)
        elif base_sha:
            differing.append(p)
    if differing:
        # The run-base blobs are read only for paths whose kept bytes differ from HEAD, in one read.
        from coordinator_core.ops.dispatch_emit import landing_halted_view

        specs = [f"{base_sha}:{p}" for p in differing]
        base = landing_halted_view.shared("base_blob", (str(root), tuple(specs)), lambda: _scoped_base_blobs(root, specs) or _blob_fetch(root, specs))
        for p, spec in zip(differing, specs):
            if base is None:
                break
            head, keep = blobs[f"HEAD:{p}"], blobs[kept[p]]
            base_text = (base[spec] or b"").decode("utf-8", "replace")
            if _hunks_present(base_text, keep.decode("utf-8", "replace"), head.decode("utf-8", "replace")):
                released.add(p)
            else:
                pending[p] = (base_text, keep)
    if pending:
        released |= _landed_in_history(root, base_sha, pending)
    return released


#: Newest versions of one path probed for the kept hunks; bounds the blobs read for a long-lived path.
_HISTORY_VERSIONS = 8


#: Commits walked back from HEAD toward `base_sha`; a longer span is not probed and the hold stands.
_HISTORY_COMMITS = 120


def _history_blobs(root: Path, base_sha: str, paths: list) -> dict:
    """`{path: [blob sha, ...]}` newest first: each distinct version of the path in the commits from HEAD back to
    `base_sha`, read in process (no git spawn). Raises when a commit or tree is unreadable or the span exceeds
    `_HISTORY_COMMITS`. Only `base_sha` itself bounds the walk: a merge parent older than it is walked to the
    cap, and the hold stands."""
    from coordinator_core.git import git_state
    from coordinator_core.ops.dispatch_emit import landing_halted_view

    head = git_state.head_sha(root)
    if not head:
        raise ValueError("no head")
    found: dict = {p: [] for p in paths}
    key = str(root)
    for sha in _commit_spine(root, head, base_sha):
        have = {p: _ENTRIES[(key, sha, p)] for p in paths if (key, sha, p) in _ENTRIES}
        missing = [p for p in paths if p not in have]
        if missing:
            entries = landing_halted_view.tree_entries(root, sha, missing)
            if entries is None:
                raise ValueError("unreadable commit")
            if len(_ENTRIES) + len(missing) > _ENTRIES_MAX:
                _ENTRIES.clear()
            for p in missing:
                have[p] = _ENTRIES[(key, sha, p)] = entries.get(p)
        for p in paths:
            entry = have[p]
            if entry is not None and entry[1] not in found[p] and len(found[p]) < _HISTORY_VERSIONS:
                found[p].append(entry[1])
    return found


#: `root -> (HEAD sha, {(base_sha, cap): commit shas in walk order | the ValueError text})`: the spine is path-free,
#: so every halted record at one HEAD shares one walk. A HEAD change drops the root's walks.
_WALKS: dict = {}
_WALKS_MAX_ROOTS = 8
_WALKS_MAX_BASES = 256
_SPAN_TOO_LONG = "span too long"

#: `(root, commit sha, path) -> (mode, blob sha) | None`: a commit's tree never changes, so entries outlive HEAD;
#: the map is cleared whole when it would pass `_ENTRIES_MAX`.
_ENTRIES: dict = {}
_ENTRIES_MAX = 100_000


def _commit_spine(root: Path, head: str, base_sha: str) -> tuple:
    """The commit shas from `head` back toward `base_sha`, breadth first, walked once per `(root, head, base_sha)`.
    Raises `ValueError` "span too long" past `_HISTORY_COMMITS` for every caller of that key; that outcome is a
    fact of the immutable graph and is cached with the successes. "unreadable commit" may be transient and is never cached."""
    key = str(root)
    cached = _WALKS.get(key)
    if cached is None or cached[0] != head:
        cached = _WALKS[key] = (head, {})
        while len(_WALKS) > _WALKS_MAX_ROOTS:
            _WALKS.pop(next(iter(_WALKS), None), None)
    bases = cached[1]
    slot = (base_sha, _HISTORY_COMMITS)
    if slot not in bases:
        try:
            walked: object = _walk_spine(root, head, base_sha)
        except ValueError as exc:
            if str(exc) != _SPAN_TOO_LONG:
                raise
            walked = _SPAN_TOO_LONG
        if len(bases) >= _WALKS_MAX_BASES:
            bases.pop(next(iter(bases), None), None)
        bases[slot] = walked
    spine = bases[slot]
    if isinstance(spine, str):
        raise ValueError(spine)
    return spine


def _span_known_too_long(root: Path, base_sha: str) -> bool:
    """Whether an earlier run's walk already showed HEAD is more than `_HISTORY_COMMITS` past `base_sha`: that
    outcome is cached, so the hold stands without starting an object-read wall (a worker thread) per run."""
    from coordinator_core.git import git_state

    cached = _WALKS.get(str(root))
    return cached is not None and cached[0] == git_state.head_sha(root) and cached[1].get((base_sha, _HISTORY_COMMITS)) == _SPAN_TOO_LONG


def _walk_spine(root: Path, head: str, base_sha: str) -> tuple:
    """Commit shas breadth first from `head` toward `base_sha`; reads each commit's parent lines only (the
    tree and message the full parse builds are not needed to count a span)."""
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import read_object

    common = resolve_git_common_dir(root)
    queue, seen, order, at = [head], {head, base_sha}, [], 0
    while at < len(queue):
        sha = queue[at]
        at += 1
        if len(order) >= _HISTORY_COMMITS:
            raise ValueError(_SPAN_TOO_LONG)
        got = read_object(common, sha)
        if got is None or got[0] != "commit":
            raise ValueError("unreadable commit")
        order.append(sha)
        for line in got[1].partition(b"\n\n")[0].split(b"\n"):
            if line.startswith(b"parent "):
                parent = line[7:].decode("ascii", errors="replace").strip()
                if not _SHA40.match(parent):
                    raise ValueError("unreadable commit")
                if parent not in seen:
                    seen.add(parent)
                    queue.append(parent)
    return tuple(order)


def _landed_in_history(root: Path, base_sha: str, pending: dict) -> set:
    """The `pending` paths (`{path: (base text, kept bytes)}`, kept hunks absent from HEAD) whose kept hunks sat
    in a version a commit since `base_sha` gave the path: a hand landing a later commit then edited over is
    still a landing. The same blob-equal or hunks-present test as HEAD, on each version. A path never
    committed with the kept hunks is absent (still held). The history is read in process; at most one
    `cat-file` spawn for the whole run, none for a scope that holds the object store in process."""
    from coordinator_core.ops.dispatch_emit import kept_work

    try:
        if _span_known_too_long(root, base_sha):
            return set()
        versions = _one_read_wall(root, "history", lambda: _history_blobs(root, base_sha, sorted(pending)))
        specs = list(dict.fromkeys(s for shas in versions.values() for s in shas[:_HISTORY_VERSIONS]))
        blobs = _blob_batch(root, specs) if specs else {}
        if blobs is None:
            return set()
        released: set = set()
        for p, (base_text, keep) in pending.items():
            keep_text = keep.decode("utf-8", "replace")
            for sha in versions.get(p, [])[:_HISTORY_VERSIONS]:
                version = blobs.get(sha)
                if version is None:
                    continue
                if version == keep or kept_work.checkin_form(root, p, keep) == version or _hunks_present(
                    base_text, keep_text, version.decode("utf-8", "replace"),
                ):
                    released.add(p)
                    break
        return released
    except Exception:  # noqa: BLE001 -- unknown: the hold stands
        return set()


def _kept_at_head(root: Path, record: Path, marker: dict) -> bool:
    """True when the halt withholds something and every withheld path is `kept_at_head_paths`."""
    from coordinator_core.ops.dispatch_emit import halted_run

    state = _SCOPE.get()
    key = ("kept", str(root), str(record))
    if state is not None and key in state["memo"]:
        return state["memo"][key]
    try:
        withheld = set(_withheld_strict(record))
    except halted_run.UnreadableHaltRecord:
        return False
    result = bool(withheld) and kept_at_head_paths(root, record, marker) == withheld
    if state is not None:
        state["memo"][key] = result
    return result


def release_calls(root: Path, halted_run_id: str) -> tuple:
    """Register lines naming the acts that free `halted_run_id`'s hold; the sizing line only when a sizing resolves."""
    lines = []
    try:
        from coordinator_core.ops.dispatch_emit import halted_run
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        root = Path(root)
        sizing = _halted_sizing(root, halted_run_id, halted_run._read(record_dir(root, halted_run_id)) or {})
    except Exception:
        sizing = ""
    if sizing:
        lines.append(f"sizing.supersede {{sizing_path: {sizing}, note: <why the run is no longer owed>}}")
    lines.append(f"dispatch.record_halted_run_landed {{run_id: {halted_run_id}, sha: <landing sha>}}")
    return tuple(lines)


def _covered(declared: tuple, prefixes: tuple, landed: set) -> bool:
    """Every declared path is landed and every declared prefix has a landed path under it."""
    if not declared and not prefixes:
        return False
    if any(p not in landed for p in declared):
        return False
    return all(any(path == pre or path.startswith(pre + "/") for path in landed) for pre in prefixes)


def mark_plan_origins_landed(root: Path, plan_rel: str, sha: str, landed_paths, *, exclude_run: Optional[str]) -> list:
    """Rewrite as `landed` at `sha` each in-window halted run, other than `exclude_run`, whose marker names `plan_rel`
    and whose declared writes `landed_paths` fully cover; returns `[{run_id, recorded}]`.

    A partial landing leaves the marker `halted` (a landed marker is skipped by `halted_run_for`, so its owed rows
    could no longer resume). Never raises; the rewritten halted.json is left uncommitted.
    """
    done: list = []
    try:
        from coordinator_core.ops import warp_run_deliverable as wrd
        from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract
        from coordinator_core.ops.dispatch_emit import halted_run, run_close, run_token, stopped_runs
        from coordinator_core.ops.dispatch_emit.ask_contract import HALT_PLAN_FIELD, RECORD_DIR_ROOT

        base = Path(root)
        plan = wrd._norm(plan_rel)
        landed = {p for p in (wrd._norm(x) for x in landed_paths) if p}
        moment = time.time()
        with os.scandir(base / RECORD_DIR_ROOT) as entries:
            names = sorted(e.name for e in entries if e.is_dir())
        for run_id in names:
            stamp = stopped_runs._stamp_epoch(run_id)
            if run_id == exclude_run or stamp is None or moment - stamp > run_token.TTL_SECONDS:
                continue
            record = base / RECORD_DIR_ROOT / run_id
            marker = halted_run._read(record)
            if marker is None or marker.get("status") != halted_run.STATUS_HALTED:
                continue
            named = marker.get(HALT_PLAN_FIELD)
            if not isinstance(named, str) or wrd._norm(named) != plan:
                continue
            declared, prefixes, unreadable = wrd._manifest_declared(run_id, base)
            if unreadable or not _covered(declared, prefixes, landed):
                continue
            if not halted_run.mark_landed(record, sha):
                continue
            if (base / contract.status_rel(run_id)).is_file():
                run_close.sibling_release(base, run_id, sha)
            done.append({"run_id": run_id, "recorded": f"{RECORD_DIR_ROOT}/{run_id}/{halted_run.HALTED_FILE}"})
    except Exception:
        return done
    return done


def _holder_hunks(root: Path, run_id: str, path: str, head_lines: list, common: Path) -> Optional[list]:
    """The HEAD-coordinate hunks of `path` the halted `run_id` still keeps (its kept blob against HEAD), or
    None when they cannot be named: not a halted marker, no single kept blob for the path, an unreadable
    object, or a diff past the match bound. In process, no spawn."""
    from coordinator_core.git import git_objects
    from coordinator_core.ops.dispatch_emit import halted_run, kept_work
    from coordinator_core.ops.dispatch_emit.own_hunk_stage import _hunks_of
    from coordinator_core.ops.dispatch_emit.run_hunk_claims import exceeds_match_bound

    record = _record(root, run_id)
    marker = _halted_marker(record)
    if not marker or marker.get("status") != halted_run.STATUS_HALTED:
        return None
    plan = _kept_plan(record)
    sha = plan[1].get(path) if plan is not None and path in plan[0] else None
    if sha is None:
        return None
    obj = git_objects.read_object(common, sha)
    if obj is None or obj[0] != "blob":
        return None
    form = kept_work.checkin_form(root, path, obj[1])
    if form is None:
        return None
    kept_lines = form.splitlines(keepends=True)
    if exceeds_match_bound(head_lines, kept_lines):
        return None
    return _hunks_of(path, head_lines, kept_lines)


def hunks_clear_of_holders(root: Path, holders: dict) -> dict:
    """`{path: (clear hunks, some_overlap)}` for each `holders` path (`{path: [halted run ids]}`) whose
    worktree hunks against HEAD include some that overlap none of the holders' kept hunks.

    `clear hunks` are the landing's hunks (HEAD coordinates, `own_hunk_stage` shape) that may be staged
    while the holders' hunks stay in the tree; `some_overlap` is True when other hunks of the path
    overlap a holder's and stay withheld. A path is absent (held whole) when any holder's kept hunks
    cannot be named, the path is not in HEAD, or every hunk overlaps. Zero git spawn; never raises."""
    out: dict = {}
    try:
        from coordinator_core.git.git_dir import resolve_git_common_dir
        from coordinator_core.ops.dispatch_emit import own_hunk_stage

        root = Path(root)
        diffs = own_hunk_stage.read_diff(root, list(holders))
        common = resolve_git_common_dir(root)
        for path, rids in holders.items():
            diff = diffs.get(path)
            if diff is None:
                continue
            head_lines = diff.head_bytes.splitlines(keepends=True)
            spans: list = []
            for rid in rids:
                kept = _holder_hunks(root, rid, path, head_lines, common)
                if kept is None:
                    spans = None
                    break
                spans += kept
            if spans is None:
                continue
            clear = [h for h in diff.hunks if not any(h.overlaps(s) for s in spans)]
            if clear:
                out[path] = (clear, len(clear) < len(diff.hunks))
    except Exception:  # noqa: BLE001 -- unknown holds the path whole
        return {}
    return out
