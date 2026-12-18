"""Resolve a predecessor plan to the live or parked run that will land it.

`ask_stage` uses the answer to park a dependent run on `run_landed` of that run instead of dropping
its rows behind an uncoded `depends_on_plan` predecessor.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Optional

from coordinator_core.frontmatter.primitives import read_fm_field_unquoted, split_frontmatter
from coordinator_core.ops._path_guard import contained_path
from coordinator_core.ops.dispatch_emit import run_token, stage_wait


def plan_sizing_object(root: Path, plan_rel: str) -> Optional[str]:
    """The `sizing_object` frontmatter value of the repo plan at `plan_rel`, or None."""
    path = contained_path(root / plan_rel, [root])
    if path is None or not path.is_file():
        return None
    try:
        split = split_frontmatter(path.read_text(encoding="utf-8"))
    except OSError:
        return None
    if split is None:
        return None
    value = read_fm_field_unquoted(split.fm_text, "sizing_object")
    return value if value and value != "null" else None


def live_predecessor_run(
    root: Path, plan_rel: str, held_records: Optional[list[dict]] = None
) -> Optional[str]:
    """Run id of the held run whose bound sizing is the predecessor plan's `sizing_object` and which
    is live (`run_token.is_live`) or parked (has a `stage_wait` record); None when the plan names no
    sizing or no such run exists. A record with no `sizing_rel` (a raw ask not yet bound) never
    matches. A run with a landed successor (a later run of the same sizing whose stage reads `landed`)
    never matches: it will not signal, and the wait on it is released. An unparked run that never started
    (`never_started`) never matches either: nothing will start it, so a wait on it is not offered. Pass `held_records` to
    share one `run_token.held_records(root)` read across calls."""
    sizing = plan_sizing_object(root, plan_rel)
    if not sizing:
        return None
    want = run_token.normalize_sizing_rel(root, sizing)
    records = run_token.held_records(root) if held_records is None else held_records
    for record in records:
        run_id = record.get("run_id")
        bound = record.get("sizing_rel")
        if not isinstance(run_id, str) or not run_id or not isinstance(bound, str) or not bound:
            continue
        if run_token.normalize_sizing_rel(root, bound) != want:
            continue
        parked = stage_wait.read(root, run_id) is not None
        if run_token.is_live(root, run_id) or parked:
            if _landed_under_successor(root, run_id, bound):
                continue
            if not parked and never_started(root, run_id):
                continue
            tip, landed = _refire_tip(root, run_id)
            if landed:
                continue
            return tip if tip != run_id and run_token.is_live(root, tip) else run_id
    return None


def _refire_tip(root: Path, run_id: str) -> tuple[str, bool]:
    """Follow `run_id`'s `superseded-by-refire` successor chain to its tip: `(tip, tip_landed)`. A chain
    that cycles, breaks or reads unreadable answers `(run_id, False)` so the wait stands on `run_id`."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    seen = {run_id}
    current = run_id
    try:
        while True:
            marker = halted_run.read_strict(record_dir(root, current))
            if marker is None:
                return current, False
            if marker.get("status") == halted_run.STATUS_LANDED:
                return current, current != run_id
            evidence = halted_run._refire_evidence(marker)
            successor = evidence.get("successor") if evidence else None
            if not isinstance(successor, str) or not successor:
                return current, False
            if successor in seen:
                return run_id, False
            seen.add(successor)
            current = successor
    except Exception:  # noqa: BLE001 -- an unreadable record keeps the wait
        return run_id, False


def never_started(root: Path, run_id: str) -> bool:
    """True when `run_id` will not land without someone starting it: a token minted past the heartbeat window with no
    executing Workflow and no heartbeat (`blocker_check._never_fired`), or a halted marker with no fire record. A
    parked run is the caller's to exclude. False on any unreadable source."""
    from coordinator_core.ops.dispatch_emit import blocker_check

    try:
        if blocker_check._never_fired(root, run_id):
            return True
        return _halted_without_fire(root, run_id)
    except Exception:  # noqa: BLE001 -- an unreadable source keeps the wait
        return False


def _halted_without_fire(root: Path, run_id: str) -> bool:
    from coordinator_core.ops.dispatch_emit import halted_run, staged_stall
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    if halted_run.read_strict(record_dir(root, run_id)) is None:
        return False
    return not staged_stall.fire_records_for_run(root, run_id)


def _landed_under_successor(root: Path, run_id: str, sizing_rel: str) -> bool:
    """True when a later run of `sizing_rel` landed the work (or hand-landed it at HEAD): `run_id` will
    never signal landed, so a wait on it is released. An unreadable record answers False (the wait stands)."""
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    try:
        return co_tenant_owner.landed_successor(root, run_id, sizing_rel) is not None
    except Exception:  # noqa: BLE001 -- an unreadable record keeps the wait
        return False


def queued_predecessor_ask(root: Path, plan_rel: str, exclude_run_id: Optional[str] = None) -> Optional[str]:
    """`spool:<id>` of the oldest held, pending or claimed ask-spool entry whose payload sizing is the
    predecessor plan's `sizing_object` (the run it will mint is the one that lands the plan); None when
    the plan names no sizing or no entry asks for it. A minted entry is a run, `live_predecessor_run`'s.
    An entry whose header names `exclude_run_id` is the caller's own ask and never matches, so a
    predecessor plan sharing the dependent's sizing cannot park the dependent on its own landing.
    Reads the spool directory once."""
    from coordinator_core.ask_spool import record
    from coordinator_core.ops.dispatch_emit.blocker_check import SPOOL_REF_PREFIX

    sizing = plan_sizing_object(root, plan_rel)
    if not sizing:
        return None
    want = run_token.normalize_sizing_rel(root, sizing)
    repo = str(root)
    try:
        names = sorted(os.listdir(record.spool_dir(repo)))
    except OSError:
        return None
    for name in names:
        suffix = next((s for s in (record.PENDING_SUFFIX, record.CLAIMED_SUFFIX) if name.endswith(s)), None)
        if suffix is None:
            continue
        spool_id = name[: -len(suffix)]
        try:
            header, payload = record.read_entry(record.entry_path(repo, spool_id, suffix))
            body = json.loads(payload)
        except (OSError, ValueError):
            continue
        if exclude_run_id and header.get("run_id") == exclude_run_id:
            continue
        key = record.coalesce_key(body) if isinstance(body, dict) else None
        if key and key.startswith("sizing:") and run_token.normalize_sizing_rel(root, key[len("sizing:"):]) == want:
            return SPOOL_REF_PREFIX + spool_id
    return None
