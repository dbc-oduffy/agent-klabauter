"""
coordinator_core.ops.session_hierarchy_derive — JSON-RPC "session_hierarchy.derive"
operation.

Purpose: query all handoffs (active + archived) in agent-klabauter's OWN checkout, derive
the session/workstream hierarchy projection (``coordinator_core.session_hierarchy.
derive.derive`` — the ported jq transform), and write a full-rebuild, atomic,
per-machine shard to ``state/session-hierarchy.<machine-slug>.json``.

Engine-self-checkout op (mirrors ``engine_drift.py``'s "inspects the engine's OWN
checkout" posture, but MUTATING rather than read-only): this op always targets
Agent-klabauter's own worktree, resolved via ``Path(__file__)`` + ``git rev-parse``, NOT any
caller-supplied ``repo_root`` — post-migration, handoffs live in agent-klabauter
(``coordinator_agent_klabauter_root``/state/handoffs, archive/handoffs) regardless of which
repo dispatches the call. ``repo_root`` is therefore accepted (handler signature
parity with every other op) and ignored. ``_OP_KEY_SCOPE`` classifies this op
``"none"`` for the same reason ``percolate.run``/``cartography.*``/``engine.drift``
are ``"none"`` — no per-caller repo state is consulted.

Self-registration: importing this module calls
``register_op("session_hierarchy.derive", _handler)`` as a side-effect. Add this
module to ``coordinator_core/ops/__init__.py`` (+ ``ops/_registry_map.py`` +
``ipc.py::_OP_KEY_SCOPE`` + ``authz/classification.py``) to complete registration —
central-registry edits are DEFERRED to the EM per the concurrent-build-wave
central-registry-deferral convention; see this chunk's
``central-reg/T3a-g3c.txt`` fragment.

CLI entrypoint: ``main(argv)`` is the direct-import target for the DoE trampoline
(``coordinator/bin/derive-session-hierarchy``, mirrors the ``handoff-gate-aging`` /
``scope-warning-resolve`` shape) — a plain synchronous call, NOT routed through the
JSON-RPC handler (no event loop needed for a CLI invocation with no repo_root
router to consult).

Spec backlink: coordinator-content-repo:pln-bash-to-naked-python-engine-mi-c09292 § T3a-g3c
Port of: derive-session-hierarchy.sh (DoE f0aa2d56, 2026-07-16)

Negative-spec:
- Does NOT re-implement the query-records enumeration/frontmatter-parse — reuses
  ``coordinator_core.ops.ceremony.records_query.query_records`` (the in-process,
  synchronous, non-RPC helper) for both ``handoff`` and ``handoff-archived`` types.
- Does NOT validate the written JSON with a post-write parse-check (the bash
  oracle's ``jq empty`` belt-and-suspenders) — a Python object built in-memory and
  serialised via ``json.dump`` cannot itself produce invalid JSON, so this is a
  deliberate simplification, not an omission (see the T3a-g3 recipe § 3 "Python
  port notes").
"""

from __future__ import annotations

MUTATES = ["state/session-hierarchy.*.json"]

import asyncio
import json
import logging
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import List, Optional

from coordinator_core.git.repo_root import show_toplevel
from coordinator_core.ipc import register_op
from coordinator_core.ops.ceremony.records_query import query_records
from coordinator_core.ops.emit._slug import machine_slug
from coordinator_core.ops.session_context import resolve_current_session_id
from coordinator_core.session.declared_writes import declare_write
from coordinator_core.session_hierarchy.derive import derive
from coordinator_core.win_portability import no_console_creationflags

_LOG = logging.getLogger(__name__)

_PROG = "derive-session-hierarchy"


def _engine_worktree_root() -> Optional[Path]:
    engine_dir = Path(__file__).resolve().parent
    out = show_toplevel(str(engine_dir))
    if not out:
        return None
    return Path(out)


def _atomic_write_json(path: Path, records: List[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(records, fh, indent=2)
            fh.write("\n")
        os.replace(tmp, path)
        # DR-276: declared AFTER the write lands, never before — the contract
        # is a report of what was ACTUALLY written, not of an intended
        # surface.
        declare_write(path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            print(f"skip: _atomic_write_json: os.unlink(tmp) failed: {sys.exc_info()[1]}", file=sys.stderr)
            pass
        raise


def _stats(records: List[dict]) -> dict:
    complete = sum(1 for r in records if (r.get("system") or {}).get("completeness") == "complete")
    partial = sum(1 for r in records if (r.get("system") or {}).get("completeness") == "partial")
    n_session = sum(1 for r in records if r.get("session_type") == "session")
    n_blitz = sum(1 for r in records if r.get("session_type") == "blitz")
    n_ws = sum(1 for r in records if r.get("session_type") == "workstream")
    return {
        "total": len(records),
        "session": n_session,
        "blitz": n_blitz,
        "workstream": n_ws,
        "complete": complete,
        "partial": partial,
    }


def _run(worktree_root: Path) -> dict:
    handoffs_active = query_records("handoff", worktree_root, limit=0)
    handoffs_archived = query_records("handoff-archived", worktree_root, limit=0)
    # 2026-09-06 (docs/plans/2026-09-06-partitioned-close-review-identity-
    # triage.md C1, AC2b): was `os.environ.get("CS_SESSION_ID", "")` — this op
    # is `@register_op("session_hierarchy.derive")`, so it is warm-reachable
    # directly, and under a warm-served request `os.environ` names whoever
    # spawned the resident server, not the session whose request this is.
    # `resolve_current_session_id` reads the per-request `session_identity_
    # override` ContextVar first (the caller's real identity, carried across
    # the wire) and falls back to the same env ladder cold, so the cold
    # (CLI/`main()`) path is unchanged. `CS_SESSION_ID` itself was never a
    # name any resolver in this repo populates via the warm-carried-identity
    # mechanism, so retaining it would have kept this stamp permanently
    # spawner-attributed under warm dispatch. Same shape/consequence as
    # `ops/queue_append.py`'s own `created_by_session` field (D1's applied
    # pattern) — this op stamps the identical field name.
    created_by_session = resolve_current_session_id() or ""

    records = derive(handoffs_active, handoffs_archived, created_by_session, repo_root=worktree_root)

    slug = machine_slug()
    output_file = worktree_root / "state" / f"session-hierarchy.{slug}.json"
    _atomic_write_json(output_file, records)

    stats = _stats(records)
    stats["output_file"] = str(output_file)
    stats["machine_slug"] = slug
    return stats


@register_op("session_hierarchy.derive")
async def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "session_hierarchy.derive" handler.

    Params: none consumed. ``repo_root`` is accepted for handler-signature
    parity but IGNORED — this op always targets agent-klabauter's own checkout (see
    module docstring "Engine-self-checkout op").

    Returns the stats dict (``total``/``session``/``blitz``/``workstream``/
    ``complete``/``partial``/``output_file``/``machine_slug``), or
    ``{"error": "engine worktree unresolvable"}`` if the engine's own git
    worktree cannot be resolved (fail-soft, mirrors ``handoff_lineage_
    ancestry``'s absent-``repo_root`` empty-payload posture rather than
    raising).
    """
    worktree_root = await asyncio.to_thread(_engine_worktree_root)
    if worktree_root is None:
        _LOG.warning("session_hierarchy.derive: engine worktree unresolvable")
        return {"error": "engine worktree unresolvable"}
    return _run(worktree_root)


def main(argv: List[str]) -> int:
    worktree_root = _engine_worktree_root()
    if worktree_root is None:
        print(f"{_PROG}: engine worktree unresolvable (git rev-parse failed)", file=sys.stderr)
        return 1

    print(f"[{_PROG}] Engine worktree: {worktree_root}", file=sys.stderr)
    stats = _run(worktree_root)
    print(f"[{_PROG}] Output: {stats['output_file']}", file=sys.stderr)
    print(f"[{_PROG}] Done.", file=sys.stderr)
    print(f"[{_PROG}]   Total records : {stats['total']}", file=sys.stderr)
    print(f"[{_PROG}]   session       : {stats['session']}", file=sys.stderr)
    print(f"[{_PROG}]   blitz         : {stats['blitz']}", file=sys.stderr)
    print(f"[{_PROG}]   workstream    : {stats['workstream']}", file=sys.stderr)
    print(f"[{_PROG}]   complete      : {stats['complete']}", file=sys.stderr)
    print(f"[{_PROG}]   partial       : {stats['partial']}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
