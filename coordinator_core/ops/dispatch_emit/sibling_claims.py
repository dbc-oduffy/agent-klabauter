"""Which admitted landing paths does another unlanded run of this tree claim?

`sibling_run_claims` composes `warp_run_deliverable.live_run_write_claims` and
`halted_run_write_claims` (a live token's declared writes, or a halted unresumed in-window run's
withheld paths) over the admitted set, then adds the sources those readers do not read for a halted
run: its `run.json` `sizing_rel`, its `run-outcome.json` `inline_review.prep.slice_files`, and
its manifest's `review_declared_paths`. `filter_own` drops the claimed paths the committing run
does not itself declare.

Invariants: in-process file reads only, bar one `git cat-file --batch` for all in-window halted runs' kept
blobs (`halted_hold_release.prefetch_kept_at_head` in a `release_scope()`, so `release_reason` runs once per
halted run); an unreadable declaration contributes
nothing and nothing raises; a token past its TTL with no halt marker is not a claim; a released halted run
(`halted_hold_release.release_reason`) claims nothing; a fresh-token run minted at or after
`minted_before` is junior and claims nothing. Stdlib
only at module top (terminal_commit cold-import pin); the readers are imported lazily.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Callable, Iterable, Mapping, Optional, Sequence

SIBLING_WITHHELD_REASON = "sibling-claimed"


def reland_remedy(sizing_rel: str) -> str:
    """One register line naming `warp_fire.fire_command`'s refire Workflow call for the run bound
    to `sizing_rel`: the engine resumes the halted run from its run-outcome.json and lands only
    its own claimed paths. `sizing_rel` is forward-slash normalised; no new op. `dispatch.ask_gate`
    only returns the gate acceptance and fires nothing, so it is never the remedy."""
    from coordinator_core import warp_fire

    path = _norm(sizing_rel) or "<sizing>"
    return (
        f"re-land: {warp_fire.fire_command(path)} "
        "-- re-fires the halted run from its run-outcome.json."
    )


def _norm(path: object) -> str:
    text = str(path or "").replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def _read_json(path: Path) -> dict:
    from coordinator_core.git import call_io_scope

    try:
        raw = call_io_scope.read_bytes(path)
        data = json.loads(raw) if raw is not None else None
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _stat_json(path: Path) -> dict:
    """`_read_json`, reused across calls while the file's (mtime_ns, size) is unchanged: a warm repeat costs
    one stat per record file, not an open. An absent file is `{}` after that one stat. The result is shared:
    callers only read it."""
    from coordinator_core.ops.dispatch_emit import run_dir_stat_cache

    key = os.fspath(path)
    try:
        st = os.stat(key)
    except OSError:
        return {}
    return run_dir_stat_cache.cached("sibling-record-json", key, lambda _p: _read_json(Path(key)), st)


LIVE_INDEX_DEADLINE_MS = 150.0
LIVE_INDEX_UNAVAILABLE = "live-run-index-unavailable"


class LiveIndexUnavailable(RuntimeError):
    """The live-run index could not be read (`STALLED`, or `MISSING` with an incomplete token scan): the sibling
    set is unknown, so a caller holds rather than treats it as empty."""


def live_unlanded_candidates(root: Path) -> list:
    """Sorted run ids that may still claim a path: the live-run index's keys plus the halted-withheld index's
    runs, plus the runs named by an unreadable `halted_withheld_index` file, minus those whose stamp is past
    the token TTL (an unstamped id is kept). Index reads, shared per release scope. Once the withheld index
    is built, the landing's shared record-dir view also names a halted run in neither index (read only when
    the scope already holds it, never listed here). Raises
    `LiveIndexUnavailable` when the live index is `STALLED`, or `MISSING` and the token records cannot all be read."""
    found = _candidates(root)
    if found is None:
        raise LiveIndexUnavailable(LIVE_INDEX_UNAVAILABLE)
    return found


def _candidates(root: Path) -> Optional[list]:
    from coordinator_core.ops.dispatch_emit import landing_halted_view

    return landing_halted_view.shared("live_unlanded", str(root), lambda: _candidates_read(Path(root)))


def _candidates_read(root: Path) -> Optional[list]:
    """`live_unlanded_candidates`' value, None when the sibling set is unknown. Never raises."""
    from coordinator_core.ops.dispatch_emit import halted_withheld_index, landing_halted_view, live_run_index, run_token
    from coordinator_core.ops.dispatch_emit.halt_resume_record import MISSING, STALLED

    try:
        live = live_run_index.read(root, LIVE_INDEX_DEADLINE_MS)
        if live is STALLED:
            return None
        if live is MISSING:  # only a later mint writes it again, so the token records it is built from answer
            live = {r["run_id"] for r in run_token.held_records(root, strict=True)}
        now = time.time()
        built = (halted_withheld_index._dir(root) / halted_withheld_index.SENTINEL).exists()
        unreadable: set = set()
        indexed = halted_withheld_index.entries(root, unreadable)
        ids = set(live) | set(indexed) | unreadable
        if built:
            ids |= _unindexed_halted_ids(root, now, ids)
        out = []
        for run_id in sorted(ids):
            stamp = landing_halted_view.stamp(run_id)
            if stamp is None or now - stamp <= run_token.TTL_SECONDS:
                out.append(run_id)
        return out
    except Exception:  # noqa: BLE001 -- unreadable index: the sibling set is unknown
        return None


def _unindexed_halted_ids(root: Path, now: float, known: set) -> set:
    """In-window run ids outside `known` holding a `halted.json`, named by the landing's shared record-dir
    view (`halted_hold_release.record_stamps`). Only a view the scope already holds is read, never a new
    `state/warp` listing. Trap: a halted run in neither index is then named only when the landing's own pass
    has already paid for the view."""
    from coordinator_core.ops.dispatch_emit import halted_hold_release, halted_run, run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    state = halted_hold_release._SCOPE.get()
    stamps = (state or {}).get("stamps", {}).get(str(root)) or []
    base = os.path.join(root, RECORD_DIR_ROOT)
    return {
        name for name, stamp in stamps
        if name not in known and stamp is not None and now - stamp <= run_token.TTL_SECONDS
        and os.path.exists(os.path.join(base, name, halted_run.HALTED_FILE))
    }


def _stamped_candidates(root: Path) -> list:
    """`[(run id, minted epoch or None)]` over `live_unlanded_candidates`. Raises `LiveIndexUnavailable` when the
    set is unknown."""
    from coordinator_core.ops.dispatch_emit import landing_halted_view

    found = _candidates(root)
    if found is None:
        raise LiveIndexUnavailable(LIVE_INDEX_UNAVAILABLE)
    return [(run_id, landing_halted_view.stamp(run_id)) for run_id in found]


def _warp_run_names(root: Path) -> list:
    """Sorted names in `state/warp`, one name-only listing per release scope; empty when unreadable."""
    from coordinator_core.ops.dispatch_emit import landing_halted_view
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    def listing() -> list:
        try:
            return sorted(os.listdir(Path(root) / RECORD_DIR_ROOT))
        except OSError:
            return []

    return landing_halted_view.shared("warp_run_names", str(root), listing)


def _in_window_run_ids(root: Path, own_run_id: Optional[str]) -> list:
    """Run ids other than `own_run_id` among `live_unlanded_candidates` whose stamp is inside the token TTL (an
    unstamped id is excluded, as `_unlanded_run_ids` never lists a halted run without one) and whose `state/warp`
    dir holds a `halted.json`: the set `halted_hold_release.prefetch_kept_at_head` batches blobs for. A token-only
    run has no marker and nothing to prefetch (one existence check, no record-dir resolve or marker parse); a
    halted run kept only under `scratch/warp` falls back to its own blob batch. Raises `LiveIndexUnavailable` when the set is unknown."""
    from coordinator_core.ops.dispatch_emit import halted_run, run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    now = time.time()
    base = os.path.join(root, RECORD_DIR_ROOT)
    out = []
    for run_id, stamp in _stamped_candidates(root):
        if run_id != own_run_id and stamp is not None and now - stamp <= run_token.TTL_SECONDS and os.path.exists(
            os.path.join(base, run_id, halted_run.HALTED_FILE)
        ):
            out.append(run_id)
    return out


def _withholds_any(marker: dict, covering: Sequence[str]) -> bool:
    """Whether the halt marker's withheld paths cover (equal, or are a directory over) any of `covering`.
    Trap: a marker whose withheld set cannot be read counts as covering, so a hold is never dropped unread."""
    from coordinator_core.ops.dispatch_emit import halted_run, run_ownership

    try:
        withheld = halted_run._withheld_of(marker)
    except Exception:  # noqa: BLE001 -- unknown set: it holds
        return True
    return run_ownership.covers_any(withheld, covering)


def index_clear_runs(root: Path, covering: Optional[Sequence[str]]) -> frozenset:
    """Run ids whose `halted_withheld_index` entry names withheld paths, none of them covering `covering`:
    those runs withhold nothing of the landing, so their marker is never opened. Read once per scope, one
    small file per in-window run. A run with no entry, a declared-only entry, or an unreadable entry is
    absent (its marker is read), and an unreadable index yields the empty set. Never raises."""
    if not covering:
        return frozenset()
    from coordinator_core.ops.dispatch_emit import landing_halted_view

    wanted = tuple(sorted({_norm(c) for c in covering if c}))
    return landing_halted_view.shared("index_clear", (str(root), wanted), lambda: _index_clear_read(Path(root), wanted))


def _index_clear_read(root: Path, wanted: tuple) -> frozenset:
    from coordinator_core.ops.dispatch_emit import landing_halted_view, run_ownership, run_token
    from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx

    try:
        now = time.time()
        clear = set()
        for run_id, entry in idx.entries(root).items():
            stamp = landing_halted_view.stamp(run_id)
            if stamp is None or now - stamp > run_token.TTL_SECONDS:
                continue
            if entry.paths and not run_ownership.covers_any(entry.paths, wanted):
                clear.add(run_id)
        return frozenset(clear)
    except Exception:  # noqa: BLE001 -- index unreadable: every marker is read
        return frozenset()


def _indexed_halt_marker(record: Path) -> Optional[dict]:
    """A stand-in halt marker (status and withheld paths only) for a run with a fresh index entry, else None:
    the caller reads `halted.json`. Trap: carries no other marker field."""
    from coordinator_core.ops.dispatch_emit import halted_run, halted_withheld_index

    root = halted_run._root_of(record)
    row = halted_withheld_index.claim_get(root, record.name) if root is not None else None
    entry = halted_run.fresh_index_entry(record)
    if row is not None and row["h"]:
        paths = set(row["w"]) | set(entry.paths if entry is not None else ())  # the index entry may name more than the marker
        return {halted_run.HALT_RUN_ARTIFACTS_FIELD: {"withheld": {p: "" for p in paths}}, "status": halted_run.STATUS_HALTED}
    if entry is None:
        return None
    return {
        "status": halted_run.STATUS_HALTED,
        halted_run.HALT_RUN_ARTIFACTS_FIELD: {"withheld": {p: "" for p in entry.paths}},
    }


RELEASED_OWN_PREFIRE = "own-prefire-ask"
RELEASED_LANDED_ASK = "landed-ask-successor"
_RUN_STAMP = re.compile(r"\d{8}T\d{6}-[0-9a-f]{6}")


def _own_prefire_key(root: Path, own_run_id: Optional[str]) -> tuple:
    """`(sizing_rel, session id)` of the landing run: the pair its pre-fire ask token must carry to be one
    owner with it. `("", "")` when either is unknown, so nothing aliases."""
    from coordinator_core.ops import warp_run_deliverable
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit import landing_halted_view
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

    if not own_run_id or not safe_id(own_run_id):
        return "", ""

    def compute() -> tuple:
        sizing = warp_run_deliverable._lineage_sizing(root, own_run_id)
        sid = (read_run_stage(root, own_run_id) or {}).get("session_id")
        return (sizing, sid) if sizing and isinstance(sid, str) and sid else ("", "")

    return landing_halted_view.shared("own_prefire_key", (str(root), own_run_id), compute)


def _driver_sessions(root: Path, run_id: str) -> tuple:
    """The sessions that drove `run_id`, off its stage record; `()` when none is recorded. One read; never raises."""
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

    try:
        drivers = (read_run_stage(root, run_id) or {}).get("driver_session_ids")
    except Exception:  # noqa: BLE001 -- an unreadable stage record names no driver, so the hold stands
        return ()
    return tuple(d for d in drivers if isinstance(d, str) and d) if isinstance(drivers, list) else ()


def _ask_successor_landed(root: Path, ask_id: str, sizing: str) -> bool:
    """Whether a run of `sizing` minted at or after the ask `ask_id` has landed (its spent token receipt
    carries `landed`). A landed run is in neither run index, so this reads the shared name-only `state/warp`
    listing, filtered by the sizing prefix before any receipt read (one per matching run); no stamp parse, no spawn."""
    from coordinator_core.ops.dispatch_emit import run_token

    prefix = f"warp-{Path(sizing).stem}-"
    since = ask_id[4:19]
    home = run_token._record_home(root)
    for name in _warp_run_names(root):
        tail = name[len(prefix):]
        if not name.startswith(prefix) or not _RUN_STAMP.fullmatch(tail) or tail[:15] < since:
            continue
        receipt = run_token.read_cached(run_token._record_path(root, name, spent=True, home=home))
        if isinstance(receipt, dict) and isinstance(receipt.get("landed"), dict):
            return True
    return False


def released_ask_holder(
    root: Path, run_id: str, own_run_id: Optional[str], home: Optional[Path] = None,
) -> Optional[str]:
    """Why the pre-fire ask run `run_id` holds nothing against the landing run `own_run_id`, else None.

    `RELEASED_OWN_PREFIRE`: the ask token binds the landing run's sizing, and its session is the landing run's
    or the landing run's session drove the ask (its stage record), so the ask id and the run id are one owner. `RELEASED_LANDED_ASK`: a run of the ask's sizing minted since has landed.
    Only `ask-` ids with a token record are weighed; a foreign ask of another session or sizing never
    releases. Token and receipt reads only. A scan over many runs passes `home` (`run_token._record_home`)
    to resolve it once."""
    from coordinator_core.ops.dispatch_emit import run_token

    if run_id == own_run_id or not run_token.is_ask_run_id(run_id):
        return None
    home = home if home is not None else run_token._record_home(root)
    record = next((
        r for claimed in (False, True)
        if (r := run_token.read_cached(run_token._record_path(root, run_id, claimed=claimed, home=home))) is not None
    ), None)
    sizing = _norm(record.get("sizing_rel")) if record else ""
    if not sizing:
        return None
    own_sizing, own_sid = _own_prefire_key(root, own_run_id)
    if own_sid and own_sizing == sizing and (
        record.get("session_id") == own_sid or own_sid in _driver_sessions(root, run_id)
    ):
        return RELEASED_OWN_PREFIRE
    return RELEASED_LANDED_ASK if _ask_successor_landed(root, run_id, sizing) else None


def submitting_session(root: Path, own_run_id: Optional[str]) -> str:
    """The session recorded on `own_run_id`'s stage record, else ``""``: runs minted under it are the
    run's siblings, never peers. One read; never raises."""
    if not own_run_id:
        return ""
    try:
        from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

        sid = (read_run_stage(root, own_run_id) or {}).get("session_id")
    except Exception:  # noqa: BLE001 -- an unreadable stage record names no submitter
        return ""
    return sid if isinstance(sid, str) else ""


def _live_row_names_none(row: dict, interest: frozenset, by_dir: bool) -> bool:
    """Whether a not-halted claim row's paths, prefixes and extras all miss `interest` (paths, or with `by_dir`
    directories, where a prefix covering or lying under one counts as naming it)."""
    named = [_norm(p) for p in (*row["p"], *row["e"])]
    prefixes = [_norm(p) for p in row["x"]]
    if by_dir:
        return not any(p.rpartition("/")[0] in interest for p in (*named, *prefixes)) and not any(
            d == pre or d.startswith(pre + "/") for d in interest for pre in prefixes
        )
    return not any(c in named or any(c == pre or c.startswith(pre + "/") for pre in prefixes) for c in interest)


def _names_no_landing(root: Path, run_id: str, interest: frozenset, by_dir: bool, live: bool = False) -> bool:
    """True when `run_id`'s valid claim row names no path of `interest` (landing paths, or with `by_dir` landing
    directories): it is skipped without opening a record. A missing, stale or unreadable-flagged row, or one with
    no declared path or prefix (its claim may come from plan-spine `writes`), is False. A run not halted is also
    False unless `warp_run_deliverable.may_skip_unweighed`. `live` (the run holds a token) derives a row for a run
    with no marker. Needs an open `call_io_scope` for a row not yet stored to be derived."""
    from coordinator_core.ops import warp_run_deliverable
    from coordinator_core.ops.dispatch_emit import halted_hold_release, halted_run, halted_withheld_index
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    row = halted_withheld_index.claim_footprint(root, run_id, live=live)
    if row is None or row["u"] or not (row["p"] or row["x"]):
        return False
    if not row["h"]:
        return warp_run_deliverable.may_skip_unweighed(run_id) and _live_row_names_none(row, interest, by_dir)
    record = root / RECORD_DIR_ROOT / run_id
    standin = _indexed_halt_marker(record)
    if standin is None:
        return False
    if not by_dir:
        return halted_hold_release._irrelevant(root, record, standin, interest)
    named = (*halted_run._withheld_of(standin), *row["p"], *row["x"], *row["e"])
    return not any(_norm(p).rpartition("/")[0] in interest for p in named)


def _unlanded_run_ids(
    root: Path, own_run_id: Optional[str], own_plan: Optional[str] = None, minted_before: Optional[tuple] = None,
    covering: Optional[Sequence[str]] = None, landing: Optional[Iterable[str]] = None, *, by_dir: bool = False,
    keep: Optional[Callable[[str], bool]] = None,
) -> list:
    """Run ids other than `own_run_id` that are halted and unresumed, or hold a fresh token
    (unclaimed or claimed) and are a live peer's (`warp_run_deliverable._live_peer_run`), sorted.
    Candidates are `live_unlanded_candidates` (raises `LiveIndexUnavailable` when the set is unknown: the
    caller holds); the token is a point read per run, never a token-store listing. A stamped run id older than
    the token TTL is never opened. A halted run
    `halted_hold_release.release_reason` frees (against `own_run_id`/`own_plan`), and a resumed run
    whose successor landed or whose sizing is superseded, is not listed. A listed halted run may
    still claim nothing: `_held_extras` narrows it to what it withheld or left dirty. With `covering`, a
    readable halted run that withholds none of those paths is skipped before `release_reason` weighs it, and a run
    whose index entry shows that (`index_clear_runs`) is skipped without opening its marker.

    Without `landing` the list is complete. With `landing` (the landing's paths; with `by_dir`, its
    directories) a run `_names_no_landing` is left out: its valid claim row was checked for withheld
    paths, manifest and commit-request paths and prefixes, and the extra records (`_extra_declared`); plan-spine
    `writes` are not in a row, so a run declaring nothing else is kept. With or without it, a run whose valid row
    says not halted and holds no fresh token is left out unread, as it is never listed. A run `keep` answers True
    for is never left out for naming no landing path (a source a claim row does not carry)."""
    from coordinator_core.ops.dispatch_emit import halted_hold_release, halted_withheld_index

    interest = None if landing is None else frozenset(_norm(p) for p in landing)
    from coordinator_core.git import call_io_scope

    with halted_hold_release.release_scope():
        # an inherited release scope on another thread has no thread-local io scope, and rows derive only inside one
        with contextlib.nullcontext() if call_io_scope.scope_open() else call_io_scope.call_io_scope():
            found = _weigh_unlanded(root, own_run_id, own_plan, minted_before, covering, interest, by_dir, keep)
    halted_withheld_index.claims_flush(root)
    return found


def _weigh_unlanded(
    root: Path, own_run_id: Optional[str], own_plan: Optional[str], minted_before: Optional[tuple],
    covering: Optional[Sequence[str]], interest: Optional[frozenset], by_dir: bool,
    keep: Optional[Callable[[str], bool]] = None,
) -> list:
    """`_unlanded_run_ids`' body."""
    from coordinator_core.ops import warp_run_deliverable
    from coordinator_core.ops.dispatch_emit import halted_hold_release, halted_run, halted_withheld_index, run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    def token_fresh(run_id: str) -> bool:
        return any(
            (r := run_token.read_cached(run_token._record_path(root, run_id, claimed=c, home=home))) is not None
            and run_token._fresh(r) for c in (False, True)
        )

    now = time.time()
    found = []
    clear = index_clear_runs(root, covering)
    home = run_token._record_home(root)
    submitter = submitting_session(root, own_run_id)
    holding = frozenset() if interest is None else frozenset(run_token.held_run_ids(root))
    for run_id, stamp in _stamped_candidates(root):
        if run_id == own_run_id or run_id in clear:
            continue
        if stamp is not None and now - stamp > run_token.TTL_SECONDS:
            continue
        if (
            interest is not None and _names_no_landing(root, run_id, interest, by_dir, run_id in holding)
            and not (keep is not None and keep(run_id))
        ):
            continue
        row = halted_withheld_index.claim_footprint(root, run_id)
        if row is not None and not row["h"] and not token_fresh(run_id):
            continue
        if released_ask_holder(root, run_id, own_run_id, home):
            continue
        try:
            if warp_run_deliverable._no_marker(root, run_id):
                marker = None
            else:
                marker = _indexed_halt_marker(root / RECORD_DIR_ROOT / run_id)
                if marker is None:
                    marker = halted_run.read_strict_run(root / RECORD_DIR_ROOT / run_id)
        except halted_run.UnreadableHaltRecord:
            found.append(run_id)
            continue
        halted = marker is not None and marker.get("status") == halted_run.STATUS_HALTED
        if halted and covering is not None and not _withholds_any(marker, covering):
            continue  # before supersession, which opens the run's records
        if marker is not None and halted_hold_release.supersession_reason(root, run_id) is not None:
            continue
        if halted:
            if halted_hold_release.irrelevant(root, root / RECORD_DIR_ROOT / run_id, marker):
                continue
            if stamp is not None and not halted_hold_release.release_reason(root, run_id, own_run_id, own_plan):
                found.append(run_id)
            continue
        for claimed in (False, True):
            record = run_token.read_cached(run_token._record_path(root, run_id, claimed=claimed, home=home))
            if record is not None and run_token._fresh(record):
                if minted_before is not None and (record.get("minted_at"), run_id) >= tuple(minted_before):
                    break
                if (marker is None or not warp_run_deliverable.resumed_run_released(root, run_id, own_run_id)) and (
                    warp_run_deliverable._live_peer_run(root, record, submitter, str(root))
                ):
                    found.append(run_id)
                break
    return [run_id for run_id in found if not never_launched_unowned(root, run_id)]


def never_launched_unowned(root: Path, run_id: str) -> bool:
    """True when `run_id` was minted and never launched (`warp_live.run_has_no_runner`) and its stage-record owner session
    is not live: such a run claims no co-declared path. An unreadable record or liveness answer is False (the run holds)."""
    try:
        from coordinator_core import warp_live
        from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage
        from coordinator_core.session import liveness

        if not warp_live.run_has_no_runner(root, run_id):
            return False
        owner = (read_run_stage(root, run_id) or {}).get("session_id")
        return not (isinstance(owner, str) and owner and owner in liveness.live_session_ids(str(root)))
    except Exception:  # noqa: BLE001 -- unknown is not dead
        return False


def halted_records(
    root: Path, own_run_id: Optional[str], covering: Optional[Sequence[str]] = None, *, skip_irrelevant: bool = False,
) -> list:
    """`[(record dir, halt marker)]` for each halted run other than `own_run_id` within the token TTL:
    the runs `_unlanded_run_ids` may weigh through `release_reason`, for `prefetch_kept_blobs`. One
    record-dir scan, file reads only; never raises. With `covering`, only runs withholding one of those paths.
    With `skip_irrelevant`, a run with a fresh index entry that `halted_hold_release.irrelevant` clears
    against the scope's interest is dropped without opening its marker (the prefetch skips it anyway)."""
    from coordinator_core.ops import warp_run_deliverable
    from coordinator_core.ops.dispatch_emit import halted_hold_release, halted_run, halted_withheld_index, run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    out: list = []
    try:
        now = time.time()
        clear = index_clear_runs(root, covering)
        for name, stamp in _stamped_candidates(root):
            if name == own_run_id or name in clear or stamp is None or now - stamp > run_token.TTL_SECONDS:
                continue
            record = root / RECORD_DIR_ROOT / name
            if skip_irrelevant:
                row = halted_withheld_index.claim_footprint(root, name)
                if row is not None and not row["h"]:
                    continue  # a valid row whose marker is not halted: nothing to read
                if row is None and warp_run_deliverable._no_marker(root, name):
                    continue  # no marker at all (a live run): two stats, nothing to read
                standin = _indexed_halt_marker(record)
                if standin is not None and halted_hold_release.irrelevant(root, record, standin):
                    continue
            marker = halted_run._read(record)
            if marker is not None and marker.get("status") == halted_run.STATUS_HALTED:
                if covering is None or _withholds_any(marker, covering):
                    out.append((record, marker))
    except Exception:  # noqa: BLE001 -- the blobs are read on demand instead
        return out
    return out


def _extra_declared(root: Path, run_id: str) -> set:
    """Paths a run's own records name that the manifest reader does not: `run.json`
    `sizing_rel`, `run-outcome.json` `inline_review.prep.slice_files`, and the manifest's
    `review_declared_paths`. Read once per `release_scope` (`landing_halted_view`)."""
    from coordinator_core.ops.dispatch_emit import halted_withheld_index, landing_halted_view

    def read() -> frozenset:
        row = halted_withheld_index.claim_footprint(root, run_id)
        return frozenset(row["e"]) if row is not None else frozenset(_extra_declared_read(root, run_id))

    return set(landing_halted_view.shared("extra_declared", (str(root), run_id), read))


def _extra_declared_read(root: Path, run_id: str) -> set:
    from coordinator_core.ops import warp_run_deliverable
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, RUN_OUTCOME_FILE, record_dir

    out: set = set()
    try:
        rdir = record_dir(root, run_id)
    except ValueError:
        return out
    sizing = _stat_json(rdir / "run.json").get("sizing_rel")
    out.add(warp_run_deliverable._norm(sizing) if isinstance(sizing, str) else "")
    prep = (_stat_json(rdir / RUN_OUTCOME_FILE).get("inline_review") or {})
    prep = prep.get("prep") if isinstance(prep, dict) else None
    files = prep.get("slice_files") if isinstance(prep, dict) else None
    if isinstance(files, list):
        out.update(_norm(f) for f in files if isinstance(f, str))
    manifest = _stat_json(root / RUN_DIR_ROOT / run_id / "manifest.json") or _stat_json(rdir / "manifest.json")
    declared = manifest.get("review_declared_paths")
    if isinstance(declared, list):
        out.update(_norm(p) for p in declared if isinstance(p, str))
    out.discard("")
    return out


def _head_blobs(root: Path, paths: set) -> dict:
    """`{path: HEAD blob id or None}` for `paths`, read in-process (no spawn)."""
    from coordinator_core.git import git_state

    found = git_state.head_blobs(root, sorted(paths))
    return {p: (found[p][1] if p in found else None) for p in paths}


def _own_dirt(root: Path, run_id: str, path: str, head: Optional[dict] = None) -> bool:
    """Whether the current bytes at `path` are `run_id`'s own work, judged from its records: a
    `kept.json` chunk fingerprint equal to the file, or a manifest `write_baseline` entry (the
    pre-stage fingerprint) the file no longer equals while HEAD still holds that baseline (compared
    through `kept_work.matches_committed`, as the baseline is a raw-bytes sha). A baseline
    HEAD has moved past (`head[path]` differs; `head` None counts as moved) is no evidence: the
    difference is the landed base, not this run's edit. A run that recorded neither, or whose
    recorded blob differs from the file, owns none of it. A baseline of None (the run created the
    path) is own dirt while HEAD still lacks the path."""
    from coordinator_core.ops.dispatch_emit import kept_work
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, record_dir

    try:
        rdir = record_dir(root, run_id)
    except ValueError:
        return False
    current = kept_work.fingerprint(root, path)
    if current is None:
        return False
    if current in kept_work.kept_fingerprints(rdir).get(path, ()):
        return True
    manifest = _read_json(rdir / "manifest.json") or _read_json(root / RUN_DIR_ROOT / run_id / "manifest.json")
    base = manifest.get("write_baseline")
    if isinstance(base, dict):
        recorded = {_norm(k): v for k, v in base.items()}
        if path in recorded and recorded[path] is None:
            return head is not None and path in head and head[path] is None
        return (
            path in recorded and recorded[path] != current
            and head is not None and head.get(path) is not None
            and kept_work.matches_committed(root, path, recorded[path], head[path])
        )
    return False


def _own_dirty(root: Path, run_id: str, hot: set, dirty, attributable=None) -> set:
    """The `hot` paths dirty now that carry hunks attributable to `run_id` (`attributable`, a
    `halted_hunk_attribution.reader`; a halted run with no hunks in a path holds nothing) and whose
    dirt `_own_dirt` credits to it; `dirty()` is read only when `hot` is non-empty."""
    if not hot:
        return set()
    hot = hot & dirty()
    if hot and attributable is not None:
        hot = attributable(run_id, hot)
    head = _head_blobs(root, hot) if hot else None
    return {p for p in hot if _own_dirt(root, run_id, p, head)}


def _held_extras(
    root: Path, run_id: str, dirty=None, wanted: Optional[set] = None, attributable=None,
    own_run_id: Optional[str] = None, own_plan: Optional[str] = None, halted: Optional[bool] = None,
) -> set:
    """`_extra_declared`, narrowed for a halted run to `halted_hold_release.held_paths` against
    `own_run_id`/`own_plan` (empty once a release rule frees the run) plus the run's own sizing file
    when dirty (no hunk evidence needed), and those dirty now with hunks attributable to the run and its
    own dirt (`dirty()`, read at most once and only if a candidate in `wanted` remains -- an extra
    outside the candidates must not cost the status spawn)."""
    from coordinator_core.ops import warp_run_deliverable
    from coordinator_core.ops.dispatch_emit import halted_hold_release, halted_run

    extra = _extra_declared(root, run_id)
    if warp_run_deliverable._halted(root, run_id) if halted is None else halted:
        try:
            held = extra & halted_hold_release.held_paths(root, run_id, own_run_id, own_plan)
        except halted_run.UnreadableHaltRecord as exc:
            logging.getLogger(__name__).warning("sibling %s holds every wanted path: %s", run_id, exc.reason)
            return extra | (wanted or set())
        rest = extra - held
        if wanted is not None:
            rest &= wanted
        if dirty is None:
            return held
        sizing = {warp_run_deliverable.record_sizing_rel(root, run_id)} & rest
        sizing = sizing & dirty() if sizing else set()
        return held | sizing | _own_dirty(root, run_id, rest - sizing, dirty, attributable)
    return extra


def _dirty_reader(root: Path, wanted: set):
    """No-arg callable: the `wanted` paths dirty in the tree (tracked-modified or untracked), decided in
    process by `landing_halted_view.dirty_status`, else from one `git status --porcelain` through the
    shared seam; memoised so every sibling shares it."""
    cache: list = []

    def read() -> set:
        if not cache:
            from coordinator_core.git.run import run_git
            from coordinator_core.ops.dispatch_emit import landing_halted_view

            found: set = set()
            in_process = landing_halted_view.dirty_status(root, wanted)
            if in_process is not None:
                cache.append(in_process)
                return in_process
            result = run_git(
                ["-C", str(root), "--literal-pathspecs", "status", "--porcelain", "-z",
                 "--untracked-files=all", "--", *sorted(wanted)],
            )
            if result.ok:
                # -z v1: "XY path"; a rename/copy entry is followed by a bare source-path token
                # with no XY prefix -- both sides are dirty, and slicing [3:] off it is wrong.
                tokens = iter(result.stdout.split("\0"))
                for entry in tokens:
                    if len(entry) > 3:
                        found.add(_norm(entry[3:]))
                        if "R" in entry[:2] or "C" in entry[:2]:
                            found.add(_norm(next(tokens, "")))
                found.discard("")
            cache.append(found)
        return cache[0]

    return read


def _declares(root: Path, run_id: str, path: str) -> bool:
    """Whether `run_id`'s manifest or commit request declares `path` (exactly or under a prefix).
    Reads go through `_manifest_declared`, memoised per run inside the caller's `release_scope()`."""
    from coordinator_core.ops import warp_run_deliverable

    paths, prefixes, _unreadable = warp_run_deliverable._manifest_declared(run_id, root)
    return path in paths or any(path == p or path.startswith(p + "/") for p in prefixes)


def live_unreleased(
    root: Path, live: Optional[dict], own_run_id: Optional[str], minted_before: Optional[tuple],
    exclude_session: str = "",
) -> Optional[dict]:
    """`live` (`warp_run_deliverable.live_run_write_claims`' `{path: sessions}`, called with the same
    `exclude_session`, `minted_before` and `own_run_id`) without the holders `released_ask_holder` frees:
    the token view names runs, so a path held only by released ask runs drops out and a shared one keeps
    the other sessions. A path the run-naming view does not carry keeps its sessions. When no live ask
    run is released, `live` returns as given and the token store is not listed again."""
    if not live or not _released_ask_ids(root, own_run_id):
        return live
    from coordinator_core.ops import warp_run_deliverable

    scan = warp_run_deliverable._live_claim_scan(root, set(live), exclude_session, str(root), minted_before, own_run_id)
    if not scan:
        return live
    unreleased = _sessions_unreleased(root, scan, own_run_id)
    return {p: unreleased[p] if p in scan else sessions for p, sessions in live.items() if p not in scan or p in unreleased}


def _released_ask_ids(root: Path, own_run_id: Optional[str]) -> frozenset:
    """The in-TTL `ask-` run ids among `live_unlanded_candidates` that `released_ask_holder` frees against
    `own_run_id`, with one token read per such id; empty when the candidate set is unknown."""
    from coordinator_core.ops.dispatch_emit import run_token

    now = time.time()
    try:
        candidates = _stamped_candidates(root)
    except LiveIndexUnavailable:  # nothing is freed
        return frozenset()
    return frozenset(
        name for name, stamp in candidates
        if run_token.is_ask_run_id(name) and (stamp is None or now - stamp <= run_token.TTL_SECONDS)
        and released_ask_holder(root, name, own_run_id)
    )


def _sessions_unreleased(root: Path, scan: Mapping, own_run_id: Optional[str]) -> dict:
    """`{path: sorted sessions}` of a `_live_claim_scan` result, minus the holders `released_ask_holder` frees;
    a path left with none is absent."""
    freed: dict = {}
    out: dict = {}
    for path, entries in scan.items():
        kept = {
            sid for _minted, rid, sid in entries
            if freed.setdefault(rid, released_ask_holder(root, rid, own_run_id)) is None
        }
        if kept:
            out[path] = sorted(kept)
    return out


def sibling_run_claims(
    worktree_root: Path, own_run_id: Optional[str], candidates: Iterable[str], *,
    own_plan: Optional[str] = None, minted_before: Optional[tuple] = None,
    own_declared: Optional[Iterable[str]] = None, unlanded: Optional[list] = None,
) -> dict:
    """`{path: owning run id}` for each of `candidates` another unlanded run claims, paths
    forward-slash normalised. The claim lookup is the one `terminal_commit._live_run_claims`
    makes (one live-token listing, one halted-record scan, both excluding `own_run_id`); this
    adds no token-store listing of its own. A live claim is named by the unlanded run that
    declares it, else by its holding session id. First claimant wins. Never raises.

    A halted run claims what it withholds plus the manifest/spine/extra paths it declares that are
    dirty now with hunks attributable to it (`halted_hunk_attribution`) and its own dirt
    (`_own_dirt`; one shared status read, spawned only when such a candidate exists; one index
    parse for the whole call). Dirt another run left in a declared path, or a declarer with no
    hunks in it, claims nothing. A halted run
    whose only declaration of a path is its plan spine's `writes` does not claim it dirty when
    `own_declared` holds it: the landing run's own write is not that run's dirt. `unlanded` is a
    caller's `_unlanded_run_ids` for the same arguments, passed so the scan is not repeated. An unreadable
    live-run index claims every candidate under `LIVE_INDEX_UNAVAILABLE`: the sibling set is unknown."""
    root = Path(worktree_root)
    wanted = {_norm(p) for p in candidates if p}
    wanted.discard("")
    claims: dict = {}
    if not wanted:
        return claims
    if _candidates(root) is None:
        return {p: LIVE_INDEX_UNAVAILABLE for p in sorted(wanted)}
    dirty = _dirty_reader(root, wanted)
    own = {_norm(p) for p in own_declared or () if p}
    try:
        from coordinator_core.git import git_state
        from coordinator_core.ops import warp_run_deliverable
        from coordinator_core.ops.dispatch_emit import halted_hold_release, halted_hunk_attribution, halted_run

        attr = halted_hunk_attribution.reader(root, own_run_id, landing_plan=own_plan)
        with git_state.index_read_cache_scope(), halted_hold_release.blob_scope(root):
            halted = warp_run_deliverable.halted_run_write_claims(
                root, wanted, exclude_run=own_run_id, own_plan=own_plan,
            ) or {}
            superseded: dict = {}
            for path, run_ids in sorted(halted.items()):
                for r in run_ids:
                    if r not in superseded:
                        superseded[r] = halted_hold_release.supersession_reason(root, r) is not None
                holders = [r for r in run_ids if not superseded[r] and not never_launched_unowned(root, r)]
                if holders:
                    claims.setdefault(path, holders[0])
            if wanted <= claims.keys():  # first claimant wins: nothing later can change a claimed path
                return claims
            submitter = submitting_session(root, own_run_id)
            live = live_unreleased(
                root,
                warp_run_deliverable.live_run_write_claims(
                    root, wanted, exclude_session=submitter, cwd=str(root), exclude_run=own_run_id,
                    minted_before=minted_before,
                ),
                own_run_id, minted_before, submitter,
            ) or {}
            halted_hold_release.prefetch_kept_at_head(root, [
                r for r in _in_window_run_ids(root, own_run_id)
                if not _names_no_landing(root, r, frozenset(wanted), False)
            ])
            if unlanded is None:
                unlanded = _unlanded_run_ids(root, own_run_id, own_plan, minted_before, landing=wanted)
            halted_ids = {run_id for run_id in unlanded if warp_run_deliverable._halted(root, run_id)}
            extras = {
                run_id: _held_extras(root, run_id, dirty, wanted, attr, own_run_id, own_plan, run_id in halted_ids)
                for run_id in unlanded
            }
            for path, sessions in sorted(live.items()):
                owner = next((r for r in unlanded if _declares(root, r, path)), sessions[0])
                claims.setdefault(path, owner)
            for run_id in unlanded:
                for path in sorted(extras[run_id] & wanted):
                    claims.setdefault(path, run_id)
                if run_id in halted_ids:
                    paths, prefixes, _unreadable = warp_run_deliverable._manifest_declared(run_id, root)
                    if paths or prefixes:
                        hot = {p for p in wanted if p not in claims and _declares(root, run_id, p)}
                        for path in sorted(_own_dirty(root, run_id, hot, dirty, attr)):
                            claims.setdefault(path, run_id)
                    else:
                        from coordinator_core.ops.dispatch_emit import peer_hunk_gate

                        spine_all = peer_hunk_gate._spine_writes(root, run_id) & wanted
                        spine = spine_all - own
                        for path in sorted(_own_dirty(root, run_id, spine, dirty, attr)):
                            claims.setdefault(path, run_id)
                        freed = spine_all & own
                        if freed:
                            try:
                                withheld = halted_hold_release.held_paths(root, run_id, own_run_id, own_plan)
                            except halted_run.UnreadableHaltRecord as exc:
                                for path in sorted(freed):
                                    claims.setdefault(path, run_id)
                                logging.getLogger(__name__).warning("sibling %s holds %s", run_id, exc.reason)
                                continue
                            for path in sorted((freed - withheld) & dirty()):
                                logging.getLogger(__name__).warning(
                                    "spine-only halted sibling %s: dirty declared path %s freed for landing run %s",
                                    run_id, path, own_run_id,
                                )
    except LiveIndexUnavailable:
        return {p: LIVE_INDEX_UNAVAILABLE for p in sorted(wanted)}
    except Exception:  # noqa: BLE001 -- contest unknown: claim nothing further
        return claims
    return claims


def shared_dir_holds(
    worktree_root: Path,
    own_run_id: Optional[str],
    own_paths: Iterable[str],
    candidates: Iterable[str],
    *,
    own_plan: Optional[str] = None,
) -> list:
    """The `candidates` sitting in a directory that both `own_paths` and an unlanded sibling run's
    declared paths occupy: a sibling's undeclared dirt there cannot be told from this session's own,
    so it is held whole (never hunk-split). Never raises."""
    wanted = [_norm(p) for p in candidates if p]
    if not wanted:
        return []
    own_dirs = {_norm(p).rpartition("/")[0] for p in own_paths if p}
    try:
        from coordinator_core.ops import warp_run_deliverable
        from coordinator_core.ops.dispatch_emit import halted_hold_release, halted_run

        root = Path(worktree_root)
        held_dirs: set = set()
        with halted_hold_release.release_scope():
            if _candidates(root) is None:
                return wanted
            unlanded = _unlanded_run_ids(
                root, own_run_id, own_plan,
                landing=own_dirs & {p.rpartition("/")[0] for p in wanted}, by_dir=True,
            )
            for run_id in unlanded:
                if warp_run_deliverable._halted(root, run_id):
                    try:
                        declared = tuple(warp_run_deliverable.halted_withheld_paths(root, run_id))
                    except halted_run.UnreadableHaltRecord:
                        return wanted
                else:
                    paths, _prefixes, _unreadable = warp_run_deliverable._manifest_declared(run_id, root)
                    declared = (*paths, *_extra_declared(root, run_id))
                held_dirs.update(p.rpartition("/")[0] for p in declared if isinstance(p, str) and p)
    except LiveIndexUnavailable:
        return wanted
    except Exception:  # noqa: BLE001 -- contest unknown: hold nothing further
        return []
    shared = own_dirs & held_dirs
    return [p for p in wanted if p.rpartition("/")[0] in shared]


def filter_own(
    paths: Iterable[str], claims: Mapping[str, str], own_declared: Iterable[str],
) -> tuple:
    """`(kept, withheld)`: `paths` minus those a sibling claims, except a path the run itself
    declares. `withheld` maps each dropped path to its claimant run id. Order is preserved."""
    own = {_norm(p) for p in own_declared if p}
    kept: list = []
    withheld: dict = {}
    for path in paths:
        key = _norm(path)
        owner = claims.get(key)
        if owner is not None and key not in own:
            withheld[path] = owner
        else:
            kept.append(path)
    return kept, withheld
