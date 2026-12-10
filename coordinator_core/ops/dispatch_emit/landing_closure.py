"""The minimal closed landing set for a halted co-tenant run: its own delta plus the halted runs it imports from.

`closure` seeds with the run's withheld own-delta (`land_run_joint._own_deltas`) plus the worktree bytes of every path
its own-edits journal names, finds halted suppliers by journal as well as by withheld index, names a mutual-import
group of runs under `cycles`, reads the imports of every
own-delta Python blob, and for each import of an uncommitted peer module that HEAD plus the set cannot satisfy
adds the single halted owner's whole own-delta, to a fixed point. Each run enters once, so the set never
exceeds the halted-run count. A run with no readable own-delta, a path with several owners or a live owner,
and an import no halted run owns go to `unresolved`, never into the set. Reads only git objects and records.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from coordinator_core.session import record_homes

NO_DELTA = "no-own-delta"
STATUS_UNREADABLE = "worktree-status-unreadable"
NO_OWNER = "no-halted-owner"
MANY_OWNERS = "several-owners"
LIVE_OWNER = "live-owner"
WORKTREE_REF = "worktree:"


def _norm(path: str) -> str:
    return path.replace("\\", "/").removeprefix("./")


def _own_deltas(root: Path, run_id: str) -> dict:
    from coordinator_core.ops.dispatch_emit import land_run_joint

    return land_run_joint._own_deltas(root, run_id)


def _journal_paths(root: Path, run_id: str) -> list:
    """Repo-relative paths `run_id`'s own-edits journal names that exist in the worktree."""
    from coordinator_core.ops.dispatch_emit import own_edit_journal
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        named = own_edit_journal.entries(record_dir(root, run_id))
    except ValueError:
        return []
    return sorted(_norm(p) for p in named if (root / _norm(p)).is_file())


def _run_deltas(root: Path, run_id: str) -> dict:
    """``{path: blob ref}``: the withheld own-delta plus each journaled path's worktree bytes (a ``worktree:`` ref)."""
    out = dict(_own_deltas(root, run_id))
    for path in _journal_paths(root, run_id):
        out.setdefault(path, WORKTREE_REF + path)
    return out


def _journal_owners(root: Path, path: str, seed: str) -> tuple:
    """``(halted runs, live runs)`` other than `seed` whose own-edits journal names `path`; halted means the run stage reads halted."""
    from coordinator_core.ops.dispatch_emit import ask_contract, run_token

    base = Path(record_homes.home_dir(str(root), "warp"))
    try:
        names = sorted(e.name for e in base.iterdir() if e.is_dir())
    except OSError:
        return [], []
    halted, live = [], []
    for name in names:
        if name == seed or not (base / name / "own-edits.jsonl").is_file():
            continue
        if path not in _journal_paths_named(root, name):
            continue
        if run_token.is_live(root, name):
            live.append(name)
        elif (ask_contract.read_run_stage(root, name) or {}).get("stage") == "halted":
            halted.append(name)
    return halted, live


def _journal_paths_named(root: Path, run_id: str) -> set:
    from coordinator_core.ops.dispatch_emit import own_edit_journal
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        return {_norm(p) for p in own_edit_journal.entries(record_dir(root, run_id))}
    except ValueError:
        return set()


def _blob_bytes(root: Path, sha: str) -> Optional[bytes]:
    if sha.startswith(WORKTREE_REF):
        target = (root / sha[len(WORKTREE_REF):]).resolve()
        try:
            target.relative_to(root.resolve())
            return target.read_bytes()
        except (OSError, ValueError):
            return None
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import read_object

    got = read_object(resolve_git_common_dir(root), sha)
    return got[1] if got is not None and got[0] == "blob" else None


def _head_sources(root: Path, rels: list) -> dict:
    from coordinator_core.ops.dispatch_emit.clean_overlay_verify import _head_sources as read

    return read(root, rels)


def _uncommitted(root: Path) -> Optional[set]:
    from coordinator_core.ops.dispatch_emit.worktree_snapshot import changed_python_paths

    changed = changed_python_paths(root)
    return None if changed is None else {_norm(p) for p in changed}


def _owner_state(root: Path, path: str, seed: str) -> tuple:
    """``(halted owners, live owners)`` of `path` as `co_tenant_owner.peer_hunk_runs` names them."""
    from coordinator_core.ops.dispatch_emit import co_tenant_owner, run_token

    named = co_tenant_owner.peer_hunk_runs(root, path, exclude_run_id=seed)
    live = [rid for rid in named if run_token.is_live(root, rid)]
    halted = [rid for rid in named if rid not in live]
    if not halted and not live:
        halted, live = _journal_owners(root, path, seed)
    return halted, live


def _needs(root: Path, members: dict, uncommitted: set) -> list:
    """``[(importer run, importer path, target path, module, symbol)]`` for each import of an uncommitted peer module
    that HEAD plus the set's own-delta blobs cannot satisfy; `symbol` is empty when the whole module is absent at HEAD."""
    from coordinator_core.ops.dispatch_emit import test_reach
    from coordinator_core.ops.dispatch_emit.clean_overlay_verify import _defined_names

    held = {path for deltas in members.values() for path in deltas}
    peers = {p for p in uncommitted if p.endswith(".py")} - held
    modules = test_reach._module_map(peers | {p for p in held if p.endswith(".py")})
    heads: dict = {}
    defined: dict = {}

    def head_of(target: str) -> Optional[bytes]:
        if target not in heads:
            heads.update(_head_sources(root, [target]))
        return heads[target]

    out: list = []
    for run_id, deltas in members.items():
        for rel in sorted(p for p in deltas if p.endswith(".py")):
            data = _blob_bytes(root, deltas[rel])
            if data is None:
                continue
            records = test_reach._scan_imports(data.decode("utf-8", "replace"))
            for base, names in test_reach._resolved_imports(rel, records):
                target = modules.get(base)
                if target in peers:
                    if head_of(target) is None:
                        out.append((run_id, rel, target, base, ""))
                    elif "*" not in names:
                        have = defined.setdefault(target, _defined_names(head_of(target)))
                        if "__getattr__" not in have:
                            for name in names:
                                if name not in have and modules.get(f"{base}.{name}") is None:
                                    out.append((run_id, rel, target, base, name))
                for name in names:
                    sub = modules.get(f"{base}.{name}")
                    if sub in peers and head_of(sub) is None:
                        out.append((run_id, rel, sub, f"{base}.{name}", ""))
    return out


def _member_imports(root: Path, members: dict) -> list:
    """``[importer_run, owner_run]`` for each import of one member's own-delta module by another member."""
    from coordinator_core.ops.dispatch_emit import test_reach

    held = {p: rid for rid, deltas in members.items() for p in deltas if p.endswith(".py")}
    modules = test_reach._module_map(set(held))
    out: list = []
    for run_id, deltas in members.items():
        for rel in sorted(p for p in deltas if p.endswith(".py")):
            data = _blob_bytes(root, deltas[rel])
            if data is None:
                continue
            records = test_reach._scan_imports(data.decode("utf-8", "replace"))
            for base, names in test_reach._resolved_imports(rel, records):
                for module in (base, *(f"{base}.{n}" for n in names)):
                    owner = held.get(modules.get(module))
                    if owner is not None and owner != run_id and [run_id, owner] not in out:
                        out.append([run_id, owner])
    return out


def _cycles(runs: list, edges: list, pairs: list = ()) -> list:
    """Groups of two or more runs that each reach the others through `edges` (``[importer_run, path, owner_run]``)
    and `pairs` (``[importer_run, owner_run]``)."""
    reach = {r: {e[2] for e in edges if e[0] == r and e[2] != r} | {p[1] for p in pairs if p[0] == r} for r in runs}
    for _ in runs:
        for r in runs:
            reach[r] = reach[r].union(*(reach.get(n, set()) for n in reach[r]))
    out: list = []
    for r in runs:
        group = [m for m in runs if m == r or (m in reach[r] and r in reach.get(m, set()))]
        if len(group) > 1 and group not in out and not any(set(group) <= set(g) for g in out):
            out.append(group)
    return out


def _result(runs: list, members: dict, edges: list, unresolved: list, pairs: list = ()) -> dict:
    return {
        "runs": list(runs),
        "paths": sorted({path for deltas in members.values() for path in deltas}),
        "edges": [list(e) for e in edges],
        "unresolved": [list(u) for u in unresolved],
        "cycles": _cycles(list(runs), [list(e) for e in edges], list(pairs)),
    }


def _expand(root: Path, runs: list, edges: list, unresolved: list, extra: list) -> dict:
    """Grow `runs` to a fixed point over `extra` (needs in `_needs` shape) and the imports of every own-delta blob.
    An `unresolved` row's third field is the missing symbol, or the reason when no symbol applies."""
    seed = runs[0]
    members = {run_id: _run_deltas(root, run_id) for run_id in runs}
    seen_unresolved = {tuple(u) for u in unresolved}
    seen_edges = {tuple(e) for e in edges}

    def refuse(row: tuple) -> None:
        if row not in seen_unresolved:
            seen_unresolved.add(row)
            unresolved.append(list(row))

    uncommitted = _uncommitted(root)
    if uncommitted is None:
        uncommitted = set()
        refuse((seed, "", STATUS_UNREADABLE))
    pending = list(extra)
    while True:
        pending += _needs(root, members, uncommitted)
        added = False
        for importer_run, importer, target, module, symbol in pending:
            halted, live = _owner_state(root, target, seed)
            reason = LIVE_OWNER if live else MANY_OWNERS if len(halted) > 1 else NO_OWNER if not halted else ""
            owner = halted[0] if not reason else None
            if owner is not None and owner not in members:
                deltas = _run_deltas(root, owner)
                if target in deltas:
                    runs.append(owner)
                    members[owner] = deltas
                    added = True
                else:
                    owner, reason = None, NO_DELTA
            elif owner is not None and target not in members[owner]:
                owner, reason = None, NO_DELTA
            if owner is None:
                refuse((importer, module, symbol or reason))
                continue
            edge = (importer_run, target, owner)
            if edge not in seen_edges:
                seen_edges.add(edge)
                edges.append(list(edge))
        pending = []
        if not added:
            break
    return _result(runs, members, edges, unresolved, _member_imports(root, members))


def closure(root: Path, run_id: str) -> dict:
    """``{runs, paths, edges, unresolved}``: `run_id`'s own delta plus every halted run whose own delta supplies an
    uncommitted import the set would otherwise lack. `runs` is in discovery order, seed first; `paths` is the union
    of the runs' own-delta paths; `edges` is ``[importer_run, path, owner_run]``; `unresolved` is
    ``[importer, module, symbol]`` (a run with no own delta is ``[run_id, "", "no-own-delta"]``)."""
    root = Path(root)
    if not _run_deltas(root, run_id):
        return _result([run_id], {run_id: {}}, [], [[run_id, "", NO_DELTA]])
    return _expand(root, [run_id], [], [], [])


def grow(root: Path, closure: dict, failing_paths: list) -> dict:
    """`closure` plus the single halted owner of each of `failing_paths` (a path a verify of HEAD plus the set found
    missing), then the imports of the added own deltas to a fixed point. A path with no halted owner, several, or a
    live one is added to `unresolved`; `closure` itself is not mutated."""
    root = Path(root)
    runs = list(closure["runs"])
    held = set(closure.get("paths", []))
    extra = [(runs[0], "", _norm(p), _norm(p), "") for p in failing_paths if _norm(p) not in held]
    return _expand(
        root, runs, [list(e) for e in closure.get("edges", [])], [list(u) for u in closure.get("unresolved", [])], extra,
    )
