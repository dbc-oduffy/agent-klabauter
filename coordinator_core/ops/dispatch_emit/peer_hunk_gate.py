"""Landing holds for a shared path: a live peer run's hunks, and a reviewer's out-of-ask hunks.

`co_declared_peer_holds` names the landing paths this run declares that another unlanded run also
claims (a path-level commit cannot split the peer's hunks off). `out_of_ask_holds` names the
landing paths a findings-ledger row marks `out_of_ask: true` or rates critical (P0; the structured
fields; reviewer prose is never read) whose status is still unresolved.
`refusal_message` words both for the operator. `landing_holds` also holds a path another run owns
whose bytes carry hunks beyond this run's own-hunk blob (or whose withheld print is typed `co_tenant`):
a separable path lands its own blob, a live owner parks the run, else it is withheld as provenance
`co-tenant-hunks-unattributed`.

Invariants: in-process file reads only (no spawn), except one write: a live co-tenant owner parks the
run through `co_tenant_owner._park_behind` (`stage_wait.park` is idempotent, a repeat keeps the first
deadline, so a re-evaluated hold re-parks harmlessly); and the
`halted_criterion_met.met_at_head` reads (a status and a log) when a surviving holder is halted (it is recorded as
`released` on its marker before its hold is dropped; an error keeps every hold); a halted holder
whose owner session is not live (hunks or not) is released first
(`RELEASE_OWNER_NOT_LIVE`, sharing the one status read; no extra spawn); an unreadable
record contributes nothing and nothing raises; two halted runs (both halted, both withholding the
path) against each other hold nothing (the path lands whole, carrying both), while a live landing
run is held by a halted holder; a halted run that
`halted_hold_release.release_reason` frees holds nothing; a junior fresh-token sibling claims
nothing against a senior committer; a clean landing path is not contention (callers pass only the
paths the commit carries). Stdlib
only at module top (land_run cold-import pin); the readers are imported lazily.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import re
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Iterable, Iterator, Optional, Sequence

from coordinator_core.ops.dispatch_emit import land_deadline

_LOG = logging.getLogger(__name__)

PEER_HUNKS_CO_DECLARED = "peer-hunks-co-declared"
OUT_OF_ASK_HUNKS = "out-of-ask-hunks"
UNREADABLE_PEER_CLAIMS = "unreadable-peer-claims"
CO_TENANT_HUNKS_UNATTRIBUTED = "co-tenant-hunks-unattributed"

_RESOLVED = frozenset({"applied", "em-rejected", "em_rejected"})


def _norm(path: object) -> str:
    text = str(path or "").replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


#: The landing's wanted paths while `co_declared_peer_holds` reads sibling spines; None reads whole spines.
_WANTED: ContextVar[Optional[frozenset]] = ContextVar("peer_hunk_gate_wanted", default=None)

#: `(blob_sha, wanted)` -> rows-touching-wanted writes (or the parse exception) for reads outside a release scope.
_BLOB_SPINES: "OrderedDict[tuple, object]" = OrderedDict()
_BLOB_SPINES_MAX = 512


@contextmanager
def _spine_wanted(wanted: Iterable[str]) -> Iterator[None]:
    """Bind `wanted` so `_sibling_spines` reads only the rows touching those paths."""
    token = _WANTED.set(frozenset(wanted))
    try:
        yield
    finally:
        _WANTED.reset(token)


def _row_writes(row: object) -> set:
    writes = row.get("writes") if isinstance(row, dict) else None
    out = {_norm(w) for w in writes if isinstance(w, str)} if isinstance(writes, list) else set()
    out.discard("")
    return out


def _git_blob_sha(data: bytes) -> str:
    """The git blob id of `data`, computed in-process."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _spine_body(text: str, plan_rel: str) -> Optional[str]:
    """The plan-tasks block body of `text`; None when absent; raises when malformed."""
    from coordinator_core.frontmatter.body_blocks import LocateStatus, locate_fenced_block

    located = locate_fenced_block(text.replace("\r\n", "\n"))  # the locator reads a CRLF fence as absent
    if located.status is LocateStatus.ABSENT:
        return None
    if located.status is not LocateStatus.LOCATED:
        raise ValueError(f"plan spine of {plan_rel} is malformed")
    return located.body


def _writes_fragment(row_lines: list) -> str:
    """The `writes:` key of one column-0 spine row (its key lines dedented to column 0), "" when the
    row has none. Only the row's own key indent counts, so a `writes:` inside a block scalar is never read."""
    first = row_lines[0]
    indent = len(first) - len(first[1:].lstrip(" "))
    key = "writes:"
    start = None
    for i, ln in enumerate(row_lines):
        if (ln[indent:] if i == 0 else ln).startswith(" " * indent + key if i else key):
            start = i
            break
    if start is None:
        return ""
    out = [row_lines[start][indent:]]
    for ln in row_lines[start + 1:]:
        text = ln.strip()
        pad = len(ln) - len(ln.lstrip(" "))
        if text and pad < indent:
            break
        if text and pad == indent and not text.startswith("- "):
            break
        out.append(ln[indent:])
    return "\n".join(out)


_PLAIN_TOKEN = r"[A-Za-z0-9_./-]+"
_PLAIN_WRITES = re.compile(
    rf"writes:(?:[ \t]*\[[ \t]*(?:{_PLAIN_TOKEN}(?:[ \t]*,[ \t]*{_PLAIN_TOKEN})*)?[ \t]*\]"
    rf"|(?:[ \t]*\n[ \t]*- {_PLAIN_TOKEN}[ \t]*)*)[ \t\n]*\Z"
)


def _plain_writes(fragment: str) -> bool:
    """True when a `writes:` fragment is only plain path tokens (a block list or an inline list): it
    always parses, so a row whose text names no wanted path needs no YAML load to be known to claim none."""
    return _PLAIN_WRITES.match(fragment) is not None


def _fragment_rows(fragments: list) -> str:
    """One `- id:` row list carrying each `writes:` fragment as its row's only other key, so every
    fragment of a plan is loaded by one YAML call. A fragment that does not parse fails the whole load."""
    return "\n".join(
        f"- id: r{i}\n" + "\n".join("  " + ln if ln else ln for ln in fragment.split("\n"))
        for i, fragment in enumerate(fragments)
    )


def _rows_touching(body: str, wanted: frozenset) -> set:
    """`writes` of the spine rows whose `writes` name a `wanted` path. A top-level `- ` row is sliced
    from the block text; a row whose text mentions a wanted path (backslashes read as `/`) is parsed
    whole, any other row only through its own `writes:` key, so no row's other keys are loaded. A
    block that does not open as a column-0 row list is parsed whole. A `writes` that does not
    parse raises."""
    import yaml

    from coordinator_core.frontmatter.yaml_load import SAFE_LOADER as loader

    lines = body.split("\n")
    first = next((ln for ln in lines if ln.strip() and not ln.lstrip().startswith("#")), "")
    out: set = set()
    if first.startswith("- ") or first == "-":
        starts = [i for i, ln in enumerate(lines) if ln.startswith("- ") or ln == "-"]
        fragments: list = []
        for a, b in zip(starts, starts[1:] + [len(lines)]):
            row_lines = lines[a:b]
            chunk = "\n".join(row_lines)
            if any(w in chunk.replace("\\", "/") for w in wanted):
                rows = yaml.load(chunk, Loader=loader) or []
                for row in rows if isinstance(rows, list) else []:
                    writes = _row_writes(row)
                    if writes & wanted:
                        out |= writes
            else:
                fragment = _writes_fragment(row_lines)
                if fragment and not _plain_writes(fragment):
                    fragments.append(fragment)
        if fragments:
            rows = yaml.load(_fragment_rows(fragments), Loader=loader) or []
            for row in rows if isinstance(rows, list) else []:
                writes = _row_writes(row)
                if writes & wanted:
                    out |= writes
        return out
    rows = yaml.load(body, Loader=loader) or []
    for row in rows if isinstance(rows, list) else []:
        writes = _row_writes(row)
        if writes & wanted:
            out |= writes
    return out


def _plan_rows_touching(root: Path, plan_rel: str, wanted: frozenset) -> set:
    """Rows-touching-`wanted` writes of `plan_rel`, parsed once per (git blob sha, wanted): the sha is
    stat-cached per plan path, and the answer (a parse exception too) is held in the release scope's
    state, else in a bounded process-wide table."""
    from coordinator_core.ops.dispatch_emit import halted_hold_release, run_dir_stat_cache

    read: list = []  # the bytes the blob sha was computed from, so a cold plan is read once

    def _blob_of(p: str) -> str:
        data = Path(p).read_bytes()
        read.append(data)
        return _git_blob_sha(data)

    path = root / plan_rel
    try:
        blob = run_dir_stat_cache.cached("sibling-plan-blob", path, _blob_of)
    except FileNotFoundError:
        return set()
    state = halted_hold_release._SCOPE.get()
    memo = state.setdefault("sibling_blob_spines", {}) if state is not None else _BLOB_SPINES
    key = (blob, wanted)
    if key not in memo:
        try:
            data = read[0] if read else path.read_bytes()
            body = _spine_body(data.decode("utf-8"), plan_rel)
            value: object = set() if body is None else _rows_touching(body, wanted)
        except OSError:
            raise  # a transient read failure must not be remembered
        except Exception as exc:  # noqa: BLE001 -- a parse failure is cached and carried to every sharing run
            value = exc
        if state is None and len(memo) >= _BLOB_SPINES_MAX:
            memo.popitem(last=False)
        memo[key] = value
    value = memo[key]
    if isinstance(value, Exception):
        raise value
    return set(value)


def _plan_spine_writes(root: Path, plan_rel: str) -> set:
    """`writes` of every row in `plan_rel`'s spine, or, while a landing's wanted paths are bound
    (`_spine_wanted`), only the rows whose `writes` name one of them. Empty when the plan file or
    spine block is absent; raises when the spine is malformed or unparseable."""
    import yaml

    from coordinator_core.frontmatter.yaml_load import SAFE_LOADER as loader

    wanted = _WANTED.get()
    if wanted is not None:
        return _plan_rows_touching(root, plan_rel, wanted)
    out: set = set()
    try:
        body = _spine_body((root / plan_rel).read_text(encoding="utf-8"), plan_rel)
    except FileNotFoundError:
        return out
    if body is None:
        return out
    rows = yaml.load(body, Loader=loader) or []
    for row in rows if isinstance(rows, list) else []:
        out |= _row_writes(row)
    return out


def _sibling_spines(root: Path, run_ids: Iterable[str]) -> dict:
    """`{run_id: set | Exception}`: each run's plan-spine `writes` (a set; empty when the run records no
    sizing or its sizing or plan file is absent) or the exception its read raised (the caller holds).
    One pass: each sizing is read once and each distinct plan path is parsed once, however many runs
    share it. Sizing and plan reads are answered from `run_dir_stat_cache` while the file's stat is
    unchanged (a parse Exception is cached too). Inside a `halted_hold_release.release_scope()` the
    answers are also memoised per (root, run_id) and per plan path in the scope's state. Under
    `_spine_wanted`, a plan answers only the rows touching the wanted paths, cached by blob sha
    (`_plan_rows_touching`), and the memos are keyed by the wanted set as well."""
    import yaml

    from coordinator_core.frontmatter.yaml_load import SAFE_LOADER
    from coordinator_core.ops import warp_run_deliverable
    from coordinator_core.ops.dispatch_emit import halted_hold_release, run_dir_stat_cache

    state = halted_hold_release._SCOPE.get()
    wanted = _WANTED.get()
    if state is None:
        runs_memo: dict = {}
        plans_memo: dict = {}
    else:
        runs_memo = state.setdefault("sibling_spines", {})
        plans_memo = state.setdefault("sibling_plan_spines", {})
    run_ids = list(run_ids)
    sizings_memo = state.setdefault("sibling_sizing_plans", {}) if state is not None else {}
    if any((str(root), r, wanted) not in runs_memo for r in run_ids):
        land_deadline.check("peer_hunk_gate.sibling_spine")  # once per call: a per-run check costs a ledger entry each
    out: dict = {}
    for run_id in run_ids:
        key = (str(root), run_id, wanted)
        if key not in runs_memo:
            try:
                sizing_rel = warp_run_deliverable.record_sizing_rel(root, run_id)
                spine: object = set()
                if sizing_rel:
                    sizing_key = (str(root), sizing_rel)
                    if sizing_key not in sizings_memo:
                        def _read_sizing_plan(p: str) -> str:
                            try:
                                sizing = yaml.load(Path(p).read_text(encoding="utf-8"), Loader=SAFE_LOADER) or {}
                            except FileNotFoundError:
                                sizing = {}
                            return _norm(sizing.get("plan")) if isinstance(sizing, dict) else ""

                        sizings_memo[sizing_key] = run_dir_stat_cache.cached(
                            "sibling-sizing-plan", root / sizing_rel, _read_sizing_plan,
                        )
                    plan_rel = sizings_memo[sizing_key]
                    if plan_rel:
                        plan_key = (str(root), plan_rel, wanted)
                        if plan_key not in plans_memo:
                            def _read_plan_spine(_p: str, _plan_rel: str = plan_rel) -> object:
                                try:
                                    return _plan_spine_writes(root, _plan_rel)
                                except OSError:
                                    raise  # a transient read failure must not outlive the stat it was read under
                                except Exception as exc:  # noqa: BLE001 -- a parse failure is cached and carried to every sharing run
                                    return exc

                            plans_memo[plan_key] = (
                                _read_plan_spine(plan_rel) if wanted is not None
                                else run_dir_stat_cache.cached("sibling-plan-spine", root / plan_rel, _read_plan_spine)
                            )
                        spine = plans_memo[plan_key]
            except Exception as exc:  # noqa: BLE001 -- this run's spine unknown: the caller holds
                spine = exc
            runs_memo[key] = spine
        out[run_id] = runs_memo[key]
    return out


def _spine_writes(root: Path, run_id: str) -> set:
    """`writes` of every row in the plan spine the run's sizing names. Empty when the run records no
    sizing, or its sizing or plan file is absent, or the plan has no spine block; raises when a
    present file or spine cannot be read or parsed (the caller holds)."""
    spine = _sibling_spines(root, [run_id])[run_id]
    if isinstance(spine, Exception):
        raise spine
    return set(spine)


def co_declared_peer_holds(
    worktree_root: Path,
    own_run_id: Optional[str],
    landing_paths: Iterable[str],
    own_declared: Iterable[str],
    *,
    own_plan: Optional[str] = None,
    minted_before: Optional[tuple] = None,
) -> list:
    """`_co_declared_peer_holds` with the landing paths bound as the wanted set, so every sibling
    spine read inside the gate answers only the rows touching them."""
    from coordinator_core.git import call_io_scope
    from coordinator_core.session import liveness

    paths = list(landing_paths)
    # invariant: a caller's open call_io_scope is kept (a nested one would shadow it); otherwise this call opens one so each
    # sibling's `_live_peer_run` tail and run files are read once however many scans weigh the run
    io_scope = contextlib.nullcontext() if call_io_scope.scope_open() else call_io_scope.call_io_scope()
    # invariant: one registry snapshot serves every sibling's liveness probe in this call (a per-probe TTL re-read costs ~1.2s on a 5k-row registry)
    with io_scope, liveness.session_snapshot_scope(), _spine_wanted({_norm(p) for p in paths if p} - {""}):
        return _co_declared_peer_holds(
            worktree_root, own_run_id, paths, own_declared, own_plan=own_plan, minted_before=minted_before,
        )


def _co_declared_peer_holds(
    worktree_root: Path,
    own_run_id: Optional[str],
    landing_paths: Iterable[str],
    own_declared: Iterable[str],
    *,
    own_plan: Optional[str] = None,
    minted_before: Optional[tuple] = None,
) -> list:
    """`[(path, sibling_run_id)]` for each landing path in `own_declared` that another unlanded
    run claims: the case `sibling_claims.filter_own` lets through. A halted sibling claims what
    its halt record withholds plus the manifest or plan-spine paths it declares that are dirty now;
    a live sibling with no stage manifest is also read through its plan spine's `writes`. A
    fresh-token sibling minted at or after `minted_before=(minted_at, run_id)` is junior and
    claims nothing. Sorted by path. Never raises; a claim read that fails holds every declared wanted
    path under `UNREADABLE_PEER_CLAIMS`. Side effect: a halted holder that is phantom (its owner session
    is not live, whatever hunk it left) or whose criterion is met at HEAD gets `released` written to its halt marker and is
    dropped from the result."""
    root = Path(worktree_root)
    wanted = sorted({_norm(p) for p in landing_paths if p} - {""})
    own = {_norm(p) for p in own_declared if p}
    if not wanted or not own:
        return []
    land_deadline.check("peer_hunk_gate.co_declared_peer_holds")
    try:
        from coordinator_core.ops import warp_run_deliverable
        from coordinator_core.ops.dispatch_emit import halted_hold_release, sibling_claims

        with halted_hold_release.blob_scope(root, interest=wanted):  # interest drops halted runs claiming none of `wanted`; keep it
            halted_hold_release.prefetch_kept_blobs(
                root, sibling_claims.halted_records(root, own_run_id, skip_irrelevant=True),
            )
            indexed = _indexed_declared(root)
            try:
                unlanded = sibling_claims._unlanded_run_ids(
                    root, own_run_id, own_plan, minted_before, landing=wanted,
                    keep=lambda r: not indexed.get(r, frozenset()).isdisjoint(wanted),
                )
            except sibling_claims.LiveIndexUnavailable:
                return [(p, sibling_claims.LIVE_INDEX_UNAVAILABLE) for p in wanted if p in own]
            claims = dict(sibling_claims.sibling_run_claims(
                root, own_run_id, wanted, own_plan=own_plan, minted_before=minted_before, own_declared=own,
                unlanded=unlanded,
            ))
            spine_runs = []
            for run_id in unlanded:
                if run_id in indexed:
                    if not warp_run_deliverable._halted(root, run_id):
                        for path in wanted:
                            if path in indexed[run_id]:
                                claims.setdefault(path, run_id)
                    continue
                if warp_run_deliverable._halted(root, run_id):
                    continue
                paths, prefixes, _unreadable = warp_run_deliverable._manifest_declared(run_id, root)  # unindexed run
                if not (paths or prefixes):
                    spine_runs.append(run_id)
                elif paths and not prefixes and not _unreadable:
                    _index_live_sibling(root, run_id, paths)
            if spine_runs:  # no spine to read: the check would only name this leg for time spent before it
                land_deadline.check("peer_hunk_gate.sibling_spine")
                spines = _sibling_spines(root, spine_runs)
                for run_id in spine_runs:
                    spine = spines[run_id]
                    if isinstance(spine, Exception):  # this sibling's spine unknown: it holds every wanted path
                        for path in wanted:
                            claims.setdefault(path, run_id)
                        continue
                    for path in wanted:
                        if path in spine:
                            claims.setdefault(path, run_id)
                land_deadline.mark("peer_hunk_gate.holds_resolve")  # ends the sibling_spine leg at the last spine read
            holders = {p: [r] for p, r in claims.items()}
            if holders:
                for run_id in unlanded:
                    open_paths = [p for p in wanted if p in holders and run_id not in holders[p]]
                    if open_paths:
                        for path in sorted(_also_claims_many(root, run_id, open_paths, indexed)):
                            holders[path].append(run_id)
            contested = [p for p in wanted if p in holders and p in own]
            mutual = {
                r: _mutual_halted_holds(root, own_run_id, r, [p for p in contested if r in holders[p]], own_plan)
                for r in sorted({r for p in contested for r in holders[p]})
            }
            pairs = [(p, r) for p in contested for r in sorted(holders[p]) if p not in mutual[r]]
            holds = pairs
            if not holds:
                return holds
            return _release_criterion_met(root, holds, landing_run_id=own_run_id, landing_plan=own_plan)
    except Exception:  # noqa: BLE001 -- a contest that cannot be computed holds every declared wanted path
        return [(p, UNREADABLE_PEER_CLAIMS) for p in wanted if p in own]


def _index_live_sibling(root: Path, run_id: str, paths: Iterable[str]) -> None:
    """Record a live unindexed sibling's manifest footprint once, so later landings read it from the
    index instead of its manifest. Best effort: a write that fails leaves the sibling unindexed."""
    try:
        from coordinator_core.ops.dispatch_emit import halted_withheld_index

        halted_withheld_index.record_declared(root, run_id, paths)
    except Exception:  # noqa: BLE001 -- the sibling is read through its manifest again next time
        _LOG.debug("could not index live sibling %s", run_id, exc_info=True)


def _indexed_declared(root: Path) -> dict:
    """`{run_id: declared paths}` for every run whose staged footprint the per-run index records: one
    directory listing, no per-sibling manifest parse. Empty when the index is unreadable. Trap: an
    entry is written once (`_index_live_sibling`) and never refreshed, so a sibling whose manifest
    footprint widens afterwards is under-claimed until its entry is rewritten."""
    try:
        from coordinator_core.ops.dispatch_emit import halted_withheld_index

        return {r: frozenset(e.declared) for r, e in halted_withheld_index.entries(root).items() if e.declared}
    except Exception:  # noqa: BLE001 -- no index: every live sibling is read through its spine
        return {}


def _also_claims(root: Path, run_id: str, path: str, indexed: dict) -> bool:
    """`_also_claims_many` for the one `path`."""
    return path in _also_claims_many(root, run_id, [path], indexed)


def _also_claims_many(root: Path, run_id: str, paths: Sequence[str], indexed: dict) -> set:
    """The subset of the already-contested `paths` an unlanded `run_id` also claims, without a status read:
    a halted run when it withholds the path; a live run when the index's declared footprint, its extra
    records or (no indexed footprint) its plan spine declare it. Dirt-only halted claims name only the
    first claimant (they need the shared status read). The run's withheld set, extras, manifest and spine
    are read once for all `paths`, not once per path. A claim that cannot be read adds no holder."""
    from coordinator_core.ops import warp_run_deliverable
    from coordinator_core.ops.dispatch_emit import sibling_claims

    out: set = set()
    try:
        if warp_run_deliverable._halted(root, run_id):
            withheld = {_norm(w) for w in warp_run_deliverable.halted_withheld_paths(root, run_id)}
            return {p for p in paths if p in withheld}
        declared = indexed.get(run_id, ())
        extra = sibling_claims._extra_declared(root, run_id)
        out = {p for p in paths if p in declared or p in extra}
        rest = [p for p in paths if p not in out]
        if not rest or run_id in indexed:
            return out
        out.update(p for p in rest if sibling_claims._declares(root, run_id, p))  # unindexed run: its manifest
        rest = [p for p in rest if p not in out]
        if not rest:
            return out
        declared_paths, prefixes, _unreadable = warp_run_deliverable._manifest_declared(run_id, root)
        if declared_paths or prefixes:
            return out
        spine = _sibling_spines(root, [run_id])[run_id]  # re-read unless inside a release_scope
        if isinstance(spine, Exception):
            raise spine
        out.update(p for p in rest if p in spine)
        return out
    except Exception:  # noqa: BLE001 -- this run's claim unknown: it adds no further holder
        return out


def _release_criterion_met(
    root: Path, holds: list, *, landing_run_id: Optional[str] = None, landing_plan: Optional[str] = None,
) -> list:
    """`holds` without the halted holders released on the would-refuse path; each release is recorded
    on its marker (`released`) before its hold is dropped. Two kinds: a phantom holder (owner session
    not live, hunks or not: `RELEASE_OWNER_NOT_LIVE`; reads no dirt), then, through one dirty reader, a holder
    whose landing commit is reachable from HEAD with its withheld paths clean (`RELEASE_CRITERION_MET`).
    Up to two git spawns (one `git status`, one `git log`) plus `head_sha` when a phantom is found, only
    when a halted holder exists (the spawns the budgeted-path gate must count). Any error keeps every
    hold. `landing_run_id` and `landing_plan` are no longer read here (callers still pass them)."""
    try:
        from coordinator_core.git import git_state
        from coordinator_core.ops import warp_run_deliverable
        from coordinator_core.ops.dispatch_emit import (
            halted_criterion_met, halted_hold_release, halted_phantom_release, halted_run, sibling_claims,
        )
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        halted = sorted({s for _p, s in holds if warp_run_deliverable._halted(root, s)})
        own_withheld = {s: {_norm(p) for p in halted_run.halted_withheld(record_dir(root, s))} for s in halted}
        if not halted:
            return holds
        released = set()
        phantom = halted_phantom_release.phantom_holders(root, halted, own_withheld)
        head = git_state.head_sha(root) if phantom else None
        for run_id in sorted(phantom) if head else ():
            if halted_run.record_released(record_dir(root, run_id), head, halted_hold_release.RELEASE_OWNER_NOT_LIVE):
                _LOG.info(
                    "halted run %s released: %s at %s", run_id, halted_hold_release.RELEASE_OWNER_NOT_LIVE, head,
                )
                released.add(run_id)
        remaining = [
            s for s in halted
            if s not in released and not _holds_baselined_path(root, s, holds, own_withheld[s])
        ]
        dirty = sibling_claims._dirty_reader(root, set().union(*(own_withheld[s] for s in remaining))) if remaining else None
        met = halted_criterion_met.met_at_head(root, remaining, dirty) if remaining else {}
        for run_id, sha in met.items():
            if halted_run.record_released(
                record_dir(root, run_id), sha, halted_hold_release.RELEASE_CRITERION_MET,
            ):
                _LOG.info(
                    "halted run %s released: %s at %s", run_id, halted_hold_release.RELEASE_CRITERION_MET, sha,
                )
                released.add(run_id)
        return [(p, s) for p, s in holds if s not in released]
    except Exception:  # noqa: BLE001 -- release unknown: every hold stands
        return holds


def _holds_baselined_path(root: Path, run_id: str, holds: list, withheld: set) -> bool:
    """True when `run_id` holds a path it did not withhold and recorded a `write_baseline` for:
    sibling_claims claims such a path only after attribution failed to explain its dirt as the
    landing run's, so the run has hunks of its own and its criterion cannot be met. A file read,
    no spawn; a run with no baseline is never excluded."""
    from coordinator_core.ops.dispatch_emit import halted_hunk_attribution

    extra = [_norm(p) for p, s in holds if s == run_id and _norm(p) not in withheld]
    if not extra:  # every hold is a withheld path: the baseline file cannot change the answer, so it is not read
        return False
    baseline = halted_hunk_attribution._baseline(root, run_id)
    return bool(baseline) and any(p in baseline for p in extra)


def _mutual_halted_holds(
    root: Path, own_run_id: Optional[str], holder: str, paths: Iterable[str], own_plan: Optional[str] = None,
) -> set:
    """The subset of `paths` on which both `holder` and `own_run_id` are halted and withhold the path,
    and the holder's own claim view names `own_run_id` as the path's first claimant: two halted runs
    holding one path against each other. Landing the path whole carries both runs' hunks (the
    shared-tree blob), so neither run is superseded; the holder's `dispatch.record_halted_run_landed`
    follows the landing. A live landing run is never mutual: the holder's hunk is foreign to it. The
    holder's claim view is read once for every surviving path, not once per path."""
    if not own_run_id or holder == own_run_id:
        return set()
    from coordinator_core.ops import warp_run_deliverable
    from coordinator_core.ops.dispatch_emit import halted_hold_release, halted_run, sibling_claims
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    if not warp_run_deliverable._halted(root, holder) or not warp_run_deliverable._halted(root, own_run_id):
        return set()
    own_withheld = {_norm(w) for w in halted_run.halted_withheld(record_dir(root, own_run_id))}
    candidates = [p for p in paths if p in own_withheld]
    if not candidates:
        return set()
    held = {_norm(w) for w in halted_hold_release.held_paths(root, holder, own_run_id, own_plan)}
    candidates = [p for p in candidates if p in held]
    if not candidates:
        return set()
    mirror = sibling_claims.sibling_run_claims(root, holder, candidates)
    return {p for p in candidates if mirror.get(p) == own_run_id}


def _mutual_halted_hold(
    root: Path, own_run_id: Optional[str], holder: str, path: str, own_plan: Optional[str] = None,
) -> bool:
    """`_mutual_halted_holds` for the one `path`."""
    return path in _mutual_halted_holds(root, own_run_id, holder, [path], own_plan)


def _names_path(finding: str, path: str, basename_unique: bool) -> bool:
    text = finding.replace("\\", "/")
    if path in text:
        return True
    return basename_unique and path.rpartition("/")[2] in text


_ARM_OUT_OF_ASK = "out-of-ask"
_ARM_CRITICAL = "critical"
_ARM_CONFORMANCE = "conformance"
_ARM_FOREIGN_HUNKS = "foreign-hunks"
LEDGER_CONFLICT_STEM = "ledger-conflict"


def _carries_foreign_hunks(root: Path, run_id: str, path: str, records: dict) -> bool:
    """True when the worktree `path` holds a hunk over HEAD that is not one of the run's own recorded
    hunks (`land_run._own_hunks`: the run's changes over its `write_baseline` blob, taken from the
    blob its `measured-rev.json` records for the path, else from the worktree). Peer dirt present at
    stage, or added after the measure, counts. False when the run records no baseline blob for the
    path, the path is untracked at HEAD, or a side is unreadable: nothing measured, nothing held.
    Zero spawns; never raises.

    `records` is the caller's per-run memo: the manifest and measured record are each read into it
    on first need, so a scan over many paths reads each file once."""
    try:
        from coordinator_core.git import git_objects
        from coordinator_core.git.git_dir import resolve_git_common_dir
        from coordinator_core.ops.dispatch_emit import halted_hunk_attribution, kept_work, landing_integrity, own_hunk_stage
        from coordinator_core.ops.dispatch_emit.land_run import _hunk_blocks, _own_hunks

        if "manifest" not in records:
            records["manifest"] = halted_hunk_attribution._manifest(root, run_id)
        with halted_hunk_attribution.pinned_manifest(root, run_id, records["manifest"]):
            base_blob = (halted_hunk_attribution._baseline(root, run_id) or {}).get(path)
        diff = own_hunk_stage.read_diff(root, [path]).get(path)
        if not base_blob or diff is None:
            return False
        content = (root / path).read_bytes()
        if "measured" not in records:
            records["measured"] = landing_integrity._measured_record(root, run_id) or {}
        blobs = records["measured"].get("blobs")
        measured = blobs.get(path) if isinstance(blobs, dict) else None
        recorded = content
        if isinstance(measured, str):
            obj = git_objects.read_object(resolve_git_common_dir(root), measured)
            if obj is None:
                return False
            recorded = obj[1]
        own = _own_hunks(root, path, base_blob, recorded)
        form = kept_work.checkin_form(root, path, content)
        if own is None or form is None:
            return False
        total = _hunk_blocks(diff.head_bytes.splitlines(keepends=True), form.splitlines(keepends=True))
        return bool(total - own)
    except Exception:  # noqa: BLE001 -- unmeasurable: no foreign-hunk hold
        return False


def _unresolved_out_of_ask(text: str) -> list:
    """`(label, naming_text, arm)` for each unresolved findings-ledger row (status not applied or
    em-rejected; a row with no explicit status is unresolved): one carrying the structured
    `out_of_ask: true` marker (arm `out-of-ask`), else one whose `severity` canonicalises to P0
    (arm `critical`), else any other (arm `foreign-hunks`, which `_scan_holds` keeps only for a path
    `_carries_foreign_hunks` measures). Prose is never read."""
    from coordinator_core.ops.review_findings_ledger import LedgerError, _parse_ledger_rows
    from coordinator_core.ops.review_mint.wave_bookkeeping import _canonical_severity

    try:
        rows = _parse_ledger_rows(text) or []
    except LedgerError:
        return []
    out = []
    for row in rows:
        if row.get("status") in _RESOLVED:
            continue
        if row.get("out_of_ask") is True:
            arm = _ARM_OUT_OF_ASK
        elif _canonical_severity(row.get("severity")) == "P0":
            arm = _ARM_CRITICAL
        else:
            arm = _ARM_FOREIGN_HUNKS
        files = row.get("files") if isinstance(row.get("files"), list) else [row.get("file")]
        named = " ".join(str(f) for f in files if isinstance(f, str))
        label = str(row.get("summary") or row.get("title") or row.get("id") or arm)
        out.append((label, named, arm))
    return out


_CONFORMED = frozenset({"met", "n/a", "na"})


def _unmet_conformance(text: str) -> list:
    """`(label, naming_text)` for each `brief_conformance` row of a sidecar whose `status`/`verdict` is
    not met and which names a file: through `file`/`files`, else the `<path>:` head of `file_line`
    (the reviewer row schema) or `evidence`.
    No other field is read."""
    import yaml

    from coordinator_core.frontmatter.primitives import split_frontmatter
    from coordinator_core.ops.review_mint.wave_bookkeeping import _brief_conformance_rows

    split = split_frontmatter(text.replace("\r\n", "\n"))
    fm = (yaml.safe_load(split.fm_text) or {}) if split else {}
    out = []
    for row in _brief_conformance_rows(fm if isinstance(fm, dict) else {}, text):
        if str(row.get("status") or row.get("verdict") or "").lower() in _CONFORMED:
            continue
        files = row.get("files") if isinstance(row.get("files"), list) else [row.get("file")]
        named = [f for f in files if isinstance(f, str) and f]
        for key in ("file_line", "evidence"):
            if named or not isinstance(row.get(key), str):
                continue
            head = row[key].partition(":")[0].strip()
            if head and not any(c.isspace() for c in head):
                named.append(head)
        label = row.get("item") or row.get("brief_item") or row.get("requirement_id") or row.get("requirement")
        out.extend((str(label or "brief-conformance"), path) for path in named)
    return out


def _final_tree_met_rows(root: Path, record_rel: str, plan_id: object) -> tuple[set[str], set[str]]:
    from coordinator_core.ops.dispatch_emit.verdict_supersession import criterion_at_current_bytes

    try:
        criterion = criterion_at_current_bytes(root, record_rel, plan_id)
    except (OSError, TypeError, ValueError):
        return set(), set()
    if criterion is None or not isinstance(rows := criterion.get("register_rows"), list):
        return set(), set()
    met = {
        row["id"] for row in rows
        if isinstance(row, dict) and isinstance(row.get("id"), str) and row.get("status") == "met"
    }
    return met, {entry["path"] for entry in criterion["judged_files"]}


def _edited_since_review(root: Path, prep_rel: object, path: str) -> bool:
    """True only when the review's pre-review snapshot holds `path` and the file on disk now
    hashes differently (EOL-folded). No snapshot, no entry or an unreadable side is False."""
    import json

    from coordinator_core.git.content_hash import eol_folded_sha256
    from coordinator_core.ops.pre_review_dir import pre_review_dir

    suffix = ".review-prep.md"
    if not isinstance(prep_rel, str) or not prep_rel.endswith(suffix):
        return False
    prep = root / prep_rel
    try:
        if root.resolve() not in prep.resolve().parents:
            return False
        snap = pre_review_dir(prep.parent, prep.name[: -len(suffix)])
        blob_name = json.loads((snap / "manifest.json").read_text(encoding="utf-8"))["files"][path]
        if not isinstance(blob_name, str) or not blob_name or "/" in blob_name or "\\" in blob_name or blob_name.startswith("."):
            return False
        reviewed = (snap / blob_name).read_bytes()
        current = (root / path).read_bytes()
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False
    return eol_folded_sha256(reviewed) != eol_folded_sha256(current)


def landing_holds(
    worktree_root: Path, session_id: Optional[str], run_id: str, plan_path: Optional[str],
    all_paths: Sequence[str], deleted_paths: Sequence[str], chunk_declared: Iterable[str],
    own_declared: Iterable[str], own_seniority: Optional[tuple],
    ledger_conflicts: Sequence[str] = (),
) -> dict:
    """`{path: holding run id}` the landing must withhold: paths a halted peer withholds, plus paths a
    reviewer's unresolved out-of-ask finding, unresolved critical finding or a ledger conflict
    (`ledger_conflicts`, each string naming a landing path) names while a peer co-declares them. A
    critical or conflict path is held only while a foreign hunk is attributed to it or a peer
    co-declares it; an out-of-ask path is held regardless. A declared path in any of these sets is
    released when `landable_under_hold` can carry it (the peer's hunks are absent, or this run's own
    hunks split off as a settled blob; a reviewer- or conflict-named path only through the split), and
    a deleted path or an unreadable halt record releases the hold. Every provenance pass of one call
    shares one `hunk_provenance.RunInvariants`."""
    from coordinator_core.ops.dispatch_emit import hunk_provenance

    with hunk_provenance.invariants_scope(worktree_root, run_id):
        return _landing_holds(
            worktree_root, session_id, run_id, plan_path, all_paths, deleted_paths, chunk_declared,
            own_declared, own_seniority, ledger_conflicts,
        )


def unchanged_declared(root: Path, paths: Iterable[str]) -> set:
    """The members of ``paths`` whose worktree blob equals the blob HEAD holds: a declared write the run did
    not change carries nothing to land, so no hold on it applies. A path that is absent from HEAD, absent or
    unreadable in the worktree, or whose bytes differ is not in the result; any read failure answers none."""
    wanted = sorted({_norm(p) for p in paths if p})
    if not wanted:
        return set()
    try:
        from coordinator_core.git import git_state
        from coordinator_core.ops.dispatch_emit import kept_work

        head = git_state.head_blobs(root, wanted)
        out: set = set()
        for rel in wanted:
            entry = head.get(rel)
            target = Path(root) / rel
            if not entry or not target.is_file():
                continue
            form = kept_work.checkin_form(root, rel, target.read_bytes())
            if form is not None and _git_blob_sha(form) == entry[1]:
                out.add(rel)
        return out
    except Exception:  # noqa: BLE001 -- no proof the blob is unchanged: the path stays a candidate
        return set()


def _landing_holds(
    worktree_root: Path, session_id: Optional[str], run_id: str, plan_path: Optional[str],
    all_paths: Sequence[str], deleted_paths: Sequence[str], chunk_declared: Iterable[str],
    own_declared: Iterable[str], own_seniority: Optional[tuple],
    ledger_conflicts: Sequence[str],
) -> dict:
    from coordinator_core.ops.dispatch_emit import hunk_provenance
    from coordinator_core.ops.dispatch_emit.land_run import UNREADABLE_HALT_RECORD, foreign_halted_withheld
    from coordinator_core.ops.workflow_fire.finalizer import review_owner
    from coordinator_core.session.core import resolve_session_id

    declared = set(chunk_declared)
    unchanged = unchanged_declared(worktree_root, [p for p in all_paths if p in declared and p not in deleted_paths])
    if unchanged:
        all_paths = [p for p in all_paths if p not in unchanged]
    held = foreign_halted_withheld(worktree_root, run_id, plan_path, [*all_paths, *deleted_paths])
    unknown = sorted(p for p, h in held.items() if h == UNREADABLE_HALT_RECORD)
    for p in unknown:  # a live holder found below names the path; an unknown one holds it at the end
        del held[p]
    oa_stems: dict = {}
    needs_foreign_hunk: set = set()
    unconditional: set = set()
    for p, stem, _label, arm in _scan_holds(
        worktree_root, review_owner(session_id) or resolve_session_id(), run_id, all_paths,
    ):
        oa_stems.setdefault(p, stem)
        (needs_foreign_hunk if arm == _ARM_CRITICAL else unconditional).add(p)
    for p in _conflict_paths(ledger_conflicts, all_paths):
        oa_stems.setdefault(p, LEDGER_CONFLICT_STEM)
        needs_foreign_hunk.add(p)
    needs_foreign_hunk -= unconditional
    oa_paths = sorted(set(oa_stems) - set(held))
    if oa_paths:
        held.update(co_declared_peer_holds(
            worktree_root, run_id, oa_paths, own_declared, own_plan=plan_path, minted_before=own_seniority,
        ))
        unheld = [p for p in oa_paths if p not in held]
        attributed = _attributed_owners(worktree_root, run_id, plan_path, unheld)
        for p in unheld:
            if attributed.get(p):
                held[p] = attributed[p]
            elif p not in needs_foreign_hunk:
                held[p] = oa_stems[p]
    live_held = _live_sibling_holds(
        worktree_root, run_id, plan_path,
        [p for p in all_paths if p in declared and p not in held and p not in deleted_paths],
        own_declared, own_seniority,
    )
    held.update(live_held)
    co_tenant = _co_tenant_holds(
        worktree_root, run_id,
        [p for p in all_paths if p in declared and p not in held and p not in deleted_paths],
    )
    for p, (owner, _state) in co_tenant.items():
        held[p] = owner or CO_TENANT_HUNKS_UNATTRIBUTED
    declared_held = {p: h for p, h in held.items() if p in declared and p not in live_held}
    if declared_held:
        carried = hunk_provenance.landable_under_hold(
            worktree_root, run_id, plan_path,
            {p: h for p, h in declared_held.items() if p not in deleted_paths},
            split_only=frozenset(oa_paths) | frozenset(co_tenant),
        )
        for p in declared_held:
            if p in carried or p in deleted_paths:
                del held[p]
    for p in [p for p in co_tenant if p in held]:
        owner, state = co_tenant[p]
        if state == "live" and _sequence_behind(worktree_root, run_id, owner, p):
            held[p] = owner
        else:
            held[p] = co_tenant_unattributed_message(worktree_root, p, owner)
    # The checks above never name a run with a damaged marker and no token, so its unknown hold stands.
    for p in unknown:
        held.setdefault(p, UNREADABLE_HALT_RECORD)
    return held


def co_tenant_unattributed_message(root: Path, path: str, owner: str) -> str:
    """The withhold reason of a path whose bytes carry a co-tenant run's hunks that cannot be separated
    from this run's (provenance kind `CO_TENANT_HUNKS_UNATTRIBUTED`; it never refuses a landing)."""
    who = f"run {owner}" if owner else "another run"
    return (
        f"{CO_TENANT_HUNKS_UNATTRIBUTED}: {who} holds uncommitted hunks on {path}; "
        f"hand-land check: coordinator/bin/landed-tree-test-verify.py --repo {root} --paths {path}"
    )


def _typed_print_owners(root: Path, run_id: str) -> dict:
    """`{path: owner run id}` for each typed `co_tenant` entry of the run's withheld print (owner `""` when
    the entry names none). Empty on a missing or unreadable print."""
    try:
        import json

        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
        from coordinator_core.ops.dispatch_emit.write_baseline import WITHHELD_PRINTS_FILE

        data = json.loads((record_dir(root, run_id) / WITHHELD_PRINTS_FILE).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 -- no readable print: no typed entry
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        _norm(p): str(v.get("owner") or "") for p, v in data.items()
        if isinstance(v, dict) and v.get("kind") == "co_tenant"
    }


def _carries_other_hunks(root: Path, run_id: str, path: str, owner: str) -> bool:
    """True when the worktree bytes of `path` (checkin form) differ from the blob of HEAD plus only this
    run's own hunks (`run_hunk_claims.own_hunks` over `own_hunk_stage.own_blob`), or when that blob cannot be
    built (no HEAD side, no attributable own hunk, an unreadable side): unknown carries. No spawn."""
    try:
        from coordinator_core.ops.dispatch_emit import kept_work, own_hunk_stage, run_hunk_claims

        diff = own_hunk_stage.read_diff(root, [path]).get(_norm(path))
        if diff is None:
            return True
        split = run_hunk_claims.own_hunks(
            root, run_id, path, list(diff.hunks), {owner: False} if owner else {}, head_blob=diff.head_sha,
        )
        if not split.own:
            return True
        form = kept_work.checkin_form(root, path, (root / path).read_bytes())
        if form is None:
            return True
        return own_hunk_stage.own_blob(root, path, diff.head_bytes, split.own) != kept_work.blob_sha(form)
    except Exception:  # noqa: BLE001 -- unmeasurable: the path carries
        return True


def _co_tenant_holds(root: Path, run_id: str, paths: Sequence[str]) -> dict:
    """`{path: (owner run id, owner state)}` for each of `paths` whose withheld print is typed `co_tenant`
    or which `co_tenant_owner.owner_of` gives to another run, while the bytes carry hunks beyond the run's
    own-hunk blob. The state is `owner_of`'s ("live") or None when only the print names the owner. A halted
    run is never an owner (`owner_of` is live-only; a typed print naming a non-live owner is skipped), and a
    halted landing run holds nothing here (two halted runs land a path whole). Never raises."""
    if not paths:
        return {}
    try:
        from coordinator_core.ops import warp_run_deliverable
        from coordinator_core.ops.dispatch_emit import co_tenant_owner, run_token

        if warp_run_deliverable._halted(root, run_id):
            return {}
        typed = _typed_print_owners(root, run_id)
        out: dict = {}
        for p in paths:
            try:
                found = co_tenant_owner.owner_of(root, p, exclude_run_id=run_id)
            except Exception:  # noqa: BLE001 -- no nameable owner
                found = {"run_id": None, "state": None}
            named = found.get("run_id")
            typed_owner = typed.get(p)
            if not named and (typed_owner is None or (typed_owner and not run_token.is_live(root, typed_owner))):
                continue
            owner = named or typed_owner or ""
            if _carries_other_hunks(root, run_id, p, owner):
                out[p] = (owner, found.get("state") if named else None)
        return out
    except Exception:  # noqa: BLE001 -- a hold that cannot be computed adds none
        return {}


def _sequence_behind(root: Path, run_id: str, owner: str, path: str) -> bool:
    """Park `run_id` behind the live `owner` of `path` through `co_tenant_owner._park_behind` (the stage-wait
    record the owner's run-token consume wakes). False when the park is refused; never raises."""
    try:
        from types import SimpleNamespace

        from coordinator_core.ops.dispatch_emit import co_tenant_owner

        return bool(co_tenant_owner._park_behind(root, run_id, owner, SimpleNamespace(peer=path)))
    except Exception:  # noqa: BLE001 -- no park: the path is withheld as unattributed
        return False


def _conflict_paths(conflicts: Sequence[str], landing_paths: Iterable[str]) -> list:
    """Each landing path a ledger conflict string names, by path or by a basename unique within
    `landing_paths`. Sorted."""
    paths = sorted({_norm(p) for p in landing_paths if p} - {""})
    names = [p.rpartition("/")[2] for p in paths]
    return sorted({
        path for text in conflicts if isinstance(text, str) for path, name in zip(paths, names)
        if _names_path(text, path, names.count(name) == 1)
    })


def _live_sibling_holds(
    root: Path, run_id: str, plan_path: Optional[str], paths: Sequence[str],
    own_declared: Iterable[str], own_seniority: Optional[tuple],
) -> dict:
    """`{path: live sibling run id}` for each of `paths` a live sibling declares (stage manifest, index
    or plan-spine `writes`, read by `co_declared_peer_holds`) while the path's worktree bytes carry a
    hunk this run did not produce (`unproduced_hunks` attributed it; unreadable provenance holds
    nothing here). A path with no foreign hunk is not held. A foreign hunk no sibling declares is held
    under the owner `unproduced_hunks` names (`hunk_provenance.UNKNOWN_OWNER` for an undeclared peer).
    A halted or launcher-gone owner (`hunk_provenance._non_live`) holds nothing here: halted holders
    are `foreign_halted_withheld`'s. Never raises."""
    if not paths:
        return {}
    try:
        from coordinator_core.ops.dispatch_emit import hunk_provenance

        candidates: dict = {}
        for path, holder in co_declared_peer_holds(
            root, run_id, paths, own_declared, own_plan=plan_path, minted_before=own_seniority,
        ):
            if holder != UNREADABLE_PEER_CLAIMS and not hunk_provenance._non_live(root, holder):
                candidates.setdefault(path, holder)
        found = {
            f.path: _detail_owner(f.detail) for f in hunk_provenance.unproduced_hunks(
                root, run_id, list(paths), own_plan=plan_path, advisories=[],
            )
            if f.detail.startswith("committed lines")  # attributed foreign hunks; unreadable provenance is the integrity gate's
        }
        held = {p: h for p, h in candidates.items() if p in found}
        for path, owner in found.items():
            if path not in held and path not in candidates and owner and not hunk_provenance._non_live(root, owner):
                held[path] = owner
        orphaned = [
            p for p, owner in found.items()
            if p not in held and owner and owner != hunk_provenance.UNKNOWN_OWNER and hunk_provenance._non_live(root, owner)
        ]
        if orphaned:  # a halted owner's hunk: its live refire declaring the path holds it (junior or not)
            for path, holder in co_declared_peer_holds(
                root, run_id, orphaned, own_declared, own_plan=plan_path, minted_before=None,
            ):
                if holder != UNREADABLE_PEER_CLAIMS and not hunk_provenance._non_live(root, holder):
                    held.setdefault(path, holder)
        return held
    except Exception:  # noqa: BLE001 -- a hold that cannot be computed adds none
        return {}


def _detail_owner(detail: str) -> str:
    """The run named by an `unproduced_hunks` "committed lines ...; probable owner X" detail, else ''."""
    return detail.rpartition("probable owner ")[2].strip() if "probable owner " in detail else ""


def _attributed_owners(root: Path, run_id: str, plan_path: Optional[str], paths: Sequence[str]) -> dict:
    """`{path: owner}` for each of `paths` whose foreign hunk `unproduced_hunks` attributes to a named run
    (never `UNKNOWN_OWNER`). Never raises; unattributable paths are absent."""
    if not paths:
        return {}
    try:
        from coordinator_core.ops.dispatch_emit import hunk_provenance

        out: dict = {}
        for f in hunk_provenance.unproduced_hunks(root, run_id, list(paths), own_plan=plan_path, advisories=[]):
            owner = _detail_owner(f.detail) if f.detail.startswith("committed lines") else ""
            if owner and owner != hunk_provenance.UNKNOWN_OWNER:
                out[f.path] = owner
        return out
    except Exception:  # noqa: BLE001 -- no attribution: the reviewer stem names the hold
        return {}


def out_of_ask_holds(
    worktree_root: Path, session_id: str, run_id: str, landing_paths: Iterable[str],
) -> list:
    """`[(path, sidecar_stem, label)]` for each landing path an unresolved `out_of_ask: true` ledger
    row, a critical (P0) ledger row or an unmet `brief_conformance` row in one of the run's integrated
    wave sidecars names in `file`/`files`, by path or by a basename unique within `landing_paths`.
    Sorted by path. Never raises."""
    return sorted({h[:3] for h in _scan_holds(worktree_root, session_id, run_id, landing_paths)})


def _scan_holds(
    worktree_root: Path, session_id: str, run_id: str, landing_paths: Iterable[str],
) -> list:
    """`[(path, stem, label, arm)]` behind `out_of_ask_holds`; `arm` is why the row holds the path."""
    root = Path(worktree_root)
    paths = sorted({_norm(p) for p in landing_paths if p} - {""})
    if not paths or not session_id:
        return []
    try:
        import yaml

        from coordinator_core.frontmatter.primitives import split_frontmatter
        from coordinator_core.ops.review_mint.wave_bookkeeping import review_wave_bookkeeping_stem

        share = root / ".coordinator-local" / "subagent-share" / session_id
        record_path = share / f"{review_wave_bookkeeping_stem(run_id, None)}.md"
        record_rel = record_path.relative_to(root).as_posix()
        record = record_path.read_text(encoding="utf-8")
        split = split_frontmatter(record.replace("\r\n", "\n"))
        fm = (yaml.safe_load(split.fm_text) or {}) if split else {}
        stems = fm.get("integrated_from") if isinstance(fm, dict) else None
        if not isinstance(stems, list):
            return []
        names = [p.rpartition("/")[2] for p in paths]
        holds = set()
        foreign: dict = {}
        records: dict = {}
        edited: dict[str, bool] = {}
        final_tree: Optional[tuple[set[str], set[str]]] = None
        for stem in (s for s in stems if isinstance(s, str) and s):
            land_deadline.check("peer_hunk_gate.out_of_ask_holds")
            try:
                text = (share / f"{stem}.md").read_text(encoding="utf-8")
            except OSError:
                continue
            rows = (
                *_unresolved_out_of_ask(text),
                *((label, named, _ARM_CONFORMANCE) for label, named in _unmet_conformance(text)),
            )
            for label, named, arm in rows:
                for path, name in zip(paths, names):
                    if not _names_path(named, path, names.count(name) == 1):
                        continue
                    if arm == _ARM_CONFORMANCE:
                        if path not in edited:
                            edited[path] = _edited_since_review(root, fm.get("prep_sidecar"), path)
                        if edited[path]:
                            if final_tree is None:
                                final_tree = _final_tree_met_rows(root, record_rel, fm.get("plan_id"))
                            if label in final_tree[0] and path in final_tree[1]:
                                continue
                    if arm == _ARM_FOREIGN_HUNKS:
                        if path not in foreign:
                            foreign[path] = _carries_foreign_hunks(root, run_id, path, records)
                        if not foreign[path]:
                            continue
                    holds.add((path, stem, label, arm))
    except Exception:  # noqa: BLE001 -- record unknown: hold nothing
        return []
    return sorted(holds)


def refusal_message(
    holds: Iterable[tuple], run_id: str, root: Optional[Path] = None, overlaps: Optional[dict] = None,
) -> str:
    """The refusal text for `(path, sibling_run_id)` holds: names every sibling run, and the
    withhold and peer-commits routes (`peer_claim_contract.refusal` wording). With `root`, each
    halted holder also gets its `halted_hold_release.release_calls`. `overlaps` (`split_own_hunks`)
    adds, per path, each foreign hunk sharing lines with this run's hunk and its owning run."""
    from coordinator_core.ops.dispatch_emit import peer_claim_contract

    pairs = list(holds)
    message, _fields = peer_claim_contract.refusal(
        [(p, f"run {s}") for p, s in pairs], run_id,
    )
    text = f"{PEER_HUNKS_CO_DECLARED}: {message}"
    for path in sorted(overlaps or {}):
        named = ", ".join(f"run {r} {h}" for r, h in overlaps[path])
        text += f" Overlap on {path}: your hunk shares lines with {named}."
    if root is None:
        return text
    try:
        from coordinator_core.ops import warp_run_deliverable
        from coordinator_core.ops.dispatch_emit import halted_hold_release

        for holder in sorted({s for _p, s in pairs}):
            if warp_run_deliverable._halted(Path(root), holder):
                calls = "; ".join(halted_hold_release.release_calls(Path(root), holder))
                text += f" Release run {holder}: {calls}."
                withheld = halted_hold_release.held_paths(Path(root), holder, run_id)
                mutual = sorted({p for p, s in pairs if s == holder and _norm(p) in {_norm(w) for w in withheld}})
                if mutual:
                    text += (
                        f" Mutual hold: run {holder} withholds {', '.join(mutual)} against this run too."
                        " Neither run is superseded: land the path whole in one commit (the tree blob, which"
                        " carries both runs' hunks), then call dispatch.record_halted_run_landed"
                        f" {{run_id: {holder}, sha: <that commit>}}."
                    )
    except Exception:  # noqa: BLE001 -- release wording unknown: the base refusal stands
        return text
    try:
        from coordinator_core.ops.dispatch_emit import foreign_hunks

        for path, holder, headers, attributed in foreign_hunks.foreign_hunks(Path(root), pairs):
            more = max(getattr(headers, "total", len(headers)) - len(headers), 0)
            tail = f" (+{more} more)" if more else ""
            label = (
                f"Foreign hunks in run {holder}'s kept blob: {path}" if attributed
                else f"Uncommitted hunks on {path} (held by run {holder}; may include your own):"
            )
            text += f" {label} {' '.join(headers)}{tail}."
    except Exception:  # noqa: BLE001 -- hunk naming unknown: the base refusal stands
        pass
    return text
