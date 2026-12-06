"""Which run owns a peer-dirty path a run's clean export needs, and what the needing run does about it.

`owner_of` reads the live-run index (fallback `live_run_writes.live_footprints`) and names only a live run;
`peer_hunk_runs` also reads the halted-withheld index, for attribution. `resolve` parks the needing run
behind a live owner through `stage_wait.park` (the owner's `run_token.consume`/`discard` wakes it) or
returns the typed cause when no live run holds the path. In-process reads only: no spawn, no poll.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path, PurePosixPath
from typing import Callable, Mapping, Optional

from coordinator_core.ops.dispatch_emit import ask_contract, co_tenant_cycle, co_tenant_kept, halted_run, halted_withheld_index, live_run_index, live_run_writes, run_lineage, run_token, stage_wait, staged_stall
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

PARKED = "co-tenant-wait"
CAUSE_TYPED = "co_tenant_dependency"
CAUSE_CYCLE = co_tenant_cycle.CAUSE_CYCLE
CAUSE_OWN_DELTA = "own_delta"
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
    """`{run_id: footprint}` of every live-token run whose marker reads `resumed`; one token listing and one marker/manifest read per run."""
    out: dict = {}
    for record in run_token.live_records(root):
        rid = record["run_id"]
        try:
            marker = halted_run.read_strict(record_dir(root, rid))
        except (ValueError, OSError):
            continue
        if marker and marker.get("status") == halted_run.STATUS_RESUMED:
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


def _launcherless_halted(root: Path, run_id: str) -> bool:
    """A run with a live token and a written halt marker that nothing resumes (no launcher escrow, or a `superseded` or `staged_stall` marker): a wait behind it never wakes."""
    marker = _halted_marker(root, run_id)
    if marker is None:
        return False
    return (
        run_token.escrowed(root, run_id) is None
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


def _landed_successor(root: Path, run_id: str, sizing_rel: object) -> Optional[str]:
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

    __slots__ = ("members", "ancestors")

    def __init__(self, paths) -> None:
        self.members = frozenset(_norm(p) for p in paths if isinstance(p, str) and p)
        self.ancestors = frozenset(a for m in self.members for a in live_run_writes._ancestors_s(m))

    def names(self, path: str) -> bool:
        return path in self.members or path in self.ancestors or any(a in self.members for a in live_run_writes._ancestors_s(path))


class _PeerState:
    """One landing's reads for `peer_hunk_runs`: live footprints, the halted index, kept sets, liveness and kin, each read once."""

    def __init__(self, root: Path, exclude_run_id: str) -> None:
        self.root = root
        self.exclude = exclude_run_id
        self.live = {rid: _PathSet(fp) for rid, fp in _live_footprints(root, exclude_run_id).items() if fp is not None}
        self.halted = [
            (rid, _PathSet(entry.paths), _PathSet((*entry.paths, *entry.declared)))
            for rid, entry in halted_withheld_index.entries(root).items()
            if rid != exclude_run_id
        ]
        self._kept: dict = {}
        self._alive: dict = {}
        self._kin: dict = {}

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
    """Other runs (live footprint, halted withheld or kept paths) whose records name `path`, chain kin dropped; attribution only, never a hold. Inside an open `call_io_scope` the live footprints, halted index, kept sets and kin are read once per landing, not per path."""
    from coordinator_core.git import call_io_scope

    root = Path(root)
    path = _norm(path)
    state = call_io_scope.memo("peer-hunk-state", f"{root}\0{exclude_run_id}", lambda: _snapshotted(root, lambda: _PeerState(root, exclude_run_id)))
    named = {rid for rid, held in state.live.items() if rid != exclude_run_id and held.names(path) and state.alive(rid)}
    for rid, withheld, declared in state.halted:
        if declared.names(path) and (withheld.names(path) or state.kept(rid).names(path)):
            named.add(rid)
    kin = state.kin_of(named)
    return tuple(sorted(rid for rid in named if rid not in kin))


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
    kin = run_lineage.chain_kin(root, exclude_run_id, candidates)
    for rid in candidates:
        if rid not in kin:
            return {"run_id": rid, "state": "live"}
    return {"run_id": None, "state": None}


def _park_behind(root: Path, run_id: str, owner: str, exc) -> bool:
    """Park `run_id` behind a live `owner`; a halted owner (marker written, launcher or not) holds nothing, so no park."""
    if _halted_marker(root, owner) is not None:
        return False
    record = run_token._read_rec(root, run_id) or {}
    parked = stage_wait.park(
        root, run_id, [owner], [exc.peer],
        session_id=record.get("session_id") or "", sizing_rel=record.get("sizing_rel") or "", reason=PARKED,
    )
    if parked is None:
        return False
    if not run_token.is_live(root, owner):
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


def closure_remedy(run_id: str) -> str:
    """The `coordinator-invoke dispatch.land_run` call that lands `run_id` with the halted runs its own delta needs."""
    return "coordinator-invoke dispatch.land_run '" + json.dumps({"closure_of": run_id}) + "'"


def resolve(root: Path, run_id: str, exc) -> dict:
    """A foreign live run's uncommitted test helper (`_test_helper_collect`) -> `{cause: "collect_at_head" |
    "exclude_importer", ...}` and no park. An `exc.peer` in the own chain's kept or evicted set (`own_chain_paths`) whose live bytes are absent, a
    recorded blob or HEAD's blob -> `{cause: "own_delta", owner: None, own_run, ...}` and no park. Otherwise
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
        if found["state"] == "live" and _park_behind(root, run_id, found["run_id"], exc):
            return {"parked": PARKED, "owner": found["run_id"], **named}
        if found["state"] is None or _halted_marker(root, found["run_id"]) is not None:
            break
    peers = list(peer_hunk_runs(root, exc.peer, exclude_run_id=run_id))
    typed = {"cause": CAUSE_TYPED, "owner": None, "peer_runs": peers, **named}
    if any(_halted_marker(root, rid) is not None for rid in peers):
        typed["remedy"] = closure_remedy(run_id)
    return typed
