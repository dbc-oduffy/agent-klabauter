"""Peer-merge hold: probe for a MERGE_HEAD another run owns, and the halt-commit deferral record.

A halt landing or run start cannot commit while a peer's merge is open. The deferral record lives at
`<RECORD_DIR_ROOT>/<run_id>/halt-commit-deferred.json` so a later drain can retry the halt commit.
Every read is a file read; no git spawn.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Optional, Sequence, Union

from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

PEER_MERGE_HELD = "peer-merge-open"
HALT_DEFERRED_ON_PEER_MERGE = "halt-deferred-on-peer-merge"
DEFERRAL_NAME = "halt-commit-deferred.json"
PEER_MERGE_RETRY_AFTER_S = 30
UNKNOWN_OWNER = "unknown"
LINEAGE_MAX_HOPS = 16
BACK_POINTER_KEYS = ("resumed_from", "predecessor", "chain_parent")
SUCCESSOR_KEYS = ("successor_runs", "continued_by")
_SCHEMA = 1

RepoRoot = Union[str, Path]


def peer_merge_open(root: RepoRoot, run_id: str, record_roots: Sequence[RepoRoot] = ()) -> Optional[str]:
    """The owning run id of an open merge this run does not own ("unknown" when the merge has no
    valid owner record); None when no merge is open or the open merge is `run_id`'s own or a lineage
    relative's. `root` is where MERGE_HEAD and the owner record live; the lineage walk reads run
    records from `root` first, then each of `record_roots` (a linked worktree or the main checkout
    that holds the run's `run.json`). An empty `run_id` never takes the lineage branch.
    Side effect: a lineage-relative merge is restamped to `run_id`."""
    from coordinator_core.git import merge_owner
    from coordinator_core.git.git_dir import resolve_git_dir

    if not (resolve_git_dir(root) / "MERGE_HEAD").exists():
        return None
    owner = merge_owner.owner(root)
    if owner == run_id:
        return None
    if owner and run_id and _same_lineage(root, run_id, owner, record_roots):
        merge_owner.restamp(root, run_id)
        return None
    return owner or UNKNOWN_OWNER


def _same_lineage(root: RepoRoot, run_id: str, other: str, record_roots: Sequence[RepoRoot] = ()) -> bool:
    """True when `other` is reachable from `run_id` by at most LINEAGE_MAX_HOPS `resumed_from` /
    `predecessor` / `chain_parent` back pointers (all of a run.json's pointers are followed) or
    `superseded_by` forward pointers; a run's own forward pointers include the `successor_runs` /
    `continued_by` of its run.json and the refire successor its halt marker names, which the mint
    writes on the ancestor before the refire's own run.json is restaged. Each run's record is read
    from `root`, else the first of `record_roots` that holds it. Reads one file per visited run and root and lists no directory.
    Never raises."""
    try:
        from coordinator_core.ops.dispatch_emit import ask_fanout_contract
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        bases: list[Path] = []
        for candidate in (root, *record_roots):
            if Path(candidate) not in bases:
                bases.append(Path(candidate))

        def run_json(rid: str) -> dict:
            for base in bases:
                try:
                    link = json.loads((record_dir(base, rid) / "run.json").read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                return link if isinstance(link, dict) else {}
            return {}

        def halt_successor(rid: str) -> list[str]:
            for base in bases:
                try:
                    marker = json.loads((record_dir(base, rid) / "halted.json").read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                evidence = marker.get("superseded_evidence") if isinstance(marker, dict) else None
                named = evidence.get("successor") if isinstance(evidence, dict) else None
                return [named] if isinstance(named, str) else []
            return []

        def back(rid: str) -> list[str]:
            link = run_json(rid)
            parents: list[str] = []
            for key in BACK_POINTER_KEYS:
                parent = link.get(key)
                if isinstance(parent, str) and safe_id(parent) and parent != rid and parent not in parents:
                    parents.append(parent)
            return parents

        def forward(rid: str) -> list[str]:
            children: list[str] = []
            for base in bases:
                nxt = ask_fanout_contract.read_superseded_by(base, rid)
                if nxt:
                    children.append(nxt)
                    break
            ledger = run_json(rid)
            named = ledger.get(SUCCESSOR_KEYS[0])
            for child in [*(named if isinstance(named, list) else []), ledger.get(SUCCESSOR_KEYS[1]), *halt_successor(rid)]:
                if isinstance(child, str) and safe_id(child) and child != rid and child not in children:
                    children.append(child)
            return children

        for start, goal in ((run_id, other), (other, run_id)):
            for step in (back, forward):
                seen = {start}
                frontier = [start]
                for _ in range(LINEAGE_MAX_HOPS):
                    reached: list[str] = []
                    for cur in frontier:
                        for nxt in step(cur) if safe_id(cur) else []:
                            if nxt == goal:
                                return True
                            if nxt not in seen:
                                seen.add(nxt)
                                reached.append(nxt)
                    if not reached:
                        break
                    frontier = reached
        return False
    except Exception:
        return False


def _deferral_path(root: RepoRoot, run_id: str) -> Path:
    if not isinstance(run_id, str) or not safe_id(run_id):
        raise ValueError(f"unsafe run id for a halt deferral: {run_id!r}")
    return Path(root) / RECORD_DIR_ROOT / run_id / DEFERRAL_NAME


def write_deferral(root: RepoRoot, run_id: str, params: dict) -> Path:
    """Atomically record the halt-commit params to retry once the peer merge clears. Returns the
    record path; ValueError on an unsafe run id."""
    from coordinator_core.atomic_replace import atomic_write_bytes

    target = _deferral_path(root, run_id)
    pointers = _pointer_dir(root)
    if pointers is not None:
        try:
            pointers.mkdir(parents=True, exist_ok=True)
            (pointers / run_id).touch()
        except OSError:
            (pointers / ADOPTED_NAME).unlink(missing_ok=True)
    payload = {"schema": _SCHEMA, "run_id": run_id, "params": params}
    atomic_write_bytes(target, (json.dumps(payload, indent=2, default=str) + "\n").encode("utf-8"), preserve_mode=False)
    return target


#: `<engine_record_dir>/halt-deferrals/<root key>/<run_id>`: one empty pointer per deferral record of a checkout, written
#: before the record and removed after it. Legal reader states: pointer and record, or a pointer alone (skipped); never a
#: record alone. `.adopted` marks a checkout whose pre-pointer records were found by one scan of its record root; a
#: checkout without a single run gets no folder, since a question about a repository leaves nothing behind.
_DEFERRALS_DIR_NAME = "halt-deferrals"
ADOPTED_NAME = ".adopted"


def _pointer_dir(root: RepoRoot) -> Optional[Path]:
    """The checkout's pointer dir (`<engine_record_dir>/halt-deferrals/<short sha256 of the resolved root>`); None when the
    repo has no engine record dir, whose callers keep the scan of the record root."""
    from coordinator_core.ops.dispatch_emit.engine_record_home import engine_record_dir

    try:
        home = engine_record_dir(Path(root))
        resolved = Path(root).resolve()
    except OSError:
        return None
    if home is None:
        return None
    return home / _DEFERRALS_DIR_NAME / hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:16]


def _adopt(root: RepoRoot, pointers: Path) -> bool:
    """One scan of the checkout's record root: a pointer for every record found, then `.adopted`; nothing when it holds no
    run. False, with `.adopted` unwritten, when the scan or a pointer write failed."""
    base = Path(root) / RECORD_DIR_ROOT
    try:
        names = os.listdir(base)
    except FileNotFoundError:
        names = []
    except OSError:
        return False
    if not names:
        return True
    try:
        pointers.mkdir(parents=True, exist_ok=True)
        for name in names:
            if safe_id(name) and (base / name / DEFERRAL_NAME).exists():
                (pointers / name).touch()
        (pointers / ADOPTED_NAME).touch()
    except OSError:
        return False
    return True


def _pointer_names(root: RepoRoot) -> Optional[list]:
    """Sorted run ids the checkout's pointer dir names, after adopting its older records once; None when the repo has no
    pointer dir or it cannot be read, whose callers scan the record root."""
    pointers = _pointer_dir(root)
    if pointers is None:
        return None
    try:
        listed = os.listdir(pointers)
    except FileNotFoundError:
        listed = []
    except OSError:
        return None
    if ADOPTED_NAME not in listed:
        if not _adopt(root, pointers):
            return None
        try:
            listed = os.listdir(pointers)
        except FileNotFoundError:
            listed = []
        except OSError:
            return None
    return sorted(n for n in listed if n != ADOPTED_NAME)


def has_deferral(root: RepoRoot) -> bool:
    """True when the checkout may hold a deferral record: one pointer names it, or the pointers cannot be read (the full
    read then decides)."""
    names = _pointer_names(root)
    if names is not None:
        return bool(names)
    try:
        with os.scandir(Path(root) / RECORD_DIR_ROOT) as entries:
            return any(os.path.exists(os.path.join(e.path, DEFERRAL_NAME)) for e in entries)
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _deferrals_in(root: RepoRoot) -> list[tuple[str, dict]]:
    base = Path(root) / RECORD_DIR_ROOT
    names = _pointer_names(root)
    if names is None:
        try:
            names = sorted(os.listdir(base))
        except OSError:
            return []
    found: list[tuple[str, dict]] = []
    for name in names:
        if not safe_id(name):
            continue
        try:
            data = json.loads((base / name / DEFERRAL_NAME).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        params = data.get("params")
        if data.get("schema") == _SCHEMA and data.get("run_id") == name and isinstance(params, dict):
            found.append((name, params))
    return found


def pending_deferral_sites(roots: list[RepoRoot]) -> list[tuple[Path, str, dict]]:
    """Every readable deferral across `roots` as (record_root, run_id, params), the first root's records
    first and each run id listed once (the earliest root wins). Never raises."""
    found: list[tuple[Path, str, dict]] = []
    seen: set[str] = set()
    for root in roots:
        for run_id, params in _deferrals_in(root):
            if run_id not in seen:
                seen.add(run_id)
                found.append((Path(root), run_id, params))
    return found


def pending_deferrals(root: RepoRoot, *more_roots: RepoRoot) -> list[tuple[str, dict]]:
    """Every readable deferral under `root` and any `more_roots` (e.g. the main checkout beside a
    linked worktree) as (run_id, params). An unreadable or malformed record is skipped. Never raises."""
    return [(run_id, params) for _, run_id, params in pending_deferral_sites([root, *more_roots])]


def clear_deferral(root: RepoRoot, run_id: str) -> bool:
    """Remove the run's deferral record. True when it is gone (absent counts); False when an
    OS error left it in place. Never raises."""
    try:
        _deferral_path(root, run_id).unlink()
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        return False
    pointers = _pointer_dir(root)
    if pointers is not None:
        try:
            (pointers / run_id).unlink(missing_ok=True)
        except OSError:
            pass
    return True
