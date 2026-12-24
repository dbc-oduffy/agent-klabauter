"""Adopted draft record: the paths (and blob prints) an ask adopted as run-owned work at submit.

``run.json`` carries ``adopted_draft: {"<posix path>": "<blob sha at submit>"}``. ``record_adoption`` writes it
under one ``locked_rmw``; ``adopted_paths`` returns the recorded paths whose live blob still is the recorded
print or a later edit holding every line the print added over HEAD. A path absent from the record is never
returned, so an unrelated co-tenant hunk is never adopted. In-process, zero git spawns.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Mapping, Optional

ADOPTED_DRAFT_FIELD = "adopted_draft"


def _clean(entries: object) -> dict[str, str]:
    from coordinator_core.ops.dispatch_emit.kept_work import _norm

    out: dict[str, str] = {}
    if isinstance(entries, Mapping):
        for rel, blob in entries.items():
            key = _norm(rel)
            if key is not None and isinstance(blob, str) and blob:
                out[key] = blob
    return out


def record_adoption(root: Path, run_json: Path, entries: Mapping[str, str]) -> bool:
    """Merge ``entries`` ({path: blob sha at submit}) into run.json ``adopted_draft`` under one RMW.

    A path already recorded keeps its first print. Returns False when nothing was added; a malformed
    ``entries`` item is dropped. The live bytes behind each print are persisted so a later edit can be
    checked as a descendant."""
    from coordinator_core.locked_write import MutateAbort, locked_rmw
    from coordinator_core.ops.dispatch_emit.kept_work import fingerprint
    from coordinator_core.ops.dispatch_emit.write_baseline import common_dir_for, persist_raw

    wanted = _clean(entries)
    if not wanted:
        return False
    common = common_dir_for(root)
    for rel, blob in wanted.items():
        if fingerprint(root, rel) == blob:
            try:
                persist_raw(common, (Path(root) / rel).read_bytes())
            except OSError:
                pass
    added = [False]

    def mutate(old: str) -> str:
        try:
            data = json.loads(old)
        except ValueError as exc:
            raise MutateAbort("run.json is not JSON") from exc
        if not isinstance(data, dict):
            raise MutateAbort("run.json is not an object")
        prior = _clean(data.get(ADOPTED_DRAFT_FIELD))
        fresh = {p: b for p, b in wanted.items() if p not in prior}
        if not fresh:
            return old
        data[ADOPTED_DRAFT_FIELD] = {**prior, **fresh}
        added[0] = True
        return json.dumps(data, sort_keys=True) + "\n"

    locked_rmw(run_json, mutate, repo_root=root)
    return added[0]


def unchanged_paths(root: Path, run_id: str) -> frozenset:
    """The adopted-draft paths of ``run_id`` whose live bytes are still exactly the recorded print: the ones a stage
    may take whole (``hand_edit_record.record_adopted``). A path edited since the submit is not among them."""
    from coordinator_core.ops.dispatch_emit import ask_contract
    from coordinator_core.ops.dispatch_emit.kept_work import fingerprint

    try:
        run = ask_contract._read_json_object(ask_contract.record_dir(root, run_id) / "run.json")
    except (OSError, ValueError):
        return frozenset()
    recorded = _clean(run.get(ADOPTED_DRAFT_FIELD)) if isinstance(run, dict) else {}
    return frozenset(rel for rel, blob in recorded.items() if fingerprint(root, rel) == blob)


def adopted_paths(root: Path, run_id: str) -> frozenset:
    """The adopted-draft paths of ``run_id`` whose live blob matches or descends from the recorded print.

    Empty when the run has no run.json, no record, or an unreadable one; never raises."""
    from coordinator_core.ops.dispatch_emit import ask_contract
    from coordinator_core.ops.dispatch_emit.kept_work import fingerprint
    from coordinator_core.ops.dispatch_emit.write_baseline import _carries_print

    try:
        run = ask_contract._read_json_object(ask_contract.record_dir(root, run_id) / "run.json")
    except (OSError, ValueError):
        return frozenset()
    recorded = _clean(run.get(ADOPTED_DRAFT_FIELD)) if isinstance(run, dict) else {}
    held: set[str] = set()
    for rel, blob in recorded.items():
        live: Optional[str] = fingerprint(root, rel)
        if live is not None and _carries_print(root, rel, blob, live):
            held.add(rel)
    return frozenset(held)
