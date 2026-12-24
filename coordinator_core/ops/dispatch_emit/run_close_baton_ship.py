"""
coordinator_core.ops.dispatch_emit.run_close_baton_ship -- the inline ``baton-ship`` close leg.

Purpose: for each baton the run claims, write the ship stamp (``deployment_state: shipped``,
``shipped_in``) and append one Session Ledger row, as file writes with no git and no process
spawn, so the baton files can ride the coded-stamp commit's ``also_commit``.

Negative-spec:
  - ``sha`` is the landed work commit, never the stamp commit (a file cannot name the commit
    that contains it).
  - Calls the verbs' sync text forms (``stamp_apply``, ``ship_apply``, ``append_apply``)
    directly, never their CLIs or IPC; the owed verbs compose inside one ``locked_rmw`` write.
  - A baton already stamped ``shipped_in`` this sha with this run's ledger row is
    ``discharged``; a rerun appends no second ledger row.
  - The ledger row's summary is the fixed ``run <run_id> shipped in <sha8>`` text: it names the
    run, it is not judge prose.
  - ``ship_delivered`` is the one decision every close route calls: a claimed baton ships only when it
    is the run's own baton or carries a deliverable_id the run delivers. Commit trailers are not evidence.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Optional, Sequence

from coordinator_core.frontmatter.primitives import read_fm_field_unquoted, split_frontmatter
from coordinator_core.ops.dispatch_emit.run_close import LegResult

_CEREMONY = "run-close"
_SIZING_ID = re.compile(r"^deliverable_id:\s*[\"']?([^\s\"']+)", re.MULTILINE)


def _marker(run_id: str, sha: str) -> str:
    return f"run {run_id} shipped in {sha[:8]}"


def _read(root: Path, rel: str) -> Optional[str]:
    try:
        return (root / rel).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _stamped(text: str, sha: str) -> bool:
    split = split_frontmatter(text)
    if split is None:
        return False
    shipped_in = read_fm_field_unquoted(split.fm_text, "shipped_in")
    state = read_fm_field_unquoted(split.fm_text, "deployment_state")
    return bool(shipped_in) and state == "shipped" and sha.startswith(shipped_in[:8])


def _has_ledger_row(text: str, run_id: str, sha: str) -> bool:
    marker = _marker(run_id, sha)
    in_ledger = False
    for line in text.splitlines():
        if line.startswith("## "):
            in_ledger = line.strip().lower().startswith("## session ledger")
            continue
        if in_ledger and marker in line:
            return True
    return False


def _ship_baton(
    root: Path, rel: str, run_id: str, sha: str, text: str,
) -> tuple[bool, Optional[str]]:
    """Apply the owed verbs in one locked write; return whether bytes changed and any refusal."""
    from coordinator_core.locked_write import LockTimeout, MutateAbort, locked_rmw

    need_stamp = not _stamped(text, sha)
    need_row = not _has_ledger_row(text, run_id, sha)
    if not (need_stamp or need_row):
        return False, None
    stage = ["stamp"]
    changed = False

    def compose(old: str) -> str:
        nonlocal changed
        from coordinator_core.ops.handoff_append_session_ledger import append_apply, append_apply_unclaimed
        from coordinator_core.ops.handoff_stamp import stamp_apply
        from coordinator_core.ops.handoff_transition import ship_apply

        new = old
        if need_stamp:
            stage[0] = "stamp"
            new = stamp_apply(
                new, {"handoff_path": rel, "sha": sha[:8], "kind": "ship-commit"}, repo_root=root
            )
            stage[0] = "ship"
            new = ship_apply(new, {"handoff_path": rel, "verb": "ship"}, repo_root=root)
        if need_row:
            stage[0] = "ledger row"
            split = split_frontmatter(new)
            status = read_fm_field_unquoted(split.fm_text, "status") if split else None
            append = append_apply if status in ("claimed", "consumed") else append_apply_unclaimed
            new = append(
                new,
                {"handoff_path": rel, "summary": _marker(run_id, sha), "closing_ceremony": _CEREMONY},
                repo_root=root,
            )
        changed = new != old
        return new

    try:
        locked_rmw(root / rel, compose, repo_root=root)
    except MutateAbort as exc:
        reply = exc.args[0] if exc.args else None
        error = reply.get("error") if isinstance(reply, dict) else reply
        return False, f"{stage[0]} refused: {error}"
    except (LockTimeout, OSError) as exc:
        return False, f"{stage[0]} refused: {exc}"
    return changed, None


def _posix(rel: str) -> str:
    return str(rel).replace("\\", "/")


def run_deliverable_ids(root: Path, plan_rel: Optional[str]) -> frozenset:
    """The ids a run delivers: its plan's ``deliverable_id`` and ``trailer_deliverable_ids``, and the
    ``deliverable_id`` of the sizing the plan cites. Empty when the plan or sizing is unreadable."""
    text = _read(root, plan_rel) if plan_rel else None
    if text is None:
        return frozenset()
    from coordinator_core.ops.dispatch_emit.commit_request import (
        plan_deliverable_id,
        plan_trailer_deliverable_ids,
        valid_deliverable_id,
    )

    text = text.replace("\r\n", "\n")
    ids = {i for i in (plan_deliverable_id(text), *plan_trailer_deliverable_ids(text)) if i}
    split = split_frontmatter(text)
    cited = read_fm_field_unquoted(split.fm_text, "sizing_object") if split else None
    rel = _posix(cited) if cited else ""
    sizing = _read(root, rel) if rel and not rel.startswith("/") and ".." not in rel.split("/") else None
    found = _SIZING_ID.search(sizing) if sizing is not None else None
    did = valid_deliverable_id(found.group(1)) if found else None
    if did:
        ids.add(did)
    return frozenset(ids)


def _own_baton(root: Path, run_id: str) -> Optional[str]:
    """The baton the run's gate recorded under the bare run id (the close-job key may end ``.workflow``)."""
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_baton

    bare = run_id[: -len(".workflow")] if run_id.endswith(".workflow") else run_id
    rel = read_run_baton(root, bare)
    return _posix(rel) if rel else None


def split_delivered(
    root: Path, run_id: str, plan_rel: Optional[str], claimed_batons: Sequence[str]
) -> tuple:
    """``(delivered, undelivered)`` over *claimed_batons*, order kept.

    A baton is delivered when it is the run's own baton, or its ``deliverable_id`` is one the run
    delivers (``run_deliverable_ids``). An unreadable baton, or one naming no id, is not delivered
    unless it is the run's own. Reads only the run's records and each claimed baton's head.
    """
    own = _own_baton(root, run_id)
    ids = run_deliverable_ids(root, plan_rel)
    delivered: list = []
    undelivered: list = []
    for rel in claimed_batons:
        if own is not None and _posix(rel) == own:
            delivered.append(rel)
            continue
        text = _read(root, rel) if ids else None
        split = split_frontmatter(text.replace("\r\n", "\n")) if text is not None else None
        did = read_fm_field_unquoted(split.fm_text, "deliverable_id") if split else None
        (delivered if did and did in ids else undelivered).append(rel)
    return delivered, undelivered


def ship_delivered(
    root: Path,
    run_id: str,
    claimed_batons: Sequence[str],
    sha: str,
    plan_rel: Optional[str] = None,
    refuse: Optional[str] = None,
) -> tuple:
    """Ship the claimed batons the run delivered; returns ``(LegResult, shipped)``.

    ``shipped`` is the delivered batons when the leg ``ran``, else empty. Undelivered batons keep
    their bytes and are named in the detail; with none delivered the leg is ``not-applicable``.
    *refuse* fails the leg when something is delivered (a gate on shipping, never on skipping).
    """
    if not claimed_batons:
        return LegResult("not-applicable", "run claims no baton"), []
    delivered, left = split_delivered(root, run_id, plan_rel, claimed_batons)
    note = f"left unshipped, not delivered by this run: {', '.join(left)}" if left else ""
    if not delivered:
        return LegResult("not-applicable", note), []
    if refuse:
        return LegResult("failed", refuse), []
    result = baton_ship_leg(root, run_id, delivered, sha)
    if note:
        result = LegResult(result.status, f"{result.detail}; {note}")
    return result, (delivered if result.status == "ran" else [])


def baton_ship_leg(
    root: Path, run_id: str, claimed_batons: Sequence[str], sha: str,
    *, written_paths: list[str] | None = None,
) -> LegResult:
    """Stamp each claimed baton shipped at *sha* and append its Session Ledger row.

    ``not-applicable`` with no claimed baton; ``discharged`` when every baton already carries
    this sha's stamp and this run's ledger row; ``failed`` naming the first baton that refused;
    otherwise ``ran``. Reruns write nothing for a baton already done.
    If supplied, ``written_paths`` records completed writes, including before a later refusal.
    """
    if not claimed_batons:
        return LegResult("not-applicable", "run claims no baton")
    if not sha:
        return LegResult("failed", "no landed work commit to stamp shipped_in with")
    wrote = False
    for rel in claimed_batons:
        text = _read(root, rel)
        if text is None:
            return LegResult("failed", f"{rel}: baton not readable")
        if _stamped(text, sha) and _has_ledger_row(text, run_id, sha):
            continue
        changed, error = _ship_baton(root, rel, run_id, sha, text)
        if error is not None:
            return LegResult("failed", f"{rel}: {error}")
        if changed and written_paths is not None:
            written_paths.append(_posix(rel))
        wrote = True
    names = ", ".join(claimed_batons)
    if not wrote:
        return LegResult("discharged", f"already shipped at {sha[:8]}: {names}")
    return LegResult("ran", f"shipped at {sha[:8]}: {names}")
