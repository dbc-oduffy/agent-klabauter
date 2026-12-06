"""
coordinator_core.ops.research_dir_restructure — JSON-RPC
"research.restructure_for_repeat_topic" op.

Purpose: Native replacement for the relay-protocol repeat-topic restructure fence
(coordinator/pipelines/relay-protocol.md:147 — ``mkdir -p docs/research/{topic}``
then two ``mv``s), invoked when the PM indicates a research topic will be
revisited: the dated result markdown and the archived paper-trail dir are moved
into the run-dir layout (``_research_layout``) under ``docs/research/{topic_slug}/``;
the run slug is the result basename after its date prefix:

    docs/research/{topic_slug}/{YYYY-MM-DD}-{run_slug}/synthesis.md
    docs/research/{topic_slug}/{YYYY-MM-DD}-{run_slug}/workdir/

``new_dir`` is the run dir. Both destinations must classify as run-child.

Crash/rerun story (Wave-3 settlement A5, AMENDS — implemented exactly as settled,
docs/plans/2026-07-22-wave-3-design-settlements-15-design-bear.md § A5): the two
renames are non-transactional by construction; recoverability comes from the
resumable per-step design, NOT from pretending atomicity. Each step ("dated
result" → topic dir; "paper trail" dir → topic dir) is an independently checked
step over ``mkdir(topic_dir, exist_ok=True)``, classified by the settled
four-state table BEFORE any mutation:

  src present + dest absent  → ``os.rename``; record the step in steps_applied.
  src absent  + dest present → step already done; skip as a no-op.
  src present + dest present → structured error naming BOTH paths (a rerun must
                               not guess which copy is canonical; CC-7).
  src absent  + dest absent  → structured error (substrate missing — the
                               caller's premise failed; CC-7).

A crash between the two renames leaves step 1 done, step 2 pending; the rerun
skips 1 and completes 2 — "completes whatever step is still pending". A full
rerun after success finds both steps already done and returns
``{restructured: false, steps_applied: []}`` with ``new_dir`` populated.

DEC-7 idempotency note: idempotency is achieved by the resumable step-order
check — each step's post-state (src absent + dest present) is exactly the state
the four-state table classifies as skip, so the second identical invocation
no-ops per step by construction, and a crash-interrupted state is COMPLETED on
rerun rather than merely detected. All four states of both steps are classified
before the first write, so an error state never leaves a partial mutation from
THIS invocation behind.

Scope: ``_OP_KEY_SCOPE`` will key this op ``"common_dir"`` (settlement A5
ratifies the manifest's scope verdict) — ``docs/research/`` is a top-level doc
dir shared across linked worktrees; ``repo_root`` arrives as the git common dir
and every path derives from ``main_worktree_root(repo_root)``, so a cross-repo
invocation restructures the CALLER's docs/research/, never agent-klabauter's own.
Registration on the other three surfaces (``__init__``/``op_scopes``/
``_registry_map``) lands in the separate CC-3 serial pass, not in this module.

Spec backlinks:
  docs/plans/2026-07-22-wave-3-design-settlements-15-design-bear.md § A5, § CC-1..CC-7
  docs/plans/2026-07-22-coordinator-ops-buildout-from-fence-inventory.md § Mandated resolvers
  state/audits/2026-07-22-command-payload-inventory/op-classification.tsv
  (restructure-research-dir-for-repeat-topic)

Negative-spec:
  - Does NOT shell out to anything — pure ``os``/``pathlib`` renames (CC-1; the
    legacy ``mv``s and ``mkdir -p`` are replaced natively, Windows-first).
  - Does NOT carry ``dry_run`` — the manifest contract for this op has no
    dry_run key, so CC-6 does not apply here.
  - Does NOT accept caller paths outside the worktree's ``docs/research/`` tree
    — both supplied paths are containment-checked against that root; an escape
    is a structured error, not a resolved write.
  - Does NOT guess on either CC-7 error state (both-present, both-absent) and
    never overwrites an existing destination.
  - Does NOT git-commit (the fence's surrounding commit stays with the caller).

Claim restatement: each step's touch-claim(s), if any, are re-declared onto
the post-move path immediately before that step's ``os.rename`` — a directory
tree (``paper_trail``) via ``coordinator_core.session.scope.
restate_touched_tree``, a single file (``dated_result``) via that module's
sibling ``coordinator_core.session.scope.restate_touched_path``. See
``_restructure_sync``'s docstring for why this does not disturb the
crash/rerun step protocol above.
"""

from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path
from typing import List, Optional, Tuple

from coordinator_core.ipc import register_op
from coordinator_core.ops import _research_layout as _layout
from coordinator_core.ops._path_guard import contained_path, safe_id
from coordinator_core.ops.fleet._common import main_worktree_root
from coordinator_core.session.core import resolve_session_id
from coordinator_core.session.scope import restate_touched_path, restate_touched_tree

_DATE_PREFIX = re.compile(r"^(\d{4}-\d{2}-\d{2})")

_STEP_DATED_RESULT = "dated_result"
_STEP_PAPER_TRAIL = "paper_trail"


def _err(error: str, **extra) -> dict:
    out = {"exit_code": 1, "restructured": False, "new_dir": "",
           "steps_applied": [], "error": error}
    out.update(extra)
    return out


def _date_prefix_of(name: str) -> Optional[str]:
    m = _DATE_PREFIX.match(name)
    return m.group(1) if m else None


def _classify_step(src: Path, dest: Path) -> str:
    src_present = src.exists()
    dest_present = dest.exists()
    if src_present and not dest_present:
        return "pending"
    if not src_present and dest_present:
        return "done"
    if src_present and dest_present:
        return "both_present"
    return "both_absent"


def _resolve_step_src(
    raw: str, worktree: Path, research_dir: Path
) -> Tuple[Optional[Path], Optional[str]]:
    if not raw:
        return None, "empty path"
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = worktree / candidate
    resolved = contained_path(candidate, [research_dir])
    if resolved is None:
        return None, (
            f"path escapes the worktree docs/research/ tree: {raw!r} "
            f"(root: {str(research_dir)!r})"
        )
    return resolved, None


def _restructure_sync(
    worktree: Path,
    research_dir: Path,
    topic_dir: Path,
    dated_result_raw: str,
    paper_trail_raw: str,
    session_id: str,
) -> dict:
    result_src, reason = _resolve_step_src(dated_result_raw, worktree, research_dir)
    if result_src is None:
        return _err(f"dated_result_path: {reason}")
    trail_src, reason = _resolve_step_src(paper_trail_raw, worktree, research_dir)
    if trail_src is None:
        return _err(f"archived_paper_trail_dir: {reason}")

    result_date = _date_prefix_of(result_src.name)
    if result_date is None:
        return _err(
            "dated_result_path basename does not start with a YYYY-MM-DD date "
            f"prefix: {str(result_src)!r} (caller premise failed; CC-7)"
        )
    trail_date = _date_prefix_of(trail_src.name)
    if trail_date is None:
        return _err(
            "archived_paper_trail_dir basename does not start with a YYYY-MM-DD "
            f"date prefix: {str(trail_src)!r} (caller premise failed; CC-7)"
        )

    run_slug = result_src.stem[len(result_date) + 1:] or topic_dir.name
    run_name = f"{result_date}-{run_slug}"
    if not _layout.RUN_RE.match(run_name):
        return _err(
            f"dated_result_path yields an invalid run name {run_name!r} "
            "(want YYYY-MM-DD-<lowercase-slug>; caller premise failed; CC-7)"
        )
    run_dir = topic_dir / run_name
    result_dest = run_dir / "synthesis.md"
    trail_dest = run_dir / "workdir"
    for dest in (result_dest, trail_dest):
        rel = dest.relative_to(research_dir).as_posix()
        if _layout.classify(rel) != _layout.RUN_CHILD:
            return _err(f"destination is not a run-dir child: {rel!r}")

    steps = [
        (_STEP_DATED_RESULT, result_src, result_dest),
        (_STEP_PAPER_TRAIL, trail_src, trail_dest),
    ]

    # Classify ALL steps before mutating ANYTHING — an error state on either
    # step aborts the whole invocation with zero writes from this call.
    states = {}
    for step_name, src, dest in steps:
        state = _classify_step(src, dest)
        if state == "both_present":
            return _err(
                f"step {step_name!r}: both src and dest exist — a rerun must "
                f"not guess which is canonical: src={str(src)!r} "
                f"dest={str(dest)!r}",
                src=str(src), dest=str(dest), step=step_name,
            )
        if state == "both_absent":
            return _err(
                f"step {step_name!r}: neither src nor dest exists — substrate "
                f"missing, caller premise failed: src={str(src)!r} "
                f"dest={str(dest)!r}",
                src=str(src), dest=str(dest), step=step_name,
            )
        states[step_name] = state

    cwd = str(worktree)
    steps_applied: List[str] = []
    if any(state == "pending" for state in states.values()):
        run_dir.mkdir(parents=True, exist_ok=True)
        for step_name, src, dest in steps:
            if states[step_name] != "pending":
                continue
            if session_id:
                if step_name == _STEP_PAPER_TRAIL:
                    restate_touched_tree(session_id, str(src), str(dest), cwd=cwd)
                else:
                    restate_touched_path(session_id, str(src), str(dest), cwd=cwd)
            os.rename(src, dest)
            steps_applied.append(step_name)

    return {
        "exit_code": 0,
        "restructured": bool(steps_applied),
        "new_dir": str(run_dir),
        "steps_applied": steps_applied,
    }


@register_op("research.restructure_for_repeat_topic")
async def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "research.restructure_for_repeat_topic" handler.

    Params:
        topic_slug              (str) — required; the persistent per-topic dir
                                        name under docs/research/. Must be a
                                        safe single path segment.
        dated_result_path       (str) — required; the dated result markdown
                                        (``YYYY-MM-DD-{topic}.md``), absolute
                                        or worktree-relative.
        archived_paper_trail_dir (str) — required; the archived paper-trail dir
                                        (``docs/research/archive/YYYY-MM-DD-…``),
                                        absolute or worktree-relative.

    Returns (exit_code 0):
        restructured  (bool)      — True iff at least one rename was applied.
        new_dir       (str)       — the topic dir path (always populated).
        steps_applied (list[str]) — subset of ["dated_result", "paper_trail"]
                                    actually renamed THIS invocation.
    Returns (exit_code 1): structured error with ``error`` naming the paths.
    """
    topic_slug = str(params.get("topic_slug") or "")
    dated_result_raw = str(params.get("dated_result_path") or "")
    paper_trail_raw = str(params.get("archived_paper_trail_dir") or "")

    if not topic_slug:
        return _err("missing required param: topic_slug")
    if not safe_id(topic_slug):
        return _err(f"topic_slug is not a safe path segment: {topic_slug!r}")
    if not dated_result_raw:
        return _err("missing required param: dated_result_path")
    if not paper_trail_raw:
        return _err("missing required param: archived_paper_trail_dir")
    if repo_root is None:
        return _err(
            "repo_root (engine common_dir) is required for "
            "research.restructure_for_repeat_topic"
        )

    worktree = main_worktree_root(repo_root)
    research_dir = worktree / "docs" / "research"
    topic_dir = research_dir / topic_slug

    session_id = resolve_session_id(str(worktree))

    return await asyncio.to_thread(
        _restructure_sync,
        worktree,
        research_dir,
        topic_dir,
        dated_result_raw,
        paper_trail_raw,
        session_id,
    )
