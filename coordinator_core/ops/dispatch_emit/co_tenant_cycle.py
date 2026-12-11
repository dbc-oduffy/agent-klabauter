"""Co-tenant need cycles: runs that each wait on a path another of them owns, so none can ever land.

An edge X -> Y reads "X cannot land until Y does". It exists when X's `stage_wait` record lists Y in
`blockers`, when X's refire sits in the ask spool held behind Y (`held.waiting_runs`), or when X is a halted co-tenant run (`halted` starting `co_tenant`) and `owner_of` names Y
the holder of one of X's own paths. A halted marker persists no owner or peer path (its detail is prose
and is never parsed), so the halted edge is derived from the paths X itself withholds or declares: a path
both X and Y hold is the contention that halted X. `cycle_through` walks from the owner the needer is
blocked on looking for a way back to the needer; `joint_remedy` renders the one call that lands the
cycle's runs together. In-process reads only: no spawn, no git.
"""

from __future__ import annotations

import ast
import difflib
import json
import re
from pathlib import Path
from typing import Optional

from coordinator_core.ops.dispatch_emit import halted_run, halted_withheld_index, stage_wait
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

CAUSE_CYCLE = "co_tenant_cycle"
_CO_TENANT_PREFIX = "co_tenant"
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _halted_co_tenant(root: Path, run_id: str) -> bool:
    try:
        marker = halted_run.read_strict(record_dir(root, run_id))
    except (ValueError, OSError):
        return False
    if not marker or marker.get("status") != halted_run.STATUS_HALTED:
        return False
    return str(marker.get("halted") or "").startswith(_CO_TENANT_PREFIX)


def needs(root: Path, run_id: str) -> tuple:
    """The runs `run_id` is waiting on, sorted."""
    from coordinator_core.ask_spool import held
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    out = {b for b in ((stage_wait.read(root, run_id) or {}).get("blockers") or ()) if isinstance(b, str) and b}
    out |= {b for b in held.waiting_runs(root).get(run_id, ()) if isinstance(b, str) and b}
    if _halted_co_tenant(root, run_id):
        entry = halted_withheld_index.entries(root).get(run_id)
        for path in (*entry.paths, *entry.declared) if entry is not None else ():
            found = co_tenant_owner.owner_of(root, path, exclude_run_id=run_id)
            if found["run_id"]:
                out.add(found["run_id"])
    out.discard(run_id)
    return tuple(sorted(out))


def joint_needs(root: Path, run_id: str, ids) -> tuple:
    """The ids of `ids` that `run_id` waits on, sorted.

    `needs(root, run_id)` restricted to `ids`, plus, when `run_id` is halted co_tenant*, every other id
    whose halted-withheld entry (paths and declared) names one of `run_id`'s own entry paths: two halted
    runs hold no live token, so a path both withhold is the only edge between them, in both directions."""
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    root = Path(root)
    wanted = {i for i in ids if isinstance(i, str) and i and i != run_id}
    out = set(needs(root, run_id)) & wanted
    if wanted and _halted_co_tenant(root, run_id):
        index = halted_withheld_index.entries(root)
        mine = index.get(run_id)
        for path in (*mine.paths, *mine.declared) if mine is not None else ():
            for other in wanted - out:
                entry = index.get(other)
                if entry is not None and co_tenant_owner._names(path, (*entry.paths, *entry.declared)):
                    out.add(other)
    if wanted - out:
        out |= _content_edges(root, run_id, wanted - out)
    return tuple(sorted(out))


def _read_deltas(root: Path, run_id: str) -> dict:
    """`{path: blob sha}` of the run's `withheld-own-delta.json`; empty when absent or unreadable."""
    from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE

    try:
        doc = json.loads((record_dir(root, run_id) / WITHHELD_OWN_DELTA_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    paths = doc.get("paths") if isinstance(doc, dict) else None
    out: dict = {}
    for path, spec in (paths.items() if isinstance(paths, dict) else ()):
        blob = spec.get("blob") if isinstance(spec, dict) else None
        if isinstance(path, str) and isinstance(blob, str) and blob:
            out[path.replace("\\", "/")] = blob
    return out


def _bound_names(node: ast.stmt) -> set:
    names: set = set()
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        names.add(node.name)
    elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.For, ast.AsyncFor, ast.With, ast.AsyncWith)):
        for sub in ast.walk(node):
            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                names.add(sub.id)
    return names


def _top_level(text: str, lines: Optional[set] = None) -> set:
    """Names bound by top-level statements of `text`, limited to statements touching `lines` when given.

    A text that does not parse binds nothing."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return set()
    names: set = set()
    for node in tree.body:
        if lines is not None and not lines & set(range(node.lineno, (node.end_lineno or node.lineno) + 1)):
            continue
        names |= _bound_names(node)
    return names


def _delta_facts(head_text: str, post_text: str) -> tuple:
    """`(defines, uses)` of one own delta: top-level names its added lines bind that HEAD does not, and
    identifiers its added lines mention."""
    head_lines, post_lines = head_text.splitlines(), post_text.splitlines()
    added: set = set()
    for tag, _i1, _i2, j1, j2 in difflib.SequenceMatcher(None, head_lines, post_lines, autojunk=False).get_opcodes():
        if tag in ("insert", "replace"):
            added.update(range(j1 + 1, j2 + 1))
    if not added:
        return set(), set()
    uses = set(_IDENT.findall("\n".join(post_lines[n - 1] for n in sorted(added))))
    return _top_level(post_text, added) - _top_level(head_text), uses


def _facts(root: Path, run_id: str) -> tuple:
    """`(defines, uses)` unioned over the python paths of `run_id`'s own deltas; empty without a delta."""
    from coordinator_core.authoring_leaks import HeadView
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import read_object

    deltas = {p: b for p, b in _read_deltas(root, run_id).items() if p.endswith(".py")}
    defines: set = set()
    uses: set = set()
    if not deltas:
        return defines, uses
    head = HeadView(root, deltas)
    common = resolve_git_common_dir(root)
    for path, sha in deltas.items():
        got = read_object(common, sha)
        if got is None or got[0] != "blob":
            continue
        head_raw = head.head_bytes(path) if head.in_head(path) else b""
        if head_raw is None:
            continue
        d, u = _delta_facts(head_raw.decode("utf-8", "replace"), got[1].decode("utf-8", "replace"))
        defines |= d
        uses |= u
    return defines, uses


def _content_edges(root: Path, run_id: str, candidates) -> set:
    """The `candidates` whose own delta defines a top-level name `run_id`'s own delta uses and HEAD lacks."""
    _, uses = _facts(root, run_id)
    if not uses:
        return set()
    return {other for other in sorted(candidates) if _facts(root, other)[0] & uses}


def cycle_through(root: Path, needer: str, owner: str) -> Optional[tuple]:
    """The need cycle `(needer, owner, ...)` that closes back on `needer`, or None.

    The caller has established `needer -> owner`; the walk follows `owner`'s needs, depth first over
    sorted edges, visiting each run once (so it ends on any graph, bounded by the run count). The
    first path found back to `needer` is returned with `needer` first and not repeated."""
    root = Path(root)
    if not needer or not owner or needer == owner:
        return None
    seen = {needer, owner}
    stack: list = [((needer, owner), iter(needs(root, owner)))]
    while stack:
        path, edges = stack[-1]
        for nxt in edges:
            if nxt == needer:
                return path
            if nxt not in seen:
                seen.add(nxt)
                stack.append(((*path, nxt), iter(needs(root, nxt))))
                break
        else:
            stack.pop()
    return None


def joint_remedy(cycle) -> str:
    """The `coordinator-invoke dispatch.land_run` call that lands every run of `cycle` as one joint landing."""
    return "coordinator-invoke dispatch.land_run '" + json.dumps({"joint": list(cycle)}) + "'"
