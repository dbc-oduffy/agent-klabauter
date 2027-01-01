"""Which run owns a peer-dirty path a run's clean export needs, and what the needing run does about it.

`owner_of` reads the live-run index (fallback `live_run_writes.live_footprints`) and names only a live run;
`peer_hunk_runs` also reads the halted-withheld index, for attribution. `resolve` parks the needing run
behind a live owner through `stage_wait.park` (the owner's `run_token.consume`/`discard` wakes it) or
returns the typed cause when no live run holds the path. In-process reads only: no spawn, no poll.
"""

from __future__ import annotations

import bisect
import json
import os
import re
import time
from pathlib import Path, PurePosixPath
from typing import Callable, Mapping, Optional

from coordinator_core.ops.dispatch_emit import ask_contract, closure_recovery, co_tenant_cycle, co_tenant_kept, halted_run, halted_withheld_index, live_run_index, live_run_writes, run_lineage, run_token, stage_wait, staged_stall
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

PARKED = "co-tenant-wait"
CAUSE_TYPED = "co_tenant_dependency"
CAUSE_CYCLE = co_tenant_cycle.CAUSE_CYCLE
CAUSE_OWN_DELTA = "own_delta"
CAUSE_OWN_FOOTPRINT_UNWRITTEN = "own_footprint_unwritten"
CAUSE_COLLECT_AT_HEAD = "collect_at_head"
CAUSE_EXCLUDE_IMPORTER = "exclude_importer"
_INDEX_DEADLINE_MS = 150.0


def _norm(path: str) -> str:
    return live_run_writes._norm_s(path)


def _live_footprints(root: Path, exclude_run_id: str) -> Mapping[str, Optional[frozenset]]:
    from coordinator_core.git import call_io_scope

    return call_io_scope.memo("live-footprints", f"{root}\0{exclude_run_id}", lambda: _snapshotted(root, lambda: _read_live_footprints(root, exclude_run_id)))


def _snapshotted(root: Path, read: Callable[[], object]) -> object:
    """Run `read` with the token listing shared across every co-tenant read of this call (one listing per root)."""
    from coordinator_core.git import call_io_scope

    with run_token.listing_snapshot(call_io_scope.memo("token-listing", str(root), dict)):
        return read()


def _read_live_footprints(root: Path, exclude_run_id: str) -> Mapping[str, Optional[frozenset]]:
    index = live_run_index.read(root, _INDEX_DEADLINE_MS, exclude_run_id=exclude_run_id)
    if index is live_run_index.MISSING or index is live_run_index.STALLED:
        return live_run_writes.live_footprints(root, exclude_run_id=exclude_run_id)
    return index


def _resumed_footprints(root: Path, exclude_run_id: str, known: Mapping[str, Optional[frozenset]]) -> dict:
    """trap: `live_footprints` drops a run whose marker reads `resumed`, yet a fresh token under that id is the run executing again with its writes uncommitted. `{run_id: footprint}` of those runs."""
    from coordinator_core.git import call_io_scope

    every = call_io_scope.memo("resumed-footprints", str(root), lambda: _snapshotted(root, lambda: _all_resumed_footprints(root)))
    return {rid: fp for rid, fp in every.items() if rid != exclude_run_id and rid not in known}


def _all_resumed_footprints(root: Path) -> dict:
    """`{run_id: footprint}` of every live-token run whose marker reads `resumed`, or reads `halted`/`superseded` while live evidence says the run holds (`holder_liveness`); one token listing and one marker/manifest read per run, plus the fire, submission and launch dir reads of `holder_liveness` for each halted or superseded run."""
    out: dict = {}
    for record in run_token.live_records(root):
        rid = record["run_id"]
        try:
            marker = halted_run.read_strict(record_dir(root, rid))
        except (ValueError, OSError):
            continue
        status = marker.get("status") if marker else None
        if status == halted_run.STATUS_RESUMED or (
            status in (halted_run.STATUS_HALTED, halted_run.STATUS_SUPERSEDED) and holder_liveness(root, rid) != NOT_LIVE
        ):
            try:
                manifest = json.loads((record_dir(root, rid) / "manifest.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(manifest, dict):
                out[rid] = live_run_writes.manifest_footprint(manifest)
    return out


def _halted_marker(root: Path, run_id: str) -> Optional[dict]:
    try:
        marker = halted_run.read_strict(record_dir(root, run_id))
    except (ValueError, OSError):
        return None
    return marker if marker and marker.get("status") in (halted_run.STATUS_HALTED, halted_run.STATUS_SUPERSEDED) else None


NOT_LIVE = "not_live"
LIVE = "live"
INDETERMINATE = "indeterminate"
_HEARTBEAT_WINDOW_S = 600.0


def _workflow_executing(root: Path, run_id: str) -> bool:
    """Positive evidence the run's Workflow is executing: a pending or running headless fire with a live driver, or a launch record of this run's mint whose owner session has not exited. Never reads a halt marker or `last_activity_at`; False on any read failure, but True for a token record that could not be read: it names no launch to rule out."""
    try:
        from coordinator_core import warp_live

        if halted_run.fire_live(root, run_id):
            return True
        record = run_token._read_rec(root, run_id) or {}
        if run_token.is_unreadable(record):
            return True
        submission = warp_live._read_json(warp_live._submission_path(root, run_id)) or {}
        session = submission.get("session_id") or record.get("session_id")
        script = submission.get("script_path") or record.get("script_path")
        minted = record.get("minted_at")
        if not (isinstance(session, str) and session and isinstance(script, str) and script and isinstance(minted, (int, float))):
            return False
        if warp_live._owner_exited(session, float(minted)):
            return False
        return bool(warp_live._own_launch_ids(session, script, warp_live._launch_dirs(None), submission.get("tool_use_id"), float(minted)))
    except Exception:  # noqa: BLE001 -- an unreadable source is no positive evidence
        return False


def _recent_writes(root: Path, run_id: str) -> bool:
    """True when the run's edit journal, write prints or leg bindings changed inside the heartbeat window: a run started
    inside a launcher leaves no launch record of its own, and its legs may stamp no `last_activity_at` for that long."""
    from coordinator_core.ops.dispatch_emit import own_edit_journal, run_write_prints

    rdir = record_dir(root, run_id)
    for name in (own_edit_journal.JOURNAL_FILE, run_write_prints.PRINTS_FILE, run_write_prints.AGENT_RUNS_FILE):
        try:
            if time.time() - (rdir / name).stat().st_mtime < _HEARTBEAT_WINDOW_S:
                return True
        except OSError:
            continue
    return False


def _recent_heartbeat(root: Path, run_id: str) -> bool:
    """True when the run's run-stage record shows a `last_activity_at` inside the heartbeat window, a `staged` run wrote
    inside it (`_recent_writes`), or a non-`halted` stage has no stamp at all: weak evidence, which only turns a not-live verdict into indeterminate. A `staged` or
    `minted` stage whose stamp is past the window is no heartbeat (the engine itself reads it died_mid_stage): Mac
    c7b973 waited forever on a9c691, staged, launcherless and its producers dead."""
    from datetime import datetime, timezone

    stage = ask_contract.read_run_stage(root, run_id) or {}
    if stage.get("last_activity_at") is None and isinstance(stage.get("stage"), str) and stage["stage"] not in ("halted", "landed"):
        return True
    if stage.get("stage") == "staged" and _recent_writes(root, run_id):
        return True
    try:
        last = datetime.fromisoformat(str(stage.get("last_activity_at")).strip().replace("Z", "+00:00"))
    except ValueError:
        return False
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - last).total_seconds() < _HEARTBEAT_WINDOW_S


def holder_liveness(root: Path, run_id: str, *, fresh: bool = False) -> str:
    """`LIVE`, `NOT_LIVE` or `INDETERMINATE` for `run_id` as a path holder, from live evidence (a held run token, a live Workflow or fire, a heartbeat), never from `last_activity_at` or a halt marker alone. Inside a `call_io_scope` one probe per `(root, run_id)` serves every caller; `fresh=True` probes again (a recheck after a state change), outside a scope every call probes.

    A held token with an executing workflow is `LIVE` whatever a stale marker or stamp says. A held token with no halt marker, or one minted after the marker, is `LIVE`. A held token minted before a halt marker with no executing proof is `INDETERMINATE` on a recent heartbeat, else `NOT_LIVE`. No held token and no executing workflow is `NOT_LIVE`; an executing workflow with no held token is `INDETERMINATE`. Callers treat `INDETERMINATE` as a holder to wait on, never as "no live run holds"."""
    if fresh:
        return _probe_liveness(root, run_id)
    from coordinator_core.git import call_io_scope

    return call_io_scope.memo("holder-liveness", f"{root}\0{run_id}", lambda: _probe_liveness(root, run_id))


def producers_dead(root: Path, run_id: str) -> bool:
    """True only when every producer evidence of `run_id` is provably dead: no executing workflow or fire, no recent heartbeat, and death positively proven for the token's producer (the record's `launcher_pid` gone, or with no `launcher_pid` the record's `session_id` owner exited). A held token with no halt marker is not evidence of life here, so this reads a TaskStop-killed run as dead where `holder_liveness` reads it `LIVE`. No recorded pid and no session, or any read failure: False (absent proof is never dead)."""
    try:
        if _workflow_executing(root, run_id) or _recent_heartbeat(root, run_id):
            return False
        record = run_token._read_rec(root, run_id)
        if not isinstance(record, dict) or run_token.is_unreadable(record):
            return False
        pid = record.get("launcher_pid")
        if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
            from coordinator_core.session.core import pid_alive

            return not pid_alive(pid)
        session = record.get("session_id")
        if isinstance(session, str) and session:
            from coordinator_core import warp_live

            minted = record.get("minted_at")
            return bool(warp_live._owner_exited(session, float(minted) if isinstance(minted, (int, float)) else None))
        return False
    except Exception:  # noqa: BLE001 -- an unreadable record proves nothing dead
        return False


def _probe_liveness(root: Path, run_id: str) -> str:
    executing = _workflow_executing(root, run_id)
    if not run_token.is_live(root, run_id):
        return INDETERMINATE if executing else NOT_LIVE
    if executing or _halted_marker(root, run_id) is None:
        return LIVE
    record = run_token._read_rec(root, run_id) or {}
    if not run_token._predates_halt(root, record):
        return LIVE
    return INDETERMINATE if _recent_heartbeat(root, run_id) else NOT_LIVE


def _launcherless_halted(root: Path, run_id: str) -> bool:
    """A run with a live token and a written halt marker that nothing resumes (no launcher escrow, or a `superseded` or `staged_stall` marker): a wait behind it never wakes. A run whose Workflow is executing is never launcherless."""
    marker = _halted_marker(root, run_id)
    if marker is None or _workflow_executing(root, run_id):
        return False
    return (
        (run_token.escrowed(root, run_id) is None and not run_token.escrow_unknown(root, run_id))
        or marker.get("status") == halted_run.STATUS_SUPERSEDED
        or marker.get("halted") == staged_stall.HALT_STAGED_STALL
    )


def _proceeded_without(root: Path, run_id: str) -> frozenset:
    record = stage_wait.read(root, run_id) or {}
    held = record.get("proceeded_without")
    return frozenset(x for x in held if isinstance(x, str)) if isinstance(held, list) else frozenset()


def _withheld_by(root: Path, run_id: str) -> tuple:
    """The paths `run_id` left uncommitted at its halt: its marker's `run_artifacts.withheld` plus its index
    entry's paths. () with neither record, which `work_landed_at_head` reads as "withheld nothing known"
    (every dirty declared path then keeps the run unlanded)."""
    marker = _halted_marker(root, run_id) or {}
    withheld = (marker.get("run_artifacts") or {}).get("withheld")
    held = [p for p in withheld if isinstance(p, str)] if isinstance(withheld, (dict, list)) else []
    entry = halted_withheld_index.entries(root).get(run_id)
    return tuple(_norm(p) for p in (*held, *(entry.paths if entry else ())))


def work_landed_at_head(root: Path, run_id: str) -> bool:
    """True when the run's declared write set (`review_declared_paths` plus row `writes` of its manifest) holds
    at least one path that differs between the run's base and HEAD and is clean in the working tree, and every
    other declared path is clean too or dirty with a hunk the run did not withhold at its halt (a later run's
    dirt, never this run's own): its work is committed. Dirt on a path the run did withhold, or any dirt when
    the run's withheld set is unknown, keeps it unlanded. False on an unreadable manifest, no recorded
    base, an empty write set or any unreadable tree: nothing then proves the work landed. In-process object
    reads only; no spawn."""
    try:
        import json

        from coordinator_core.git.git_dir import resolve_git_common_dir
        from coordinator_core.git.git_objects import read_object
        from coordinator_core.git.git_state import _parse_tree_entries, head_sha
        from coordinator_core.ops.dispatch_emit import ask_fanout_contract
        from coordinator_core.ops.dispatch_emit.halted_run_landed import _clean_at_head, _manifest_write_set

        doc = json.loads((record_dir(root, run_id) / "manifest.json").read_text(encoding="utf-8"))
        paths = _manifest_write_set(doc)
        base = ask_fanout_contract.pinned_run_base(root, run_id, doc)
        head = head_sha(root)
        if not paths or not base or not head:
            return False
        common = resolve_git_common_dir(root)
        dirs: dict = {}

        def _dir(tree_sha: str) -> Optional[dict]:
            if tree_sha not in dirs:
                got = read_object(common, tree_sha)
                dirs[tree_sha] = _parse_tree_entries(got[1]) if got and got[0] == "tree" else None
            return dirs[tree_sha]

        clean = _clean_at_head(root, common, _dir, paths, head)
        held = _withheld_by(root, run_id)
        if any(p not in clean and (not held or _names(p, held)) for p in paths):
            return False
        return bool(clean - _clean_at_head(root, common, _dir, paths, base))
    except Exception:  # noqa: BLE001 -- an unreadable record proves nothing landed
        return False


_STAMP = re.compile(r"\d{8}T\d{6}")


def _later_runs(root: Path, run_id: str, sizing_rel: object) -> list:
    """Later runs of `run_id`'s sizing, oldest first: record dirs `warp-<sizing stem>-<stamp>-<hex>` or
    `ask-<stamp>-<sizing hex>` with a stamp past `run_id`'s. One directory listing; no spawn."""
    if not isinstance(sizing_rel, str) or not sizing_rel:
        return []
    rel = sizing_rel.replace("\\", "/")
    stem = PurePosixPath(rel).stem
    hexes = run_lineage.sizing_hexes([rel])
    mine = (_STAMP.findall(run_id) or [""])[-1]
    try:
        with os.scandir(record_dir(root, run_id).parent) as it:
            names = sorted(e.name for e in it)
    except (OSError, ValueError):
        return []
    out = []
    for name in names:
        stamp = (_STAMP.findall(name) or [""])[-1]
        if name == run_id or not stamp or stamp <= mine:
            continue
        if name.startswith(f"warp-{stem}-") or (name.startswith("ask-") and name.rsplit("-", 1)[-1] in hexes):
            out.append((stamp, name))
    return [name for _stamp, name in sorted(out)]


def landed_successor(root: Path, run_id: str, sizing_rel: object) -> Optional[str]:
    """A later run of `run_id`'s sizing whose run-stage reads `landed`, or reads `halted` with its work landed
    at HEAD (`work_landed_at_head`: a hand-landed run), else None. One stage read per later run."""
    for name in _later_runs(root, run_id, sizing_rel):
        stage = (ask_contract.read_run_stage(root, name) or {}).get("stage")
        if stage == "landed" or (stage == "halted" and work_landed_at_head(root, name)):
            return name
    return None


def _names(path: str, held: tuple) -> bool:
    """True when `held` (repo-relative paths) holds `path` itself or a directory containing it."""
    return bool(live_run_writes.overlaps([path], {"_": frozenset(held)}))


class _PathSet:
    """A path set indexed so `names(path)` answers `live_run_writes.overlaps([path], {"_": paths})` (equal, containing or contained) in O(depth)."""

    __slots__ = ("_paths", "_members", "_joined")

    def __init__(self, paths) -> None:
        self._paths = paths if isinstance(paths, (tuple, frozenset)) else tuple(paths)
        self._members = None
        self._joined = None

    @property
    def members(self) -> frozenset:
        if self._members is None:
            norm = live_run_writes._norm_s
            self._members = frozenset([norm(p) for p in self._paths if isinstance(p, str) and p])
        return self._members

    def names(self, path: str, parents: Optional[tuple] = None) -> bool:
        """`parents` is `path`'s `_ancestors_s` tuple when the caller asks many sets about one path."""
        members = self.members
        if path in members or not members.isdisjoint(live_run_writes._ancestors_s(path) if parents is None else parents):
            return True
        if path == ".":
            return bool(members)
        if self._joined is None:
            self._joined = "\0" + "\0".join(members)
        return f"\0{path}/" in self._joined


class _PeerState:
    """One landing's reads for `peer_hunk_runs`: live footprints, the halted index, kept sets, liveness and kin, each read once."""

    def __init__(self, root: Path, exclude_run_id: str) -> None:
        self.root = root
        self.exclude = exclude_run_id
        footprints = _live_footprints(root, exclude_run_id)
        self.live = {rid: _PathSet(fp) for rid, fp in footprints.items() if fp is not None}
        # trap: a by-path read of the index misses a run whose kept set is wider than its withheld paths.
        self._halted_entries = {
            rid: entry for rid, entry in halted_withheld_index.entries(root).items() if rid != exclude_run_id
        }
        self._by_member: Optional[dict] = None
        self._member_keys: list = []
        self.resumed = {
            rid: _PathSet(fp) for rid, fp in _resumed_footprints(root, exclude_run_id, footprints).items() if fp is not None
        }
        self._kept: dict = {}
        self._withheld: dict = {}
        self._alive: dict = {}
        self._kin: dict = {}
        self._landed: dict = {}

    def halted_naming(self, path: str, up: tuple) -> list:
        """`(run id, withheld set)` of each halted run whose paths or declared footprint equal, contain or sit under
        `path`, in run-id order. One member index over every halted entry, so a query touches the matching runs only."""
        if self._by_member is None:
            by_member: dict = {}
            for rid, entry in self._halted_entries.items():
                for p in (*entry.paths, *entry.declared):
                    if p:
                        by_member.setdefault(live_run_writes._norm_s(p) if p[0] == "/" else p, set()).add(rid)
            self._by_member = by_member
            self._member_keys = sorted(by_member)
        hit: set = set()
        for key in (path, *up):
            hit |= self._by_member.get(key, set())
        keys = self._member_keys
        lo = 0 if path == "." else bisect.bisect_left(keys, path + "/")
        hi = len(keys) if path == "." else bisect.bisect_left(keys, path + "0")
        for key in keys[lo:hi]:
            hit |= self._by_member[key]
        for rid in hit:
            if rid not in self._withheld:
                self._withheld[rid] = _PathSet(self._halted_entries[rid].paths)
        return [(rid, self._withheld[rid]) for rid in sorted(hit)]

    def landed(self, rid: str) -> bool:
        if rid not in self._landed:
            self._landed[rid] = closure_recovery.run_landed_sha(self.root, rid) is not None
        return self._landed[rid]

    def kept(self, rid: str) -> _PathSet:
        if rid not in self._kept:
            self._kept[rid] = _PathSet(co_tenant_kept.kept_paths(self.root, rid))
        return self._kept[rid]

    def alive(self, rid: str) -> bool:
        if rid not in self._alive:
            self._alive[rid] = run_token.is_live(self.root, rid)
        return self._alive[rid]

    def kin_of(self, named: set) -> set:
        fresh = sorted(rid for rid in named if rid not in self._kin)
        if fresh:
            kin = run_lineage.chain_kin(self.root, self.exclude, fresh)
            self._kin.update({rid: rid in kin for rid in fresh})
        return {rid for rid in named if self._kin[rid]}


def peer_hunk_runs(root: Path, path: str, *, exclude_run_id: str) -> tuple:
    """Other runs (live footprint, resumed and unlanded footprint, halted withheld or kept paths) whose records name `path`, chain kin dropped; attribution only, never a hold. Inside an open `call_io_scope` the live footprints, halted index, kept sets and kin are read once per landing, not per path."""
    return peer_hunk_runs_many(root, [path], exclude_run_id=exclude_run_id)[path]


def peer_hunk_runs_many(root: Path, paths, *, exclude_run_id: str) -> dict:
    """`{path as given: peer_hunk_runs(path)}` for every path in `paths`: the landing's peer state is resolved once and chain kin is read once for the union of named runs, so a landing asks one question however many paths it holds."""
    from coordinator_core.git import call_io_scope

    root = Path(root)
    given = list(dict.fromkeys(paths))
    # An answer is held for the scope, so a later per-path `peer_hunk_runs` is a lookup; a raise holds nothing.
    answered: dict = call_io_scope.memo("peer-hunk-named", f"{root}\0{exclude_run_id}", dict)
    asked = [p for p in given if p not in answered]
    if not asked:
        return {p: answered[p] for p in given}
    state = call_io_scope.memo("peer-hunk-state", f"{root}\0{exclude_run_id}", lambda: _snapshotted(root, lambda: _PeerState(root, exclude_run_id)))
    named_by: dict = {}
    for given_path in asked:
        path = _norm(given_path)
        up = tuple(live_run_writes._ancestors_s(path))
        named = {rid for rid, held in state.live.items() if rid != exclude_run_id and held.names(path, up) and state.alive(rid)}
        for rid, withheld in state.halted_naming(path, up):
            if withheld.names(path, up) or state.kept(rid).names(path, up):
                named.add(rid)
        named |= {rid for rid, held in state.resumed.items() if held.names(path) and state.alive(rid) and not state.landed(rid)}
        named_by[given_path] = named
    kin = state.kin_of(set().union(*named_by.values()))
    answered.update({path: tuple(sorted(rid for rid in named if rid not in kin)) for path, named in named_by.items()})
    return {p: answered[p] for p in given}


def owner_of(root: Path, path: str, *, exclude_run_id: str, include_waiting: bool = False) -> dict:
    """`{run_id, state}` of the live run holding `path` uncommitted (a run with a live token whose staged
    footprint names it), else `{run_id: None, state: None}`: a halted run holds nothing (`peer_hunk_runs`
    names it for attribution). `exclude_run_id`, its chain kin and a live run already parked behind
    `exclude_run_id` are never the owner, unless `include_waiting`: `resolve` keeps that run so the two-run
    wait cycle is named instead of read as no owner."""
    root = Path(root)
    return _snapshotted(root, lambda: _owner_of(root, path, exclude_run_id, include_waiting))  # type: ignore[return-value]


def _owner_of(root: Path, path: str, exclude_run_id: str, include_waiting: bool) -> dict:
    path = _norm(path)
    footprints = _live_footprints(root, exclude_run_id)
    live = live_run_writes.overlaps([path], footprints)
    if not live:
        live = live_run_writes.overlaps([path], _resumed_footprints(root, exclude_run_id, footprints))
    skipped = _proceeded_without(root, exclude_run_id)
    candidates = sorted(
        rid for rid in live
        if rid != exclude_run_id and rid not in skipped and run_token.is_live(root, rid)
        and (include_waiting or exclude_run_id not in ((stage_wait.read(root, rid) or {}).get("blockers") or ()))
    )
    candidates = [rid for rid in candidates if not _run_withholds_path(root, rid, path)]
    kin = run_lineage.chain_kin(root, exclude_run_id, candidates)
    for rid in candidates:
        if rid not in kin and not _unfired_orphan(root, rid):
            if _halted_marker(root, rid) is not None and holder_liveness(root, rid) == INDETERMINATE:
                return {"run_id": rid, "state": INDETERMINATE}
            return {"run_id": rid, "state": "live"}
    return {"run_id": None, "state": None}


def _run_withholds_path(root: Path, run_id: str, path: str) -> bool:
    """True when `run_id`'s withhold.jsonl names `path` or an ancestor of it: a withhold recorded after staging
    never reached the indexed footprint, and a withheld path is never held by its run. Unreadable: not withheld."""
    from coordinator_core.ops.dispatch_emit import run_withhold

    try:
        withheld = run_withhold.read([record_dir(root, run_id)])
    except Exception:  # noqa: BLE001 -- an unreadable withhold list keeps the hold
        return False
    return not live_run_writes.without_withheld([path], withheld)


def _unfired_orphan(root: Path, run_id: str) -> bool:
    """True for a live token that never fired past `blocker_check.UNFIRED_ORPHAN_BOUND_S`: it holds no path."""
    import time

    from coordinator_core.ops.dispatch_emit import blocker_check

    return blocker_check.unfired_orphan(root, run_id, time.time())


def _park_behind(root: Path, run_id: str, owner: str, exc) -> bool:
    """Park `run_id` behind a live or indeterminate `owner`; a halted owner (marker written, launcher or not) that `holder_liveness` reads not live holds nothing: no park."""
    if _halted_marker(root, owner) is not None and holder_liveness(root, owner) == NOT_LIVE:
        return False
    record = run_token._read_rec(root, run_id) or {}
    parked = stage_wait.park(
        root, run_id, [owner], [exc.peer],
        session_id=record.get("session_id") or "", sizing_rel=record.get("sizing_rel") or "", reason=PARKED,
    )
    if parked is None:
        return False
    if not run_token.is_live(root, owner) and holder_liveness(root, owner, fresh=True) == NOT_LIVE:
        stage_wait.clear(root, run_id)
        return False
    return True


def settle_waiters(root: Path, owner: str, now: float, notify: Callable[[str, str], object]) -> list:
    """After `owner` halts: run one `stranded_wait.sweep` and tell the session of each waiter parked behind `owner` what the engine did; the actions on `owner`."""
    from coordinator_core.ops.dispatch_emit import stranded_wait

    acts = [a for a in stranded_wait.sweep(Path(root), now) if a.get("owner") == owner]
    for act in acts:
        session = (stage_wait.read(Path(root), act["waiter"]) or {}).get("session_id")
        if isinstance(session, str) and session:
            notify(session, f"run {act['waiter']} waited behind {owner}, which halted: {_ACTION_TEXT.get(act['action'], act['action'])}")
    return acts


_ACTION_TEXT = {
    "owner-refire": "the engine spooled a refire of the owner and resumes this run after it (stranded-wait sweep)",
    "proceed-without-owner": "the engine released this run to proceed without the owner",
    "wake": "the owner no longer holds the path; the engine resumes this run",
    "attention": "the wait is held for a PM flag; remove the flag to proceed without the owner",
}


def _chain_run_ids(root: Path, run_id: str) -> list:
    from coordinator_core.ops.dispatch_emit.landing_integrity import _resumed_chain

    try:
        kin = [*_resumed_chain(root, run_id), *run_lineage.lineage_kin(root, run_id)]
    except Exception:  # noqa: BLE001 -- unreadable lineage: the run alone
        kin = []
    return [run_id, *dict.fromkeys(k for k in kin if k and k != run_id)]


def _record_blobs(root: Path, rid: str) -> dict:
    """`{path: frozenset(blobs)}` of `rid`'s kept.json and evicted.json; empty on any unreadable record."""
    from coordinator_core.ops.dispatch_emit import halt_tree_evict, kept_work

    out: dict = {}
    try:
        home = record_dir(root, rid)
        for path, blobs in kept_work.kept_fingerprints(home).items():
            out.setdefault(_norm(path), set()).update(blobs)
        for path, entry in halt_tree_evict._load(home).items():
            out.setdefault(_norm(path), set()).add(entry["blob"])
    except Exception:  # noqa: BLE001 -- unreadable record: it names no own path
        return {}
    return {p: frozenset(b) for p, b in out.items()}


def _own_chain(root: Path, run_id: str) -> dict:
    out: dict = {}
    for rid in _chain_run_ids(root, run_id):
        for path, blobs in _record_blobs(root, rid).items():
            out.setdefault(path, (rid, blobs))
    return out


def own_chain_paths(root: Path, run_id: str) -> dict:
    """`{path: (run id, blob)}` over kept.json and evicted.json of `run_id` and its `resumed_from` and same-sizing
    predecessors; the nearest run naming a path wins. A path kept under several blobs maps to the least one."""
    return {p: (rid, min(blobs)) for p, (rid, blobs) in _own_chain(Path(root), run_id).items() if blobs}


def _own_bytes_hold(root: Path, path: str, blobs: frozenset) -> bool:
    """True when `path` is absent, holds a recorded blob, or holds HEAD's blob; an unreadable file or HEAD is False."""
    from coordinator_core.git import git_state
    from coordinator_core.ops.dispatch_emit.kept_work import blob_sha

    try:
        data = (root / path).read_bytes()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    live = blob_sha(data)
    if live in blobs:
        return True
    try:
        head = git_state.head_blobs(root, [path]).get(path)
    except Exception:  # noqa: BLE001 -- unreadable HEAD proves nothing: foreign stays the closed answer
        return False
    return head is not None and head[1] == live


def _own_run_of(root: Path, run_id: str, peer: str) -> Optional[str]:
    held = _own_chain(root, run_id).get(_norm(peer))
    return held[0] if held and _own_bytes_hold(root, _norm(peer), held[1]) else None


def _is_test_helper(path: str) -> bool:
    """True for a path under a `tests`/`test` directory, a `test_*.py` or `*_test.py` file, or a `conftest.py`."""
    parts = PurePosixPath(_norm(path)).parts
    name = parts[-1] if parts else ""
    return (
        any(p in ("tests", "test") for p in parts[:-1])
        or name == "conftest.py" or (name.startswith("test_") and name.endswith(".py")) or name.endswith("_test.py")
    )


def _in_head(root: Path, path: str) -> Optional[bool]:
    """True when HEAD's tree holds `path`, False when it does not, None when HEAD is unreadable."""
    from coordinator_core.git import git_state

    try:
        return _norm(path) in git_state.head_blobs(root, [_norm(path)])
    except Exception:  # noqa: BLE001 -- unreadable HEAD proves nothing: the wait path stays the answer
        return None


def _test_helper_collect(root: Path, run_id: str, exc) -> Optional[dict]:
    """A needed `exc.peer` that is a test helper uncommitted in a live foreign run never parks the needer (a park
    on a test leg is what closes the wait cycle). It exists at HEAD -> `{cause: "collect_at_head", owner, ...}`:
    the clean overlay's HEAD blob is what collects. Absent at HEAD and `exc.importer` is itself held by a live
    foreign run -> `{cause: "exclude_importer", exclude: [importer], owner, ...}`. Else None."""
    if not _is_test_helper(exc.peer):
        return None
    found = owner_of(root, exc.peer, exclude_run_id=run_id, include_waiting=True)
    if not found["run_id"]:
        return None
    named = {"module": getattr(exc, "module", "") or "", "symbol": exc.symbol, "importer": exc.importer}
    present = _in_head(root, exc.peer)
    if present:
        return {"cause": CAUSE_COLLECT_AT_HEAD, "owner": found["run_id"], "collect": _norm(exc.peer), **named}
    if present is False and _is_test_helper(exc.importer) and owner_of(root, exc.importer, exclude_run_id=run_id, include_waiting=True)["run_id"]:
        return {"cause": CAUSE_EXCLUDE_IMPORTER, "owner": found["run_id"], "exclude": [_norm(exc.importer)], **named}
    return None


CAUSE_FOREIGN_UNTRACKED = "foreign_untracked"
CAUSE_FOREIGN_UNTRACKED_PARKED = "foreign_untracked_parked"


def _claim_index(root: Path, exclude_run_id: str) -> dict:
    """`{path: (run id, ...)}` of the paths other runs claim through their own-edits journal, write prints or, for a live or resumed run, its staged manifest footprint (never a halted run's withheld or declared set alone). The runs read are the live and resumed footprints and the halted-withheld index, chain kin of `exclude_run_id` dropped; no run directory is scanned."""
    from coordinator_core.ops.dispatch_emit import own_edit_journal, run_write_prints

    known = _live_footprints(root, exclude_run_id)
    resumed = _resumed_footprints(root, exclude_run_id, known)
    halted = {rid: entry for rid, entry in halted_withheld_index.entries(root).items() if rid != exclude_run_id}
    candidates = sorted({*known, *resumed, *halted} - {exclude_run_id})
    kin = run_lineage.chain_kin(root, exclude_run_id, candidates) if candidates else set()
    claims: dict = {}
    for rid in candidates:
        if rid in kin:
            continue
        held: set = set()
        try:
            held.update(own_edit_journal.entries(record_dir(root, rid)))
        except (OSError, ValueError):
            pass
        held.update(run_write_prints.read(root, rid) or {})
        footprint = known.get(rid) or resumed.get(rid)
        if footprint and (_halted_marker(root, rid) is None or holder_liveness(root, rid) != NOT_LIVE):
            held.update(footprint)
        for path in held:
            norm = _norm(path)
            if norm and not norm.startswith("scratch/"):
                claims.setdefault(norm, []).append(rid)
    return {p: tuple(rids) for p, rids in claims.items()}


def _own_claims(root: Path, run_id: str) -> frozenset:
    from coordinator_core.ops.dispatch_emit import own_edit_journal, run_write_prints

    held: set = set()
    try:
        held.update(own_edit_journal.entries(record_dir(root, run_id)))
    except (OSError, ValueError):
        pass
    held.update(run_write_prints.read(root, run_id) or {})
    return frozenset(_norm(p) for p in held)


def _claimants_of(root: Path, run_id: str, path: str) -> list:
    """Every run other than `run_id` and its kin whose own-edits journal, write prints or live/resumed manifest footprint claim `path`; [] when the records cannot be read."""
    try:
        return list(_claim_index(root, run_id).get(_norm(path), ()))
    except Exception:  # noqa: BLE001 -- an unreadable record names no claimant
        return []


def claimant_states(root: Path, run_ids) -> list:
    """`[{"run_id", "state"}]` for each of `run_ids`: `live` (`holder_liveness` is not `NOT_LIVE`), `held` (not live, halted marker written) or `parked` (not live, no halt marker)."""
    out: list = []
    for rid in run_ids:
        if holder_liveness(root, rid) != NOT_LIVE:
            state = "live"
        else:
            state = "held" if _halted_marker(root, rid) is not None else "parked"
        out.append({"run_id": rid, "state": state})
    return out


def foreign_untracked(root: Path, run_id: str, paths, *, own=()) -> dict:
    """`{path: {"owner": run id, "state": "live" | "parked", "cause": CAUSE_FOREIGN_UNTRACKED | CAUSE_FOREIGN_UNTRACKED_PARKED}}` for each of `paths` (node ids cut at `::`) that no git index tracks, that another run claims (own-edits journal, write prints or live/resumed manifest footprint) and that `run_id` never touched (its own journal, write prints and `own`). A claimant is `parked` when `holder_liveness` reads it `NOT_LIVE` (parked, halted or abandoned), else `live`; one live claimant makes the path `live`. {} when HEAD's index or the run records cannot be read: nothing is then excluded. In-process reads only. Opens a `call_io_scope` of its own when the caller has none, so the claim index and each holder's liveness are read once per scan, not once per path."""
    from coordinator_core.git import call_io_scope

    if call_io_scope.scope_open():
        return _foreign_untracked(root, run_id, paths, own=own)
    with call_io_scope.call_io_scope():
        return _foreign_untracked(root, run_id, paths, own=own)


def _foreign_untracked(root: Path, run_id: str, paths, *, own=()) -> dict:
    """The scan itself; `foreign_untracked` calls it inside a `call_io_scope`."""
    from coordinator_core.git import call_io_scope
    from coordinator_core.ops.dispatch_emit import test_reach

    root = Path(root)
    if not run_id:
        return {}

    def compute() -> dict:
        index = _snapshotted(root, lambda: _claim_index(root, run_id))
        if not index:
            raise LookupError("empty claim index is never memoized: a failed record read reads as no claim")
        return index  # type: ignore[return-value]

    try:
        claims = call_io_scope.memo("foreign-untracked-claims", f"{root}\0{run_id}", compute)
        tracked = test_reach._tracked(root)
        mine = _own_claims(root, run_id) | {_norm(p) for p in own}
    except Exception:  # noqa: BLE001 -- an unreadable record excludes nothing
        return {}
    out: dict = {}
    for raw in paths:
        path = _norm(str(raw).split("::", 1)[0])
        if not path or path in out or path in tracked or path in mine or path not in claims:
            continue
        live = [rid for rid in claims[path] if holder_liveness(root, rid) != NOT_LIVE]
        owner = (live or claims[path])[0]
        state = "live" if live else "parked"
        out[path] = {
            "owner": owner, "state": state,
            "cause": CAUSE_FOREIGN_UNTRACKED if live else CAUSE_FOREIGN_UNTRACKED_PARKED,
        }
    return out


def receipt_fields(found: Mapping[str, dict]) -> dict:
    """The receipt keys for a `foreign_untracked` result: `foreign_untracked` (live owner), `foreign_untracked_parked` (non-live owner) and `foreign_untracked_owners`; {} when `found` is empty."""
    if not found:
        return {}
    return {
        CAUSE_FOREIGN_UNTRACKED: sorted(p for p, v in found.items() if v["state"] == "live"),
        CAUSE_FOREIGN_UNTRACKED_PARKED: sorted(p for p, v in found.items() if v["state"] == "parked"),
        "foreign_untracked_owners": {p: v["owner"] for p, v in sorted(found.items())},
    }


def closure_remedy(run_id: str) -> str:
    """The `coordinator-invoke dispatch.land_run` call that lands `run_id` with the halted runs its own delta needs."""
    return "coordinator-invoke dispatch.land_run '" + json.dumps({"closure_of": run_id}) + "'"


def advised_writes(root: Path, run_id: str) -> frozenset:
    """Normalised `writes` of every dispatchable row of the run's plan that the run's own write set (`run_write_set_full`) does not already count: the paths the halt advises writing that no verify credit covers. Empty when the plan or manifest is unreadable (fail closed: nothing is admitted)."""
    from coordinator_core.frontmatter.body_blocks import LocateStatus
    from coordinator_core.ops.dispatch_emit import run_write_set
    from coordinator_core.ops.dispatch_emit.spine_read import NON_DISPATCHABLE_DISPOSITIONS, load_rows_memo, with_canonical_disposition

    try:
        base = record_dir(root, run_id)
        manifest = run_write_set._json_object(base / "manifest.json")
        plan_rel = run_write_set._plan_rel(root, manifest, run_write_set._sizing_rel(base)) if manifest is not None else None
        if not plan_rel:
            return frozenset()
        loaded = load_rows_memo((root / plan_rel).read_text(encoding="utf-8"))
        if loaded.status is not LocateStatus.LOCATED:
            return frozenset()
        from coordinator_core.ops.dispatch_emit import in_run_widen

        counted = frozenset(run_write_set.run_write_set_full(root, run_id, "")[0]) | frozenset(_norm(p) for p in in_run_widen.widened_paths(base))
        paths = set()
        for raw in loaded.rows:
            row = with_canonical_disposition(raw)
            if isinstance(row, dict) and row.get("disposition") not in NON_DISPATCHABLE_DISPOSITIONS:
                paths.update(_norm(w) for w in run_write_set._str_list(row.get("writes")))
        return frozenset(paths) - counted
    except Exception:  # noqa: BLE001 -- an unreadable plan advises nothing (fail closed)
        return frozenset()


def resolve(root: Path, run_id: str, exc) -> dict:
    """A `exc.peer` no index tracks that only non-live (parked, halted, abandoned) runs claim (`foreign_untracked`) ->
    `{cause: "foreign_untracked_parked", owner: None, peer_runs}`: never `co_tenant_dependency`, never a park.
    A foreign live run's uncommitted test helper (`_test_helper_collect`) -> `{cause: "collect_at_head" |
    "exclude_importer", ...}` and no park. An `exc.peer` in the own chain's kept or evicted set (`own_chain_paths`) whose live bytes are absent, a
    recorded blob or HEAD's blob -> `{cause: "own_delta", owner: None, own_run, ...}` and no park. An `exc.peer` in the
    run's `advised_writes` that no live run holds -> `{cause: "own_footprint_unwritten", owner: None,
    path, ...}`; held by another run, the typed dict carries `not_permitted` naming the holder. Otherwise
    park `run_id` behind the live owner of `exc.peer` -> `{parked: "co-tenant-wait", owner, module,
    symbol, importer}`; no live owner (a halted run's record only, or none) -> `{cause:
    "co_tenant_dependency", owner: None, peer_runs: [halted or other runs naming the path], ...}` and no
    park record. An owner whose own needs lead back to `run_id` ->
    `{cause: "co_tenant_cycle", cycle: [run ids], remedy, owner, ...}` with no park record and no `parked`
    key (`clean_overlay_verify` reads `parked` before `cause`). An owner that ended between attribution and
    the park (its wake already ran) is un-parked and attributed once more."""
    root = Path(root)
    module = getattr(exc, "module", "") or (exc.symbol if getattr(exc, "missing", "") == "module" else "")
    named = {"module": module, "symbol": exc.symbol, "importer": exc.importer}
    own_run = _own_run_of(root, run_id, exc.peer)
    if own_run:
        return {"cause": CAUSE_OWN_DELTA, "owner": None, "own_run": own_run, **named}
    advised = _norm(exc.peer) in advised_writes(root, run_id)
    if advised:
        holder = owner_of(root, exc.peer, exclude_run_id=run_id, include_waiting=True)
        if holder["state"] not in ("live", INDETERMINATE) and not peer_hunk_runs(root, exc.peer, exclude_run_id=run_id):
            return {"cause": CAUSE_OWN_FOOTPRINT_UNWRITTEN, "owner": None, "path": _norm(exc.peer), **named}
    parked = foreign_untracked(root, run_id, [exc.peer]).get(_norm(exc.peer))
    if parked and parked["state"] == "parked":
        claimants = claimant_states(root, _claimants_of(root, run_id, exc.peer) or [parked["owner"]])
        return {
            "cause": CAUSE_FOREIGN_UNTRACKED_PARKED, "owner": None,
            "peer_runs": [c["run_id"] for c in claimants], "claimants": claimants,
            "remedy": closure_remedy(run_id), CAUSE_FOREIGN_UNTRACKED_PARKED: [_norm(exc.peer)], **named,
        }
    helper = _test_helper_collect(root, run_id, exc)
    if helper:
        return helper
    for _ in range(2):
        found = owner_of(root, exc.peer, exclude_run_id=run_id, include_waiting=True)
        cycle = co_tenant_cycle.cycle_through(root, run_id, found["run_id"]) if found["run_id"] else None
        if cycle:
            return {
                "cause": CAUSE_CYCLE, "cycle": list(cycle), "remedy": co_tenant_cycle.joint_remedy(cycle),
                "owner": found["run_id"], **named,
            }
        if found["state"] in ("live", INDETERMINATE) and _park_behind(root, run_id, found["run_id"], exc):
            return {"parked": PARKED, "owner": found["run_id"], **named}
        if found["state"] is None or (_halted_marker(root, found["run_id"]) is not None and holder_liveness(root, found["run_id"]) == NOT_LIVE):
            break
    peers = list(peer_hunk_runs(root, exc.peer, exclude_run_id=run_id))
    typed = {"cause": CAUSE_TYPED, "owner": None, "peer_runs": peers, **named}
    undecided = [rid for rid in peers if holder_liveness(root, rid) == INDETERMINATE]
    if undecided:
        typed["indeterminate"] = undecided
    claimants = claimant_states(root, [*peers, *(r for r in _claimants_of(root, run_id, exc.peer) if r not in peers)])
    if claimants:
        typed["claimants"] = claimants
    if advised:
        if found["run_id"]:
            typed["not_permitted"] = f"{_norm(exc.peer)} is in this run's advised writes but held by {found['run_id']} ({found['state'] or 'halted'})"
        elif peers:
            typed["not_permitted"] = f"{_norm(exc.peer)} is in this run's advised writes but {peers[0]} still holds uncommitted hunks on it"
    if any(_halted_marker(root, rid) is not None for rid in peers) or any(c["state"] != "live" for c in claimants):
        typed["remedy"] = closure_remedy(run_id)
    return typed
