"""
coordinator_core.ops.dispatch_emit.op — JSON-RPC "dispatch.emit" operation.

Purpose: thin RPC wrapper that registers the dispatch-emit pipeline
(``spine_read`` -> ``wave_map`` -> ``pathspec`` -> ``emit``,
docs/plans/2026-08-12-emitter-turns-a-spine-into-one-workflow.md § C5) as an
op, and is the ONE place in this pipeline that touches disk for a write.
Every upstream module (``spine_read.py``, ``wave_map.py``, ``pathspec.py``,
``emit.py``) is pure — this module composes their output via
``emit.emit_script`` and writes the resulting script TEXT to a caller-named
path, path-guarded through ``coordinator_core.ops._path_guard.contained_path``
before the write (never written unguarded).

Unlike ``workflow.scaffold`` (returns text only, no disk write) and
``workflow.validate`` (reads a caller-supplied path, guarded via
``coordinator_core.cartography._guard.path_guard``), this op is the WRITE
leg — mirrors the containment shape most write-ops in this package family
use (``coordinator_core.ops._path_guard.contained_path`` with an explicit
``allowed_roots`` list), not the read-only ``cartography._guard`` shape.

Wire params:
    plan_path (str, required unless the queue route is used) — plan file to
                                     read the task spine from (passed straight
                                     to ``emit.emit_script``). Mutually
                                     exclusive with ``queue``/``profile``
                                     (``QueuePlanConflictError``).
    queue (list[str], required for the queue route) — one or more queue
                                     directories, forwarded to
                                     ``queue_emit.emit_queue_script``. Present
                                     (with ``profile``) selects the queue
                                     route instead of the plan route; queue
                                     input never falls back to the wave path.
    profile (str, required for the queue route) — the queue-grind profile
                                     name, forwarded to
                                     ``queue_emit.emit_queue_script``.
    profile_dir (str, required for the queue route) — directory
                                     ``<profile>.yaml`` lives under.
                                     Deliberately NOT containment-guarded
                                     against ``repo_root``/``target_root``:
                                     unlike ``queue`` (row content), a DoE
                                     profile is an operator-trusted input
                                     that routinely lives in a different
                                     repo (coordinator-content-repo) than the one whose
                                     rows are being closed. Guarding it here
                                     would refuse a legitimate cross-repo
                                     profile_dir in production.
    appetite (str, optional, default "standard") — forwarded to
                                     ``queue_emit.emit_queue_script``.
    overrides (dict, optional)    — knob overrides, keys ⊆ {"where", "limit",
                                     "budget_tokens"}, forwarded verbatim.
    output_path (str, required)   — path to write the emitted ``.mjs`` script
                                     to. Path-guarded under ``target_root``
                                     BEFORE the file is written. On the queue
                                     route, its guarded parent is passed to
                                     ``emit_queue_script`` as ``run_dir``.
    target_root (str, optional)   — explicit containment root. If omitted,
                                     the containment root defaults to
                                     ``repo_root`` (the per-request resolved
                                     repo root) when the caller's request
                                     carries one, so the guard meaningfully
                                     constrains a WRITE op (unlike a
                                     parent-of-output default, which is
                                     trivially satisfied by any path). Only
                                     when ``repo_root`` is unavailable does
                                     this fall back to ``output_path``'s own
                                     parent directory — the same
                                     default-derivation shape
                                     ``workflow.validate`` uses for its
                                     READ-only guard.
    name (str, optional)          — forwarded to ``emit.emit_script``.
    description (str, optional)   — forwarded to ``emit.emit_script``.
    pipeline (str, optional)      — the PIPELINE route: a DoE manifest name
                                     (``<content-root>/pipelines/**/<name>.manifest.yaml``).
                                     Needs ``brief`` (non-empty) and ``repo_root``
                                     or ``target_root``; optional ``subjects``
                                     (a list of strings or objects with a ``subject``
                                     key, or a research spec object with ``subjects``
                                     and ``topics``), ``lists`` (name -> list; a roster
                                     entry is ``{slug, agent_type}`` or ``slug=agent_type``),
                                     ``scratch_dir`` (repo-relative,
                                     guarded), ``flags`` (str->str|bool) and ``validator``
                                     (a one-line command; ``{{validator}}`` fills it, and a
                                     stage naming that token is emitted only when it is
                                     given, so a manifest fans it per batch with
                                     ``over: inputs.<list>``). Exclusive of
                                     every other route selector
                                     (``PipelineParamConflictError``). Output
                                     defaults to
                                     ``scratch/warp/<run-id>.workflow.mjs``;
                                     receipt extras add pipeline/run_id/
                                     manifest_sha256/subjects. Emit-only. Every
                                     emit declares the run's scratch dir as a
                                     per-run output root readers may write
                                     across a repo boundary
                                     (``bump_out_of_repo_tool_write`` honours
                                     it); the reply carries ``run_output_root``
                                     (absolute).
    launcher_child (bool, optional) — ask route: render the script for a
                                     launcher to start. It holds no
                                     ``workflow()`` reader, so it can never
                                     nest; the stage op writes a staged
                                     twin the launcher starts with no args.
                                     Only the launcher's emit leg sets it.
    headless_runner (bool, optional) — the script is fired headless (node on
                                     ``workflow_fire/runtime.mjs``), not by
                                     the Workflow tool: the Workflow runner's
                                     byte cap is not enforced at emit.
                                     ``engine_ask.submit`` sets it.
    resume_missing (bool, optional) — pipeline route: re-emit only what an
                                     interrupted run did not finish. Needs the
                                     interrupted run's ``scratch_dir``. Each
                                     element of an ``over: inputs.<list>`` stage
                                     whose filled ``output`` is already a
                                     non-empty file is dropped from the emitted
                                     script; the reply and receipt carry
                                     ``resume_missing: {list: {expected,
                                     present, missing}}``. Refused when no stage
                                     fans over an input list or nothing is missing.
    labels (list[str], optional)  — pipeline or research route: spawn only the fan-out agents
                                     carrying these labels (``<stage>:<n>``, or
                                     ``<subject>:<stage>:<n>``; in a research chain
                                     ``<segment>/<label>``, a bare label the root
                                     segment's), even when their output
                                     exists; every other fan-out agent is not spawned.
                                     Absent, the script is unchanged. Needs a
                                     non-empty list of non-empty strings.
    code_lookup (str | {mode, commit}, optional) — research and pipeline routes:
                                     ``example_retrieval_repo_first`` or ``engine_corpus_only``
                                     (``code_lookup.resolve``). The latter is reported
                                     under the reply and receipt key ``code_lookup``.
    revision_kinds (dict, optional) — research route with ``from_sizing``:
                                     ``{revision id: question|note|constraint|direction}``;
                                     an unmarked revision is a note.
    question_source (dict, optional) — research route with ``from_sizing``:
                                     ``{path, sha256}`` of a sealed ask.md whose
                                     question text is used byte-for-byte. Without
                                     it, a sizing that rewords the recorded ask of
                                     an unfinished run, or a recorded ask that
                                     differs from the original wording on record,
                                     is refused.
    cloud_spawn (dict, optional)  — the CLOUD-SPAWN route: ``{kind: probe|worker,
                                     source_repo, parent_session_id,
                                     channel_pr, question}``. Replies
                                     ``{"ok": True, "create_session":
                                     {source_url, prompt, title}}`` and writes
                                     nothing; mutually exclusive with every
                                     other route param. See
                                     ``cloud_spawn_brief``.

    session_id (str, optional)    — recorded verbatim in the provenance
                                     receipt. Absent, the fleet-canonical
                                     ``session.core.resolve_session_id``
                                     ladder answers (bound request identity,
                                     ``COORDINATOR_SESSION_ID``,
                                     ``CLAUDE_SESSION_ID``,
                                     ``CLAUDE_CODE_SESSION_ID``); absent all
                                     of those, the empty string. NEVER
                                     minted — see ``_receipt_session_id``.

    ask (str | true, optional)    — the ASK route: a raw prompt, or true with
                                     ``sizing_path``. Composes the one
                                     in-session script via
                                     ``ask_compose.compose_ask_script``; output
                                     defaults to
                                     ``scratch/warp/<run-id>.workflow.mjs``.
                                     The reply adds ``run_id``.
    writes (list[str], optional)  — the ask's file footprint (XS); refused at
                                     emit when any path is outside repo root.
    exact_tests (list[str], optional) — one exact per-run test list (files or
                                     node ids), validated before anything is
                                     minted and pinned to the run's record;
                                     ask, plan and inventory routes only.
    sizing_path (str, optional)   — an existing sizing under
                                     ``state/sizings/``; implies the ASK route.
                                     Exclusive of plan/inventory/queue
                                     (``SizingPathConflictError``).
    baton (str, optional)         — ASK route: an existing baton under
                                     ``state/handoffs/``; deliverable_id (str,
                                     optional) must equal its id.

Reply fields:
    {"path": "<written path>", "ok": bool,
     "findings": [{"severity","code","message","line"?}, ...],
     "error_count": int, "warn_count": int,
     "receipt": "<written receipt path>" | None,
     "fire_args": {"repoRoot": "<posix root>", "runToken"?: "<hex>"} | absent,
     "run_id", "scratch_dir": ask/pipeline routes (scratch_dir: pipeline only)}
    ``receipt`` names the provenance sidecar written beside the script, or is
    ``None`` when it could not be written — receipt writing is best-effort and
    never fails the emit (§ The receipt is a property of emitting).
    ``ok := error_count == 0`` (WARN findings never fail the verdict) — the
    same run_checks verdict shape ``workflow.validate`` returns. The op
    writes the script to disk and returns this verdict for transparency; it
    does not refuse to write on a non-zero ``error_count`` — ``emit.py``'s
    own construction already targets AC5's zero-ERROR bar, and any refusal
    for an under-declared spine (``NoWavesError``, ``NoWritesDeclaredError``)
    is raised by ``emit_script``/``pathspec.py`` BEFORE this op ever reaches
    the write, and propagates uncaught. ``pathspec.NoTestTargetError`` is
    NOT one of these any more: ``emit.compose_script`` catches it and
    degrades to a falsifier phase or a loud no-test-phase narration instead
    of vetoing the emit — see ``emit.py`` module docstring § The terminal
    phase degrades, it never vetoes.
    ``fire_args`` is present, plan route only, when
    ``repo_root or _repo_root_for_plan(plan_path)`` resolves to a root —
    ``{"repoRoot": Path(root).as_posix()}``, a convenience for a caller that
    hand-fires from this reply. The key is OMITTED (never ``null``) when
    nothing resolves, and never present on the queue route. This is
    independent of ``fire.py``'s own root binding at fire time (which
    resolves and binds its own root regardless of whether this reply carries
    the key) — backward compatible, and a script emitted before this field
    existed still fires by ignoring an absent ``args``. On the ask route, when the emit minted
    the run's commit token, ``fire_args.runToken`` carries it: the launch args are the token's
    only carrier, never the script's bytes or a file under the repo.

The receipt is a property of emitting, not of one repo's wrapper:
    Every emission route writes a provenance sidecar at
    ``<script>.mjs.emitted.json``. The OTHER producer of that same sidecar is
    coordinator-content-repo's wrapper CLI ``coordinator/bin/emit-dispatch-workflow.py``
    (``_write_emission_receipt`` / ``script_sha256`` / ``restamp``), and the
    consumer is a DoE-side hook that verifies ``sha256`` against the script
    bytes on disk. The shape is therefore a CROSS-REPO CONTRACT: same keys,
    same raw-bytes digest, same ``isoformat(timespec="seconds")``, same
    ``json.dumps(..., indent=2, sort_keys=True) + "\\n"`` serialisation. A
    receipt differing by one key reads as tampering to that hook, which is
    worse than no receipt at all. The shape is REIMPLEMENTED here, never
    imported: agent-klabauter must not depend on a DoE path. Before this op wrote it,
    provenance depended on WHICH route emitted — a script emitted through the
    registered op was indistinguishable from a hand-authored one.

    The receipt is read by a FIRING GATE, not only by humans. ``session_id``
    and ``sha256`` are load-bearing: an empty or mismatched value has a
    behavioural consequence, not merely a loss of provenance. A receipt naming
    no session reads to the gate as a peer's claim and the emission is REFUSED
    at fire time ("its receipt names session ; this session is <id>") — which
    is why ``session_id`` resolves through the fleet-canonical ladder rather
    than a single env var, and why a mis-hashed ``sha256`` reads as tampering.

Negative-spec:
  - Does NOT derive waves, pathspecs, or script text itself — delegates
    entirely to ``emit.emit_script`` (plan route) or
    ``queue_emit.emit_queue_script`` (queue route). This module's only
    original code is the path guard, the route dispatch, the foreign-emission
    refusal, and the disk write.
  - Does NOT accept ``plan_path``/``inventory_path`` together with
    ``queue``/``profile`` — ``QueuePlanConflictError`` refuses the
    combination before either route runs.
  - Does NOT enumerate the tree, glob, or shell out. Exactly TWO filesystem
    targets, both fixed by the caller's one already-guarded ``output_path``
    and neither discovered by survey: (1) the guarded ``output_path`` itself —
    ``is_file()``/``read_bytes()``/``stat()`` for the foreign-emission
    comparison, one ``Path.write_text()``, and one ``read_bytes()`` to digest
    the bytes that actually landed; (2) the provenance receipt beside it,
    whose path is ``Path.with_name()`` off the ALREADY-GUARDED
    ``guarded_path`` — never off the raw ``output_path``, since deriving a
    write target from the unguarded input would reintroduce exactly the path
    escape ``contained_path`` exists to stop. Covered by
    ``tests/test_no_tree_survey.py``'s AST gate (extended to ``emit.py``;
    this module reads/writes no tree-survey surface of its own to gate).
  - Does NOT make ``output_path`` unique per session. Resume addresses the
    script by its deterministic name, so uniqueness would break resume;
    ``ForeignEmissionError`` is the mechanism instead.

Spec backlink: pln-the-emitter-turns-a-plan-spine-d08dda § C5
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import os
import re
import shlex
import stat
import sys
import threading
import time
import uuid
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Collection, Any, Callable, Optional, Sequence

from coordinator_core._content_root_primitive import content_root_for
from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.bounded_io import run_bounded
from coordinator_core.cartography._guard import PathEscapeError
from coordinator_core.content_root import read_content_root
from coordinator_core.git.commit_trailers import read_host_commit_trailers
from coordinator_core.ipc import register_op
from coordinator_core.locked_write import contended_lock_wait_secs, held_lock
from coordinator_core.ops._path_guard import contained_path
from coordinator_core.ops._research_grounding import GROUNDING_REPORT
from coordinator_core.ops._workflow_contract import Severity, run_checks
from coordinator_core.ops.dispatch_emit.ask_contract import (
    ASK_SOURCE_PM,
    ASK_SOURCE_RELAYED,
    ASK_SOURCES,
    ASK_TEXT_FILE,
    RECORD_DIR_ROOT,
    RELAYED_ASK_FILE,
    RUN_DIR_ROOT,
    HALT_PARKED,
    STOP_AFTER_CLEAR,
    STOP_AFTER_FILE,
    STOP_AFTER_KEY,
    STOP_AFTER_PLAN,
    lineage_stop_after,
    park_discharged,
    record_dir,
    stop_after_cleared,
    stop_after_plan_live,
    write_resume_park_cut,
    write_stop_after_clear,
    write_stop_after_marker,
)
from coordinator_core.ops.dispatch_emit import code_lookup as _code_lookup
from coordinator_core.ops.dispatch_emit import emit_failure as _emit_failure
from coordinator_core.ops.dispatch_emit import route_preference as _route_pref
from coordinator_core.ops.dispatch_emit import run_pins as _run_pins
from coordinator_core.ops.dispatch_emit.ask_fanout_contract import slice_ask_source
from coordinator_core.ops.dispatch_emit import ask_staged_prompts as _asp
from coordinator_core.ops.dispatch_emit.ask_staged_prompts import PROMPTS_DIR, deliver_script
from coordinator_core.ops.dispatch_emit.blob_pins import read_input_text
from coordinator_core.ops.dispatch_emit.extant_work import normalized_ask_hash
from coordinator_core.ops.dispatch_emit.run_id_occupancy import spent_run_reason
from coordinator_core.ops.dispatch_emit.run_token import normalize_sizing_rel
from coordinator_core.ops.dispatch_emit.cloud_spawn_brief import build_cloud_spawn
from coordinator_core.ops.dispatch_emit.delivery_credit import rows_backed_before_base
from coordinator_core.ops.dispatch_emit.grind_admission import NOT_ADMITTED_EXTRA_KEY
from coordinator_core.ops.dispatch_emit.emission_receipt import (
    _load_review_inputs,
    _receipt_session_id,
    _script_sha256,
    _write_emission_receipt,
    emission_receipt_path,
)
from coordinator_core.ops.dispatch_emit.emit import (
    _AGENT_MODEL_GRAMMAR_RE,
    check_agent_types_resolve,
    check_runner_agent_definitions,
    NoReviewStageError,  # noqa: F401 -- re-exported for callers
    NoWavesError,
    ScriptOverCapError,
    UnresolvedAgentTypeError,
    emit_script,
    resolve_agent_type_host,
    resolve_script_agent_types,
)
from coordinator_core.ops.dispatch_emit.pipeline_contract import (
    RUN_ID_PREFIX,
    PipelineEmitRefused,
    PipelineInputs,
    MANIFEST_SUFFIX,
    PIPELINES_DIR,
    segment_name,
    subject_key,
)
from coordinator_core.ops.dispatch_emit.pipeline_inputs import normalize_lists, subjects_from_value
from coordinator_core.ops.dispatch_emit.falsifier_integrity_phase import (
    plans_with_falsifier,
    review_inputs,
    review_specs,
)
from coordinator_core.ops.dispatch_emit.inventory_mint import (
    _DEP_KIND_LIVE,
    DEFAULT_MAX_INVENTORY_ROWS,
    InventoryTooLargeError,
    _resolve_dep_kinds,
    _row_body,
    _split_footprint,
    _split_id_list,
    _strip_backtick,
    mint_spine,
    parse_chunk_table,
    record_repo_root,
)
from coordinator_core.ops.dispatch_emit.landed_reconcile import reconcile_done_noop, reconcile_landed_detail
from coordinator_core.ops.dispatch_emit.tranche_chain import (
    inventory_record_for,
    recorded_tranche_state,
    stamp_tranche_state,
)
from coordinator_core.ops.dispatch_emit.queue_emit import QueuePathEscapeError, emit_queue_script
from coordinator_core.ops.dispatch_emit.request_validation import Field, validate_params
from coordinator_core.ops.read_frontmatter_field import read_frontmatter_field
from coordinator_core.ops.review_mint import op as review_mint_op  # noqa: F401 -- patched via this module by tests
from coordinator_core.ops.review_mint.roster import (
    EMIT_ROUTE_INVENTORY,
    EMIT_ROUTE_PLAN,
    EMIT_ROUTE_QUEUE,
)
from coordinator_core.session.output_tree_layout import is_month_dir
from coordinator_core.session.record_homes import home_dir
from coordinator_core.ops._param_alias import aliased_param, spellings

def _arrival_session(params: dict) -> dict:
    """The caller-session receipt fields for an EmBrief recomposed with no loaded brief behind it."""
    from coordinator_core.ops.dispatch_emit import ask_brief as _ask_brief

    sid = _receipt_session_id(params)
    return {"session_id": sid, "session_provenance": _ask_brief.session_provenance(sid, explicit=bool(params.get("session_id")))}


def _require_em_context_arrival(params: dict, em_brief: Any, root: Path) -> Any:
    """Return the EmBrief the emit composes, carrying the EM-context block named by `em_context_digest`.
    No digest, no check. A block missing from the brief is recomposed from the recorded body (and `params["ask_brief"]`
    updated when the inline brief was the carrier); a digest with no record refuses, naming the drop site.
    Trap: the digest names the full brief, which `load_em_brief` truncates past its byte cap."""
    from coordinator_core.ops.dispatch_emit import em_context_record
    from coordinator_core.ops.sizing_intake_contract import EM_CONTEXT_MARKER, em_context_digest, with_em_context

    digest = params.get("em_context_digest")
    if not digest:
        return em_brief
    text = params.get("ask_brief")
    if not text and params.get("ask_brief_file"):
        try:
            text = (Path(root) / str(params["ask_brief_file"])).read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            text = None
    if not text and em_brief is not None:
        text = em_brief.text
    if isinstance(text, str) and EM_CONTEXT_MARKER in text:
        if em_context_digest(text.rsplit(EM_CONTEXT_MARKER, 1)[1]) == digest:
            return em_brief
    from coordinator_core.ops.dispatch_emit import ask_brief as _ask_brief
    from coordinator_core.ops.dispatch_emit.sizing_fire import SizingFireRefused

    body = em_context_record.recorded(root, str(digest))
    if body is not None:
        if params.get("ask_brief"):
            params["ask_brief"] = with_em_context(params["ask_brief"], body)
            if em_brief is not None:
                return replace(em_brief, text=params["ask_brief"], source="inline")
            return _ask_brief.EmBrief(text=params["ask_brief"], source="inline", context=(), **_arrival_session(params))
        if em_brief is not None:
            return replace(em_brief, text=with_em_context(em_brief.text, body))
        return _ask_brief.EmBrief(text=with_em_context(None, body), source="inline", context=(), **_arrival_session(params))
    site = em_context_record.drop_site(params, em_brief.text if em_brief is not None else None, root)
    raise SizingFireRefused([
        f"em_context {str(digest)[:12]} did not arrive at {site}: no EM-context block matches it and no body is "
        "recorded under it. Recover with "
        f"`dispatch.minted_run {{\"run_id\":\"<run>\",\"action\":\"{em_context_record.RECOMPOSE_ACTION}\"}}`."
    ])


def _installed_plugin_root() -> Optional[str]:
    """The coordinator plugin's content root from the on-disk install (the
    harness install record, then the configured content root); None when no
    install is found. File reads only -- the emitter subprocess carries no
    harness plugin env, so ``CLAUDE_PLUGIN_ROOT`` alone under-reports."""
    from coordinator_core.subagent_sandbox.provision_report import resolve_plugin_root

    return resolve_plugin_root()


# Generator-provenance: writes the emitted script to a caller-supplied,
# path-guarded output_path -- no fixed target, purely caller-named.
GENERATES = []


class InventoryOutsideRepoError(ValueError):
    """The inventory record sits outside the repo's `state/mise-inventory/`."""


class InventoryPathConflictError(ValueError):
    """Raised when a caller passes both ``plan_path`` and ``inventory_path``.

    Mutually exclusive: ``plan_path`` names a hand-authored plan-tasks
    spine to emit directly; ``inventory_path`` names a mise-inventory
    record this op mints a spine FROM first
    (``inventory_mint.mint_spine``), then emits. Accepting both would leave
    one of the two silently ignored -- see
    ``docs/plans/2026-09-18-doe-holds-no-scripts.md`` § S1-C4.
    """


class QueueRootMissingError(ValueError):
    """Raised on the queue route when neither the request's ``repo_root``
    nor an explicit ``target_root`` param is given.

    The queue route resolves relative ``queue`` directories against
    ``target_root`` (S5) -- with neither supplied, ``target_root`` would
    silently default to ``output_path``'s own parent (the plan route's
    fallback), anchoring queue-dir resolution and containment to wherever
    the caller happened to name ``output_path``, not the repo the queue
    rows actually live in. Refused rather than defaulted."""


class QueuePlanConflictError(ValueError):
    """Raised when a caller passes ``queue``/``profile`` together with
    ``plan_path``/``inventory_path``.

    Mutually exclusive: the queue route (``queue_emit.emit_queue_script``)
    composes a script from a profile and a frozen row manifest; the plan
    route (``emit.emit_script``) composes one from a hand-authored task
    spine. Accepting both would leave one silently ignored, same reasoning as
    ``InventoryPathConflictError`` -- queue input never falls back to the
    wave path (§ Design § Entrypoint).
    """


class SizingPathConflictError(ValueError):
    """Raised when ``sizing_path`` is passed with ``plan_path``/``inventory_path``/
    ``queue``/``profile``; the sizing route selects its own arm."""


class PipelineParamConflictError(ValueError):
    """Raised when ``pipeline`` is passed with another route's selector
    (plan/inventory/queue/profile/ask/sizing_path/cloud_spawn)."""


class ForeignEmissionError(ValueError):
    """Raised when ``output_path`` already holds a DIFFERENT session's emission.

    The plan-relative default (``<plan-basename>.workflow.mjs``) is a pure
    function of the plan, so two sessions executing the same plan target the
    same file with no claim between them. Identical bytes are the ordinary
    case and stay silent -- the emitter is deterministic over an unchanged
    plan. Differing bytes mean the plan moved between the two emits, and the
    loser is whichever session emits first and fires second: it fires a wave
    map it never generated. Measured 2026-08-30 (runs wf_7b8b1e10-cbb /
    wf_7c7058e4-6f1), where a peer's emit added a `Wave 1: C10, C11` phase
    ahead of the intended C12 wave and put an explicitly-dropped cross-repo
    memo back in play.

    Negative spec: this does NOT make the path unique per session. The path is
    addressed by name on resume (``Workflow({resumeFromRunId})`` re-reads the
    script from disk), so uniqueness would break resume; refusal is the
    mechanism, and ``force`` is the deliberate override.
    """


def _refuse_unapproved_body(plan_path: str) -> None:
    """Refuse a plan whose body changed after plan review; warn when unverifiable."""
    from coordinator_core.frontmatter.primitives import (
        APPROVED_BODY_CHANGED,
        APPROVED_BODY_UNVERIFIABLE,
        check_approved_body,
    )

    try:
        text = read_input_text(Path(plan_path), errors="replace")
    except OSError:
        return
    state, message = check_approved_body(text)
    if state == APPROVED_BODY_CHANGED:
        raise ValueError(f"dispatch.emit: {Path(plan_path).name}: {message}")
    if state == APPROVED_BODY_UNVERIFIABLE:
        print(f"dispatch.emit: {Path(plan_path).name}: {message}", file=sys.stderr)


def _certified_plans(inventory_path) -> list:
    """Spec paths of the full certified set an inventory run belongs to: a tranche record
    (`<base>-t<N>.md`) answers for its base inventory, whose Chunk table holds every plan
    the mise certified, so a seam consumer elsewhere in that set is not read as outside it."""
    if not inventory_path:
        return []
    path = Path(inventory_path)
    base = path.with_name(re.sub(r"-t\d+$", "", path.stem) + ".md")
    source = base if base.is_file() else path
    try:
        rows = parse_chunk_table(read_input_text(source))
    except (OSError, ValueError):
        return []
    return sorted({s for s in (_strip_backtick(r.get("spec path", "")) for r in rows) if s.endswith(".md")})


def _repo_root_for_plan(plan_path: str) -> Optional[Path]:
    """The repo root the PLAN lives in, derived by walking up to the nearest
    ``.git``.

    Why this exists: ``dispatch.emit`` is registered ``scope: none``
    (DR-279), so ``--repo`` is refused and the per-request ``repo_root`` this
    op receives is ALWAYS ``None``. ``emit.emit_script`` uses ``repo_root``
    to anchor the executor prompts it writes -- which repo each dispatched
    agent is working in -- so with no anchor every emitted script says
    nothing about its target tree. That is harmless on a single-repo box and
    wrong the moment one session drives waves in two repos: the prompts are
    interchangeable, and an executor picks whichever tree its cwd happens to
    be in.

    The plan file itself is the one repo-identifying fact this op is always
    handed, so it is what the anchor is derived from. No subprocess: a plain
    parent walk, so this costs no spawn on a path already inside the op's
    invocation budget.

    Negative-spec:
      - Does NOT shell out to ``git rev-parse``. The walk is a filesystem
        check on each ancestor, matching the no-tree-survey AST gate this
        module is held to (``tests/test_no_tree_survey.py``).
      - Does NOT widen the guard. The returned root feeds ``emit_script``'s
        prompt anchoring only; ``target_root``/``contained_path`` containment
        is resolved separately, above, and is unaffected.
      - Does NOT fall back to the process cwd. An unresolvable plan path
        returns ``None``, which restores exactly the pre-existing
        no-anchor behaviour rather than anchoring on an unrelated tree.
    """
    try:
        resolved = Path(plan_path).resolve()
    except OSError:
        return None
    for candidate in resolved.parents:
        if (candidate / ".git").exists():
            return candidate
    return None


class SpentRunOverwriteError(ValueError):
    """Raised when an emit would rewrite a script or spine whose run id has landed or run."""


_SPENT_HINT_INVENTORY = "for an --inventory emit pass --row-budget N to continue the family at the next tranche."
_SPENT_HINT_OUTPUT = "name a different output_path to emit beside it."
_SPENT_HINT_PART = (
    "a recut of a spent part keeps its run id: emit the unspent parts, or re-emit the record "
    "without --part and with --row-budget N to continue at the next tranche."
)


def _refuse_spent_overwrite(
    target: Path, new_bytes: bytes, script_path: Path, hint: str = _SPENT_HINT_INVENTORY
) -> None:
    """Refuse to change `target` when `script_path`'s run id is spent (landed, or a
    land/resume sibling exists). Identical bytes pass: nothing would change. `force` does
    not bypass this refusal: it is checked before the foreign-emission guard."""
    if not target.is_file():
        return
    reason = spent_run_reason(script_path)
    if reason is None or target.read_bytes() == new_bytes:
        return
    raise SpentRunOverwriteError(
        f"refusing to overwrite {target.name}: its run id is spent ({reason}). {hint}"
    )


_UNBOUNDED_ROW_BUDGET = 10**6
# Rows per run when an inventory over the max_rows cap is emitted without a row_budget: under
# DEFAULT_MAX_INVENTORY_ROWS, so every defaulted tranche is itself a legal run.
DEFAULT_TRANCHE_ROW_BUDGET = 40


def _spent_spine_tranche_params(params: dict, plan_path: str) -> Optional[dict]:
    """`params` re-aimed at the inventory route when `plan_path` is a minted spine whose run id
    is spent: the rows still owed are re-minted under the family's next tranche id instead of
    refused. None when the plan is not a spine minted from a record beside it, its script is
    unspent, or the caller pinned a non-default output path, holds, or a review-only row set."""
    if params.get("review_only_rows") is not None or params.get("hold_rows"):
        return None
    spine = Path(plan_path)
    if not spine.name.endswith(".spine.md"):
        return None
    script = spine.with_name(spine.name.removesuffix(".md") + ".workflow.mjs")
    pinned = aliased_param(params, "output_path", "out_path")
    if pinned and Path(pinned).resolve() != script.resolve():
        return None
    if not spine.is_file():
        return None
    if str(read_frontmatter_field(str(spine), "derived_from") or "").strip() != "mise inventory record":
        return None
    recorded_budget, _ = recorded_tranche_state(spine)
    record = inventory_record_for(spine, family_base=recorded_budget is not None)
    if record is None:
        return None
    if spent_run_reason(script) is None:
        return None
    kept = {
        k: v for k, v in params.items() if k not in ("plan_path", "plan", "auto_split", "output_path", "out_path")
    }
    return {**kept, "inventory_path": str(record), "row_budget": recorded_budget or _UNBOUNDED_ROW_BUDGET}


_FOREIGN_REMEDY_DEFAULT = "Coordinate with that session, name a different output_path, or pass force=true deliberately."
_FOREIGN_REMEDY_ASK = "Coordinate with that session, or re-fire once its run lands or halts."


def _refuse_foreign_emission(
    output_path: Path,
    script: str,
    session_id: str,
    repo_root: Optional[Path] = None,
    *,
    run_owned: bool = False,
    remedy: str = _FOREIGN_REMEDY_DEFAULT,
) -> None:
    """Refuse to overwrite an existing emission whose bytes differ from ours,
    unless its receipt names ``session_id``: re-emitting your own output is
    not a foreign write. The refusal names the target repo-relative (POSIX)
    under ``repo_root`` (short, <=280 chars, pinned by test_op); with no resolvable
    root the absolute path is shown and that bound does not hold.

    Compares against the bytes the write would actually land (``newline=""``,
    so the script's own "
" endings are what reaches disk) -- comparing the
    encoded text against a file written under any other newline policy would
    report every re-emit as foreign on Windows.
    """
    if not output_path.is_file():
        return
    existing = output_path.read_bytes()
    ours = script.encode("utf-8")
    if existing == ours:
        return
    receipt_path = emission_receipt_path(output_path)
    recorded = None
    if receipt_path.is_file():
        try:
            recorded = json.loads(receipt_path.read_text(encoding="utf-8")).get("session_id")
        except (OSError, ValueError):
            recorded = None
    if session_id and recorded == session_id:
        return
    if run_owned:
        return
    mtime = datetime.fromtimestamp(output_path.stat().st_mtime).isoformat(timespec="minutes")
    shown = output_path.as_posix()
    if repo_root is not None:
        try:
            shown = output_path.resolve().relative_to(Path(repo_root).resolve()).as_posix()
        except (ValueError, OSError):
            pass
    raise ForeignEmissionError(
        f"{shown} already holds a DIFFERENT emission "
        f"(mtime {mtime}, {len(existing)}B vs ours {len(ours)}B). "
        f"{remedy}"
    )


class FiredDriftError(ValueError):
    """Raised by ``guard_against_fired_drift`` when a peer overwrote the
    deterministic emission path after this caller's emit returned but
    before its fire read the bytes back.
    """


def _is_halt_resume_hint(
    root: Path, reserved: object, sizing_doc: Optional[dict], sizing_rel: Optional[str],
    caller_session: Optional[str] = None,
) -> bool:
    """True when `reserved` is a halted run (`warp-` or `ask-`) of the sizing: the lookup's pick, a candidate it chose
    between, or a run still halted under the sizing's stem that the listings have since dropped.

    invariant: a slice's own reservation (`ask_parent` run) is never a hint; it settles in `_reserved_run`."""
    from coordinator_core.ops.dispatch_emit.ask_fanout_contract import parse_ask_parent
    from coordinator_core.ops.dispatch_emit.halted_run import (
        AmbiguousHaltedRuns, halted_run_to_resume, still_halted_for,
    )

    if not sizing_rel or sizing_doc is None:
        return False
    marker = parse_ask_parent((sizing_doc.get("em_analysis") or {}).get("ask_parent"))
    if marker is not None and marker[1] == reserved:
        return False
    try:
        picked = halted_run_to_resume(root, sizing_rel, caller_session=caller_session)
    except AmbiguousHaltedRuns as exc:
        picked = None
        if reserved in exc.candidates:
            return True
    if reserved == picked:
        return True
    return still_halted_for(root, reserved, sizing_rel)


def _terminal_under_fresh(root: Path, run_id: Optional[str], params: dict) -> bool:
    """True when `params.fresh` is true and `run_id` is cancelled, closed or superseded: the emit mints fresh with
    it as predecessor. Trap: rebinding gates the resume, whose refusal names `fresh` as its remedy, so a loop."""
    if params.get("fresh") is not True or not isinstance(run_id, str) or not run_id:
        return False
    from coordinator_core.ops.dispatch_emit import resume_gate

    try:
        resume_gate.check_resume(root, run_id, None, None)
    except resume_gate.ResumeRefused as exc:
        return exc.reason != resume_gate.REFUSE_FOREIGN_DRIVER
    return False


def _refire_target_run_id(halted_id: str, minted_successor: Optional[str] = None) -> str:
    """The run a refire of `halted_id` binds: itself, or `minted_successor` when the refire deliberately minted one."""
    from coordinator_core.ops.dispatch_emit import halt_refire

    return halt_refire.refire_target_run_id(halted_id, minted_successor)


_RECEIPT_ENGINE_FIELD = "engine_sha"


def _closed_for_fresh_refire(root: Path, run_id: Optional[str], successor: Optional[str] = None) -> bool:
    """True when `run_id` ran under a different engine stamp than the running one and was just closed as
    superseded-by-refire, so the emit mints fresh instead of rebinding onto it. An unstamped run, an unknown
    running engine, or a marker no longer halted or resumed answers False: the rebind stands.
    `successor` is the run id this emit mints; the close records it so an unlaunched script voids the close. An
    in-place rebuild (`successor` is the run itself) never closes the run it is rebuilding."""
    if not isinstance(run_id, str) or not run_id or successor == run_id:
        return False
    from coordinator_core.ops.dispatch_emit import halt_resume_record
    from coordinator_core.ops.dispatch_emit.halted_run import mark_superseded_by_refire, ran_under_engine

    rd = record_dir(root, run_id)
    prior, current = ran_under_engine(rd), halt_resume_record.engine_sha()
    if not prior or not current or prior == current:
        return False
    return mark_superseded_by_refire(
        rd, prior_engine=prior, engine=current, at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        successor=successor,
    )


def _reserved_run_landed(root: Path, run_id: str) -> bool:
    """True when the reserved run's sibling status is `landed`: its refire is a residue run under a
    fresh id (the landed result's `revise_and_refire` names this refire), never a rebind."""
    from coordinator_core.ops.dispatch_emit.ask_fanout_contract import STATUS_LANDED, status_rel

    try:
        prior = json.loads((root / status_rel(run_id)).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return False
    return isinstance(prior, dict) and prior.get("status") == STATUS_LANDED


def _resumed_unfired_run(root: Path, run_id: object, sizing_rel: str) -> bool:
    """True when `run_id` is a run of `sizing_rel` whose halt marker reads `resumed` but nothing runs it: no
    live fire, no live owning session, no live run on the sizing, no cleared stall. A refire that timed out
    after flipping the marker leaves this shape; its launcher's own reservation is the one working exit.
    Reads only the run's `halted.json` and run stage, the fire registry listing and the sizing's token records."""
    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.warm.live_runs import run_owner_holds

    if not isinstance(run_id, str) or not run_id:
        return False
    try:
        marker = halted_run.read_strict(record_dir(root, run_id))
    except ValueError:
        return False
    if not isinstance(marker, dict) or marker.get("status") != halted_run.STATUS_RESUMED:
        return False
    named = marker.get("sizing_rel")
    if not isinstance(named, str) or halted_run._norm(named) != halted_run._norm(sizing_rel):
        return False
    if marker.get(halted_run.STALL_CLEARED_FIELD):
        return False
    if halted_run.fire_live(root, run_id) or run_owner_holds(root, run_id):
        return False
    return warp_live.live_run_for_sizing(root, sizing_rel) is None


def _reserved_run(root: Path, reserved: object, sizing_doc: Optional[dict], sizing_rel: Optional[str]) -> tuple:
    """(run_id, parent_id) for a fan-out slice's reserved run id; ValueError when the id is not the
    sizing's own `em_analysis.ask_parent` run or is bound to a run that has not halted.

    Trap: despite the lookup-shaped name this settles a stale run (writes); never call it read-only.
    A halted slice rebinds: its refire is the only way the siblings held `after` it release.
    A non-landed status with no live run for the sizing is settled `halted` here (a write, made
    before the caller's later checks); a landed or live run is refused by name."""
    from coordinator_core.ops.dispatch_emit.ask_fanout_contract import (
        STATUS_HALTED, STATUS_LANDED, parse_ask_parent, status_rel,
    )

    if not sizing_rel or sizing_doc is None:
        raise ValueError("dispatch.emit reserved_run_id takes a slice sizing_path, not a raw ask")
    marker = parse_ask_parent((sizing_doc.get("em_analysis") or {}).get("ask_parent"))
    if marker is None or marker[1] != reserved:
        if marker is None or not _resumed_unfired_run(root, reserved, sizing_rel):
            raise ValueError(f"dispatch.emit reserved_run_id {reserved!r} is not the run {sizing_rel} reserves")
        marker = (marker[0], str(reserved))
    run_id = marker[1]
    status = root / status_rel(run_id)
    try:
        prior = json.loads(status.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return run_id, marker[0]
    except (OSError, ValueError):
        prior = {}
    prior = prior if isinstance(prior, dict) else {}
    if prior.get("status") != STATUS_HALTED:
        if prior.get("status") == STATUS_LANDED:
            raise ValueError(f"run {run_id} already landed at {prior.get('sha')}; residue is a new sizing")
        from coordinator_core import warp_live

        live = warp_live.live_run_for_sizing(root, sizing_rel)
        if live is not None and live == _OWN_MINT.get():
            return run_id, marker[0]
        if live is not None:
            raise ValueError(f"Run {live} is already working {sizing_rel}; its completion is your one wake.")
        from coordinator_core.ops.dispatch_emit import run_close

        run_close.sibling_release(root, run_id, None)
    return run_id, marker[0]


_UNFIRED_RESEND_WINDOW_SECS = 120.0


def _script_written(root: Path, record: dict) -> bool:
    script = record.get("script_path")
    if not isinstance(script, str) or not script:
        return False
    path = Path(script)
    return (path if path.is_absolute() else root / path).is_file()


def ask_identity_hash(ask: str, brief: Optional[dict] = None) -> str:
    """The key a raw ask's run is held under: the normalized ask hash, plus the brief inputs (`ask_brief`,
    `ask_brief_file`, `ask_context`) when any are given. Trap: two asks sharing a short ask text but
    carrying different briefs are different asks; hashing the text alone folded one onto the other's run."""
    given = {k: brief[k] for k in ("ask_brief", "ask_brief_file", "ask_context") if brief and brief.get(k)}
    if not given:
        return normalized_ask_hash(ask)
    return normalized_ask_hash(f"{ask}\0{json.dumps(given, sort_keys=True)}")


def _holder_source(root: Path, run_id: str) -> Optional[str]:
    """The ask source a run's record dir stamps (relayed-ask.md: relayed; ask.md: pm); None when it holds neither."""
    try:
        rec = record_dir(root, run_id)
        if (rec / RELAYED_ASK_FILE).is_file():
            return ASK_SOURCE_RELAYED
        if (rec / ASK_TEXT_FILE).is_file():
            return ASK_SOURCE_PM
    except (OSError, ValueError):
        pass
    return None



def _resend_holder(
    root: Path, sizing_rel: Optional[str], ask: object, exclude: Optional[str] = None, brief: Optional[dict] = None,
    ask_source: Optional[str] = None,
) -> Optional[str]:
    """Run id already minted for this emit's key (the sizing, else the normalized ask hash): a minted
    run nothing has fired yet inside `_UNFIRED_RESEND_WINDOW_SECS` (the lost-reply case: the caller
    never learned the id, so never fired it), else a live one. None when no held token carries the
    key. The live lookup runs only when a token carries the key, so a first emit lists nothing extra.
    `exclude` is the emit's `chain_parent`: a successor is never a resend of the run it chains from.
    `ask_source` (raw ask only): a holder whose record stamps the other source is no holder, so a submit
    stating `pm` never folds into a run minted `relayed` (nor the reverse); an unstamped holder still folds."""
    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit import run_token

    def same_source(run_id: str) -> bool:
        stamped = None if sizing_rel or ask_source is None else _holder_source(root, run_id)
        return stamped is None or stamped == ask_source

    if sizing_rel:
        records = run_token.held_records_for(root, sizing_rel=sizing_rel)
    elif isinstance(ask, str) and ask.strip():
        digest = ask_identity_hash(ask, brief)
        records = run_token.held_records_for(root, ask_sha256=digest)
    else:
        return None
    held = [r for r in records if isinstance(r.get("run_id"), str) and r["run_id"] != exclude]
    if not held:
        return None
    dirs = warp_live._launch_dirs(None)
    now = time.time()
    for record in sorted(held, key=lambda r: float(r.get("minted_at") or 0), reverse=True):
        minted = record.get("minted_at")
        # Trap: the submit hook's pre-mint marker carries ask_sha256 before any script exists; taking
        # it as a holder deduped every raw ask against itself, so no script was ever written
        # (bd878a, f53cf3). A lost reply always follows the script write, so a holder has its script.
        if (
            isinstance(minted, (int, float)) and now - minted <= _UNFIRED_RESEND_WINDOW_SECS
            and _script_written(root, record)
            and warp_live._unfired(root, record, dirs)
            and same_source(record["run_id"])
        ):
            return record["run_id"]
    if sizing_rel:
        live = warp_live.live_run_for_sizing(root, sizing_rel)
    else:
        found = warp_live.run_for_ask(root, digest)
        live = found[1] if found is not None and found[0] == "live" else None
    if isinstance(live, str) and not same_source(live):
        return None
    return None if live == exclude else live


def _emit_engine_extras() -> dict:
    """The receipt field naming the engine sha this script is emitted under; empty when unresolvable."""
    from coordinator_core.ops.dispatch_emit import halt_resume_record

    try:
        sha = halt_resume_record.engine_sha()
    except Exception:
        return {}
    return {_RECEIPT_ENGINE_FIELD: sha} if isinstance(sha, str) and sha else {}


def _script_emitted_under_other_engine(held: dict, root: Path) -> bool:
    """True when the minted run's script receipt stamps an engine sha that differs from the running one.
    An unstamped receipt, an unreadable one or an unknown running engine answers False: the re-token stands."""
    script = held.get("script_path")
    if not isinstance(script, str) or not script:
        return False
    path = Path(script)
    if not path.is_absolute():
        path = root / path
    try:
        receipt = json.loads(emission_receipt_path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    prior = receipt.get(_RECEIPT_ENGINE_FIELD) if isinstance(receipt, dict) else None
    current = _emit_engine_extras().get(_RECEIPT_ENGINE_FIELD)
    return bool(isinstance(prior, str) and prior and current and prior != current)


def _readable_token(root: Path, run_id: str) -> dict:
    """The run's live token record, {} when it has none; a `run-token-unreadable` refusal when its read stalls twice."""
    from coordinator_core.ops.dispatch_emit import resume_gate, run_token

    try:
        with run_token._patient():
            return run_token._read_rec(root, run_id) or {}
    except run_token.TokenUnreadable as exc:
        raise resume_gate.token_unreadable_refusal(exc) from exc


def _resent_live_emit(
    params: dict, root: Path, sizing_rel: Optional[str], ask: object, gated: Optional[dict] = None
) -> Optional[dict]:
    """The reply for an emit whose key is already minted into a run (`_resend_holder`): that run's
    id, no new run. A re-send after a lost reply (-32004) lands here and yields exactly one run.
    `gated` is the sizing gate's verdict for the re-send (`batons`, `uncommitted`), so the reply
    keeps the accepted receipt's keys. A still-unfired run is re-tokened under `carry_prior` and
    the new token goes to escrow for a launcher child and to `fire_args` otherwise. A fired run's
    token is never touched (a re-mint drops its claim). A halted run still rebinds,
    a landed one still refuses or residues, and a
    `reserved_run_id` emit keeps its own live-run refusal. None when no run holds the key."""
    if params.get("reserved_run_id") is not None:
        return None
    chain_parent = params.get("chain_parent")
    holder = _resend_holder(
        root, sizing_rel, ask, chain_parent if isinstance(chain_parent, str) else None, params,
        params.get("ask_source") or ASK_SOURCE_RELAYED,
    )
    if holder is None:
        return None
    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit import minted_run, requirements_ledger, run_token

    held = _readable_token(root, holder)
    # trap: the submit hook records the submission before the detached emit, so a mint with no script reads live;
    # a refire's script on disk is the halted attempt's.
    if holder == params.get("preminted_run_id") and (
        not _script_written(root, held) or (record_dir(root, holder) / "halted.json").is_file()
    ):
        return None
    if (
        sizing_rel and held.get("run_id") == holder and minted_run._never_staged(record_dir(root, holder))
        and warp_live._unfired(root, held, warp_live._launch_dirs(None))
        and requirements_ledger.register_drift(root, holder, sizing_rel)
    ):
        run_token.consume(root, holder)
        return None
    if (
        held.get("run_id") == holder and minted_run._never_staged(record_dir(root, holder))
        and warp_live._unfired(root, held, warp_live._launch_dirs(None))
        and _script_emitted_under_other_engine(held, root)
    ):
        run_token.consume(root, holder)
        return None

    if (submitted_route := SUBMITTED_EM_ROUTE.get()) is not None:
        requirements_ledger.recover_verified_route(root, holder, submitted_route)

    from coordinator_core.ops.dispatch_emit.fanout_cost import read_fanout

    record = _readable_token(root, holder)
    script = record.get("script_path")
    path = None
    digest = None
    receipt = None
    fanout = None
    if isinstance(script, str) and script:
        path = Path(script)
        if not path.is_absolute():
            path = root / path
        try:
            data = path.read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            fanout = read_fanout(data.decode("utf-8", errors="replace"))
        except OSError:
            pass
        candidate = emission_receipt_path(path)
        receipt = str(candidate) if candidate.is_file() else None
    ask_source = params.get("ask_source") or (ASK_SOURCE_PM if sizing_rel else ASK_SOURCE_RELAYED)
    fire_args = {"repoRoot": Path(root).as_posix()}
    if isinstance(script, str) and script and record.get("run_id") == holder:
        from coordinator_core import warp_live

        if warp_live._unfired(root, record, warp_live._launch_dirs(None)):
            try:
                from coordinator_core.ops.dispatch_emit.run_token_retire import mint_retiring_terminal_holder

                token = mint_retiring_terminal_holder(
                    root, holder, script, caller_session=_receipt_session_id(params) or None, params=params,
                    session_id=record.get("session_id"),
                    sizing_rel=record.get("sizing_rel"), carry_prior=True,
                    ask_sha256=record.get("ask_sha256"),
                )
            except run_token.RunInFlight as exc:
                from coordinator_core.ops.dispatch_emit import resume_gate

                raise resume_gate.run_in_flight_refusal(exc) from exc
            except run_token.TokenUnreadable as exc:
                from coordinator_core.ops.dispatch_emit import resume_gate

                raise resume_gate.token_unreadable_refusal(exc) from exc
            except (OSError, ValueError):
                pass
            else:
                if params.get("launcher_child") is not True or not run_token.escrow(root, holder, token):
                    fire_args["runToken"] = token
    reply = {
        "run_id": holder,
        "path": str(path) if path is not None else None,
        "receipt": receipt,
        "sha256": digest,
        "ok": True,
        "deduped": True,
        "findings": [],
        "error_count": 0,
        "warn_count": 0,
        "fanout": fanout,
        "ask_source": ask_source,
        "fire_args": fire_args,
    }
    if gated is not None and "batons" in gated:
        reply["batons"] = gated["batons"]
        reply["uncommitted"] = gated.get("uncommitted", [])
    return reply


def _halted(status: Path) -> bool:
    from coordinator_core.ops.dispatch_emit.ask_fanout_contract import STATUS_HALTED

    try:
        return json.loads(status.read_text(encoding="utf-8")).get("status") == STATUS_HALTED
    except (OSError, ValueError):
        return False


def _run_base_rel(run_id: str) -> str:
    """Write-once file holding a reserved run's base sha, beside its status file."""
    return f"scratch/warp/{run_id}/run-base"


def _recorded_run_base(root: Path, run_id: str) -> Optional[str]:
    """What was this run's base before any of its rows committed: the sha its first bind recorded,
    None when no bind has."""
    try:
        return (root / _run_base_rel(run_id)).read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def _resume_commit_retry(root: Optional[Path], plan_path: str) -> dict:
    """``{commit_retry, resume_run_base}`` for a plan whose halted run recorded failed wave commits, else ``{}``.

    The halted run is the one its cited sizing's refire resumes; the retry is the marker's recorded
    wave refusals and the base is the marker's run base. A base that no longer reaches HEAD, or a
    marker with no refusal or no base, yields ``{}`` (the unchanged emit).

     (``emit_script`` re-checks it).
    """
    if root is None:
        return {}
    from coordinator_core.frontmatter.primitives import read_fm_field_unquoted, split_frontmatter
    from coordinator_core.ops.dispatch_emit.emit import _require_base_reaches_head
    from coordinator_core.ops.dispatch_emit.halt_refire import commit_retry_from_reason
    from coordinator_core.ops.dispatch_emit.halted_run import (
        HALT_REASON_FIELD, HALTED_FILE, halted_run_base, halted_run_to_resume,
    )

    plan = Path(plan_path)
    try:
        split = split_frontmatter((plan if plan.is_absolute() else root / plan).read_text(encoding="utf-8"))
    except OSError:
        return {}
    sizing_rel = read_fm_field_unquoted(split.fm_text, "sizing_object") if split else None
    if not sizing_rel or sizing_rel == "null":
        return {}
    halted_id = halted_run_to_resume(root, sizing_rel)
    if not halted_id:
        return {}
    run_dir = record_dir(root, halted_id)
    try:
        marker = json.loads((run_dir / HALTED_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    retry = commit_retry_from_reason(marker.get(HALT_REASON_FIELD) if isinstance(marker, dict) else None)
    base = halted_run_base(run_dir)
    if not retry or not base:
        return {}
    try:
        _require_base_reaches_head(base, root)
    except ValueError:
        return {}
    return {"commit_retry": retry, "resume_run_base": base}


def _unfired_bind(status: Path, root: Path, run_id: str, sizing_rel: Optional[str]) -> bool:
    """True when `status` is this run's own `running` bind and no run is live on `sizing_rel`: an
    earlier emit (a timed-out hook's) bound the id and nothing fired it. File reads only."""
    if not sizing_rel:
        return False
    try:
        prior = json.loads(status.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit.ask_fanout_contract import STATUS_RUNNING

    if not isinstance(prior, dict) or prior.get("status") != STATUS_RUNNING or prior.get("run_id") != run_id:
        return False
    return warp_live.live_run_for_sizing(root, sizing_rel) in (None, _OWN_MINT.get())


def _bind_reserved_run(root: Path, run_id: str, parent_id: str, sizing_rel: Optional[str] = None) -> None:
    """Copy the parent record into the run's own record dir (a rebind whose scratch parent was
    reaped keeps the run's existing copy; neither present is refused before any status write),
    then mark the run `running`; the exclusive status create is the bind, so a second bind of
    one id is refused unless the run is halted or its earlier bind never fired (`_unfired_bind`,
    needs `sizing_rel`). The first bind also records HEAD as the run base, write-once, so a
    rebind keeps it."""
    from coordinator_core.ops.dispatch_emit.ask_fanout_contract import (
        STATUS_RUNNING, parent_record_rel, run_parent_copy_rel, status_rel,
    )
    from coordinator_core.session import claimed_write

    parent = root / parent_record_rel(parent_id)
    copy = root / run_parent_copy_rel(run_id)
    source = parent if parent.is_file() else copy if copy.is_file() else None
    if source is None:
        raise ValueError(f"dispatch.emit reserved_run_id {run_id!r}: parent record {parent_record_rel(parent_id)} is missing")
    status = root / status_rel(run_id)
    status.parent.mkdir(parents=True, exist_ok=True)
    record = json.dumps({"run_id": run_id, "status": STATUS_RUNNING}) + "\n"
    try:
        claimed_write.create_exclusive(status, record)
    except FileExistsError:
        if not _halted(status) and not _unfired_bind(status, root, run_id, sizing_rel):
            raise ValueError(f"dispatch.emit reserved_run_id {run_id!r} is already bound to a run") from None
        claimed_write.replace_text(status, record)
    if source is not copy:
        copy.parent.mkdir(parents=True, exist_ok=True)
        claimed_write.replace_text(copy, source.read_text(encoding="utf-8"))
    _record_run_base(root, run_id)


def _seed_run_base(root: Path, run_id: str, base: Optional[str]) -> None:
    """Write `base` as the run's base when it has none yet (write-once)."""
    from coordinator_core.session import claimed_write

    if base and _recorded_run_base(root, run_id) is None:
        claimed_write.replace_text(root / _run_base_rel(run_id), base + "\n")


def _record_run_base(root: Path, run_id: str) -> None:
    """Record HEAD as the run's base, write-once; a spawn-free HEAD read."""
    from coordinator_core.session import claimed_write

    if _recorded_run_base(root, run_id) is None:
        from coordinator_core.git.git_state import head_sha

        base = head_sha(root.as_posix())
        if base:
            claimed_write.replace_text(root / _run_base_rel(run_id), base + "\n")


def _pending_oracle_sizing_scope(root: Path, sizing_rel: str) -> Optional[str]:
    """The sizing's declared scope (`"review-only"` or None); a refire of a review-only sizing composes no build leg."""
    from coordinator_core.ops.dispatch_emit.pending_oracle import sizing_scope

    return sizing_scope(root, sizing_rel)


def _live_carried_notes(root: Path, run_id: str, prior: Optional[str]) -> list[dict]:
    """Live revise notes of this run and of the halted predecessor `prior`, oldest first, deduped on
    (note, at). The refire's run.json `resumed_from` is unwritten at compose time, so `prior` is
    walked explicitly."""
    from coordinator_core.ops.dispatch_emit import run_notes
    from coordinator_core.ops.dispatch_emit.requirements_ledger import carried_notes, fold_retractions

    entries = carried_notes(root, run_id) + (carried_notes(root, prior) if prior else [])
    return run_notes.live(fold_retractions(entries))


def _inherited_note_id(note: dict, run_id: str) -> str:
    """A note's id as the refire names it: bare for this run's own, `<run>:<id>` for a predecessor's,
    since note ids are per-run ordinals and two runs' `N1` would collide."""
    return note["id"] if note["run"] == run_id else f"{note['run']}:{note['id']}"


def _inherited_rows(bound: Optional[Any], notes: list[dict], run_id: str) -> list[dict]:
    """The revisions and notes a refire carries, as the submitting session is told them."""
    return [
        {"id": i.id, "first_line": i.text.split("\n", 1)[0].strip(), "kind": "revision"}
        for i in (bound.items if bound is not None else ())
        if i.origin == "revision"
    ] + [
        {"id": _inherited_note_id(n, run_id), "first_line": n["note"].split("\n", 1)[0].strip(), "kind": "note"}
        for n in notes
    ]


def _mint_reply(ask_ctx: dict) -> dict:
    """The mint-only reply, with every notice the submitting hook shows from a full emit's reply."""
    from coordinator_core.ops.dispatch_emit.ask_contract import OUTPUT_PATH_REDIRECT_KEY

    reply = {"ok": True, "run_id": ask_ctx["run_id"], "ask_source": ask_ctx["ask_source"]}
    for key, name in (
        ("pm_verification", "pm_verification"), ("pm_advisory", "pm_advisory"),
        ("output_redirect", OUTPUT_PATH_REDIRECT_KEY), ("revisions_inherited", "revisions_inherited"),
    ):
        if ask_ctx.get(key):
            reply[name] = ask_ctx[key]
    return reply


def _gate_resume(root: Path, run_id: str, params: dict, sizing_rel: Optional[str]) -> None:
    """Refuse (`ResumeRefused`, a ValueError) a resume of `run_id` under its existing id that is cancelled, superseded,
    closed or foreign-driven; the caller session is the receipt session, none behaves as legacy."""
    from coordinator_core.ops.dispatch_emit import resume_gate

    resume_gate.gate_resume(root, run_id, _receipt_session_id(params) or None, params, sizing_rel)


def _resume_halt_marker(root: Path, run_id: str, resumed_id: str, *, launched: bool) -> bool:
    """Mark `resumed_id`'s halt resumed for the emit of `run_id`; False when it was left halted.

    A same-ID launcher child (`launched`) never resumes its own run at emit: its launcher may never fire, so with
    no live fire the marker stays `halted` and the resume request is stamped, and
    `halted_run.supersede_if_resume_fire_live` flips it once a fire started after the stamp is live. A direct
    emit, or a different `resumed_id` (a successor's predecessor), flips at once."""
    from coordinator_core.ops.dispatch_emit import halted_run

    rd = record_dir(root, resumed_id)
    if launched and resumed_id == run_id and not halted_run.fire_live(root, run_id):
        halted_run.stamp_resume_requested(rd)
        return False
    return halted_run.mark_resumed(rd)


def _start_requirements(ask_ctx: dict, *, all_of_pm_ask: bool) -> Optional[object]:
    """Make the run ledger-bearing and, for a `--sizing` run, seed that sizing's
    requirement_register with its PM words and the ask now; a raw ask's sizing is minted in-run and
    its gate binds it (the ask itself, verbatim in ask.md or relayed-ask.md, joins then).

    Every stage reads the rows, `workflow.revise` grows them, and the terminal commit judges against them.
    """
    from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger
    from coordinator_core.warm import breadcrumb as _breadcrumb

    held_secs = _breadcrumb.handover_pending_remaining_secs()
    if held_secs > 0.0:
        raise ledger.HandoverPending(held_secs)
    root = Path(ask_ctx["root"])
    run_base = ask_ctx.get("run_base") or ask_ctx.get("inherited_base")
    if ask_ctx.get("reserved_parent"):
        # trap: the bind records HEAD write-once, so seed before it.
        _seed_run_base(root, ask_ctx["run_id"], run_base)
        _bind_reserved_run(root, ask_ctx["run_id"], ask_ctx["reserved_parent"], ask_ctx.get("sizing_rel"))
    launched = bool(ask_ctx.get("launcher_child"))
    if ask_ctx.get("rebound"):
        _resume_halt_marker(root, ask_ctx["run_id"], ask_ctx["run_id"], launched=launched)
    if ask_ctx.get("resumes_ask"):
        _resume_halt_marker(root, ask_ctx["run_id"], ask_ctx["resumes_ask"], launched=launched)
    if not ask_ctx.get("reserved_parent"):
        _seed_run_base(root, ask_ctx["run_id"], run_base)
    # A raw ask sourced `pm` is the PM's own words: the whole of it is mandatory from the first write.
    pm_raw_ask = ask_ctx.get("ask_source") == ASK_SOURCE_PM and not ask_ctx.get("sizing_rel")
    # invariant: an in-place rebuild resumes the run itself; the ledger keeps its prior link, never a self-link.
    resumed_from = ask_ctx.get("resumes_ask") or ask_ctx.get("resumed_from")
    run_dir_ = ledger.start(
        root, ask_ctx["run_id"], all_of_pm_ask=all_of_pm_ask or pm_raw_ask,
        resumed_from=None if resumed_from == ask_ctx["run_id"] else resumed_from,
        chain_parent=ask_ctx.get("chain_parent") or None, em_family=ask_ctx.get("em_family"),
        supersedes=ask_ctx.get("predecessor_run") or None,
        # invariant: a resume alone never makes a record owed; the close reads the mark of the runs it resumes.
        falsifier_step=not (ask_ctx.get("stop_after") or ask_ctx.get("rebound") or resumed_from),
    )
    if ask_ctx.get("stop_after_clear"):
        write_stop_after_clear(root, run_dir_)
    if ask_ctx.get("stop_after") and not (run_dir_ / STOP_AFTER_FILE).is_file():
        write_stop_after_marker(run_dir_, ask_ctx["stop_after"], "dispatch.emit")
    elif not ask_ctx.get("stop_after") and (run_dir_ / STOP_AFTER_FILE).is_file():
        # No park is in force (a parked run's own marker, discharged): leaving it live would park the refire again.
        (run_dir_ / STOP_AFTER_FILE).unlink(missing_ok=True)
    if not ask_ctx.get("stop_after"):
        write_resume_park_cut(root, run_dir_)
    if ask_ctx.get("sizing_rel"):
        prompt = ask_ctx.get("prompt")
        relayed = ask_ctx.get("ask_source") == ASK_SOURCE_RELAYED
        try:
            bound = ledger.bind(
                root, ask_ctx["run_id"], ask_ctx["sizing_rel"],
                ask_text=None if relayed else prompt, relayed_text=prompt if relayed else None,
            )
        except ledger.LedgerRefused:
            # Trap: a resume whose sizing lives only in the run's pins is already bound; its register is in the
            # old checkout and there is no tree file to seed, so the bind is skipped rather than refused.
            if ask_ctx.get("rebound") and _run_pins.resolve(root, ask_ctx["run_id"], ask_ctx["sizing_rel"]) is not None:
                return None
            raise
        predecessor = ask_ctx.get("predecessor_run")
        lost = ledger.register_shrinks(root, predecessor, ask_ctx["run_id"]) if predecessor else []
        if lost:  # checked after the bind's carry: a fresh mint is smaller than its predecessor until then
            raise ledger.LedgerRefused(
                f"the new run would drop {predecessor}'s requirement register: {', '.join(lost)}. "
                "Resubmit with the predecessor's sizing."
            )
        return bound
    return None


def _recorded_em_family(root: Path, chain_parent: Optional[str], run_id: str, *,
                        verified_route: Optional[dict] = None) -> Optional[str]:
    """The family the minted run records as `em_family`, bound for this emit's composition.

    The chain parent's record, else this run's own, else the family this process's authenticated EM session
    resolves; a recorded family wins over host markers. Never read from a request parameter."""
    from coordinator_core.ops.dispatch_emit import em_family as _em_family, requirements_ledger as ledger

    family = (verified_route or {}).get("provider")
    family = family or ledger.recorded_em_family(root, chain_parent) or ledger.recorded_em_family(root, run_id)
    if family is None:
        try:
            family = _em_family.em_family(root)
        except Exception:  # an unresolvable session records nothing; the host fallback stands
            family = None
    stack = _EMIT_LIVENESS.get()
    if family is not None and stack is not None:
        stack.enter_context(_em_family.bind_recorded_family(family))
    return family


def _chain_parent_param(root: Path, params: dict) -> Optional[str]:
    """The `chain_parent` run id, validated as an existing record dir; None when not given."""
    value = params.get("chain_parent")
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ValueError(f"dispatch.emit chain_parent takes a run id, got {value!r}")
    try:
        exists = record_dir(root, value).is_dir()
    except ValueError as exc:
        raise ValueError(f"dispatch.emit chain_parent {value!r} is not a safe run id") from exc
    if not exists:
        raise ValueError(f"dispatch.emit chain_parent {value!r} has no record dir")
    return value


def _inherited_stop_after(root: Path, run_id: str, chain_parent: Optional[str], *resumed: Optional[str]) -> Optional[str]:
    """`STOP_AFTER_PLAN` when the run's own or its chain parent's lineage holds the park, or a resumed
    predecessor's lineage does and that predecessor is a live halted run that has not already parked.

    A parked run's own lineage is discharged (its refire stages), and a `resumed` id the caller does not
    actually resume (no halt record, or a superseded, landed or closed one) lends no park. A run that has
    already staged (manifest.json) inherits nothing: its refire never re-takes an ancestor's marker."""
    from coordinator_core.ops.dispatch_emit import halted_run as _halted_run

    if (record_dir(root, run_id) / "manifest.json").is_file():
        return None
    for rid in (run_id, chain_parent):
        if not rid:
            continue
        if rid == run_id:
            try:
                own = _halted_run._read(record_dir(root, rid))
            except ValueError:
                continue
            if own and park_discharged(own):
                continue
        if lineage_stop_after(root, rid) == STOP_AFTER_PLAN:
            return STOP_AFTER_PLAN
    for rid in resumed:
        if not rid:
            continue
        try:
            rd = record_dir(root, rid)
            marker = _halted_run._read(rd)
        except ValueError:
            continue
        if not marker or marker.get("status") not in (_halted_run.STATUS_HALTED, _halted_run.STATUS_RESUMED):
            continue
        if park_discharged(marker) or (rd / "manifest.json").is_file():
            continue
        if lineage_stop_after(root, rid) == STOP_AFTER_PLAN:
            return STOP_AFTER_PLAN
    return None


def _refuse_non_ask_chain_parent(params: dict) -> None:
    """A non-ask route cannot park; a `chain_parent` whose lineage holds stop_after=plan refuses there."""
    root = params.get("repo_root") or params.get("target_root")
    if root and isinstance(params["chain_parent"], str) and lineage_stop_after(Path(root), params["chain_parent"]):
        raise ValueError(
            f"dispatch.emit {STOP_AFTER_KEY}={STOP_AFTER_PLAN} is held by chain_parent "
            f"{params['chain_parent']!r} but this route cannot park; refusing to compose an execute leg"
        )


_RUN_STAMP_TAIL = re.compile(r"-\d{8}T\d{6}-[0-9a-f]{6}$")


def _unstamped_stem(sizing_rel: str) -> str:
    """Sizing stem with any run id already carried stripped, so a mint appends exactly one stamp."""
    stem = Path(sizing_rel).stem
    if _RUN_STAMP_TAIL.search(stem):
        while _RUN_STAMP_TAIL.search(stem):
            stem = _RUN_STAMP_TAIL.sub("", stem)
        stem = stem.removeprefix("warp-")
    return stem


#: The run id this emit chose for a fresh mint, set before the mint so a caller that re-emits after a
#: failure (which rolls the first mint back) hands it back as `preminted_run_id` and the reported id survives.
FRESH_RUN_ID: "contextvars.ContextVar[Optional[str]]" = contextvars.ContextVar("dispatch_emit_fresh_run_id", default=None)
SUBMITTED_EM_ROUTE: "contextvars.ContextVar[Optional[dict]]" = contextvars.ContextVar("submitted_em_route", default=None)
PRE_GATE_ASK_RUN_ID: "contextvars.ContextVar[Optional[str]]" = contextvars.ContextVar("dispatch_emit_pre_gate_ask_run_id", default=None)
_OWN_MINT: "contextvars.ContextVar[Optional[str]]" = contextvars.ContextVar("dispatch_emit_own_mint", default=None)


def fresh_run_stamp() -> str:
    """`<%Y%m%dT%H%M%S>-<hex6>`, the tail of every run id this emit path mints."""
    return f"{datetime.now().strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:6]}"


def mint_warp_run_id(sizing_rel: str) -> str:
    """A fresh `warp-<unstamped sizing stem>-<stamp>` id of `sizing_rel`, the shape `_preminted_run_id` accepts."""
    return f"warp-{_unstamped_stem(sizing_rel)}-{fresh_run_stamp()}"


def _preminted_run_id(value: Any, sizing_rel: Optional[str]) -> str:
    """The run id a caller minted or reported before this emit: `ask-<stamp>-<hex6>` for a raw ask (with or
    without a sizing named: the spool drain mints it), else `warp-<sizing stem>-<stamp>` of this sizing;
    refuses any other shape."""
    from coordinator_core.ops.dispatch_emit.run_token import is_ask_run_id

    if not sizing_rel:
        if not is_ask_run_id(value):
            raise ValueError(f"dispatch.emit preminted_run_id {value!r} is not an ask-<stamp>-<hex6> run id")
        return value
    if is_ask_run_id(value):
        return value
    head = f"warp-{_unstamped_stem(sizing_rel)}-"
    if not (isinstance(value, str) and value.startswith(head) and re.fullmatch(r"\d{8}T\d{6}-[0-9a-f]{6}", value[len(head):])):
        raise ValueError(f"dispatch.emit preminted_run_id {value!r} is not a {head}<stamp>-<hex6> run id of {sizing_rel}")
    return value


def _script_path_under(guarded_path: Path, root: str) -> Optional[str]:
    """``guarded_path`` as the repo-relative forward-slash path
    ``dispatch.land_run`` takes as ``script_path``; None if not under ``root``."""
    try:
        return guarded_path.resolve().relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        return None


def _terminal_commit_script_path(
    guarded_path: Path, repo_root: Optional[Path], plan_path: str, target_root: str
) -> Optional[str]:
    """Repo-root-relative ``script_path`` for ``dispatch.land_run``.

    ``target_root`` defaults to the output's own parent directory when neither
    the request nor the caller names one, so relativising against it alone
    emits a bare basename that land_run (which resolves against the
    repo root) cannot find. The plan's repo root is tried first; ``target_root``
    is the fallback for a script outside that tree.
    """
    plan_root = repo_root or _repo_root_for_plan(plan_path)
    if plan_root is not None:
        rel = _script_path_under(guarded_path, str(plan_root))
        if rel is not None:
            return rel
    return _script_path_under(guarded_path, target_root)


def guard_against_fired_drift(
    script_path: Path, expected_sha256: str, *, observed_sha256: str | None = None,
) -> None:
    """Refuse to fire bytes this caller did not emit, ported from
    coordinator-content-repo's ``emit-dispatch-workflow.py ::
    _guard_against_fired_drift`` (this port's leg 3).

    ``_refuse_foreign_emission``/``_guard_against_foreign_overwrite`` close
    the emit leg only: they stop a caller clobbering a peer's already-landed
    emission. The window THIS guard closes is the other direction -- a peer
    writing the same deterministic path AFTER this caller's emit returned
    and BEFORE the script is read back to fire. A fire re-reads from disk,
    so an unguarded fire would execute the peer's wave map under this
    caller's handle with nothing in the handle saying so (DoE measured
    2026-08-30: a fired script had grown an extra wave ahead of the intended
    one, and the pre-empted row's disposition was NO MEMO OWED --
    re-dispatching it would have put an external-facing send back in play).

    ``expected_sha256`` -- a hex sha256 digest, never the script's full
    text. ``_dispatch_emit``'s own reply already carries this exact value
    (its ``"sha256"`` key, computed via ``_script_sha256`` over the bytes it
    just wrote) -- a caller threads that value straight through rather than
    holding the whole script text across the emit/fire boundary just to
    compare it. Digested the same way this module already digests every
    on-disk script (``read_bytes()``, never ``read_text()`` -- see
    ``_script_sha256``'s own docstring on why a text-mode digest disagrees
    with itself across platforms on a file nobody edited).

    Wired into ``coordinator_core.ops.workflow_fire.op :: _workflow_fire``
    (the ``workflow.fire`` RPC op) -- an ``expected`` wire param, when
    supplied, is THIS caller's sha256 (not the script text) and is checked
    immediately before ``fire.fire_workflow``'s spawn. Also wired into this
    package's own CLI (``cli.py :: main``'s ``--fire`` branch), the other
    production path that reaches ``fire_workflow`` -- both callers pass
    ``result["sha256"]`` straight from ``_dispatch_emit``'s reply, never a
    re-hashed or re-read copy.

    Negative spec: does NOT make the path unique -- resume addresses the
    script by its deterministic name, so a session-scoped path would break
    resume. The check is on the bytes' digest, never the filename. A
    missing ``script_path`` is a no-op here (``fire_workflow``'s own
    ``ScriptNotFoundError`` owns that refusal).

    Pass ``observed_sha256`` when the caller already captured the script.
    The comparison then uses that observation without reopening the path.
    """
    details = ""
    if observed_sha256 is None:
        if not script_path.is_file():
            return
        on_disk = script_path.read_bytes()
        observed_sha256 = hashlib.sha256(on_disk).hexdigest()
        if observed_sha256 != expected_sha256:
            mtime = datetime.fromtimestamp(script_path.stat().st_mtime).isoformat(timespec="seconds")
            details = f"written {mtime}, {len(on_disk)} bytes on disk, "
    if observed_sha256 == expected_sha256:
        return
    raise FiredDriftError(
        f"{script_path} changed between emit and fire ({details}sha256 {observed_sha256}; we emitted "
        f"sha256 {expected_sha256}) -- refusing to fire. A peer overwrote this "
        "deterministic path after our emit, so firing would run THEIR wave "
        "map under our handle, silently. Re-emit and re-read the wave map "
        "before firing: the rows that changed may carry dispositions this "
        "run was not authorized for."
    )


class ForeignSessionRestampError(ValueError):
    """Raised when ``restamp`` is asked to re-stamp a receipt naming a DIFFERENT
    session as the emitter.

    A restamp re-stamps THIS session's own deliberate edit, never a peer's
    emission -- restamping theirs would run their wave map under this
    session's handle with the one guard that notices switched off.
    """


class NoReceiptToRestampError(ValueError):
    """Raised when ``restamp`` is asked to re-stamp a script with no receipt
    beside it -- nothing to restamp, and a receiptless script is not gated
    by the foreign-emission check at all.
    """


class RestampScriptNotFoundError(NoReceiptToRestampError):
    """Raised when ``restamp``'s ``script_path`` itself does not exist.

    Distinct from the base class's "script exists
    but has no receipt beside it" case (typo'd path vs. a genuinely
    un-emitted script); a subclass so an existing ``except
    NoReceiptToRestampError`` still catches this, while a caller that cares
    about the distinction can catch this subclass first.
    """


class RestampParseError(ValueError):
    """Raised when ``restamp`` is asked to stamp a script that does not parse.

    A stamp vouches for bytes about to fire; stamping a broken edit moves the
    failure to the Workflow fire, after the run is already claimed."""


def restamp(script_path: Path, session_id: str) -> dict:
    """Re-stamp an emission receipt's ``sha256`` over a script THIS session
    deliberately edited after emission.

    Mirrors coordinator-content-repo's wrapper CLI ``emit-dispatch-workflow.py :: restamp``
    (the other producer of this same receipt shape, § The receipt is a
    property of emitting, not of one repo's wrapper, above) -- same refusal
    shape, same serialisation. The published surface documents
    ``--restamp <script>`` in three places; this is the engine-owned function
    that surface delegates to once it becomes a thin door-served CLI (S1-C7).

    Refuses unless the existing receipt already names ``session_id`` as the
    emitter -- a peer's emission cannot be laundered through it, and this is
    an explicit operator act naming the script, never something the fire
    path invokes on its own. What it drops is only the guarantee that the
    bytes are the emitter's verbatim output, which is exactly what the edit
    that necessitated the restamp already gave up.

    Returns the receipt dict as written to disk.

    Negative-spec:
      - Does NOT accept a raw, unguarded path. The caller (the future
        registered op wiring this up) is responsible for path-guarding
        ``script_path`` the same way ``_dispatch_emit`` guards
        ``output_path`` -- this function trusts the path it is given, same
        as ``emission_receipt_path``.
      - Does NOT resolve session identity itself. The caller supplies
        ``session_id`` (typically via ``_receipt_session_id``/
        ``resolve_session_id``), so this stays a pure refuse-or-rewrite
        function over an already-resolved identity -- no second private
        session-resolution ladder.
      - Does NOT re-derive or widen the receipt's key set. Only ``sha256``
        changes; every other key (``session_id``, ``emitted_at``, ``plan``)
        is carried over verbatim from the existing receipt.
    """
    if not script_path.is_file():
        raise RestampScriptNotFoundError(f"script not found: {script_path}")

    receipt_path = emission_receipt_path(script_path)
    if not receipt_path.is_file():
        raise NoReceiptToRestampError(
            f"no emission receipt beside {script_path.name} -- nothing to "
            "restamp. A script with no receipt is not gated by the "
            "foreign-emission check at all (it fails open on an absent "
            "receipt), so if a fire is being refused, something else is "
            "refusing it."
        )

    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    recorded = receipt.get("session_id")
    if not session_id or recorded != session_id:
        raise ForeignSessionRestampError(
            f"{receipt_path.name} names session {str(recorded)[:8]} as the "
            f"emitter; this session is {str(session_id)[:8]} -- refusing to "
            "restamp. This route re-stamps YOUR OWN deliberate edit, never a "
            "peer's emission: restamping theirs would run their wave map "
            "under your handle with the one guard that notices switched "
            "off. Coordinate with that session instead."
        )

    from coordinator_core.ops._workflow_contract import check_structure

    broken = check_structure(script_path.read_text(encoding="utf-8"))
    if broken:
        f = broken[0]
        raise RestampParseError(
            f"{script_path.name} line {f.line}: {f.message} ({f.code}) -- refusing to "
            "restamp bytes that will not parse. Fix the edit and restamp again."
        )

    receipt["sha256"] = _script_sha256(script_path)
    atomic_write_bytes(
        receipt_path,
        (json.dumps(receipt, indent=2, sort_keys=True) + "\n").encode("utf-8"),
    )
    return receipt


_PARAM_FIELDS = (
    *(
        Field(name, "str")
        for name in (
            "plan_path", "plan", "inventory_path", "profile", "profile_dir", "sizing_path",
            "output_path", "target_root", "preamble", "preamble_path", "preamble_sha256", "box_terms_path",
            "inventory_repo_root", "from_sizing", "pipeline", "brief", "scratch_dir", "validator", "part", "baton", "deliverable_id",
        )
    ),
    Field("inventory_part", "list"),
    Field("row_budget", "pos_int"),
    Field("queue", "list"),
    Field("overrides", "dict"),
    Field("stage_models", "dict"),
    Field("writes", "str_list"),
    Field("review_only_rows", "str_list"),
    Field("review_carried_paths", "str_list"),
    Field("context", "str_list"),
    Field("ask_brief", "str"),
    Field("ask_brief_file", "str"),
    Field("em_context_digest", "str"),
    Field("stop_after", "str"),
    Field("ask_source", "str"),
    Field("session_root", "str"),
    Field("route_preference", "str"),
    Field("em_rationale", "str"),
    Field("em_size", "str"),
    Field("family", "str"),
    Field("ask_context", "str_list"),
    Field("ask_context_precheck", "list"),
    Field("all_of_pm_ask", "bool"),
    Field("launcher_child", "bool"),
    Field("headless_runner", "bool"),
    Field("abandon_run", "str"),
    # A fresh refire of a cancelled, closed or superseded run: the hook passes it through; see `_terminal_under_fresh`.
    Field("fresh", "bool"),
    Field("chained_from", "str"),
    Field("required_reviewers", "str_list"),
    Field("hold_rows", "str_list"),
    Field("exact_tests", "str_list"),
    Field("hold_reason", "str"),
    Field("fanout_group", "str"),
    Field("blob_pins", "str_list"),
    Field("box_terms", "str_list"),
    Field("run_base_sha", "str"),
    Field("flags", "dict"),
    Field("lists", "dict"),
    Field("per_group", "bool"),
    Field("group_refs", "str_list"),
    Field("emits", "list"),
)


# Keys the handler and its in-process callers read beyond the typed `_PARAM_FIELDS`.
_UNTYPED_PARAM_KEYS = frozenset({
    "ask", "appetite", "name", "description", "force", "research", "subjects", "topic_slug",
    "scout_mode", "scout_questions", "lanes", "lane_count", "hot_files", "resume_missing", "labels",
    "cloud_spawn", "cross_repo_approved", "reserved_run_id", "resume_run_id", "chatty", "max_rows", "skip_landed",
    "landed_rows", "owed_test_rows", "auto_split", "sibling", "local_only", "permanence", "audience", "out_path", "session_id", "repo_root",
    "_caller_cwd", "preminted_run_id", "chain_parent", "whole_set_probe", "takeover", "launcher_id",
    "halted_resolved", "revision_kinds", "question_source", "code_lookup", "resume_in_place",
    "predecessor_run",
})


def _unknown_param_refusal(params: Any) -> Optional[dict]:
    """`{"error": ...}` naming the first top-level key outside the accepted set, else None."""
    if not isinstance(params, dict):
        return None
    accepted = {f.name for f in _PARAM_FIELDS} | _UNTYPED_PARAM_KEYS
    for key in params:
        if key not in accepted:
            return {
                "error": f"dispatch.emit params.{key} is not accepted; to abandon a run pass "
                f"{{\"abandon_run\": \"<run_id>\"}}; accepted: {', '.join(sorted(accepted))}"
            }
    return None


def _validated_stage_models(value: Any) -> Optional[dict]:
    """The queue route's ``stage_models`` mapping, or ValueError naming the bad key and the valid ones."""
    if not value:
        return None
    # Trap: deferral saves nothing while any module-level import in this package still reaches grind_stages.
    from coordinator_core.ops.dispatch_emit.grind_stages import STAGE_MODELS

    valid = sorted(STAGE_MODELS)
    for kind, model in value.items():
        if kind not in STAGE_MODELS:
            raise ValueError(f"stage_models key {kind!r} is not a stage; valid keys: {valid}")
        if not isinstance(model, str) or not _AGENT_MODEL_GRAMMAR_RE.fullmatch(model):
            raise ValueError(
                f"stage_models[{kind!r}] = {model!r} is not a model name matching {_AGENT_MODEL_GRAMMAR_RE.pattern}"
            )
    return dict(value)


def _pipeline_content_root() -> Path:
    """Content root the pipeline manifests live under; refuses, never defaults."""
    root = read_content_root()
    if not root:
        raise PipelineEmitRefused(
            ["content root unresolved: read_content_root() returned empty"]
        )
    content_root = content_root_for(root)
    if content_root is None:
        raise PipelineEmitRefused(
            [f"{Path(root).as_posix()} is neither a private clone (no coordinator/) nor a flat mirror"]
        )
    return Path(content_root)


def _local_only_root(params: dict, research: dict) -> Optional[Path]:
    """The validated machine-local root for a local-only research run, else None. The sizing's
    ``research.destination: local-only`` sets the mode, so a fire from the sizing cannot drop
    it; the caller's ``local_only`` turns it on for a sizing that does not."""
    if not (params.get("local_only") or research.get("destination") == "local-only"):
        return None
    from coordinator_core.ops import _research_local

    try:
        return _research_local.local_root()
    except _research_local.LocalRootError as exc:
        raise PipelineEmitRefused([str(exc)]) from exc


def _with_permanence(research: dict, params: dict) -> dict:
    """``research`` with the caller's ``permanence`` and ``audience`` written into the block (a caller
    value outranks the sizing's). Refuses an unknown value and a permanent run with no audience, so
    research.close never sees a permanent request it cannot place."""
    block = dict(research)
    for key, allowed in (("permanence", ("working", "permanent")), ("audience", ("client", "internal"))):
        if params.get(key) is not None:
            block[key] = params[key]
        if block.get(key) is not None and block[key] not in allowed:
            raise PipelineEmitRefused([f"research.{key} must be one of {', '.join(allowed)}, got {block[key]!r}"])
    if block.get("permanence") == "permanent" and not block.get("audience"):
        raise PipelineEmitRefused(
            ["research.permanence: permanent needs research.audience (client or internal): pass --audience"]
        )
    return block


def _local_only_scratch(local_root: Path, scratch_dir: Optional[str], run_id: str) -> str:
    """Absolute POSIX scratch dir under the local root: the caller's, or ``<root>/runs/<run_id>``.
    Absolute, so every ``root / scratch`` join in the composer lands outside the repo."""
    from coordinator_core.ops import _research_local

    given = Path(scratch_dir) if scratch_dir else Path("runs") / run_id
    try:
        scratch = _research_local.under_local_root(given, local_root, "scratch_dir")
    except _research_local.LocalRootError as exc:
        raise PipelineEmitRefused([str(exc)]) from exc
    scratch.mkdir(parents=True, exist_ok=True)
    return scratch.as_posix()


def _pipeline_scratch_rel(root: Path, scratch_dir: Optional[str], run_id: str) -> str:
    """Repo-relative POSIX scratch dir: the caller's, guarded under ``root``, or the per-run default."""
    if not scratch_dir:
        return f"{RUN_DIR_ROOT}/{run_id}"
    given = Path(scratch_dir)
    guarded = contained_path(given if given.is_absolute() else Path(root) / given, [Path(root)])
    if guarded is None:
        raise PathEscapeError(f"scratch_dir escapes repo root: {scratch_dir!r} not under {Path(root).as_posix()!r}")
    rel = guarded.relative_to(Path(root).resolve()).as_posix()
    _refuse_research_non_workdir(rel, scratch_dir)
    return rel


def _refuse_research_non_workdir(rel: str, scratch_dir: str) -> None:
    """A scratch binding under docs/research must be a run dir's ``workdir/`` (or below it)."""
    from coordinator_core.ops import _research_layout as layout

    parts = [p for p in rel.split("/") if p]
    if parts[:2] != ["docs", "research"]:
        return
    inner = "/".join(parts[2:])
    if not (layout.classify(inner) == layout.RUN_CHILD and parts[4] == "workdir"):
        raise PipelineEmitRefused(
            [f"scratch_dir {scratch_dir!r} is under docs/research but not a run dir's workdir: "
             "use docs/research/<topic>/<date>-<run-slug>/workdir"]
        )


def _output_landed(root: Path, rel: str) -> bool:
    """True when ``rel`` (repo-relative) is a non-empty regular file under ``root``.

    One ``stat``, no listing. A directory never counts: a half-written
    per-item directory would read as done, and re-reading is the safe error.
    """
    guarded = contained_path(Path(root) / rel, [Path(root)])
    if guarded is None:
        return False
    try:
        st = os.stat(guarded)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_size > 0


def _resume_missing_inputs(manifest, schedule, inputs: PipelineInputs, root: Path) -> tuple[PipelineInputs, dict[str, dict[str, int]]]:
    """Drop every input-list element whose output file already landed.

    An element is done only when, for every active stage fanned ``over:
    inputs.<list>``, the stage's filled ``output`` exists for it (for every
    subject when the stage is per-subject); a list shared by two stages
    re-emits an element either stage still lacks. Returns ``(inputs, report)``
    with ``report[list] = {expected, present, missing}``; refuses when no
    stage fans over an input list or nothing is missing.
    """
    from coordinator_core.ops.dispatch_emit.pipeline_compose import _element_value, _fill
    from coordinator_core.ops.dispatch_emit.pipeline_contract import SCOPE_SUBJECT, subject_slug

    stages = {s.id: s for s in manifest.stages}
    done: dict[str, list[bool]] = {}
    for stage in manifest.stages:
        if stage.id in schedule.skipped or not stage.fan_out.over_inputs:
            continue
        name = stage.fan_out.inputs
        elements = inputs.lists[name]
        flags = done.setdefault(name, [True] * len(elements))
        subjects = (
            [subject_key(s) for s in inputs.subjects] if schedule.scope[stage.id] == SCOPE_SUBJECT else [None]
        )
        for subject in subjects:
            scratch = (
                f"{inputs.scratch_dir.rstrip('/')}/{subject_slug(subject)}"
                if manifest.subjects_mode and subject is not None else None
            )
            for index, element in enumerate(elements):
                errors: list[str] = []
                rel = _fill(
                    stage.output, manifest=manifest, inputs=inputs, stages=stages, subject=subject,
                    errors=errors, item=_element_value(element), scratch=scratch,
                )
                flags[index] = flags[index] and not errors and _output_landed(root, rel)
    if not done:
        raise PipelineEmitRefused(["resume_missing needs a stage fanned over an input list (over: inputs.<list>)"])
    report = {
        name: {"expected": len(flags), "present": sum(flags), "missing": len(flags) - sum(flags)}
        for name, flags in done.items()
    }
    if all(entry["missing"] == 0 for entry in report.values()):
        raise PipelineEmitRefused(["resume_missing: every expected output already exists; nothing to re-emit"])
    lists = {
        name: tuple(e for e, ok in zip(inputs.lists[name], done[name]) if not ok) if name in done else inputs.lists[name]
        for name in inputs.lists
    }
    return replace(inputs, lists=lists), report


def _em_mailbox(root: Path, scratch_rel: str) -> dict:
    """Create the run's EM mailbox (empty) and name the background commands that watch it.

    Members append escalations there mid-run (`chatty.EM_MAILBOX`); nothing else reads it.
    Each command blocks until one new line arrives, prints it and exits, so it runs as a
    background Bash run (no Monitor timeout). `em_watch` reads from the first line;
    `em_rewatch` starts at the current end, so a re-armed watch never re-delivers a line
    it already saw.
    """
    from coordinator_core.ops.dispatch_emit.chatty import EM_MAILBOX

    path = root / scratch_rel / "mail" / EM_MAILBOX
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(exist_ok=True)
    engine_root = Path(__file__).resolve().parents[3].as_posix()
    script = f"{engine_root}/coordinator_core/run_engine_module.py"
    runner = (
        f"{shlex.quote(sys.executable)} {shlex.quote(script)} {shlex.quote(engine_root)} "
        "coordinator_core.workflow_watch.mailbox_line"
    )
    return {
        "em_mailbox": path.as_posix(),
        "em_watch": f"{runner} --from-start {shlex.quote(path.as_posix())}",
        "em_rewatch": f"{runner} {shlex.quote(path.as_posix())}",
    }


#: A research manifest fired by name (`--pipeline`) closes like the research route's segment.
_LEGACY_RESEARCH_TIER = {"scouts": "scouts", "notebooklm": "corpus", "unblock": "unblock"}


def _sizing_scout_mode(research: dict, given_mode: Optional[str]) -> Optional[str]:
    """The sizing's `question_mode`, refused when an explicit `scout_mode` names another or it is not a mode."""
    from coordinator_core.ops import _research_contract as rc

    sized = research.get(rc.QUESTION_MODE_KEY)
    if not sized:
        return None
    if sized not in rc.SCOUT_MODES:
        raise PipelineEmitRefused([f"sizing {rc.QUESTION_MODE_KEY} {sized!r} is not one of {', '.join(rc.SCOUT_MODES)}"])
    if given_mode and given_mode != sized:
        raise PipelineEmitRefused(
            [f"{rc.SCOUT_MODE_PARAM} {given_mode!r} differs from the sizing's {rc.QUESTION_MODE_KEY} {sized!r}; drop one"]
        )
    return sized


def _scout_target_entry(entry: dict) -> dict:
    """One `question_targets` entry as a scout target dict, carrying its `need` when it names one."""
    from coordinator_core.ops import _research_contract as rc

    target = {"target": entry["source"], "ref": entry.get("ref", "")}
    if rc.QUESTION_TARGET_NEED_KEY in entry:
        target[rc.QUESTION_TARGET_NEED_KEY] = entry[rc.QUESTION_TARGET_NEED_KEY]
    return target


def _sizing_scout_questions(research: dict) -> list:
    """`research.questions` as scout questions: each gains the `question_targets` entries numbered for it (a question with none is web).

    Refuses an entry whose question number is outside 1..N, or any entry when there are no questions.
    """
    from coordinator_core.ops import _research_contract as rc

    texts = [str(q) for q in research.get("questions") or ()]
    raw_entries = list(research.get(rc.QUESTION_TARGETS_KEY) or ())
    reasons = [f"{rc.QUESTION_TARGETS_KEY} entry {e!r} is not a mapping" for e in raw_entries if not isinstance(e, dict)]
    entries = [e for e in raw_entries if isinstance(e, dict)]
    reasons += [
        f"{rc.QUESTION_TARGETS_KEY} entry names question {e.get('question')!r}, outside 1..{len(texts)}"
        for e in entries
        if not (type(e.get("question")) is int and 1 <= e["question"] <= len(texts))
    ]
    reasons += [
        f"{rc.QUESTION_TARGETS_KEY} entry {e!r} has no string source" for e in entries if not isinstance(e.get("source"), str)
    ]
    if reasons:
        raise PipelineEmitRefused(reasons)
    questions: list = []
    for n, text in enumerate(texts, 1):
        mine = [_scout_target_entry(e) for e in entries if e["question"] == n]
        questions.append({"text": text, "targets": mine} if mine else text)
    return questions


def _shape_or_refuse(research: dict) -> dict:
    """`research_shape.shape`, its ValueError (spike, unknown class) surfaced as a pre-write refusal."""
    from coordinator_core.ops import research_shape

    try:
        return research_shape.shape(research)
    except ValueError as exc:
        raise PipelineEmitRefused([str(exc)]) from exc


_CODE_RANK_LINE = (
    "Rank code claims above web claims: where a web or NotebookLM claim contradicts a repo "
    "synthesis, the repo claim stands and the conflict is named.\n"
)


def _append_code_rank_line(root: Path, scratch_rel: str, members_brief: str) -> str:
    """Make the brief the research synthesis reads carry the code-over-web ranking line; returns its path.

    A scratch-owned brief (the ask file or `<scratch>/brief.md`) gains the line in place; a sizing is never
    edited, so `<scratch>/brief.md` points at it and carries the line.
    """
    base = scratch_rel.rstrip("/")
    if not members_brief.startswith(f"{base}/"):
        rel = f"{base}/brief.md"
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            f"The brief is `{members_brief}`; read it first.\n\n{_CODE_RANK_LINE}", encoding="utf-8", newline="\n"
        )
        return rel
    target = root / members_brief
    text = target.read_text(encoding="utf-8")
    if _CODE_RANK_LINE.strip() not in text:
        target.write_text(text.rstrip("\n") + "\n\n" + _CODE_RANK_LINE, encoding="utf-8", newline="\n")
    return members_brief


_RESEARCH_REPLAY_PARAMS = (
    "from_sizing", "ask", "topic_slug", "lists", "flags", "context", "scout_mode", "scout_questions", "fanout_group",
    "revision_kinds", "question_source", "code_lookup",
)


def _resolve_code_lookup(
    params: dict, repo_root: Optional[Path], from_sizing: object, *, routed: bool
) -> tuple[Optional[_code_lookup.CodeLookup], Optional[dict]]:
    """`(engine-corpus-only policy or None, error reply or None)` for this emit.

    ``routed`` is True on the research and pipeline routes; any other route refuses an explicit param.
    """
    given = params.get("code_lookup")
    if given is not None and not routed:
        return None, {"error": "dispatch.emit params.code_lookup applies to the research and pipeline routes only"}
    if from_sizing:
        root = _sizing_root(params, repo_root, str(from_sizing))
    else:
        plan = aliased_param(params, "plan_path", "plan")
        root = (
            repo_root or params.get("target_root") or (_repo_root_for_plan(plan) if plan else None)
            or _caller_root(params, repo_root)
        )
    if root is None:
        if given is None:
            return None, None
        return None, {"error": "dispatch.emit code_lookup needs repo_root or target_root"}
    try:
        policy = _code_lookup.resolve(root, given)
    except ValueError as exc:
        return None, {"error": f"dispatch.emit {exc}"}
    return (policy if policy.mode == _code_lookup.ENGINE_CORPUS_ONLY else None), None


def _run_block_waiver(
    params: dict, repo_root: Optional[Path], research_ready: Optional[tuple]
) -> tuple[bool, Optional[dict]]:
    """`(the UE run block is waived, error reply or None)`: waived only for an engine-corpus-only research or
    pipeline emit, which owes no belt."""
    if research_ready is not None:
        return research_ready[0].get("code_lookup") is not None, None
    from_sizing = params.get("from_sizing")
    if not (from_sizing or params.get("research") is True or params.get("pipeline")):
        return False, None
    lookup, refusal = _resolve_code_lookup(params, repo_root, from_sizing, routed=True)
    return lookup is not None, refusal


def _code_lookup_report(
    policy: _code_lookup.CodeLookup, root: object, belts: object, tshirt: object = None
) -> dict:
    """The `code_lookup` block of an engine-corpus-only research or pipeline reply and receipt.

    ``belts`` is the run's resolution without the policy: the providers it would otherwise have run.
    A mandatory slot at size ``tshirt`` with no installed provider is listed with ``provider`` None.
    """
    from coordinator_core.ops.dispatch_emit import rag_prefetch, research_belts, ue_mandatory_belt

    skipped = [
        {
            "provider": provider.get("plugin"), "slot": slot, "status": "skipped",
            "reason": "engine_corpus_only: a research belt can reach this repo's code through example-retrieval-repo",
        }
        for slot, attr in ((research_belts.SLOT_PRE_PLANNING, "pre"), (research_belts.SLOT_END_OF_RUN, "end"))
        for provider in getattr(belts, attr, ())
    ]
    provided = {entry["slot"] for entry in skipped}
    skipped += [
        {
            "provider": None, "slot": slot, "status": "skipped",
            "reason": "engine_corpus_only: no belt is owed, and no installed plugin provides this mandatory slot",
        }
        for slot in ue_mandatory_belt.mandatory_slots(root, str(tshirt) if tshirt else None)
        if slot not in provided
    ]
    return {
        "mode": policy.mode, "commit": policy.commit, "source": policy.source, "applied": True,
        "prefetch": "skipped" if rag_prefetch.prefetch_applies(Path(root).as_posix()) else "not_applicable",
        "belts": skipped,
        "enforcement": {
            "claude_code": "repo-reaching example-retrieval-repo calls are withheld by a PreToolUse hook",
            "headless_claude": "repo-reaching example-retrieval-repo tools are withheld from the tool grant, and shell "
                               "commands that start by running example-retrieval-repo are denied",
            "codex_and_other_backends": "prompt text only",
        },
    }


def _cadence_rerun_emit(root: Path, segments: list, params: dict) -> Optional[dict]:
    """The pipeline-route params that re-spawn one segment's fan-out agents into its existing scratch dir.

    A one-segment chain with no subjects re-emits as the pipeline route. A multi-segment chain re-emits as the
    research route into the same scratch dir (its labels are `<segment>/<label>`); a local-only chain, a chain with
    subjects or any other shape returns None and the close keeps its prose next_action. A one-segment chain
    emitted `from_sizing` (not local-only) re-emits as that research route too, so the re-emit keeps the sizing
    and rebuilds `research.close`; its labels stay unprefixed.
    """
    sized_single = (
        len(segments) == 1 and bool(params.get("from_sizing")) and not params.get("local_only")
    )
    if len(segments) != 1 or sized_single:
        if any(inputs.subjects for _, inputs, _ in segments) or params.get("local_only"):
            return None
        scratch = Path(segments[0][1].scratch_dir)
        replay = {
            k: params[k] for k in _RESEARCH_REPLAY_PARAMS
            if params.get(k) not in (None, "", [], {}) and not (k == "fanout_group" and params[k] == "auto")
        }
        return {
            **replay,
            **({} if replay.get("from_sizing") else {"research": True}),
            "target_root": root.as_posix(),
            "scratch_dir": (scratch if scratch.is_absolute() else root / scratch).as_posix(),
        }
    manifest, inputs, _ = segments[0]
    if inputs.subjects:
        return None
    scratch = Path(inputs.scratch_dir)
    return {
        "pipeline": manifest.pipeline,
        "brief": inputs.brief,
        "target_root": root.as_posix(),
        "scratch_dir": (scratch if scratch.is_absolute() else root / scratch).as_posix(),
        **({"flags": dict(inputs.flags)} if inputs.flags else {}),
        **({"lists": {k: list(v) for k, v in inputs.lists.items()}} if inputs.lists else {}),
        **({"fanout_group": params["fanout_group"]} if params.get("fanout_group") not in (None, "auto") else {}),
        **({"code_lookup": params["code_lookup"]} if params.get("code_lookup") else {}),
    }


def _requirement_notes(root: Path, sizing_rel: str, kinds: object = None) -> list[dict]:
    """`carried_notes`-shaped revisions a research brief for `sizing_rel` must carry, retractions folded, oldest first.

    The notes of the sizing's run (`_run_of_sizing`), those of every other run bound to the sizing (an ask
    run's note is not lost once a research pipeline run exists), and the revisions file of every
    `carry_sources` run plus the sizing's newest pipeline run (a revision sent to a halted or held run lives only there). A text held twice is kept once by
    `recorded_requirements`. Pure reads."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger as _ledger

    run_params, no_run = _ledger._run_of_sizing({"sizing": sizing_rel}, root)
    return _notes_of_run(root, sizing_rel, None if no_run else run_params["run_id"], kinds)


def _notes_of_run(root: Path, sizing_rel: str, own: Optional[str], kinds: object) -> list[dict]:
    """`_requirement_notes` with the sizing's run `own` already resolved."""
    from coordinator_core.ops.dispatch_emit import halted_run, pipeline_run
    from coordinator_core.ops.dispatch_emit import requirements_ledger as _ledger
    from coordinator_core.ops.dispatch_emit.research_requirement_map import DEFAULT_REVISION_KIND
    from coordinator_core.ops.dispatch_emit.run_token import normalize_sizing_rel

    entries = _ledger.carried_notes(root, own) if own else []
    for rid in halted_run.bound_runs(root, sizing_rel):
        if rid != own:
            entries += _ledger.carried_notes(root, rid)
    bound = normalize_sizing_rel(root, sizing_rel)
    run_ids = pipeline_run.carry_sources(root, bound)
    newest = pipeline_run.newest_run_for_sizing(root, bound)
    if newest is not None and newest not in run_ids:
        run_ids.append(newest)
    seen: set[tuple[str, str]] = set()
    for rid in run_ids:
        for entry in pipeline_run.revision_entries(root, rid):
            if (entry["run"], entry["id"]) not in seen:
                seen.add((entry["run"], entry["id"]))
                entries.append(entry)
    # The fold keeps one copy per (note, at): a declared kind on the dropped copy must survive it.
    declared: dict[tuple[str, str], str] = {}
    for entry in entries:
        if entry.get("kind", DEFAULT_REVISION_KIND) != DEFAULT_REVISION_KIND:
            key = (entry["note"], entry["at"])
            declared[key] = "question" if declared.get(key) == "question" else entry["kind"]
    folded = [
        {**e, "kind": declared[(e["note"], e["at"])]} if (e["note"], e["at"]) in declared else e
        for e in _ledger.fold_retractions(entries)
    ]
    if isinstance(kinds, dict) and kinds:
        folded += _register_revision_entries(root, sizing_rel, kinds)
    return _apply_revision_kinds(folded, kinds)


def _register_revision_entries(root: Path, sizing_rel: str, refs: dict) -> list[dict]:
    """The sizing's register revision rows that `refs` names, as revision entries of run `sizing`.

    `recorded_requirements` drops each as a repeat of its row, handing the row the declared kind."""
    from coordinator_core.ops.dispatch_emit import research_requirement_map as rmap
    from coordinator_core.ops.dispatch_emit.sizing_fire import load_sizing

    return [
        {"id": r["id"], "note": r["text"], "at": r["revision_id"], "run": "sizing", "retracted": None, "kind": r["kind"]}
        for r in rmap.recorded_requirements(load_sizing(root, sizing_rel), [])
        if r["origin"] == rmap.ORIGIN_REVISE and r["id"] in refs and r["text"]
    ]


def _apply_revision_kinds(entries: list[dict], kinds: object) -> list[dict]:
    """`entries` with the owner's `{id: kind}` map applied; an id is `<revision id>`, `<run>:<revision id>` or
    the register row id of a sizing's revision row.

    Raises ValueError on a non-mapping, an unknown kind, or an id that names no revision or more than one."""
    from coordinator_core.ops.dispatch_emit import research_requirement_map as rmap

    if kinds is None or kinds == {}:
        return entries
    if not isinstance(kinds, dict):
        raise ValueError("revision_kinds must map a revision id to a kind")
    out = list(entries)
    for ref, kind in kinds.items():
        if kind not in rmap.REVISION_KINDS:
            raise ValueError(f"revision_kinds {ref}: {kind!r} is not one of {', '.join(rmap.REVISION_KINDS)}")
        found = [i for i, e in enumerate(entries) if ref in (e["id"], f"{e.get('run')}:{e['id']}")]
        if not found:
            raise ValueError(f"revision_kinds names unknown revision id {ref!r}")
        if len(found) > 1:
            names = ", ".join(f"{entries[i].get('run')}:{entries[i]['id']}" for i in found)
            raise ValueError(f"revision_kinds id {ref!r} names more than one revision; use one of {names}")
        out[found[0]] = {**out[found[0]], "kind": kind}
    return out


def _sealed_questions(
    root: Path, sizing_rel: str, sizing: dict, research: dict, source: object, kinds: object, known: list,
) -> tuple[dict, list]:
    """`(research, question_diff)` with the sizing's question text replaced by the sealed ask's, byte-for-byte.

    `known` is the question text an earlier run recorded, if any. Refuses an ask with fewer questions than the sizing, or with an extra one no `question`-kind requirement carries."""
    from coordinator_core.ops import research_rerun_emit_op as rerun
    from coordinator_core.ops.dispatch_emit import research_requirement_map as rmap

    try:
        own = list(research.get("questions") or ())
        rows = rmap.recorded_requirements(sizing, _requirement_notes(root, sizing_rel, kinds))
        asked = {r["text"] for r in rows if r["kind"] == "question"}
        sealed = rerun.read_question_source(root, source, own, {r["text"] for r in rows}, known)
    except rerun.QuestionSourceError as exc:
        raise PipelineEmitRefused([str(exc)]) from exc
    if not own or len(sealed) < len(own):
        raise PipelineEmitRefused([
            f"question_source holds {len(sealed)} question(s) but {sizing_rel} records {len(own)}; it is not this run's ask"
        ])
    kept = {**research, "questions": sealed[:len(own)]}
    derived, _ = _questions_for_unowned_requirements(
        root, sizing_rel, sizing, kept, _sizing_scout_questions(kept), kinds
    )
    derived_texts = {str(q.get("text") if isinstance(q, dict) else q).strip() for q in derived}
    extra = [t for t in sealed[len(own):] if t not in derived_texts and rerun._unjoined(f"\n\n{t}", asked)]
    if extra:
        raise PipelineEmitRefused([
            f"question_source holds extra question(s) no question-kind requirement carries: {', '.join(map(repr, extra))}"
        ])
    return kept, rerun.question_diff(own, sealed)


def _check_reworded_questions(
    root: Path, sizing_rel: str, sizing: dict, research: dict, kinds: object, runs: list,
) -> Optional[str]:
    """The `wording_check` against `runs`; refuses a sizing or recorded ask that rewords the question text."""
    from coordinator_core.ops import research_rerun_emit_op as rerun
    from coordinator_core.ops.dispatch_emit import research_requirement_map as rmap

    own = list(research.get("questions") or ())
    if not own or not runs:
        return None
    try:
        return rerun.check_wording(
            root, sizing_rel, own, runs,
            lambda: rmap.recorded_requirements(sizing, _requirement_notes(root, sizing_rel, kinds)),
        )
    except rerun.QuestionSourceError as exc:
        raise PipelineEmitRefused([str(exc)]) from exc


def _revision_question_texts(
    root: Path, sizing_rel: str, sizing: dict, research: dict, questions: list, kinds: object,
) -> set[str]:
    """The texts of `questions` added for revisions alone: past the sizing's own, every mapped requirement a revision."""
    from coordinator_core.ops.dispatch_emit import research_requirement_map as rmap

    rows = rmap.recorded_requirements(sizing, _requirement_notes(root, sizing_rel, kinds))
    revised = {r["id"] for r in rows if r["origin"] == rmap.ORIGIN_REVISE}
    own = len((sizing.get("research") or {}).get("questions") or ())
    return {
        questions[e["question"] - 1] for e in research.get("question_requirements") or ()
        if isinstance(e, dict) and type(e.get("question")) is int and own < e["question"] <= len(questions)
        and isinstance(questions[e["question"] - 1], str) and set(e.get("requirements") or ()) <= revised
    }


def _requirement_note_rows(
    root: Path, sizing_rel: str, sizing: dict, questions: list, kinds: object = None,
) -> list[dict]:
    """The recorded requirements of kind other than `question`, in record order, that no question's text repeats."""
    from coordinator_core.ops.dispatch_emit import research_requirement_map as rmap

    asked = {str((q.get("text") if isinstance(q, dict) else q) or "").strip() for q in questions}
    return [
        r for r in rmap.recorded_requirements(sizing, _requirement_notes(root, sizing_rel, kinds))
        if r["kind"] != "question" and r["text"] and r["text"] not in asked
    ]


def _derive_requirement_questions(root: Path, sizing_rel: str, sizing: dict, kinds: object = None) -> tuple[list, list]:
    """`(questions, question_requirements)` for a sizing whose research block carries no question.

    One question per distinct text of a `question`-kind requirement (the sizing's register plus its run's live
    revise notes), each mapped to the requirement ids that share it; a requirement with no text is asked by its id.
    `([], [])` when there is no such requirement. Pure reads; the caller keeps the sizing's own questions
    when it has any."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger as _ledger
    from coordinator_core.ops.dispatch_emit import research_requirement_map as rmap

    notes = _requirement_notes(root, sizing_rel, kinds)
    questions: list = []
    mapping: list = []
    for row in rmap.recorded_requirements(sizing, notes):
        if row["kind"] != "question":
            continue
        text = row["text"] or f"Research requirement {row['id']}"
        if text in questions:
            mapping[questions.index(text)]["requirements"].append(row["id"])
            continue
        questions.append(text)
        mapping.append({"question": len(questions), "requirements": [row["id"]]})
    return questions, mapping


def _questions_for_unowned_requirements(
    root: Path, sizing_rel: str, sizing: dict, research: dict, questions: list, kinds: object = None,
) -> tuple[list, dict]:
    """`(questions, research)` with a question for each `question`-kind requirement that no question of the sizing owns.

    Other kinds never become or join a question. Owned: named by `research.question_requirements`, or the
    one sizing-origin row of a sizing that declares no mapping (it takes the first question, see `_requirement_coverage`). Each unowned row
    gets its own question, at most `MAX_SCOUT_QUESTIONS` in all: the last free place takes every remaining
    text, and with none free the texts join the last question. A derived question whose slug is empty
    or taken is prefixed by its requirement id. `questions` and `sizing` are never mutated; `research`
    gains the entries mapping the derived questions. Pure reads."""
    from coordinator_core.ops import _research_contract as rc
    from coordinator_core.ops.dispatch_emit import requirements_ledger as _ledger
    from coordinator_core.ops.dispatch_emit import research_emit
    from coordinator_core.ops.dispatch_emit import research_requirement_map as rmap

    notes = _requirement_notes(root, sizing_rel, kinds)
    rows = rmap.recorded_requirements(sizing, notes)
    sizing_declared = (sizing.get("research") or {}).get("question_requirements") or []
    if any(
        not isinstance(e, dict) or type(e.get("question")) is not int or not 1 <= e["question"] <= len(questions)
        for e in sizing_declared
    ):
        return questions, research  # an invalid declared mapping is refused downstream, as before
    owned = {rid for e in sizing_declared if isinstance(e, dict) for rid in e.get("requirements") or ()}
    sizing_rows = [r for r in rows if r["origin"] == rmap.ORIGIN_SIZING and r["kind"] == "question"]
    if not sizing_declared and len(sizing_rows) == 1:
        owned.add(sizing_rows[0]["id"])
    unowned = [r for r in rows if r["kind"] == "question" and r["id"] not in owned]
    if not unowned or not questions:
        return questions, research

    def text_of(q: object) -> str:
        return str(q.get("text") if isinstance(q, dict) else q or "")

    taken = {research_emit._slug(text_of(q)) for q in questions}

    def fresh(text: str, first_id: str) -> str:
        slug = research_emit._slug(text)
        if not slug or slug in taken:
            text = f"{first_id}: {text}"
            slug = research_emit._slug(text)
        taken.add(slug)
        return text

    def text_for(row: dict) -> str:
        return row["text"] or f"Research requirement {row['id']}"

    out = list(questions)
    entries: list = []
    free = rc.MAX_SCOUT_QUESTIONS - len(out)
    singles = unowned if len(unowned) <= free else unowned[:max(free - 1, 0)]
    for row in singles:
        out.append(fresh(text_for(row), row["id"]))
        entries.append({"question": len(out), "requirements": [row["id"]]})
    rest = unowned[len(singles):]
    if rest:
        ids = [r["id"] for r in rest]
        joined = "; ".join(text_for(r) for r in rest)
        if free > len(singles):
            out.append(fresh(joined, ids[0]))
        else:
            last = out[-1]
            joined = text_of(last) + "\n\n" + joined
            out[-1] = {**last, "text": joined} if isinstance(last, dict) else joined
        entries.append({"question": len(out), "requirements": ids})
    return out, {**research, "question_requirements": [*(research.get("question_requirements") or ()), *entries]}


def _requirement_coverage(
    root: Path,
    sizing_rel: str,
    sizing: dict,
    research: dict,
    raw_questions: list,
    questions: list,
    overridden: bool,
    kinds: object = None,
    notes_listed: bool = True,
) -> str:
    """The `## Requirement coverage` block for a sizing's research brief; "" when it records no requirement.

    Rows are the sizing's register plus the live revise notes of its run. Each maps to an emitted
    question only through `research.question_requirements`; a row of another kind is listed with no
    question, or left out when not `notes_listed`. Raises PipelineEmitRefused naming every `question`-kind row no question owns, and when
    `lists.questions` (`overridden`) replaces the questions that mapping indexes."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger as _ledger
    from coordinator_core.ops.dispatch_emit import research_requirement_map as rmap

    notes = _requirement_notes(root, sizing_rel, kinds)
    rows = rmap.recorded_requirements(sizing, notes)
    if not rows:
        return ""
    declared = research.get("question_requirements") or []
    if overridden and declared:
        raise PipelineEmitRefused([
            f"lists.questions ({len(raw_questions)} given) replaces the sizing's own questions, but "
            f"research.question_requirements of {sizing_rel} indexes the sizing's questions, not the given list; "
            "drop lists.questions, or amend the sizing's questions and mapping together"
        ])
    sizing_rows = [r for r in rows if r["origin"] == rmap.ORIGIN_SIZING and r["kind"] == "question"]
    own = (sizing.get("research") or {}).get("questions") or ()
    if not (sizing.get("research") or {}).get("question_requirements") and len(sizing_rows) == 1:
        # The sizing's one requirement is the ask every question was written from; nothing to disambiguate.
        emitted = {q["text"] for q in questions if isinstance(q, dict)}
        texts = [raw.get("text") if isinstance(raw, dict) else raw for raw in (raw_questions[:len(own)] if own else raw_questions)]
        first = next((n for n, text in enumerate(texts, 1) if text in emitted), None)
        if first is not None:
            declared = [*declared, {"question": first, "requirements": [sizing_rows[0]["id"]]}]
    try:
        mapping = rmap.map_requirements(rows, raw_questions, declared)
    except ValueError as exc:
        raise PipelineEmitRefused([f"{sizing_rel}: {exc}"]) from exc
    kept = {q["text"] for q in questions if isinstance(q, dict)}
    for rid, entry in mapping.items():
        n = entry.get("question")
        if n is None:
            continue
        raw = raw_questions[n - 1]
        if (raw.get("text") if isinstance(raw, dict) else raw) not in kept:
            mapping[rid] = {"question": None, "owner": None}
    missing = set(rmap.unassigned(mapping)) & {r["id"] for r in rows if r["kind"] == "question"}
    if missing:
        listed = "".join(f"\n  - {r['id']}: {r['text']}" for r in rows if r["id"] in missing)
        raise PipelineEmitRefused([
            f"{len(missing)} recorded requirement(s) of {sizing_rel} map to no emitted research question; the run "
            f"would spend with them unresearched:{listed}\n"
            f"fix: sizing-assemble --amend-research {sizing_rel} --research-question-requirement <question number>=<id>, "
            "or add a question for it with workflow.revise"
        ])
    if not notes_listed:
        rows = [r for r in rows if r["kind"] == "question"]
    return rmap.coverage_block(rows, mapping) if rows else ""


def _research_route_setup(
    params: dict,
    repo_root: Optional[Path],
    from_sizing: Optional[str],
    ask: object,
    group: Optional[dict] = None,
    manifests: Optional[dict] = None,
    policy: Optional[_code_lookup.CodeLookup] = None,
) -> tuple[dict, dict, dict]:
    """Resolve the research route: shape, scratch dir, ask file, loaded and validated segments.

    Returns ``(research_ctx, pipeline_ctx, params)``; ``pipeline_ctx`` carries the first
    segment's inputs so the pipeline route's scratch-root declaration and reply fields apply
    unchanged, and ``params`` gains the default ``output_path``. ``from_sizing`` takes its
    research block from the sizing and binds the sizing file as the brief; an ask writes
    ``<scratch>/ask.md`` and binds that; ``context`` files are named in the bound brief
    (``research_emit.bind_context``). ``lists['questions']`` are the scout questions; any other
    given list or ``flags`` entry overrides the segment whose manifest declares it. Every
    segment's refusals are raised together, prefixed by pipeline.

    ``group`` (``{"ref", "topic_slug"}``, per-group fan-out) narrows the sizing's notebooklm targets
    to that one ref, digests it into the run id and fixes the close topic; ``manifests`` is a
    pipeline-keyed cache shared across the groups of one emit.
    """
    from coordinator_core.ops import research_shape
    from coordinator_core.ops.dispatch_emit import research_emit
    from coordinator_core.ops.dispatch_emit import stage_family_binding as _stage_family_binding
    from coordinator_core.ops.dispatch_emit.ask_gate import no_research_block_message
    from coordinator_core.ops.dispatch_emit.pipeline_manifest import load_manifest, validate
    from coordinator_core.ops.dispatch_emit.sizing_fire import load_sizing

    from coordinator_core.ops import _research_contract as rc

    given_topic = params.get("topic_slug")
    if given_topic is not None:
        slug_refusal = research_emit.given_slug_refusal(given_topic)
        if slug_refusal:
            raise PipelineEmitRefused([slug_refusal])
    if group:
        given_topic = group["topic_slug"]
    lists = dict(params.get("lists") or {})
    given_mode = params.get(rc.SCOUT_MODE_PARAM)
    mode = given_mode or rc.DEFAULT_SCOUT_MODE
    if mode not in rc.SCOUT_MODES:
        raise PipelineEmitRefused([f"{rc.SCOUT_MODE_PARAM} {mode!r} is not one of {', '.join(rc.SCOUT_MODES)}"])
    raw_questions = params.get(rc.SCOUT_QUESTIONS_PARAM)
    if raw_questions:
        mixed = []
        if from_sizing:
            mixed.append(f"{rc.SCOUT_QUESTIONS_PARAM} cannot combine with from_sizing; the sizing's research block carries its questions")
        if lists.get("questions"):
            mixed.append(f"{rc.SCOUT_QUESTIONS_PARAM} cannot combine with lists.questions; pass one or the other")
        if mixed:
            raise PipelineEmitRefused(mixed)
        if isinstance(raw_questions, (str, bytes)) or not isinstance(raw_questions, (list, tuple)):
            raise PipelineEmitRefused([f"{rc.SCOUT_QUESTIONS_PARAM} must be a list of questions"])
        questions = list(raw_questions)
    else:
        questions = [str(q) for q in lists.get("questions") or ()]
    sizing_rel = ""
    sizing_intent = ""
    stage_family_binding = None
    loaded_sizing: dict = {}
    revision_kinds, question_source = params.get("revision_kinds"), params.get("question_source")
    question_diff: list = []
    wording_check: Optional[str] = None
    ask_format = ""
    original_questions: list = []
    if not from_sizing and (revision_kinds is not None or question_source is not None):
        raise PipelineEmitRefused(["revision_kinds and question_source need from_sizing"])
    if from_sizing:
        root = _sizing_root(params, repo_root, str(from_sizing))
        brief_rel = sizing_rel = normalize_sizing_rel(root, str(from_sizing))
        loaded_sizing = load_sizing(root, brief_rel)
        sizing_intent = str(loaded_sizing.get("intent") or "")
        try:
            stage_family_binding = _stage_family_binding.from_sizing(loaded_sizing)
        except ValueError as exc:
            raise PipelineEmitRefused([str(exc)]) from exc
        research = loaded_sizing.get("research")
        if not isinstance(research, dict) or not research:
            raise PipelineEmitRefused([no_research_block_message(brief_rel)])
        if group:
            kept, taken = [], False
            for t in research.get("targets") or ():
                if isinstance(t, dict) and t.get("source") == "notebooklm":
                    if taken or t.get("ref") != group["ref"]:
                        continue
                    taken = True
                kept.append(t)
            research = {**research, "targets": kept}
        mode = _sizing_scout_mode(research, given_mode) or mode
        from coordinator_core.ops import research_rerun_emit_op as rerun

        earlier_runs = rerun.recorded_runs(root, sizing_rel, params.get("scratch_dir"))
        earlier_run = earlier_runs[0] if earlier_runs else None
        original_questions = list((earlier_run.record.get("questions") or ()) if earlier_run else ())
        if revision_kinds is not None:
            try:
                _requirement_notes(root, sizing_rel, revision_kinds)
            except ValueError as exc:
                raise PipelineEmitRefused([str(exc)]) from exc
        if question_source is not None:
            if questions:
                raise PipelineEmitRefused(["question_source cannot combine with lists.questions"])
            research, question_diff = _sealed_questions(
                root, sizing_rel, loaded_sizing, research, question_source, revision_kinds, original_questions
            )
            original_questions = list(research["questions"])
        elif not questions:
            wording_check = _check_reworded_questions(
                root, sizing_rel, loaded_sizing, research, revision_kinds, earlier_runs
            )
        if not earlier_runs and not original_questions:
            original_questions = [str(q).strip() for q in research.get("questions") or ()]
        ask_format = rerun.recorded_format(
            earlier_run, root / question_source["path"] if question_source is not None else None
        )
        if not questions:
            questions = _sizing_scout_questions(research)
            if questions:
                questions, research = _questions_for_unowned_requirements(
                    root, sizing_rel, loaded_sizing, research, questions, revision_kinds
                )
        if not questions:
            questions, derived = _derive_requirement_questions(root, sizing_rel, loaded_sizing, revision_kinds)
            if derived:
                research = {**research, "question_requirements": derived}
    else:
        given_root = repo_root or params.get("target_root")
        if not given_root:
            raise ValueError("dispatch.emit research route requires repo_root or target_root")
        root = Path(given_root)
        research = {"value_class": "scouts", "appetite": "medium"}
        brief_rel = ""
    research = _with_permanence(research, params)
    allowlist = (
        research_emit.probe_allowlist(_pipeline_content_root())
        if any(research_emit._has_local_target(q) for q in questions)
        else None
    )
    raw_scout_questions = questions
    skipped_targets: list = []
    explicit_needs: list[dict[str, str]] = []
    no_ue: set = set()
    if from_sizing and not lists.get("questions") and (params.get("local_only") or research.get("destination") == "local-only"):
        no_ue = _revision_question_texts(root, sizing_rel, loaded_sizing, research, questions, revision_kinds)
    questions = research_emit.normalize_scout_questions(
        root, questions, allowlist, skipped_targets, explicit_needs, no_ue=no_ue,
    )
    shape = _shape_or_refuse(research)
    coverage = ""
    note_rows: list[dict] = []
    if from_sizing:
        note_rows = _requirement_note_rows(root, sizing_rel, loaded_sizing, raw_scout_questions, revision_kinds)
        coverage = _requirement_coverage(
            root, sizing_rel, loaded_sizing, research, _sizing_scout_questions(research) if lists.get("questions") else raw_scout_questions,
            questions, bool(lists.get("questions")), revision_kinds,
            notes_listed=ask_format != rerun.FORMAT_NOTES,
        )
    digest_parts = {
        "brief": brief_rel or str(ask), "research": research, "lists": lists,
        "flags": params.get("flags") or {}, "context": [str(c) for c in params.get("context") or ()],
    }
    if group:
        digest_parts["group"] = group["ref"]
    if raw_questions or from_sizing or mode != rc.DEFAULT_SCOUT_MODE:
        digest_parts["scout_questions"] = questions
        digest_parts["scout_mode"] = mode
    digest = research_emit.ask_digest(root, digest_parts)
    research_prefix = f"{RUN_ID_PREFIX}research-"
    premint = params.get("preminted_run_id")
    if isinstance(premint, str) and re.fullmatch(re.escape(research_prefix) + r"[0-9A-Za-z-]+", premint):
        run_id = premint
    else:
        run_id = research_emit.run_id_for(
            root, RUN_DIR_ROOT, research_prefix, digest, datetime.now().strftime("%Y%m%dT%H%M%S")
        )
    websearch_warning = research_emit.websearch_budget_warning(
        research_emit.live_research_runs(root, RUN_DIR_ROOT, f"{RUN_ID_PREFIX}research-", run_id, time.time())
    )
    local_root = _local_only_root(params, research)
    if local_root is None:
        scratch_rel = _pipeline_scratch_rel(root, params.get("scratch_dir"), run_id)
    else:
        scratch_rel = _local_only_scratch(local_root, params.get("scratch_dir"), run_id)
    # Workers may start in any directory: every scratch and brief path below is absolute.
    run_root = Path(root).absolute()
    repo_scratch_rel = scratch_rel
    scratch_rel = (run_root / scratch_rel).as_posix()
    if brief_rel:
        brief_rel = (run_root / brief_rel).as_posix()
    if research_emit.REPO_PIPELINE in shape["pipelines"] and (research.get("targets") or questions) and not any(
        t.get("source") == research_emit.REPO_PIPELINE for t in research.get("targets") or () if isinstance(t, dict)
    ) and not any(
        rc.SEED_KIND_SOURCE.get(s.get("kind")) == research_emit.REPO_PIPELINE
        for s in research.get("seeds") or () if isinstance(s, dict)
    ):
        # A repo-sourced ask with no named target researches the repo it was fired from: the scout
        # writes `sources: [repo]` without a target, and refusing here stranded the run post-mint.
        research = {
            **research,
            "targets": [*(research.get("targets") or ()), {"source": research_emit.REPO_PIPELINE, "ref": str(root)}],
        }
    ask_written = not from_sizing or bool(questions and not lists.get("questions"))
    notes_apart = bool(note_rows) and ask_written and ask_format == "coverage-rows"
    if ask_written:
        ask_text = str(ask or "")
        if (raw_questions or from_sizing) and not ask_text.strip():
            ask_text = questions[0]["text"]
        brief_rel = research_emit.write_ask(
            root, scratch_rel, ask_text, questions, mode, allowlist, research, intent=sizing_intent,
            not_researched=research_emit.not_researched_block(skipped_targets, raw_scout_questions),
            coverage=coverage, notes=() if notes_apart else note_rows, no_ue=no_ue,
        )
    members_brief = research_emit.bind_context(
        root, scratch_rel, brief_rel, [str(c) for c in params.get("context") or ()]
    )
    if not ask_written:
        noted = research_emit.notes_block(note_rows)
        members_brief = research_emit.bind_coverage(
            root, scratch_rel, members_brief, f"{noted}\n{coverage}" if noted else coverage
        )
    members_brief = research_emit.bind_output_paths(root, scratch_rel, members_brief, coverage=bool(coverage))
    nb_all_existing = False
    if "notebooklm" in shape["pipelines"]:
        nb_roster, nb_existing = research_emit.notebook_slot_map(
            [t for t in research.get("targets") or () if isinstance(t, dict)],
            [str(n) for n in lists.get("notebooks") or ()],
            [q["text"] if isinstance(q, dict) else q for q in questions],
        )
        nb_all_existing = bool(nb_roster) and len(nb_existing) == len(nb_roster)
        members_brief = research_emit.bind_notebooks_roster(
            root, scratch_rel, members_brief, nb_roster, existing_ids=nb_existing,
        )
    if shape.get("primary") == research_emit.REPO_PIPELINE:
        members_brief = _append_code_rank_line(root, scratch_rel, members_brief)
    if notes_apart:
        members_brief = research_emit.bind_notes(root, scratch_rel, members_brief, note_rows)
    content_root = _pipeline_content_root()
    targets = [t for t in research.get("targets") or () if isinstance(t, dict)]
    repo_segments: list[tuple[str, str]] = []
    compare_brief = ""
    multi_repo = ""
    seeds = [s for s in research.get("seeds") or () if isinstance(s, dict)]
    seed_briefs = research_emit.bind_seed_briefs(root, scratch_rel, members_brief, seeds)
    repo_seeds = [s for s in seeds if rc.SEED_KIND_SOURCE.get(s.get("kind")) == research_emit.REPO_PIPELINE]
    repo_refs = sum(1 for t in targets if t.get("source") == research_emit.REPO_PIPELINE) + len(repo_seeds)
    primary_repo = shape.get("primary") == research_emit.REPO_PIPELINE
    if research_emit.REPO_PIPELINE in shape["pipelines"] and repo_refs >= (1 if repo_seeds or primary_repo else 2):
        compare_name = research_emit.REPO_COMPARE_PIPELINE + MANIFEST_SUFFIX
        if repo_refs < 2 or any(p.is_file() for p in (content_root / PIPELINES_DIR).rglob(compare_name)):
            repo_segments, compare_brief = research_emit.bind_repo_targets(
                root, scratch_rel, members_brief, targets, seeds, primary=primary_repo
            )
        else:
            multi_repo = "unavailable: no repo-compare manifest in the content root"
    gap_briefs: dict[str, str] = {}
    if primary_repo and repo_segments:
        if manifests is None:
            repo_manifest = load_manifest(content_root, research_emit.REPO_PIPELINE)
        else:
            repo_manifest = manifests.get(research_emit.REPO_PIPELINE) or manifests.setdefault(
                research_emit.REPO_PIPELINE, load_manifest(content_root, research_emit.REPO_PIPELINE)
            )
        synthesis = research_emit.synthesis_output(repo_manifest)
        if synthesis:
            gap_briefs = research_emit.bind_gap_briefs(
                root, scratch_rel, members_brief, shape["pipelines"],
                [f"{scratch_rel.rstrip('/')}/{key}/{synthesis}" for key, _ in repo_segments],
            )
    pairs = research_emit.segments_for(
        shape,
        brief_rel=members_brief,
        scratch_rel=scratch_rel,
        questions=questions,
        sources=research.get("sources") or (),
        targets=targets,
        mode=mode,
        repo_segments=repo_segments,
        compare_brief=compare_brief,
        seed_briefs=seed_briefs,
        gap_briefs=gap_briefs,
        ue_route=research_emit.ue_route_state(root)[0],
    )
    pairs = [(pipeline, replace(inputs, run_root=run_root.as_posix())) for pipeline, inputs in pairs]
    given_flags ={str(k): str(v) for k, v in (params.get("flags") or {}).items()}
    segments = []
    reasons: list[str] = []
    claimed: set[str] = set()
    for pipeline, inputs in pairs:
        if manifests is None:
            manifest = load_manifest(content_root, pipeline)
        else:
            manifest = manifests.get(pipeline) or manifests.setdefault(pipeline, load_manifest(content_root, pipeline))
        if pipeline == "notebooklm":
            try:
                manifest = research_emit.gate_notebooklm(manifest, all_existing=nb_all_existing)
            except PipelineEmitRefused as exc:
                reasons.extend(f"pipeline {pipeline!r}: {r}" for r in exc.reasons)
                continue
        if inputs.lists.get(rc.PROBES_LIST) and rc.PROBES_LIST not in manifest.lists:
            reasons.append(
                f"pipeline {pipeline!r}: a local target needs the {rc.PROBES_LIST} list, which this manifest does not declare"
            )
            continue
        inputs = replace(
            inputs,
            lists={k: v for k, v in inputs.lists.items() if k != rc.PROBES_LIST or k in manifest.lists},
            flags={k: v for k, v in inputs.flags.items() if k != rc.LOCAL_PROBE_FLAG or k in manifest.flags},
        )
        if pipeline == rc.SCOUTS_PIPELINE and inputs.lists.get(rc.PROBES_LIST):
            inputs = replace(inputs, probe_checks=research_emit.probe_checks_for(
                questions, explicit_needs, mode, research_emit.probe_commands(content_root), research_emit.host_os_key(),
            ))
        defaults = research_emit.corpus_default_lists(
            pipeline, [q["text"] if isinstance(q, dict) else q for q in questions]
        )
        given = {
            # getattr: a plain Manifest (no list_defaults) reaches here from callers that skip load_manifest.
            **{k: v for k, v in getattr(manifest, "list_defaults", {}).items() if k not in inputs.lists},
            **{k: v for k, v in defaults.items() if k in manifest.lists and k not in inputs.lists},
            **{k: tuple(v) for k, v in lists.items() if k in manifest.lists and k != "questions"},
        }
        flags = {**inputs.flags, **{k: v for k, v in given_flags.items() if k in manifest.flags}}
        claimed.update(k for k in given_flags if k in manifest.flags)
        inputs = replace(
            inputs, flags=flags, lists=normalize_lists(manifest.lists, {**inputs.lists, **given})
        )
        key_refusals = research_emit.list_key_refusals(pipeline, inputs.lists)
        if key_refusals:
            reasons.extend(f"pipeline {pipeline!r}: {r}" for r in key_refusals)
            continue
        if "notebooks" in manifest.lists and not inputs.lists.get("notebooks"):
            reason = (
                f"pipeline {pipeline!r} needs its notebooks: record them on the sizing with "
                "sizing-assemble --research-target notebooklm=<letter or id>, or pass --list notebooks=A,B"
            )
            forcing = [
                f"{s.get('kind')}={s.get('url')}" for s in seeds if rc.SEED_KIND_SOURCE.get(s.get("kind")) == pipeline
            ]
            if forcing:
                reason += (
                    f"; seeds forcing {pipeline}: {', '.join(forcing)}; clear them with "
                    "sizing-assemble --amend-research <sizing> --clear-research-seeds "
                    "(or replace them with --research-seed <kind>=<url>)"
                )
            reasons.append(reason)
            continue
        try:
            segments.append((manifest, inputs, validate(manifest, inputs)))
        except PipelineEmitRefused as exc:
            reasons.extend(f"pipeline {pipeline!r}: {r}" for r in exc.reasons)
    reasons.extend(
        f"--flag {name} is declared by none of this run's pipelines ({', '.join(shape['pipelines'])})"
        for name in given_flags if name not in claimed
    )
    if reasons:
        raise PipelineEmitRefused(reasons)
    if not aliased_param(params, "output_path", "out_path"):
        params = {**params, "output_path": str(root / RUN_DIR_ROOT / f"{run_id}.workflow.mjs")}
    close_params = {
        "scratch_dir": (root / scratch_rel).as_posix(),
        "tier": shape["tier"],
        "run_id": run_id,
        "topic_slug": given_topic
        or research_emit.topic_slug(str(ask or ""), sizing_rel),
        "value_class": str(research["value_class"]),
    }
    if from_sizing:
        close_params["sizing"] = sizing_rel
    for key in ("permanence", "audience"):
        if research.get(key) is not None:
            close_params[key] = research[key]
    if local_root is not None:
        close_params["local_root"] = local_root.as_posix()
    for index, (manifest, _, _) in enumerate(segments):
        if manifest.pipeline == "notebooklm":
            claims = research_emit.claims_output(manifest)
            close_params["require_claims"] = [claims if index == 0 else f"notebooklm/{claims}"]
    if any(
        m.pipeline == rc.SCOUTS_PIPELINE
        and any(PurePosixPath(st.output).name == GROUNDING_REPORT for st in m.stages)
        for m, _, _ in segments
    ):
        close_params["require_grounding"] = True
    # pipeline_compose nests a segment under <scratch>/<segment name>/ when it is keyed or not first.
    nested = [segment_name(m, i) for index, (m, i, _) in enumerate(segments) if index > 0 or i.segment_key]
    if nested:
        close_params["segment_dirs"] = nested
    segment_outputs = []
    for index, (m, i, _) in enumerate(segments):
        out = research_emit.synthesis_output(m)
        if out:
            segment_outputs.append(f"{segment_name(m, i)}/{out}" if index > 0 or i.segment_key else out)
    if segment_outputs:
        close_params["require_segment_outputs"] = segment_outputs
    if compare_brief:
        compare_manifest = next(m for m, _, _ in segments if m.pipeline == research_emit.REPO_COMPARE_PIPELINE)
        close_params["require_outputs"] = [
            f"{research_emit.REPO_COMPARE_PIPELINE}/{research_emit.compare_output(compare_manifest)}"
        ]
    scout_targets: list[dict] = []
    if any(m.pipeline == rc.SCOUTS_PIPELINE for m, _, _ in segments):
        slugs = [rc.COMBINED_SCOUT_ITEM] * len(questions) if mode == "combine" else research_emit.scout_slugs(questions)
        scout_targets = [{"slug": s, "targets": q["targets"]} for s, q in zip(slugs, questions)]
    if policy is not None:
        close_params["code_lookup"] = policy.mode
    rerun_emit = _cadence_rerun_emit(root, segments, {
        **params,
        "local_only": bool(params.get("local_only")) or local_root is not None,
        "code_lookup": {"mode": policy.mode, "commit": policy.commit} if policy is not None else None,
    })
    if rerun_emit:
        close_params["rerun_emit"] = rerun_emit
    depth = str(research.get("depth") or "standard")
    if depth != "standard" and any(m.pipeline == rc.SCOUTS_PIPELINE for m, _, _ in segments):
        from coordinator_core.ops.dispatch_emit.pipeline_compose import scouts_at_depth

        segments = scouts_at_depth(segments, depth)
    tshirt = (loaded_sizing.get("estimate") or {}).get("tshirt") if isinstance(loaded_sizing.get("estimate"), dict) else None
    research_ctx = {
        "root": root,
        "run_id": run_id,
        "brief": brief_rel,
        "segments": segments,
        "scouts_per_question": depth != "standard" and any(m.pipeline == rc.SCOUTS_PIPELINE for m, _, _ in segments),
        "shape": {
            "tier": shape["tier"],
            "reason": shape["reason"],
            "pipelines": shape["pipelines"],
            "scout_mode": mode,
            "scout_targets": scout_targets,
            **({"skipped_targets": skipped_targets} if skipped_targets else {}),
            **({"research_ask": {
                "format": ask_format, **({"questions": original_questions} if original_questions else {}),
            }} if from_sizing else {}),
            **({"wording_check": wording_check} if wording_check else {}),
            **({
                "question_diff": question_diff,
                "ask_matches_source": hashlib.sha256((root / scratch_rel / research_emit.ASK_FILE).read_bytes()).hexdigest()
                == question_source["sha256"].lower(),
            } if question_source is not None else {}),
            "segments": [
                {
                    "pipeline": m.pipeline, "segment": segment_name(m, i),
                    "flags": dict(i.flags), "lists": {k: list(v) for k, v in i.lists.items()},
                }
                for m, i, _ in segments
            ],
        },
        "multi_repo": multi_repo,
        "websearch_budget_warning": websearch_warning,
        "next_action": {"op": "research.close", "params": close_params},
        "legs": research_emit.halt_legs([m.pipeline for m, _, _ in segments]),
        "stage_family_binding": stage_family_binding,
        "code_lookup": policy,
        "tshirt": tshirt,
        "belts": _research_belts_for(
            root,
            sizing_rel=sizing_rel or _repo_relative(root, brief_rel),
            tshirt=tshirt,
            ask_text=str(ask or sizing_intent or _repo_relative(root, brief_rel)),
            writes=[*_cited_research_paths(root, research), repo_scratch_rel],
        ),
    }
    pipeline_ctx = {"root": root, "run_id": run_id, "resume_missing": False, "inputs": segments[0][1]}
    return research_ctx, pipeline_ctx, params


def _cited_research_paths(root: Path, research: dict) -> list[str]:
    """Repo-relative paths a research block cites as targets; URLs and non-path refs are left out."""
    out: list[str] = []
    for target in research.get("targets") or ():
        ref = str(target.get("ref") or "").strip() if isinstance(target, dict) else ""
        if not ref or "://" in ref:
            continue
        try:
            ref = Path(ref).resolve().relative_to(Path(root).resolve()).as_posix() if Path(ref).is_absolute() else ref
        except (OSError, ValueError):
            continue
        out.append(ref)
    return out


def _repo_relative(root: Path, value: str) -> str:
    """`value` as a forward-slash path relative to `root` when it sits under it, else as given."""
    try:
        return Path(value).resolve().relative_to(Path(root).resolve()).as_posix() if Path(value).is_absolute() else Path(value).as_posix()
    except (OSError, ValueError):
        return Path(value).as_posix()


def _carry_halted_revisions_once(root: Path, sizing_rel: object, pipeline: str, run_id: str) -> None:
    """Seed the new run's revisions file from the sizing's halted predecessor, once per emitted run.

    Trap: call before the new script is written; once it is, the new run is itself the sizing's newest and nothing carries.
    """
    from coordinator_core.ops.dispatch_emit.pipeline_run import carry_halted_revisions, run_name

    carry_halted_revisions(str(root), str(sizing_rel or ""), run_name(pipeline, run_id))


def _research_belts_for(
    root: Path, *, sizing_rel: str, tshirt: object, ask_text: str, writes: list[str]
) -> object:
    """The research-belt providers of a research or pipeline run (a run with no writes of its own), or None when no installed declaration matches."""
    from coordinator_core.ops.dispatch_emit.pipeline_compose import resolve_research_belts

    return resolve_research_belts(
        Path(root).absolute().as_posix(), sizing_rel=sizing_rel, tshirt=str(tshirt) if tshirt else None,
        ask_text=ask_text, writes=writes, research=True,
    )


def _emit_per_group(
    params: dict, repo_root: Optional[Path], from_sizing: object, emit: Callable,
    policy: Optional[_code_lookup.CodeLookup] = None,
) -> dict:
    """One single-group research emit per notebooklm target of the sizing; the reply is the fan-out plan.

    Every group of the sizing is set up first so each close names all sibling run ids (a ``group_refs``
    subset still closes against the full set, so the research block survives until every group closes),
    then the selected groups are emitted through ``emit`` (the op itself) with their prepared route
    context. Refusals are raised together.
    """
    from coordinator_core.ops import research_shape
    from coordinator_core.ops.dispatch_emit import research_emit
    from coordinator_core.ops.dispatch_emit.ask_gate import no_research_block_message
    from coordinator_core.ops.dispatch_emit.research_groups import (
        GROUP_RUNS_CLOSE_PARAM, GROUPS_PARAM, GROUPS_REPLY_KEY, PER_GROUP_PARAM, groups_for, per_group_refusals,
    )
    from coordinator_core.ops.dispatch_emit.sizing_fire import load_sizing

    if not from_sizing:
        raise ValueError(f"dispatch.emit {PER_GROUP_PARAM} needs from_sizing")
    if aliased_param(params, "output_path", "out_path") or params.get("research"):
        raise ValueError(f"dispatch.emit {PER_GROUP_PARAM} derives each script path and takes no output_path or research")
    given_topic = params.get("topic_slug")
    if given_topic is not None:
        slug_refusal = research_emit.given_slug_refusal(given_topic)
        if slug_refusal:
            raise PipelineEmitRefused([slug_refusal])
    root = _sizing_root(params, repo_root, str(from_sizing))
    sizing_rel = normalize_sizing_rel(root, str(from_sizing))
    research = load_sizing(root, sizing_rel).get("research")
    if not isinstance(research, dict) or not research:
        raise PipelineEmitRefused([no_research_block_message(sizing_rel)])
    selected = tuple(params.get(GROUPS_PARAM) or ())
    reasons = per_group_refusals(_shape_or_refuse(research), research, selected)
    if reasons:
        raise PipelineEmitRefused(reasons)
    specs = groups_for(research, given_topic or research_emit.topic_slug("", sizing_rel))
    base = {k: v for k, v in params.items() if k not in (PER_GROUP_PARAM, GROUPS_PARAM, "topic_slug")}
    manifests: dict = {}
    prepared = [
        _research_route_setup(
            base, repo_root, from_sizing, None,
            group={"ref": s.ref, "topic_slug": s.topic_slug}, manifests=manifests, policy=policy,
        )
        for s in specs
    ]
    run_ids = [ctx["run_id"] for ctx, _, _ in prepared]
    entries = []
    from coordinator_core.ops.dispatch_emit import em_family

    with em_family.family_scope():
        for spec, ready in zip(specs, prepared):
            if selected and spec.ref not in selected:
                continue
            ready[0]["next_action"]["params"][GROUP_RUNS_CLOSE_PARAM] = run_ids
            sub = emit(ready[2], repo_root, _research_ready=ready)
            if "path" not in sub:
                return sub
            entries.append((spec, sub))
    first = entries[0][1]
    return {
        **first,
        PER_GROUP_PARAM: True,
        "ok": all(sub["ok"] for _, sub in entries),
        GROUPS_REPLY_KEY: [
            {
                "group": spec.group, "ref": spec.ref, "priority": spec.priority, "run_id": sub["run_id"],
                "path": sub["path"], "sha256": sub["sha256"], "receipt": sub["receipt"],
                "fanout": sub.get("fanout"), "next_action": sub["next_action"],
            }
            for spec, sub in entries
        ],
    }


def _account_inventory(
    spine_path,
    item_ids: list,
    ledger: dict,
    *,
    landed_rows=None,
    sibling=None,
) -> dict:
    """The `inventory_accounting` reply: every Chunk-table item in exactly one of
    emitted, skipped (mint ledger, landed rows, other sibling) or refused
    (`read_spine` exclusions). Raises `InventoryAccountingError` on a gap, so no
    script ships with an unaccounted row. Rows are read the way `emit_script`
    reads them; trailer-landed rows are not subtracted."""
    from coordinator_core.ops.dispatch_emit.inventory_accounting import IN_ANOTHER_PART, account
    from coordinator_core.ops.dispatch_emit.inventory_mint import _row_item_ids
    from coordinator_core.ops.dispatch_emit.spine_read import read_spine

    exclusions: list = []
    rows = read_spine(spine_path, exclusions=exclusions)
    owner = dict(zip((r.id for r in rows), _row_item_ids([{"id": r.id} for r in rows], item_ids)))
    landed = frozenset(landed_rows or ())
    keep = frozenset(sibling["keep_rows"]) if sibling else None

    emitted: dict = {}
    skipped: dict = dict(ledger)
    spine_items: dict = {}
    for r in rows:
        spine_items.setdefault(owner[r.id], []).append(r.id)
    for item, ids in spine_items.items():
        live = [i for i in ids if i not in landed and (keep is None or i in keep)]
        if live:
            emitted[item] = True
        elif keep is not None and not any(i in landed for i in ids):
            skipped[item] = IN_ANOTHER_PART
        else:
            skipped[item] = "rows already landed (landed_rows)"
    refused: dict = {}
    if exclusions:
        ex_ids = [{"id": str(e["id"])} for e in exclusions]
        for e, item in zip(exclusions, _row_item_ids(ex_ids, item_ids)):
            if item not in emitted and item not in skipped:
                refused.setdefault(item, []).append(f"{e['id']} ({e['reason']}: {e['detail']})")
    return account(item_ids, emitted, skipped, {i: "; ".join(why) for i, why in refused.items()})


def _refuse_inventory_outside_repo(inventory_path: str, repo_root) -> None:
    """A plan row's `spec path` resolves against the inventory's own
    `<repo>/state/mise-inventory/` grandparent; an inventory anywhere else
    expands no plan and emits a script of one-line stubs. A warp run's JSON manifest is not an
    inventory record at all (it has no chunk table), so its refusal names the plan route."""
    inventory = Path(inventory_path).resolve()
    root = Path(repo_root).resolve() if repo_root else _repo_root_for_plan(str(inventory))
    if root is None:
        return
    inventory_home = Path(home_dir(str(root), "mise-inventory"))
    if inventory.name == "manifest.json" and inventory.parent.parent == Path(home_dir(str(root), "warp")):
        raise InventoryOutsideRepoError(
            f"{inventory_path!r} is a warp run manifest, not an inventory record. "
            "Review that run's rows with --plan <plan.md> --review-only --rows <ids> --run-base <sha>."
        )
    record_dir = inventory.parent.parent if is_month_dir(inventory.parent.name) else inventory.parent
    if record_dir != inventory_home:
        raise InventoryOutsideRepoError(
            f"inventory {inventory_path!r} is not under {inventory_home}; "
            "plan specs resolve against that directory's repo, so this emission "
            "would carry no plan chunks. Move the record there, or pass --repo-root."
        )


_RUN_CHECKS_MEMO: dict = {}
_RUN_CHECKS_MEMO_MAX = 8


def _run_checks_memoized(script: str) -> list:
    """``run_checks(script)``, remembered per script text for this process: the contract is a pure
    function of the script, and a refire re-emits the bytes it just checked. Bounded, oldest first out."""
    key = hashlib.sha256(script.encode("utf-8")).hexdigest()
    hit = _RUN_CHECKS_MEMO.get(key)
    if hit is None:
        hit = tuple(run_checks(script))
        while len(_RUN_CHECKS_MEMO) >= _RUN_CHECKS_MEMO_MAX:
            _RUN_CHECKS_MEMO.pop(next(iter(_RUN_CHECKS_MEMO)))
        _RUN_CHECKS_MEMO[key] = hit
    return list(hit)


#: PM 2026-12-01 (via example-retrieval-repo-cd): a fast but busy box misses 150ms; the bar is 250ms.
STAGED_WRITE_DEADLINE_MS = 250.0


class StagedPromptWriteIndeterminate(Exception):
    """A staged-prompt write was refused unstarted (one outstanding for the path, or the in-flight cap); a refire is safe."""

    def __init__(self, path: Path) -> None:
        super().__init__(f"staged-prompt-write-indeterminate: {path}")
        self.reply = {
            "ok": False,
            "error": "staged-prompt-write-indeterminate",
            "path": str(path),
            "retry_safe": True,
            "detail": "dispatch.emit: staged prompt write refused unstarted (a write to this path is outstanding, or the in-flight write cap is reached); refire",
        }


def _write_staged_prompt(path: Path, data: bytes, deadline_ms: float = STAGED_WRITE_DEADLINE_MS) -> None:
    """Write one staged prompt atomically, inline on the calling thread; no timeout bounds a stalled filesystem.

    `deadline_ms` bounds only the wait for an outstanding same-path write: when `bounded_write` refuses unstarted,
    waits for that write to finish, re-checks equal-bytes convergence, writes once more, else raises
    `StagedPromptWriteIndeterminate`. Writes to other paths never refuse it. The file lands with `mkstemp`'s owner-only mode."""
    from coordinator_core.ops.dispatch_emit import halt_resume_record as _hrr

    # invariant: a prompt already on disk with these bytes counts as written, so a refire after a stall converges.
    # trap: a file of another size is rewritten unread; only an equal-size file is read.
    def _already_written() -> bool:
        try:
            if path.stat().st_size != len(data):
                return False
            with path.open("rb") as fh:
                return fh.read(len(data) + 1) == data
        except OSError:
            return False

    if _already_written():
        return
    if _hrr.bounded_write(path, data, deadline_ms, preserve_mode=False, sweep=False, inline=True) is not _hrr.STALLED:
        return
    _hrr.await_inflight_write(path, deadline_ms)
    if _already_written():
        return
    if _hrr.bounded_write(path, data, deadline_ms, preserve_mode=False, sweep=False, inline=True) is _hrr.STALLED:
        raise StagedPromptWriteIndeterminate(path)


def _bind_agent_types(script: str, session_id: str, agent_type_host: Optional[str]) -> tuple:
    """``(script, loaded)`` as written: the one agent-type rewrite both the size measure and the writer apply."""
    return resolve_script_agent_types(
        script,
        session_id=session_id,
        claude_plugin_root=os.environ.get("CLAUDE_PLUGIN_ROOT") or _installed_plugin_root(),
        agent_type_host=agent_type_host,
    )


def _agent_types_bound(session_id: str, agent_type_host: Optional[str]) -> Callable[[str], str]:
    """`_bind_agent_types` as a `measured_as` form; a refused type is left for `_emit_script_file` to raise."""

    def bind(script: str) -> str:
        try:
            return _bind_agent_types(script, session_id, agent_type_host)[0]
        except UnresolvedAgentTypeError:
            return script

    return bind


def _emit_script_file(
    path: Path,
    script: str,
    *,
    receipt_plan_path: Optional[str],
    params: dict,
    receipt_extras: Optional[dict],
    plan_findings: list,
    session_id: str,
    agent_type_host: Optional[str],
    before_write: Callable[[], None],
    ask_run: bool = False,
    run_owned: bool = False,
    tranche_record: Optional[str] = None,
) -> dict:
    """Check, write and receipt one emitted script; returns its path, sha256, receipt and findings.

    `ask_run` names a remedy the engine-ask caller can use (its args carry no `force`); `run_owned`
    marks a path the halted run being refired already owns: its bytes are overwritten whichever
    session emitted them, since a halted run has no live emission to protect. A path no halted
    run owns still refuses a differing emission."""
    script, loaded = _bind_agent_types(script, session_id, agent_type_host)
    check_agent_types_resolve(
        script,
        claude_plugin_root=os.environ.get("CLAUDE_PLUGIN_ROOT"),
        agent_type_host=agent_type_host,
        loaded=loaded,
        session_id=session_id,
    )
    check_runner_agent_definitions(script)
    findings = [*_run_checks_memoized(script), *plan_findings]
    finding_dicts = [
        {
            "severity": f.severity.value,
            "code": f.code,
            "message": f.message,
            **({"line": f.line} if f.line is not None else {}),
        }
        for f in findings
    ]
    script = deliver_script(script)  # the delivered text: composers keep the portable command form
    script_bytes = script.encode("utf-8")
    # Binding can grow the script past the cap `compose_script` measured it under; the cap binds the delivered bytes.
    from coordinator_core.ops.dispatch_emit import emit as _emit_mod

    cap = _emit_mod.runner_byte_cap()
    if cap is not None and len(script_bytes) > cap:
        row_count = script.count("] = _runRow(")
        if params.get("plan_path") and not (params.get("inventory_path") or tranche_record):
            remedy = _emit_mod.OVER_CAP_PLAN_REMEDY
        elif row_count or params.get("inventory_path") or tranche_record:
            remedy = _emit_mod.OVER_CAP_INVENTORY_REMEDY
        else:
            remedy = (
                "the composed ask script names no inventory and has no inventory rows to split: "
                "an engine defect in the composition, report it (or submit through the headless executor to run this ask)"
            )
        over = ScriptOverCapError(
            f"bound script is {len(script_bytes)} bytes, over the Workflow runner's "
            f"{cap}-byte cap -- {remedy}",
            script_size=len(script_bytes),
            row_count=row_count,
        )
        if tranche_record:
            over.tranche_inventory = tranche_record
        raise over
    # Script and receipt are one unit: a second emit of this path waits here, so the receipt's
    # digest is always of the bytes the script holds. Both writes are atomic, so a reader never
    # sees a truncated script; the digest is of the bytes written, never a read-back. The bytes
    # are written verbatim (no newline translation): a CRLF-carrying .mjs is rejected by the
    # Workflow surface that fires it.
    with held_lock(
        Path(os.path.abspath(path)),
        timeout=contended_lock_wait_secs(),
        holder_label="dispatch.emit",
    ):
        _refuse_spent_overwrite(path, script_bytes, path, _SPENT_HINT_OUTPUT)
        if not params.get("force"):
            _refuse_foreign_emission(
                path, script, session_id, _repo_root_for_plan(str(path)),
                run_owned=run_owned,
                remedy=_FOREIGN_REMEDY_ASK if ask_run else _FOREIGN_REMEDY_DEFAULT,
            )
        before_write()
        atomic_write_bytes(path, script_bytes)
        script_sha256 = hashlib.sha256(script_bytes).hexdigest()
        receipt = _write_emission_receipt(
            path,
            receipt_plan_path,
            params,
            extras={**(receipt_extras or {}), "findings": finding_dicts},
            sha256=script_sha256,
            script_bytes=script_bytes,
        )
    return {
        "path": path,
        "sha256": script_sha256,
        "receipt": receipt,
        "findings": finding_dicts,
        "error_count": sum(1 for f in findings if f.severity is Severity.ERROR),
        "warn_count": sum(1 for f in findings if f.severity is Severity.WARN),
    }


class _EmitWrites:
    """The files one inventory emit wrote, with what each held before, so a refused emit
    restores the tree: a created file is removed, an overwritten one gets its bytes back."""

    def __init__(self) -> None:
        self._prior: dict = {}
        self._made_dirs: list = []

    def track(self, path: Path) -> None:
        """Ledger a file a callee will write, so a refusal after it restores the tree."""
        if path not in self._prior:
            self._prior[path] = path.read_bytes() if path.is_file() else None
        self._made_dirs.extend(d for d in reversed(path.parents) if not d.exists())

    def write(self, path: Path, text: str) -> None:
        self.track(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")

    def rollback(self) -> None:
        for path, prior in self._prior.items():
            if prior is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(prior)
        for made in reversed(self._made_dirs):
            try:
                made.rmdir()
            except OSError:
                pass


_CALLER_CWD_KEY = "_caller_cwd"
_CALLER_RELATIVE_KEYS = (
    "plan_path", "plan", "inventory_path", "sizing_path", "from_sizing", "profile_dir", "output_path", "out_path",
)


def _caller_root(params: dict, repo_root: Optional[Path]) -> Optional[Path]:
    """The caller's repo: the request root, `repo_root` or `target_root` param, else the `.git` ancestor of the
    caller's stamped cwd. Never the engine process cwd."""
    given = repo_root or params.get("repo_root") or params.get("target_root")
    if given:
        return Path(given)
    cwd = params.get(_CALLER_CWD_KEY)
    if isinstance(cwd, str) and cwd:
        start = Path(cwd)
        for candidate in (start, *start.parents):
            if (candidate / ".git").exists():
                return candidate
    return None


def _anchor_relative_paths(params: dict, repo_root: Optional[Path] = None) -> dict:
    """`params` with each relative path param joined to the request root (`repo_root`, else the `repo_root` or
    `target_root` param), else the caller's stamped cwd, so a warm engine never resolves it against its own.
    Unchanged when none is known."""
    given = repo_root or params.get("repo_root") or params.get("target_root")
    cwd = params.get(_CALLER_CWD_KEY)
    if given and not isinstance(given, (str, Path)):
        return params
    if given:
        base = Path(given)
    elif isinstance(cwd, str) and cwd:
        base = Path(cwd)
    else:
        return params
    return {
        k: (str(base / v) if k in _CALLER_RELATIVE_KEYS and isinstance(v, str) and v and not Path(v).is_absolute() else v)
        for k, v in params.items()
    }


def _chained_child_never_started(root: Path, rdir: Path, run: dict, chained_from: Any) -> bool:
    """A minted-only run `chained_from` names as its parent: the parent's record dir exists and its
    run record binds the child's sizing. `chained_from` is caller-supplied, so it is verified here."""
    from coordinator_core.ops.dispatch_emit import halted_run as _hr
    from coordinator_core.ops.dispatch_emit import requirements_ledger as _rl
    from coordinator_core.ops.dispatch_emit import run_token as _rt

    if not isinstance(chained_from, str) or not chained_from or not rdir.is_dir() or not _hr._is_shell(rdir):
        return False
    try:
        pdir = record_dir(root, chained_from)
    except ValueError:
        return False
    if not pdir.is_dir() or pdir == rdir:
        return False
    child_sizing = run.get("sizing_rel")
    if not isinstance(child_sizing, str) or not child_sizing:
        child_sizing = next(
            (r.get("sizing_rel") for r in _rt.live_records(root) if r.get("run_id") == rdir.name), None
        )
    parent_sizing = (_rl.read_run(pdir) or {}).get("sizing_rel")
    return isinstance(child_sizing, str) and bool(child_sizing) and child_sizing == parent_sizing


def _abandon_run(params: dict, repo_root: Optional[Path]) -> dict:
    """Close a run nothing is driving: a recomposed refire shell (`resumed_from` + minted-only stage),
    a minted-only run `chained_from` names as a parent on the same sizing, or a stalled run whose
    unclaimed run token names the caller's session, or any named run still at `minted` with no live
    token and no halt marker (nothing launched). Closing a run also releases its token. Any other
    run is left untouched (`abandoned: False`)."""
    from coordinator_core.ops.dispatch_emit import halted_run as _hr
    from coordinator_core.ops.dispatch_emit import requirements_ledger as _rl
    from coordinator_core.ops.dispatch_emit import run_token as _rt

    run_id = params["abandon_run"]
    root = _caller_root(params, repo_root)
    if root is None:
        raise ValueError("dispatch.emit abandon_run requires repo_root, target_root or a caller cwd")
    rdir = record_dir(root, run_id)
    run = _rl.read_run(rdir) or {}
    shell = isinstance(run.get(_rl.RESUMED_FROM_FIELD), str) and _hr._is_shell(rdir)
    session = _receipt_session_id(params)
    owned = bool(session) and any(
        r.get("run_id") == run_id and r.get("session_id") == session for r in _rt.live_records(root)
    )
    chained = not shell and _chained_child_never_started(root, rdir, run, params.get("chained_from"))
    minted_only = (
        not shell and not chained and rdir.is_dir() and _hr._is_shell(rdir) and not _rt.is_live(root, run_id)
    )
    from coordinator_core.ops.dispatch_emit import kept_work as _kw

    def _holds_kept_work() -> bool:
        kept = _kw.read(rdir)
        return bool(kept["chunks"] or kept[_kw.POST_CHECKPOINT_KEY])

    from coordinator_core.ops.dispatch_emit import failed_fire_halt as _ffh

    marker = _hr._read(rdir) or {}
    unstaged = (
        not shell and not chained and not minted_only and rdir.is_dir()
        and marker.get("status") == _hr.STATUS_HALTED
        and marker.get("halted") == _ffh.HALT_DRIVER_EXITED_UNSTAGED
        and not _rt.is_live(root, run_id)
    )
    live = shell or chained or minted_only or unstaged or (
        owned
        and rdir.is_dir()
        and (_hr.read_strict_run(rdir) or {}).get("status") != _hr.STATUS_CLOSED
        and not _holds_kept_work()
    )
    if live:
        _hr._write(rdir, {
            "status": _hr.STATUS_CLOSED,
            "closed": {
                "reason": (
                    "refire-start-failed" if shell
                    else "chained-child-never-started" if chained
                    else "minted-only-run-abandoned" if minted_only
                    else "driver-exited-unstaged-run-abandoned" if unstaged
                    else "stalled-run-abandoned"
                ),
                "at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
            },
        })
        _rt.discard(root, run_id)
        from coordinator_core.ops.dispatch_emit import run_close as _rc

        _rc.close_builds_held_after(root, run_id, "research-run-abandoned")
    return {"path": "", "run_id": run_id, "fire_args": {}, "abandoned": live}


# Envelope keys that may sit beside `emits`; each is inherited by every element that lacks it.
_EMITS_ENVELOPE_KEYS = ("_caller_cwd", "repo_root", "session_id")


def _emit_list(params: dict, repo_root: Optional[Path]) -> dict:
    """List form: run each `emits` element through `_dispatch_emit` in order; reply `{"replies": [...]}`.

    A failing element lands as `{"error": ...}` in its own slot and never stops the rest."""
    extra = sorted(k for k in params if k != "emits" and k not in _EMITS_ENVELOPE_KEYS)
    if extra:
        return {"error": f"dispatch.emit params.emits excludes single-form keys; got: {', '.join(extra)}"}
    items = params["emits"]
    if not isinstance(items, list):
        return {"error": "dispatch.emit params.emits must be a list of single-form params objects"}
    envelope = {k: params[k] for k in _EMITS_ENVELOPE_KEYS if k in params}
    from coordinator_core.ops.dispatch_emit.sizing_fire import sizing_memo

    replies: list = []
    with sizing_memo():
        for i, item in enumerate(items):
            if not isinstance(item, dict) or "emits" in item:
                replies.append({"error": f"dispatch.emit params.emits[{i}] must be a single-form params object"})
                continue
            try:
                replies.append(_dispatch_emit({**envelope, **item}, repo_root))
            except Exception as exc:
                replies.append({"error": f"{type(exc).__name__}: {exc}"})
    return {"replies": replies}


#: The ask file is the run's input, not telemetry: its write is retried across fresh bounded workers
#: (a stalled worker keeps its key, so each attempt takes its own) for at most attempts x seconds.
RECORD_INPUT_ATTEMPTS = 3
RECORD_INPUT_ATTEMPT_SECS = 1.0


def _input_stall_text(what: str) -> str:
    total = RECORD_INPUT_ATTEMPTS * RECORD_INPUT_ATTEMPT_SECS
    return (f"dispatch.emit: {what} (filesystem stalled for {total:g}s); nothing was minted and a resubmit is safe")


def _retry_bounded(key: str, fn: Callable[[], bool]) -> bool:
    """True once one of ``RECORD_INPUT_ATTEMPTS`` bounded attempts of ``fn`` completes within ``RECORD_INPUT_ATTEMPT_SECS``."""
    return any(
        run_bounded(f"{key}#{n}", fn, deadline=RECORD_INPUT_ATTEMPT_SECS, default=False)
        for n in range(RECORD_INPUT_ATTEMPTS)
    )


def _ensure_record_dir_bounded(directory: Path) -> None:
    """Create ``directory`` (parents included); raise ``TimeoutError`` once every bounded attempt stalls.

    Residual: a mkdir that itself times out can still land late and leave the dir behind.
    """
    abandoned = threading.Event()

    def _mkdir() -> bool:
        if abandoned.is_set():
            return False
        directory.mkdir(parents=True, exist_ok=True)
        return True

    if not _retry_bounded(f"dispatch-emit-record-dir:{directory}", _mkdir):
        abandoned.set()
        raise TimeoutError(_input_stall_text(f"record dir create degraded: {directory}"))


def _write_record_file_bounded(path: Path, text: str) -> None:
    """Write ``text`` into ``path``'s existing parent; raise ``TimeoutError`` once every bounded attempt stalls.

    invariant: the bytes land by temp + replace, so a stalled attempt finishing late never truncates a landed file.
    The parent must already exist (``_ensure_record_dir_bounded``): the worker calls no mkdir, so a
    write landing after the caller's rollback removed the record dir fails with
    ``FileNotFoundError`` instead of recreating it as an orphan.
    """
    abandoned = threading.Event()

    def _write() -> bool:
        if abandoned.is_set():
            return False
        tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            tmp.write_text(text, encoding="utf-8", newline="\n")
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
        return True

    if not _retry_bounded(f"dispatch-emit-record:{path}", _write):
        abandoned.set()
        raise TimeoutError(_input_stall_text(f"record file write degraded: {path}"))


_CHAIN_CARRY_ID = re.compile(r"defer-[0-9a-f]{12}")


def _chain_record_dir(root: Path, run_id: str) -> Path:
    rdir = record_dir(root, run_id)
    # record_dir resolves symlinks, so compare against the named run in each record home.
    if rdir not in ((root / RECORD_DIR_ROOT).resolve() / run_id, (root / RUN_DIR_ROOT).resolve() / run_id):
        raise ValueError("carry is not bound to the owning run")
    return rdir


def _chain_carry_path(root: Path, owner: str, carry_id: str) -> Path:
    """Resolve the fixed carry artifact for a deferred emit's owning run."""
    if not isinstance(carry_id, str) or not _CHAIN_CARRY_ID.fullmatch(carry_id):
        raise ValueError("invalid deferred emit id")
    rdir = _chain_record_dir(root, owner)
    path = rdir / f"{carry_id}.carry.json"
    if not rdir.is_dir() or path.is_symlink():
        raise ValueError("carry is not bound to the owning run")
    return path


def _prepare_chain_carry(params: dict, ref: object) -> dict:
    """Merge a deferred run's carry over the hand-off before ordinary emit validation."""
    from coordinator_core.ops.dispatch_emit.deferred_emit_script import _brief_carry

    if (
        not isinstance(ref, dict)
        or not {"id", "owner"} <= ref.keys()
        or ref.keys() - {"id", "owner", "run_json_parent"}
        or not isinstance(params.get("target_root"), str)
        or not Path(params["target_root"]).is_absolute()
    ):
        raise ValueError("expected a deferred emit id, owning run and absolute target_root")
    root = Path(params["target_root"])
    path = _chain_carry_path(root, ref["owner"], ref["id"])
    if not path.is_file():
        raise ValueError("carry is not bound to the owning run")
    carry = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(carry, dict) or carry.get("launcher_child") is not True:
        raise ValueError("invalid deferred emit carry artifact")
    saved_headless_runner = carry.get("headless_runner") is True
    # Carry owns only the brief and launcher context written by _bind_chain_carry.
    carry = {
        **_brief_carry(carry),
        **{key: carry[key] for key in ("target_root", "session_id") if key in carry},
        "launcher_child": True,
    }
    if saved_headless_runner:
        carry["headless_runner"] = True
    if "run_json_parent" in ref:
        parent = ref["run_json_parent"]
        run_file = _chain_record_dir(root, parent) / "run.json"
        if run_file.is_symlink() or not run_file.is_file():
            raise ValueError("run.json must belong to the parent run")
        run = json.loads(run_file.read_text(encoding="utf-8"))
        if not isinstance(run, dict):
            raise ValueError("invalid parent run.json")
        if parent != ref["owner"] and run.get("chain_parent") != ref["owner"]:
            raise ValueError("parent run is outside the carry's chain")
        sizing = run.get("sizing_rel")
        if not isinstance(sizing, str) or not sizing:
            raise ValueError("parent run.json has no sizing_rel")
        params = {**params, "ask": True, "sizing_path": sizing, "chain_parent": parent}
    # The inline and spilled forms are mutually exclusive in the emit validator.
    if "ask_brief" in carry or "ask_brief_file" in carry:
        params = {key: value for key, value in params.items() if key not in ("ask_brief", "ask_brief_file")}
    return {**params, **carry}


def _bind_chain_carry(params: dict, reply: dict, carry_id: str) -> None:
    """Bind the staged emit's brief and launcher context to the run it emitted."""
    from coordinator_core.ops.dispatch_emit.deferred_emit_script import _brief_carry

    target = params["target_root"]
    root = (reply.get("fire_args") or {}).get("repoRoot") or target
    path = _chain_carry_path(Path(root), reply.get("run_id"), carry_id)
    carry = {**_brief_carry(params), "target_root": target, "launcher_child": True}
    if params.get("headless_runner") is True:
        carry["headless_runner"] = True
    if isinstance(params.get("session_id"), str) and params["session_id"]:
        carry["session_id"] = params["session_id"]
    atomic_write_bytes(path, json.dumps(carry, ensure_ascii=True).encode("utf-8"))


_EXACT_PINS_MADE: "contextvars.ContextVar[Optional[list]]" = contextvars.ContextVar("dispatch_emit_exact_pins", default=None)
_EXACT_CREATED_EXTRA: "contextvars.ContextVar[tuple]" = contextvars.ContextVar("dispatch_emit_exact_created", default=())
_EXACT_OFF_ROUTE_KEYS = ("queue", "profile", "pipeline", "from_sizing", "cloud_spawn")


def _exact_tests_root(params: dict, repo_root: Optional[Path]) -> Optional[Path]:
    """The repo the exact list is validated and pinned in; None when no root resolves."""
    sizing = params.get("sizing_path")
    try:
        if sizing:
            return _sizing_root(params, repo_root, str(sizing))
    except (ValueError, OSError):
        return None
    if params.get("ask"):
        given = repo_root or params.get("target_root")
        return Path(given) if given else None
    if repo_root:
        return Path(repo_root)
    for value in (aliased_param(params, "plan_path", "plan"), params.get("inventory_path")):
        if isinstance(value, str) and value.strip():
            found = _repo_root_for_plan(value)
            if found is not None:
                return found
    given = params.get("target_root") or params.get("repo_root")
    return Path(given) if given else _caller_root(params, repo_root)


def _declared_test_writes(params: dict, root: Path) -> tuple[str, ...]:
    """Test files the rows of `plan_path`, or of every plan `inventory_path` lists, declare in `writes`; an
    unreadable plan adds none (the emit refuses it itself). An ask route adds the test files of its `writes`."""
    from pathlib import PurePosixPath

    from coordinator_core.ops.dispatch_emit.pathspec import _is_test_file
    from coordinator_core.ops.dispatch_emit.spine_read import load_rows_memo

    declared: list[str] = [w for w in (params.get("writes") or ()) if isinstance(w, str)]
    texts: list[str] = []
    plan, inventory = aliased_param(params, "plan_path", "plan"), params.get("inventory_path")
    try:
        if inventory:
            inv = Path(inventory)
            inv_root = _inventory_repo_root(inv)
            specs = {_strip_backtick(r.get("spec path", "")) for r in parse_chunk_table(read_input_text(inv))}
            texts = [read_input_text(inv_root / s) for s in sorted(specs) if s.endswith(".md")]
        elif plan:
            texts = [read_input_text(Path(plan))]
    except (OSError, ValueError):
        texts = []
    for text in texts:
        for row in load_rows_memo(text).rows:
            declared.extend(w for w in (row.get("writes") or ()) if isinstance(w, str))
    return tuple(dict.fromkeys(
        w.replace("\\", "/") for w in declared if _is_test_file(PurePosixPath(w.replace("\\", "/")))
    ))


def _named_prior_runs(params: dict) -> tuple[str, ...]:
    return tuple(v for v in (params.get("resume_run_id"), params.get("reserved_run_id")) if isinstance(v, str) and v)


def _exact_tests_door(params: dict, repo_root: Optional[Path]) -> tuple[Optional[tuple], Optional[dict]]:
    """`(validated list, None)`, `(None, None)` when the call carries no list, or `(None, refusal reply)`.
    Runs before a run id is reserved or anything is written. A prior run the call names, whose pin holds a
    different list, is refused: a changed list is a new run."""
    raw = params.get("exact_tests")
    if raw is None:
        return None, None
    from coordinator_core.ops.dispatch_emit import exact_tests as _exact

    def refuse(why: str, problems=()) -> tuple[None, dict]:
        reply = {"ok": False, "refused": "exact_tests", "error": f"dispatch.emit exact_tests refused: {why}"}
        if problems:
            reply["problems"] = list(problems)
        return None, reply

    off = [k for k in _EXACT_OFF_ROUTE_KEYS if params.get(k)] + (["research"] if params.get("research") is True else [])
    if off:
        return refuse(f"the {', '.join(off)} route takes no exact test list; the ask, plan and inventory routes do")
    root = _exact_tests_root(params, repo_root)
    if root is None:
        return refuse("no repo root resolves for the list; pass target_root")
    created = (*_declared_test_writes(params, root), *_EXACT_CREATED_EXTRA.get())
    try:
        tests = _exact.validate(root, raw, created=created)
    except _exact.ExactTestsRefused as exc:
        return refuse("; ".join(exc.problems), exc.problems)
    try:
        for prior_id in _named_prior_runs(params):
            prior = _exact.read_pin(root, prior_id)
            if prior is not None and prior != tests:
                return refuse(f"run {prior_id} pins a different list; a changed list is a new run, so submit it fresh")
    except ValueError as exc:
        return refuse(str(exc))
    return tests, None


def _pin_exact_tests(root: Path, run_id: str, tests: Sequence[str]) -> None:
    """Pin `tests` under `run_id`'s record before anything composes; a pin this call creates is ledgered so a
    refused emit removes it."""
    from coordinator_core.ops.dispatch_emit import exact_tests as _exact

    path = record_dir(root, run_id) / _exact.PIN_NAME
    existed, dir_absent = path.exists(), not path.parent.exists()
    try:
        _exact.write_pin(root, run_id, tests)
    except _exact.ExactTestsPinError as exc:
        raise ValueError(f"{exc}; a changed list is a new run, so emit it to a new output path") from exc
    if not existed:
        ledger = _EXACT_PINS_MADE.get()
        if ledger is not None:
            ledger.append((path, dir_absent))


def _drop_exact_pins(ledger: list) -> None:
    for path, dir_absent in reversed(ledger):
        path.unlink(missing_ok=True)
        if dir_absent:
            try:
                path.parent.rmdir()
            except OSError:
                pass
    ledger.clear()


def _ask_exact_pin_list(params: dict, root: Path, run_id: str) -> Optional[tuple]:
    """The list an ask run pins: the call's own, else the pin of a prior run the call names (a refire)."""
    if params.get("exact_tests"):
        return tuple(params["exact_tests"])
    from coordinator_core.ops.dispatch_emit import exact_tests as _exact

    for prior_id in _named_prior_runs(params):
        if prior_id != run_id:
            prior = _exact.read_pin(root, prior_id)
            if prior is not None:
                return prior
    return None


@register_op("dispatch.emit")
def _dispatch_emit(
    params: dict,
    repo_root: Optional[Path] = None,
    *,
    only_review_plans: Optional[frozenset] = None,
    _research_ready: Optional[tuple] = None,
    _tagged_row_ids: Optional[frozenset[str]] = None,
    _own_run_chain_verified: bool = False,
    _mint_only: bool = False,
) -> dict:
    """JSON-RPC "dispatch.emit". `_own_run_chain_verified` is an in-process flag only `ask_gate`'s chain_emit sets after verifying
    the caller's own assigned fire; it is never read from `params`.

    `_mint_only` (ask, sizing and research routes; in-process callers only) mints the run and its records, composes no
    script and replies `{ok, run_id}`; a later emit with `preminted_run_id` writes the script onto that record."""
    from coordinator_core.session.caller_env import effective_caller_env
    from coordinator_core.session.engine_fire_caller import (
        engine_fire_refusal, engine_fire_refused_message, workflow_agent_emit_exempt)

    caller_env = effective_caller_env()
    if not _own_run_chain_verified:
        if refusal := engine_fire_refusal("dispatch.emit", caller_env, params):
            return {"error": refusal}
        if workflow_agent_emit_exempt("dispatch.emit", caller_env, params):
            from coordinator_core.ops.workflow_fire.authority import resolve_own_run_chain_emit

            chain_parent = params.get("chain_parent") if isinstance(params, dict) else None
            proof_root = _caller_root(params, repo_root) if isinstance(params, dict) else repo_root
            own_run, own_run_reason, derived_run, _derived_root = resolve_own_run_chain_emit(
                chain_parent, proof_root, caller_env)
            launcher_child_own = False
            if not own_run and isinstance(params, dict) and not chain_parent and params.get("launcher_child") is True:
                from coordinator_core.ops.workflow_fire.authority import resolve_own_launcher_child_emit

                launcher_child_own, launcher_reason = resolve_own_launcher_child_emit(
                    params.get("reserved_run_id") or params.get("resume_run_id"), proof_root, caller_env)
                own_run_reason = f"{own_run_reason}; {launcher_reason}"
            if not own_run and not launcher_child_own:
                marker = "workflow-agent emit outside its own run"
                return {"error": f"{engine_fire_refused_message('dispatch.emit', marker)} [own-run delegation: {own_run_reason}]"}
            if isinstance(params, dict) and not params.get("chain_parent") and derived_run and not launcher_child_own:
                params = {**params, "chain_parent": derived_run}
            if isinstance(params, dict) and not params.get("session_id"):
                params = {**params, "session_id": caller_env["COORDINATOR_PARENT_SESSION_ID"]}
    carry_id = None
    if isinstance(params, dict) and ("_bind_chain_carry" in params or "_chain_carry" in params):
        params = dict(params)
        has_ref = "_chain_carry" in params
        has_bind = "_bind_chain_carry" in params
        carry_id = params.pop("_bind_chain_carry", None)
        ref = params.pop("_chain_carry", None)
        if (has_ref and has_bind) or "emits" in params or "abandon_run" in params:
            return {"error": "dispatch.emit chain carry requires a single emit"}
        if has_bind and (
            not isinstance(carry_id, str)
            or not _CHAIN_CARRY_ID.fullmatch(carry_id)
            or params.get("launcher_child") is not True
            or not isinstance(params.get("target_root"), str)
            or not Path(params["target_root"]).is_absolute()
        ):
            return {"error": "dispatch.emit chain carry requires a deferred emit id, launcher_child and absolute target_root"}
        if has_ref:
            unknown = _unknown_param_refusal(params)
            if unknown is not None:
                return unknown
            try:
                params = _prepare_chain_carry(params, ref)
            except (OSError, ValueError) as exc:
                return {"error": f"dispatch.emit chain carry: {exc}"}
    unknown = _unknown_param_refusal(params)
    if unknown is not None:
        return unknown
    if not isinstance(params, dict):
        return validate_params("dispatch.emit", params, _PARAM_FIELDS)
    if "emits" in params:
        return _emit_list(params, repo_root)
    if params.get("abandon_run"):
        return _abandon_run(params, repo_root)
    params = _anchor_relative_paths(params, repo_root)
    exact_list, exact_refusal = _exact_tests_door(params, repo_root)
    if exact_refusal is not None:
        return exact_refusal
    if exact_list is not None:
        params = {**params, "exact_tests": list(exact_list)}
    pins_made: list = []
    resume_hint = params.get("resume_run_id")
    resume_hint = resume_hint if isinstance(resume_hint, str) and resume_hint else None
    if resume_hint and params.get("sizing_path") and params.get("reserved_run_id") is None:
        params = {**params, "reserved_run_id": resume_hint}
    writes = _EmitWrites()
    import contextlib

    from coordinator_core.ops.dispatch_emit import minted_run

    liveness_root = _emit_liveness_root(params, repo_root)
    premint = params.get("preminted_run_id")
    premint = premint if isinstance(premint, str) and premint else None
    if premint and liveness_root and minted_run.emit_held_by_other(liveness_root, premint):
        return {"run_id": premint, "path": "", "status": minted_run.STATUS_EMIT_PENDING,
                "retry_after": minted_run.EMIT_RETRY_AFTER_SECS}
    named_run = premint or _announced_param_id(params)
    resuming = minted_run.live_resume_holder(liveness_root, named_run) if named_run and liveness_root else None
    if resuming is not None:
        return minted_run.resume_live_reply(named_run, resuming)
    with contextlib.ExitStack() as liveness:
        if premint and liveness_root:
            liveness.enter_context(minted_run.emit_scope(liveness_root, premint))
        from coordinator_core.ops.dispatch_emit import plan_currency as _plan_currency

        liveness.enter_context(_plan_currency.currency_memo())  # one currency verdict per stage tier of this emit
        stack_token = _EMIT_LIVENESS.set(liveness)
        from coordinator_core.ops.dispatch_emit import emit as _runner_emit

        runner_token = _runner_emit._HEADLESS_RUNNER.set(params.get("headless_runner") is True)
        FRESH_RUN_ID.set(None)
        PRE_GATE_ASK_RUN_ID.set(None)
        from coordinator_core.ops.dispatch_emit import sizing_fire as _sizing_fire

        pin_token = _sizing_fire.RESUME_PIN_RUN_ID.set(
            (resume_hint or _announced_param_id(params)) if params.get("sizing_path") else None
        )
        announced_before = _announced_failure_read(liveness_root, premint or _announced_param_id(params))
        from coordinator_core.ops.dispatch_emit.requirements_ledger import RoutingUnresolved

        pins_token = _EXACT_PINS_MADE.set(pins_made)
        from coordinator_core.ops.dispatch_emit.em_family import family_scope

        try:
            with family_scope():
                reply = _dispatch_emit_body(
                    params,
                    repo_root,
                    only_review_plans=only_review_plans,
                    _research_ready=_research_ready,
                    _tagged_row_ids=_tagged_row_ids,
                    _writes=writes,
                    _mint_only=_mint_only,
                )
            if isinstance(reply, dict) and reply.get("error") and not reply.get("path"):
                _drop_exact_pins(pins_made)
            unapplied = getattr(writes, "code_lookup_unapplied", None)
            if unapplied and isinstance(reply, dict) and not reply.get("error"):
                reply = {**reply, "code_lookup": unapplied}
            if (
                carry_id is not None
                and (params.get("ask") or params.get("sizing_path"))
                and reply.get("path")
                and not reply.get("error")
                and not reply.get("retry_safe")
            ):
                try:
                    _bind_chain_carry(params, reply, carry_id)
                except (OSError, ValueError) as exc:
                    return {"error": f"dispatch.emit chain carry: {exc}", "run_id": reply.get("run_id")}
            _record_failed_reply(params, liveness_root, premint, reply, announced_before)
            return reply
        except ScriptOverCapError:
            # The over-cap re-entry cuts parts from the tranche record this emit minted.
            _drop_exact_pins(pins_made)
            raise
        except RoutingUnresolved as exc:
            writes.rollback()
            _drop_exact_pins(pins_made)
            return {"ok": False, "refused": exc.code, "error": f"{exc.code}: {exc}"}
        except BaseException as exc:
            writes.rollback()
            _drop_exact_pins(pins_made)
            if isinstance(exc, Exception):
                _record_failed_emit(
                    params, liveness_root, premint, f"{type(exc).__name__}: {exc}", announced_before,
                    locations=getattr(exc, "locations", None),
                )
            raise
        finally:
            _EXACT_PINS_MADE.reset(pins_token)
            _sizing_fire.RESUME_PIN_RUN_ID.reset(pin_token)
            _runner_emit._HEADLESS_RUNNER.reset(runner_token)
            _EMIT_LIVENESS.reset(stack_token)


def _announced_param_id(params: dict) -> Optional[str]:
    """The run id the caller named in `reserved_run_id`; None when absent or not a string."""
    value = params.get("reserved_run_id")
    return value if isinstance(value, str) and value else None


def _announced_failure_read(root: Optional[Path], run_id: Optional[str]) -> Optional[str]:
    """The failure already recorded for `run_id` before this emit ran; None when none or the id is unknown."""
    if root is None or not run_id:
        return None
    try:
        return _emit_failure.read(root, run_id)
    except OSError:
        return None


def _record_failed_emit(
    params: dict, root: Optional[Path], premint: Optional[str], refusal: str, before: Optional[str],
    locations: Optional[list] = None,
) -> None:
    """Record `refusal` for the run this emit announced (premint or reserved id, the id a sizing emit minted, or the id of a raw ask whose text the pre-gate persist kept);
    a no-op for an emit that names no run, or whose ask branch already recorded a refusal this call.
    A recorded ask run keeps its ask file, with the composed EM brief appended, so the halt never stands without its text.
    `locations` (a rulings-gate refusal's hits) land in the halt marker as `ruling_locations`."""
    if root is None or not (params.get("ask") or params.get("sizing_path")):
        return
    run_id = premint or _announced_param_id(params) or (FRESH_RUN_ID.get() if params.get("sizing_path") else None)
    if not run_id:
        persisted = PRE_GATE_ASK_RUN_ID.get()
        if persisted and persisted == FRESH_RUN_ID.get() and _persisted_ask_file(root, persisted) is not None:
            run_id = persisted
    if not run_id:
        return
    try:
        from coordinator_core.ops.dispatch_emit import minted_run as _minted_run

        if _minted_run.live_resume_holder(root, run_id):
            return
        now = _emit_failure.read(root, run_id)
        if now is not None and now != before:
            return
        from coordinator_core.ops.dispatch_emit import halted_run as _halted_run

        if now is None and _halted_run._read(record_dir(root, run_id)):
            return
        sizing_path = params.get("sizing_path")
        sizing_rel = None
        if isinstance(sizing_path, str) and sizing_path:
            try:
                sizing_rel = Path(sizing_path).relative_to(root).as_posix() if Path(sizing_path).is_absolute() else sizing_path
            except ValueError:
                sizing_rel = None
        try:
            _keep_refused_ask(params, root, run_id)
        except (OSError, ValueError):
            pass
        _emit_failure.record(
            root, run_id, sizing_rel=sizing_rel, refusal=refusal, session_id=_receipt_session_id(params) or None,
            locations=locations,
        )
    except (OSError, ValueError):
        pass


_COMPOSED_BRIEF_HEADING = "## Composed EM brief"


def _ask_record_name(ask_source: Optional[str]) -> str:
    """The record-dir file an ask of `ask_source` is kept in: relayed-ask.md for a relayed ask, ask.md for a PM ask."""
    return RELAYED_ASK_FILE if ask_source == ASK_SOURCE_RELAYED else ASK_TEXT_FILE


def _write_ask_record(root: Path, run_id: str, ask_source: Optional[str], body: Optional[str]) -> Optional[Path]:
    """Write `body` verbatim as the run's ask file (`_ask_record_name`), creating the record dir; None when `body` is empty.

    The one writer of the ask file for the pre-gate persist and the success path, so their bytes cannot differ."""
    if not body:
        return None
    ask_file = record_dir(root, run_id) / _ask_record_name(ask_source)
    _ensure_record_dir_bounded(ask_file.parent)
    _write_record_file_bounded(ask_file, body)
    return ask_file


def _persisted_ask_file(root: Path, run_id: str) -> Optional[Path]:
    """The ask file the run's record dir holds (relayed-ask.md first, then ask.md); None when it holds neither."""
    rec = record_dir(root, run_id)
    for name in (RELAYED_ASK_FILE, ASK_TEXT_FILE):
        if (rec / name).is_file():
            return rec / name
    return None


def _refused_brief_text(params: dict, root: Path) -> Optional[str]:
    """The EM brief text the refused emit was given (`ask_brief`, else the text of `ask_brief_file`); None when it named none."""
    inline = params.get("ask_brief")
    if isinstance(inline, str) and inline.strip():
        return inline
    named = params.get("ask_brief_file")
    if isinstance(named, str) and named:
        try:
            path = Path(named) if Path(named).is_absolute() else Path(root) / named
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError, ValueError):
            return None
        return text if text.strip() else None
    return None


def _keep_refused_ask(params: dict, root: Path, run_id: str) -> None:
    """Leave the refused run's ask file in its record dir holding the submitted ask text plus a `## Composed EM brief` section.

    Rewrites the ask body from `params["ask"]` when the file is gone; a no-op when the emit holds no ask text."""
    existing = _persisted_ask_file(root, run_id)
    original = None
    if existing is not None:
        original = body = existing.read_text(encoding="utf-8")
        target = existing
    else:
        ask = params.get("ask")
        if not (isinstance(ask, str) and ask):
            return
        source = params.get("ask_source") or (ASK_SOURCE_PM if params.get("sizing_path") else ASK_SOURCE_RELAYED)
        body, target = ask, record_dir(root, run_id) / _ask_record_name(source)
    brief = _refused_brief_text(params, root)
    if brief and _COMPOSED_BRIEF_HEADING not in body:
        body = f"{body}\n\n{_COMPOSED_BRIEF_HEADING}\n\n{brief}\n"
    if body == original:
        return
    _ensure_record_dir_bounded(target.parent)
    _write_record_file_bounded(target, body)


def _record_failed_reply(
    params: dict, root: Optional[Path], premint: Optional[str], reply: Any, before: Optional[str]
) -> None:
    """Record an `error` reply (not `retry_safe`) of an announced run, and an ok reply naming a run whose script file is absent.

    A parked `not-started` reply minted nothing, so it is recorded only for a run id a caller already holds."""
    if not isinstance(reply, dict) or reply.get("retry_safe") or root is None:
        return
    if reply.get("parked") is True and reply.get("status") == "not-started" and not (premint or _announced_param_id(params)):
        return
    if reply.get("error"):
        _record_failed_emit(params, root, premint, str(reply["error"]), before)
        return
    run_id = reply.get("run_id")
    if not (isinstance(run_id, str) and run_id and reply.get("path") and not reply.get("status")):
        return
    if run_id not in (premint, _announced_param_id(params), FRESH_RUN_ID.get() if params.get("sizing_path") else None):
        return
    if (root / RUN_DIR_ROOT / f"{run_id}.workflow.mjs").is_file():
        return
    _record_failed_emit(params, root, premint, f"emit returned no script for {run_id}", before)


_EMIT_LIVENESS: "contextvars.ContextVar[Optional[Any]]" = contextvars.ContextVar("dispatch_emit_liveness", default=None)


def _emit_liveness_root(params: dict, repo_root: Optional[Path]) -> Optional[Path]:
    """The root the emit liveness record resolves against; None when no root names one."""
    try:
        sizing_path = params.get("sizing_path")
        root = _sizing_root(params, repo_root, str(sizing_path)) if sizing_path else (repo_root or params.get("target_root"))
    except (ValueError, OSError):
        return None
    return Path(root) if root and isinstance(root, (str, Path)) else None


def _native_xs_preassembly(ask_ctx: dict, params: dict) -> Optional[Any]:
    """The `NativeXsPreassembly` of a native raw or intake-sizing XS ask, or None when nothing is settled here.

    Only a non-headless ask that no EM steer, resume, plan-only stop or chain hop moved off the XS lane is settled
    here, a launcher child included; any other ask (a headless fire keeps its engineOp legs) returns None.
    """
    if (
        (ask_ctx["sizing_rel"] is None and not ask_ctx["prompt"]) or params.get("headless_runner") is True
        or params.get("review_only") is True or params.get("objective")
        or ask_ctx.get("stop_after") or ask_ctx.get("chain_parent") or ask_ctx.get("reserved_parent")
        or ask_ctx.get("rebound") or ask_ctx.get("resumes_ask") or ask_ctx.get("resumed_from")
        or ask_ctx["route_preference"].route_preference is not None
        or (ask_ctx.get("em_size") is not None and str(ask_ctx["em_size"]).strip().upper() not in ("", "XS"))
    ):
        return None
    from coordinator_core.ops.dispatch_emit.ask_compose import preassemble_native_xs

    baton = ask_ctx.get("baton")
    root = Path(ask_ctx["root"])
    relayed_file = (
        (record_dir(root, ask_ctx["run_id"]) / RELAYED_ASK_FILE).as_posix()
        if ask_ctx["ask_source"] == ASK_SOURCE_RELAYED and ask_ctx["sizing_rel"] is None else None
    )
    return preassemble_native_xs(
        root.as_posix(), ask_ctx["prompt"], ask_ctx["run_id"], relayed_ask_file=relayed_file,
        deliverable_id=str(baton["deliverable_id"]) if baton and baton.get("deliverable_id") else "",
        em_size=ask_ctx.get("em_size"), family=ask_ctx.get("family"), intake_rel=ask_ctx["sizing_rel"],
    )


def _hold_emit_liveness(root: Path, run_id: str) -> None:
    """Hold the emit liveness record of a run this emit minted until `_dispatch_emit` exits (a deferred start waits on it)."""
    from coordinator_core.ops.dispatch_emit import minted_run

    stack = _EMIT_LIVENESS.get()
    if stack is not None:
        stack.enter_context(minted_run.emit_scope(root, run_id))


def _ask_run_base(ask_ctx: dict) -> Optional[str]:
    """The run's base sha: the one already recorded, else the inherited or halted one, else HEAD."""
    from coordinator_core.git.git_state import head_sha
    from coordinator_core.ops.dispatch_emit.halted_run import halted_run_base

    root, run_id = Path(ask_ctx["root"]), ask_ctx["run_id"]
    return (
        _recorded_run_base(root, run_id)
        or ask_ctx.get("inherited_base")
        or halted_run_base(record_dir(root, run_id))
        or head_sha(root.as_posix())
    )


def _mint_research_run(params: dict, research_ctx: dict, sizing_rel: Optional[str]) -> dict:
    """Mint a research run's token and `minted` stage, composing nothing; the reply names the run."""
    from coordinator_core.ops.dispatch_emit import resume_gate, run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import stamp_run_stage
    from coordinator_core.ops.dispatch_emit.requirements_ledger import HandoverPending
    from coordinator_core.ops.dispatch_emit.run_token_retire import mint_retiring_terminal_holder
    from coordinator_core.warm import breadcrumb

    held_secs = breadcrumb.handover_pending_remaining_secs()
    if held_secs > 0.0:
        return HandoverPending(held_secs).reply
    root, run_id = Path(research_ctx["root"]), research_ctx["run_id"]
    session = _receipt_session_id(params)
    _hold_emit_liveness(root, run_id)
    script_path = _script_path_under(Path(aliased_param(params, "output_path", "out_path")), root.as_posix())
    try:
        mint_retiring_terminal_holder(
            root, run_id, script_path or "", caller_session=session or None, params=params,
            session_id=session, sizing_rel=sizing_rel, carry_prior=True,
        )
    except run_token.RunInFlight as exc:
        raise resume_gate.run_in_flight_refusal(exc) from exc
    except run_token.TokenUnreadable as exc:
        raise resume_gate.token_unreadable_refusal(exc) from exc
    except (OSError, ValueError):
        pass
    stamp_run_stage(root, run_id, "minted", session_id=session)
    return {"ok": True, "run_id": run_id}


def _dispatch_emit_body(
    params: dict,
    repo_root: Optional[Path] = None,
    *,
    only_review_plans: Optional[frozenset] = None,
    _research_ready: Optional[tuple] = None,
    _writes: _EmitWrites,
    _tagged_row_ids: Optional[frozenset[str]] = None,
    _mint_only: bool = False,
) -> dict:
    """JSON-RPC "dispatch.emit" handler.

    ``_writes`` ledgers every file the inventory route writes before the script emit; the
    caller rolls it back when the emit refuses.

    ``_research_ready`` is the per-group seam's own (never a request param): a research route
    context already set up by ``_emit_per_group``.

    ``per_group`` (bool, with ``from_sizing``; optional ``group_refs`` subset): one independent
    single-notebook research emit per notebooklm target in sizing order, replied as
    ``research_groups`` plus ``per_group: true``.

    ``only_review_plans`` is the lanes flow's own seam (never a request
    param): when not ``None``, an ``--inventory`` emission reviews only those
    plans' falsifiers, the rest being reviewed by the part that owns them.

    Args (via params):
        plan_path (str): plan file to read the task spine from. Mutually
            exclusive with ``inventory_path`` (see
            ``InventoryPathConflictError``) and with ``queue``/``profile``
            (see ``QueuePlanConflictError``).
        inventory_path (str, optional): a mise-inventory record to mint a
            spine FROM first (``inventory_mint.mint_spine``), written to
            ``<run-id>.spine.md`` beside the record, then emitted exactly
            as a hand-authored ``plan_path`` would be. Mutually exclusive
            with ``plan_path``.
        queue (list[str], optional): one or more queue directories -- the
            QUEUE route. Present together with ``profile`` instead of
            ``plan_path``/``inventory_path``; mutually exclusive with them
            (``QueuePlanConflictError``). Forwarded to
            ``queue_emit.emit_queue_script``.
        profile (str, optional): the queue-grind profile name -- required
            alongside ``queue`` for the queue route.
        profile_dir (str, optional): directory ``<profile>.yaml`` lives
            under -- required alongside ``queue``/``profile``.
        appetite (str, optional, default "standard"): forwarded to
            ``queue_emit.emit_queue_script``.
        overrides (dict, optional): knob overrides, keys ⊆ {"where", "limit",
            "budget_tokens"}, forwarded verbatim.
        output_path (str): path to write the emitted ``.mjs`` script to.
        target_root (str, optional): explicit containment root; defaults to
            ``repo_root`` when the request carries one, else to
            ``output_path``'s parent directory (see module docstring).
        name (str, optional): forwarded to ``emit.emit_script`` (plan route).
        description (str, optional): forwarded to ``emit.emit_script`` (plan
            route).
        cloud_spawn (dict, optional): the cloud-spawn route -- see module
            docstring. Replies ``{"ok": True, "create_session": {...}}``.
        chatty (bool, optional, default False): plan route; compose an opt-in
            chatty workflow (``emit.compose_script``'s ``chatty``). Ask route: the
            planBlitz call carries the chatty review wave and the reply carries the
            run's EM mailbox (``em_mailbox``, ``em_watch``, ``em_rewatch``).
        force (bool, optional, default False): overwrite an ``output_path``
            that already holds a different session's emission. Off by
            default -- see ``ForeignEmissionError``.
        session_id (str, optional): emitter identity recorded in the
            provenance receipt; falls back to the fleet-canonical
            ``session.core.resolve_session_id`` ladder, then to "". Never
            minted -- see ``_receipt_session_id``.
        preamble (str, optional): a run-wide posture block rendered
            once (a ``_shared``/``PREAMBLE`` const, route-dependent) into
            every EXECUTOR-tier prompt this emission composes -- never the
            commit/preflight/verify-op/test phases. Forwarded verbatim to
            ``emit.emit_script`` (plan route) or ``queue_emit.
            emit_queue_script`` (queue route); this op never opens or reads
            a preamble FILE itself.
        preamble_path (str, optional): the ``--preamble FILE`` path the
            caller read ``preamble`` from -- recorded in the receipt
            alongside ``preamble_sha256``, never resolved or re-read here.
        preamble_sha256 (str, optional): the caller-computed digest of the
            preamble file's bytes -- recorded verbatim, never recomputed.
        box_terms (list[str], optional), box_terms_path (str, optional): the
            driver's binding box constraints (``--box-terms FILE``, one term per
            line). The caller splices them into ``preamble``; this op records them
            in the emission receipt and, on the plan route, the script's
            ``meta.boxTerms``.
        lanes (bool, optional): with ``inventory_path`` -- partition the
            inventory into write-disjoint lanes and byte-bounded sequential
            parts, pin ``<run-id>.lanes.json``, and emit one script per ready
            part holding a live row (``_emit_lanes``). Exclusive of
            ``output_path``.
        part (str, optional): with ``lanes`` -- emit only this part; refuses
            when it is not ready.
        lane_count (int, optional, default 3), hot_files (int, optional,
            default 40): partition parameters, honoured only when the lane
            map is first written.

    Returns:
        {"path": str, "ok": bool, "findings": [<finding dict>, ...],
         "error_count": int, "warn_count": int,
         "receipt": str | None,
         "fire_args": {"repoRoot": str} | absent}
        ``receipt`` is the provenance sidecar's path, or ``None`` when it could
        not be written -- that failure never changes the verdict. ``fire_args``
        is present (plan route only) when a repo root resolves -- see module
        docstring § Reply fields.

    Raises:
        ValueError — if ``plan_path``/``output_path`` (plan route) or
        ``queue``/``profile``/``profile_dir``/``output_path`` (queue route)
        is missing (descriptive message naming the required param), matching
        the cartography.symbols/tree and ``workflow.validate`` error
        contract. Also raised (as ``emit.NoWavesError`` / ``pathspec.
        NoWritesDeclaredError``, propagated uncaught) if the spine
        under-declares — see ``emit.py`` module docstring.
        ``pathspec.NoTestTargetError`` does NOT reach here: ``emit_script``
        -> ``compose_script`` catches it and degrades the terminal phase
        instead (see ``emit.py`` module docstring § The terminal phase
        degrades, it never vetoes).
        QueuePlanConflictError — if ``queue``/``profile`` is passed together
        with ``plan_path``/``inventory_path``.
        PathEscapeError — if ``output_path`` resolves outside
        ``target_root``.
        QueuePathEscapeError (queue route) — if ``run_dir`` (the guarded
        ``output_path``'s parent) or a ``queue`` directory resolves outside
        ``repo_root``.
        ForeignEmissionError — if ``output_path`` already holds a different
        emission and ``force`` is not set.
    """
    refusal = validate_params("dispatch.emit", params, _PARAM_FIELDS)
    if refusal is not None:
        return refusal
    blocked = _ue_run_block_refusal(params, repo_root)
    if blocked is not None:
        waived, lookup_refusal = _run_block_waiver(params, repo_root, _research_ready)
        if lookup_refusal is not None:
            return lookup_refusal
        if not waived:
            return {"error": blocked}
    from coordinator_core.ops.dispatch_emit.fanout_cost import FANOUT_GROUP_MODES, read_fanout

    fanout_group = params.get("fanout_group")
    if fanout_group is None:
        fanout_group = "auto"
    if fanout_group not in FANOUT_GROUP_MODES:
        return {"error": f"dispatch.emit params.fanout_group must be one of {list(FANOUT_GROUP_MODES)}, got {fanout_group!r}"}
    # Passed only when it departs from the default: "auto" is each composer's own default.
    fanout_kwargs = {"fanout_group": fanout_group} if fanout_group != "auto" else {}
    pins = params.get("blob_pins")
    if pins:
        from coordinator_core.ops.dispatch_emit.blob_pins import (
            BlobPinMismatchError,
            bind_blob_reads,
            check_blob_pins,
            parse_blob_pins,
        )

        explicit_root = repo_root or params.get("repo_root") or params.get("target_root")
        pin_plan = aliased_param(params, "plan_path", "plan")
        pin_root = (
            Path(explicit_root)
            if explicit_root
            else (_repo_root_for_plan(pin_plan) if pin_plan else None) or _caller_root(params, repo_root)
        )
        if pin_root is None:
            return {"error": "BlobPinMismatchError: params.blob_pins needs a repo root and none resolved"}
        try:
            captured = check_blob_pins(pin_root, parse_blob_pins(pins))
        except BlobPinMismatchError as exc:
            return {"error": f"BlobPinMismatchError: {exc}"}
        _EMIT_LIVENESS.get().enter_context(bind_blob_reads(captured))
    plan_path = aliased_param(params, "plan_path", "plan")
    inventory_path = params.get("inventory_path")
    queue = params.get("queue")
    profile_name = params.get("profile")
    sizing_path = params.get("sizing_path")
    ask = params.get("ask")
    ask_ctx: Optional[dict] = None
    receipt_extras: Optional[dict] = None
    pipeline_name = params.get("pipeline")
    pipeline_ctx: Optional[dict] = None
    lanes_requested = bool(params.get("lanes"))
    lane_flags = [
        name
        for name in ("lanes", "part", "lane_count", "hot_files")
        if params.get(name) is not None and params.get(name) is not False
    ]
    if lane_flags and not inventory_path:
        raise ValueError(
            f"dispatch.emit {', '.join(lane_flags)} requires inventory_path"
        )
    if params.get("part") and not lanes_requested:
        raise ValueError("dispatch.emit part requires lanes")
    if lanes_requested and aliased_param(params, "output_path", "out_path"):
        raise ValueError(
            "dispatch.emit lanes derives each part's script path; output_path is not accepted"
        )

    if params.get("resume_missing") and not pipeline_name:
        raise ValueError("dispatch.emit resume_missing is a pipeline-route option and needs pipeline")
    rerun_labels = None
    if params.get("labels") is not None:
        raw_labels = params["labels"]
        if not (pipeline_name or params.get("from_sizing") or params.get("research") is True):
            raise ValueError("dispatch.emit labels is a pipeline-route option and needs pipeline (or the research route)")
        if (
            not isinstance(raw_labels, (list, tuple)) or not raw_labels
            or not all(isinstance(x, str) and x for x in raw_labels)
        ):
            raise ValueError("dispatch.emit labels must be a non-empty list of non-empty strings")
        rerun_labels = tuple(dict.fromkeys(raw_labels))

    from_sizing = params.get("from_sizing")
    research_flag = params.get("research", False)
    if not isinstance(research_flag, bool):
        raise ValueError("dispatch.emit research must be a boolean")
    research_route = bool(from_sizing) or research_flag
    lookup = None
    if _research_ready is None:
        routed = research_route or bool(pipeline_name)
        lookup, lookup_refusal = _resolve_code_lookup(params, repo_root, from_sizing, routed=routed)
        if lookup_refusal is not None:
            return lookup_refusal
        if lookup is not None and not routed and _writes is not None:
            _writes.code_lookup_unapplied = {
                "mode": lookup.mode, "applied": False,
                "reason": "code_lookup applies to the research and pipeline routes only; this emit is unchanged",
            }
    if _research_ready is None and (params.get("per_group") or params.get("group_refs")):
        if params.get("per_group") is False:
            raise ValueError("dispatch.emit group_refs needs per_group")
        return _emit_per_group(params, repo_root, from_sizing, _dispatch_emit, policy=lookup)
    if fanout_group == "split" and not (research_route or pipeline_name or plan_path or inventory_path):
        return {
            "error": "dispatch.emit params.fanout_group 'split' is honoured by the plan, pipeline and "
            "research routes only; the queue and ask composers take no override"
        }
    research_ctx: Optional[dict] = None
    if research_route:
        if research_flag and not (isinstance(ask, str) and ask):
            raise ValueError("dispatch.emit research needs an ask prompt string")
        if (
            plan_path or inventory_path or queue or profile_name or pipeline_name or sizing_path
            or params.get("cloud_spawn") is not None or (from_sizing and ask)
        ):
            raise PipelineParamConflictError(
                "dispatch.emit research route accepts from_sizing, or research with an ask, "
                "alone -- not with plan_path/inventory_path/queue/profile/pipeline/sizing_path/cloud_spawn"
            )
        research_ctx, pipeline_ctx, params = _research_ready or _research_route_setup(
            params, repo_root, from_sizing, ask, policy=lookup
        )
        lookup = research_ctx.get("code_lookup")
        repo_root = repo_root or research_ctx["root"]
        if _mint_only:
            return _mint_research_run(
                params, research_ctx,
                normalize_sizing_rel(Path(research_ctx["root"]), str(from_sizing)) if from_sizing else None,
            )
    elif _mint_only and not (ask or sizing_path):
        raise ValueError("dispatch.emit mint-only is an ask, sizing or research route mode")

    if pipeline_name:
        if plan_path or inventory_path or queue or profile_name or ask or sizing_path or params.get("cloud_spawn") is not None:
            raise PipelineParamConflictError(
                "dispatch.emit accepts pipeline alone, not with plan_path/inventory_path/"
                f"queue/profile/ask/sizing_path/cloud_spawn (got pipeline={pipeline_name!r})"
            )
        brief = params.get("brief")
        if not (isinstance(brief, str) and brief.strip()):
            raise ValueError("dispatch.emit pipeline route requires a brief path")
        given_root = repo_root or params.get("target_root")
        if not given_root:
            raise ValueError("dispatch.emit pipeline route requires repo_root or target_root")
        pipeline_root = Path(given_root)
        brief_path = Path(brief)
        try:
            os.stat(brief_path if brief_path.is_absolute() else pipeline_root / brief_path)
        except OSError:
            raise ValueError(f"dispatch.emit pipeline brief path does not exist: {brief}") from None
        run_root = pipeline_root.absolute()
        brief = (run_root / brief_path).as_posix()
        run_id = (
            f"{RUN_ID_PREFIX}{pipeline_name}-{datetime.now().strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:6]}"
        )
        resume_missing = params.get("resume_missing", False)
        if not isinstance(resume_missing, bool):
            raise ValueError("dispatch.emit resume_missing must be a boolean")
        if resume_missing and not params.get("scratch_dir"):
            raise ValueError(
                "dispatch.emit resume_missing needs the interrupted run's scratch_dir; "
                "the per-run default is fresh and holds no outputs"
            )
        raw_subjects = params.get("subjects")
        subjects = () if raw_subjects is None else tuple(subjects_from_value(raw_subjects, base=pipeline_root))
        pipeline_ctx = {
            "root": pipeline_root,
            "run_id": run_id,
            "resume_missing": resume_missing,
            "inputs": PipelineInputs(
                brief=brief,
                subjects=subjects,
                scratch_dir=(run_root / _pipeline_scratch_rel(pipeline_root, params.get("scratch_dir"), run_id)).as_posix(),
                flags=dict(params.get("flags") or {}),
                lists=dict(params.get("lists") or {}),
                validator=params.get("validator"),
                run_root=run_root.as_posix(),
            ),
        }
        if not aliased_param(params, "output_path", "out_path"):
            params = {**params, "output_path": str(pipeline_root / RUN_DIR_ROOT / f"{run_id}.workflow.mjs")}
        repo_root = repo_root or pipeline_root

    if not ((ask or sizing_path) and research_ctx is None) and params.get("chain_parent") is not None:
        _refuse_non_ask_chain_parent(params)

    if (ask or sizing_path) and research_ctx is None:
        if plan_path or inventory_path or queue or profile_name:
            raise SizingPathConflictError(
                "dispatch.emit accepts ask/sizing_path alone, not with plan_path/"
                f"inventory_path/queue/profile (got ask={ask!r}, sizing_path={sizing_path!r})"
            )
        if not sizing_path and not (isinstance(ask, str) and ask):
            raise ValueError("dispatch.emit ask requires a prompt string or sizing_path")
        chosen_source = params.get("ask_source")
        ask_source = chosen_source if chosen_source else (ASK_SOURCE_PM if sizing_path else ASK_SOURCE_RELAYED)
        pm_verdict: Optional[str] = None
        pm_advisory: Optional[str] = None
        pm_turn_recorded: Optional[int] = None
        if ask_source not in ASK_SOURCES:
            raise ValueError(f"dispatch.emit ask_source takes one of {ASK_SOURCES}, got {ask_source!r}")
        if ask_source == ASK_SOURCE_RELAYED and sizing_path:
            raise ValueError("dispatch.emit ask_source 'relayed' marks a raw ask's text; sizing_path carries none")
        route_pref = _route_pref.RoutePreference(None, None)
        if params.get("route_preference") is not None or params.get("em_rationale") is not None:
            if sizing_path:
                raise ValueError(
                    "dispatch.emit route_preference/em_rationale mark a raw ask; sizing_path carries its own"
                )
            bad = _route_pref.refusal(
                "dispatch.emit", params.get("route_preference"), params.get("em_rationale")
            )
            if bad:
                raise ValueError(bad)
            route_pref = _route_pref.parse(params.get("route_preference"), params.get("em_rationale"))
        em_size: Optional[str] = None
        if params.get("em_size") is not None:
            from coordinator_core.ops.dispatch_emit.ask_contract import VALID_SIZES

            em_size = str(params["em_size"]).strip().upper()
            if em_size not in VALID_SIZES:
                raise ValueError(f"dispatch.emit em_size takes one of {VALID_SIZES}, got {params['em_size']!r}")
        family: Optional[str] = None
        if params.get("family") is not None:
            from coordinator_core.ops.dispatch_emit import stage_family as _stage_family_arg

            family = _stage_family_arg.resolve(str(params["family"]).strip())
        sizing_rel: Optional[str] = None
        relayed_slice_text: Optional[str] = None
        if sizing_path:
            ask_root = _sizing_root(params, repo_root, str(sizing_path))
            sizing_rel = normalize_sizing_rel(ask_root, str(sizing_path))
            ask_baton = _read_baton_ids(
                ask_root, params.get("baton"), params.get("deliverable_id")
            )
            from coordinator_core.ops.dispatch_emit.sizing_fire import load_sizing as _load_ask_sizing
            from coordinator_core.ops.sizing_intake_contract import (
                needs_size_stage, read_em_brief, read_em_context_paths,
            )

            intake_doc = _load_ask_sizing(ask_root, sizing_rel)
            sizing_doc = intake_doc
            if needs_size_stage(intake_doc):
                # Sized in-run: the gate and plan-blitz args are the run's, as for a raw ask.
                ask_sizing = {"writes": list(params.get("writes") or []), "batons": []}
                if ask_sizing["writes"]:
                    ask_sizing["writes"] = _merge_scoped_writes(ask_root, ask_sizing["writes"])
                route_pref = _route_pref.from_em_analysis(intake_doc)
                if slice_ask_source(intake_doc) == ASK_SOURCE_RELAYED:
                    ask_source = ASK_SOURCE_RELAYED
                    relayed_slice_text = str(intake_doc.get("intent") or "") or None
            else:
                intake_doc = None
                ask_sizing = _gate_sizing_at_emit(
                    ask_root, sizing_rel, list(params.get("writes") or []), baton=ask_baton,
                    cross_repo_approved=bool(params.get("cross_repo_approved")),
                )
            resent = _resent_live_emit(
                params, ask_root, sizing_rel, None, ask_sizing if intake_doc is None else None
            )
            if resent is not None:
                return resent
        else:
            intake_doc = sizing_doc = None
            given_root = repo_root or params.get("target_root")
            if not given_root:
                raise ValueError("dispatch.emit ask requires repo_root or target_root")
            ask_root = Path(given_root)
            resent = _resent_live_emit(params, ask_root, None, ask)
            if resent is not None:
                return resent
            ask_baton = _read_baton_ids(
                ask_root, params.get("baton"), params.get("deliverable_id")
            )
            if ask_source == ASK_SOURCE_PM:
                from coordinator_core.ops import baton_pm_turns as _pm_turns

                pm_check = _pm_turns.verify_pm_ask(
                    ask, session_id=_receipt_session_id(params) or None,
                    cwd=params.get("session_root") or str(ask_root),
                )
                pm_verdict = pm_check["verdict"]
                if pm_verdict == "unmatched":
                    pm_verdict = "unmatched-admitted"
                    pm_advisory = (
                        "ask_source 'pm': the ask quotes no recorded PM turn yet (a mid-turn message "
                        "is recorded at turn end); admitted and recorded, unreconciled."
                    )
                    nearest = pm_check.get("nearest")
                    if nearest:
                        pm_advisory += f" Nearest recorded turn {nearest['turn']}: {nearest['text'][:400]!r}."
                        if pm_check.get("diff"):
                            pm_advisory += f" Diff: {pm_check['diff']}."
                    recorded = _pm_turns.append_turn(
                        ask, session_id=_receipt_session_id(params) or None,
                        cwd=params.get("session_root") or str(ask_root),
                    )
                    pm_turn_recorded = recorded.get("turn") if recorded.get("ok") else None
        # A chain hop (`chain_parent` names the ask run) always mints its own run: it takes no premint or
        # reservation, and never rebinds to an `ask-` run, whose script the hop's caller refuses to start.
        chain_hop = params.get("chain_parent") is not None
        reserved_param = None if chain_hop else params.get("reserved_run_id")
        run_stamp = fresh_run_stamp()
        run_id = f"warp-{_unstamped_stem(sizing_rel)}-{run_stamp}" if sizing_rel else f"ask-{run_stamp}"
        premint = params.get("preminted_run_id")
        # trap: a fan-out child's premint is its `ask-` reservation, which is not the sizing's warp shape.
        if not chain_hop and premint is not None and (premint != reserved_param or str(premint).startswith("warp-")):
            run_id = _preminted_run_id(premint, sizing_rel)
        FRESH_RUN_ID.set(None if chain_hop else run_id)
        from coordinator_core.ops.dispatch_emit import minted_run as _own

        _OWN_MINT.set(
            premint if isinstance(premint, str) and premint == reserved_param
            and _own.is_minted_only(record_dir(ask_root, premint)) else None
        )
        reserved_parent = None
        rebound = False
        output_redirect = None
        inherited_base = None
        resumes_ask = None
        resumed_from = None
        resumed_real = None  # the `resumed_from` ids this fire truly resumes; notes and superseded lookups resume nothing
        settled_unmarked = None  # a spent unmarked run this fire closed; stamped with the final `run_id`
        from coordinator_core.ops.dispatch_emit.ask_gate import token_spent as _token_spent

        chain_parent = _chain_parent_param(ask_root, params)
        fresh_mint = bool(sizing_rel) and params.get("fresh") is True
        retired_reserved = (
            reserved_param
            if reserved_param is not None and isinstance(reserved_param, str)
            and sizing_rel and (
                _token_spent(ask_root, reserved_param)
                or _reserved_run_landed(ask_root, reserved_param)
            )
            else None
        )
        hinted = retired_reserved is None and reserved_param is not None and _is_halt_resume_hint(
            ask_root, reserved_param, sizing_doc, sizing_rel, _receipt_session_id(params) or None
        )
        if retired_reserved is None and reserved_param is not None and not hinted:
            run_id, reserved_parent = _reserved_run(ask_root, reserved_param, sizing_doc, sizing_rel)
            from coordinator_core.ops.dispatch_emit.halted_run import halted_run_to_resume, notes_predecessor

            predecessor = None if fresh_mint else halted_run_to_resume(
                ask_root, sizing_rel, caller_session=_receipt_session_id(params) or None
            )
            closed_predecessor = None
            if predecessor != run_id and _closed_for_fresh_refire(ask_root, predecessor, run_id):
                closed_predecessor, predecessor = predecessor, None
            resumed_from = predecessor if predecessor != run_id else None
            resumed_real = resumed_from
            if resumed_from is None and not fresh_mint:
                resumed_from = (
                    None if closed_predecessor == chain_parent else closed_predecessor
                ) or notes_predecessor(ask_root, sizing_rel, exclude=run_id)
        elif sizing_rel and fresh_mint:
            pass  # `fresh` on a sizing submit mints past every halted run: no pick, no lineage, record untouched
        elif sizing_rel:
            from coordinator_core.ops.dispatch_emit.halted_run import (
                halted_ask_run_for, halted_run_base, halted_run_for, notes_predecessor, preferred_halted_run,
            )

            preferred_ask = None
            hook_found_none = params.get("halted_resolved") == "none" and not hinted and reserved_param is None
            if not hinted and not hook_found_none and reserved_param is None:
                from coordinator_core.ops.dispatch_emit.unmarked_run import ACTION_SETTLED, settle_unmarked

                try:
                    unmarked_action, unmarked_id = settle_unmarked(ask_root, sizing_rel, _receipt_session_id(params) or None)
                except (OSError, ValueError):
                    unmarked_action, unmarked_id = None, None
                if unmarked_action == ACTION_SETTLED and unmarked_id:
                    settled_unmarked = unmarked_id
            if hinted:
                preferred = reserved_param
            elif hook_found_none:
                preferred = None
            else:
                preferred = preferred_halted_run(ask_root, sizing_rel, caller_session=_receipt_session_id(params) or None)
            if preferred is None:
                halted_id = None if hook_found_none else halted_run_for(ask_root, sizing_rel)
            else:
                halted_id, preferred_ask = (preferred, None) if preferred.startswith("warp-") else (None, preferred)
            if chain_parent is not None and halted_id == chain_parent:
                halted_id = None  # a successor never rebinds onto the run it chains from
            closed_halt = None  # the halt this refire closed as superseded-by-refire: still its predecessor
            swap_closes = params.get("resume_in_place") is not True
            if halted_id and (
                (swap_closes and _closed_for_fresh_refire(ask_root, halted_id, run_id))
                or _terminal_under_fresh(ask_root, halted_id, params)
            ):
                closed_halt, halted_id = halted_id, None
            if preferred_ask and (
                _closed_for_fresh_refire(ask_root, preferred_ask, run_id)
                or _terminal_under_fresh(ask_root, preferred_ask, params)
            ):
                closed_halt, preferred_ask = preferred_ask, None
            if closed_halt:
                run_id = _refire_target_run_id(closed_halt, run_id)
            if halted_id:
                inherited_base = _recorded_run_base(ask_root, halted_id) or halted_run_base(
                    record_dir(ask_root, halted_id)
                )
            else:
                resumes_ask = preferred_ask or (None if hook_found_none else halted_ask_run_for(ask_root, sizing_rel))
                if chain_parent is not None and resumes_ask == chain_parent:
                    resumes_ask = None
                if resumes_ask and (
                    _closed_for_fresh_refire(ask_root, resumes_ask, run_id)
                    or _terminal_under_fresh(ask_root, resumes_ask, params)
                ):
                    closed_halt, resumes_ask = closed_halt or resumes_ask, None
                if resumes_ask:
                    _gate_resume(ask_root, resumes_ask, params, sizing_rel)
                    inherited_base = _recorded_run_base(ask_root, resumes_ask) or halted_run_base(
                        record_dir(ask_root, resumes_ask)
                    )
                else:
                    resumed_from = (
                        closed_halt
                        or halted_ask_run_for(ask_root, sizing_rel, ignore_superseded=True)
                        or notes_predecessor(ask_root, sizing_rel, exclude=run_id)
                    )
                    if chain_parent is not None and resumed_from == chain_parent:
                        resumed_from = None
            if retired_reserved is not None and resumed_from is None and not halted_id:
                resumed_from = retired_reserved
            if halted_id:
                from coordinator_core.ops.dispatch_emit.halted_run import rebind_blocker, recorded_emitter

                blocker = None
                if not aliased_param(params, "output_path", "out_path"):
                    blocker = rebind_blocker(ask_root, halted_id, _receipt_session_id(params))
                    if blocker is None:
                        spent = spent_run_reason(ask_root / RUN_DIR_ROOT / f"{halted_id}.workflow.mjs")
                        blocker = "run-spent" if spent else None
                if blocker is None:
                    _gate_resume(ask_root, halted_id, params, sizing_rel)
                    run_id, rebound = _refire_target_run_id(halted_id), True
                else:
                    resumed_from = resumed_real = halted_id
                    output_redirect = {
                        "from": f"{RUN_DIR_ROOT}/{halted_id}.workflow.mjs",
                        "to": f"{RUN_DIR_ROOT}/{run_id}.workflow.mjs",
                        "halted_run": halted_id,
                        "prior_session": recorded_emitter(ask_root, halted_id),
                        "reason": blocker,
                    }
        if chain_parent is not None and run_id == chain_parent:
            # Trap: a chained script under its parent's id collides on state/warp and the hop refuses it.
            run_id = f"warp-{_unstamped_stem(sizing_rel)}-{run_stamp}" if sizing_rel else f"ask-{run_stamp}"
            reserved_parent, rebound, output_redirect = None, False, None
        if settled_unmarked:
            from coordinator_core.ops.dispatch_emit import halted_run as _halted_run

            try:
                _halted_run.stamp_refire_successor(record_dir(ask_root, settled_unmarked), run_id)
            except (OSError, ValueError):
                pass
        from coordinator_core.ops.dispatch_emit import requirements_ledger as route_ledger

        if params.get("preminted_run_id") == run_id and not (resumes_ask or resumed_from):
            # trap: the mint already flipped the predecessor's halt, so the lookups above no longer find it.
            recorded = route_ledger.read_run(route_ledger.run_dir(ask_root, run_id)) or {}
            resumed_from = recorded.get(route_ledger.RESUMED_FROM_FIELD)
            from coordinator_core.ops.dispatch_emit.halted_run import HALTED_FILE

            # invariant: a run minted over its own halt composes the resume's full script, wherever it is composed.
            rebound = rebound or (record_dir(ask_root, run_id) / HALTED_FILE).is_file()

        verified = route_ledger.route_from_lineage(
            ask_root, run_id, chain_parent, resumes_ask, resumed_real, reserved_parent,
        )
        submitted = SUBMITTED_EM_ROUTE.get()
        if submitted is not None and verified is not None and submitted != verified:
            raise route_ledger.RoutingUnresolved("Submission and continuation disagree on the authenticated EM route.")
        verified = verified or submitted
        if verified is not None:
            if route_ledger.route_backend(verified) != "claude":
                from coordinator_core.ops.dispatch_emit import emit as runner_emit

                runner_emit._HEADLESS_RUNNER.set(True)
        recorded_family = _recorded_em_family(ask_root, chain_parent, run_id, verified_route=verified)
        prompt = ask if isinstance(ask, str) and ask else None
        sizing_stop = (
            intake_doc["em_analysis"].get(STOP_AFTER_KEY)
            if intake_doc is not None and isinstance(intake_doc.get("em_analysis"), dict)
            else None
        )
        param_stop = params.get(STOP_AFTER_KEY)
        stop_clear = param_stop == STOP_AFTER_CLEAR
        if (
            param_stop == STOP_AFTER_PLAN and sizing_doc is not None
            and not chain_parent and params.get("launcher_child") is not True
        ):
            from coordinator_core.ops.dispatch_emit.sizing_fire import xs_stop_after_refusal

            xs_refusal = xs_stop_after_refusal(sizing_doc, param_stop)
            if xs_refusal:
                raise ValueError(f"dispatch.emit {xs_refusal}")
        if stop_clear:
            effective_stop = None
        elif param_stop:
            effective_stop = param_stop
        elif stop_after_cleared(ask_root, run_id):
            # A cleared run keeps only a marker written on it since the clear (a later revise re-arms it).
            effective_stop = STOP_AFTER_PLAN if stop_after_plan_live(record_dir(ask_root, run_id)) else None
        else:
            effective_stop = (
                sizing_stop
                or _inherited_stop_after(ask_root, run_id, chain_parent, resumes_ask, resumed_real, reserved_parent)
            )
        if effective_stop not in (None, STOP_AFTER_PLAN):
            raise ValueError(
                f"dispatch.emit {STOP_AFTER_KEY} takes only {STOP_AFTER_PLAN!r}, got {effective_stop!r}"
            )
        if effective_stop and (record_dir(ask_root, run_id) / "manifest.json").is_file():
            raise ValueError(
                f"dispatch.emit {STOP_AFTER_KEY}={effective_stop} cannot be honoured: run {run_id} is already "
                "staged (manifest.json); it never composes an execute leg"
            )
        ask_ctx = {
            "stop_after": effective_stop,
            "stop_after_clear": stop_clear,
            "chain_parent": chain_parent,
            "predecessor_run": params.get("predecessor_run"),
            "root": ask_root, "prompt": prompt, "sizing_rel": sizing_rel, "run_id": run_id,
            "reserved_parent": reserved_parent, "rebound": rebound, "output_redirect": output_redirect,
            "launcher_child": params.get("launcher_child") is True,
            "inherited_base": inherited_base, "resumes_ask": resumes_ask,
            "resumed_from": resumed_from,
            "ask_source": ask_source, "pm_verification": pm_verdict,
            "pm_advisory": pm_advisory, "pm_turn_recorded": pm_turn_recorded,
            "relayed_slice_text": relayed_slice_text,
            "route_preference": route_pref,
            "em_size": em_size,
            "family": family,
            "em_family": recorded_family,
            "required_reviewers": list(params.get("required_reviewers") or ()),
            "chatty": bool(params.get("chatty")),
        }
        if ask_baton is not None:
            ask_ctx["baton"] = ask_baton
        ask_ctx["dir_absent_at_entry"] = not record_dir(Path(ask_ctx["root"]), run_id).is_dir()
        if verified is not None:
            route_ledger.bind_verified_route(ask_root, run_id, verified)
        persisted_key = (str(ask_ctx["root"]), run_id, ask_source, ask_ctx["prompt"] or ask_ctx["relayed_slice_text"])
        try:
            persisted_ask = _write_ask_record(Path(persisted_key[0]), run_id, ask_source, persisted_key[3])
        except TimeoutError:
            if ask_ctx["dir_absent_at_entry"]:
                import shutil

                shutil.rmtree(record_dir(Path(ask_ctx["root"]), run_id), ignore_errors=True)
            raise
        if persisted_ask is not None:
            PRE_GATE_ASK_RUN_ID.set(run_id)
        from dataclasses import replace as _dc_replace

        from coordinator_core.ops.dispatch_emit import ask_brief as _ask_brief

        brief_file = params.get("ask_brief_file")
        try:
            if (params.get("em_context_digest") and not params.get("ask_brief")
                    and _ask_brief.brief_file_missing(ask_root, brief_file)):
                brief_file = None
            em_brief = _ask_brief.load_em_brief(
                ask_root,
                brief=params.get("ask_brief"),
                brief_file=brief_file,
                context=params.get("ask_context")
                or (read_em_context_paths(intake_doc) if intake_doc is not None else ()),
                session_id=_receipt_session_id(params),
                session_explicit=bool(params.get("session_id")),
            )
        except _ask_brief.EmBriefRefused as exc:
            from coordinator_core.ops.dispatch_emit.sizing_fire import SizingFireRefused

            raise SizingFireRefused([str(exc)], locations=getattr(exc, "locations", [])) from exc
        if intake_doc is not None and not (params.get("ask_brief") or params.get("ask_brief_file")):
            sizing_brief = read_em_brief(intake_doc)
            if sizing_brief:
                em_brief = (
                    _dc_replace(em_brief, text=sizing_brief, source=sizing_rel)
                    if em_brief is not None
                    else _ask_brief.EmBrief(
                        text=sizing_brief, source=sizing_rel, context=(),
                        session_id=_receipt_session_id(params),
                        session_provenance=_ask_brief.session_provenance(
                            _receipt_session_id(params), explicit=bool(params.get("session_id")),
                        ),
                    )
                )
        em_brief = _require_em_context_arrival(params, em_brief, ask_root)
        if em_brief is not None:
            ask_ctx["em_brief"] = em_brief
            brief_fields = _ask_brief.receipt_fields(em_brief)
            if params.get("ask_context_precheck"):
                brief_fields["precheck_context_checks"] = _ask_brief.recompute_precheck(
                    ask_root, params["ask_context_precheck"],
                    params.get("ask_context")
                    or (read_em_context_paths(intake_doc) if intake_doc is not None else ()),
                    em_brief.session_id,
                )
            receipt_extras = {"em_brief": brief_fields}
        if sizing_path and intake_doc is None:
            ask_ctx.update(ask_sizing)
            receipt_extras = {
                **(receipt_extras or {}),
                "batons": ask_sizing["batons"],
                "uncommitted": ask_sizing["uncommitted"],
            }
            if ask_ctx["chatty"]:
                # The gate resolved its args before the run id existed; the wave template names the run.
                ask_ctx["plan_blitz_args"] = _resolve_plan_blitz_args(
                    (Path(ask_root) / sizing_rel).as_posix(), chatty_run_id=run_id
                )
        else:
            # A raw ask's arm is unknown until the in-run size phase, so its script always
            # carries the planBlitz branch and needs the launch args the sizing route resolves.
            ask_ctx["plan_blitz_args"] = _resolve_plan_blitz_args(
                None, chatty_run_id=run_id if ask_ctx["chatty"] else None
            )
            if intake_doc is not None:
                ask_ctx["writes"] = ask_sizing["writes"]
        receipt_extras = {
            **(receipt_extras or {}),
            **_served_ask_receipt_extras(
                sizing_path, sizing_doc if sizing_path else None, pm_turn_recorded
            ),
            **_emit_engine_extras(),
        }
        if not aliased_param(params, "output_path", "out_path"):
            default_out = ask_root / RUN_DIR_ROOT / f"{run_id}.workflow.mjs"
            default_out.parent.mkdir(parents=True, exist_ok=True)
            params = {**params, "output_path": str(default_out)}
        repo_root = repo_root or ask_root
        if sizing_path:
            if ask_baton is not None:
                from coordinator_core.ops.dispatch_emit.ask_contract import write_run_baton

                write_run_baton(ask_root, run_id, ask_baton["path"])
            _repoint_fire_holds(ask_root, ask_sizing["batons"], Path(params["output_path"]))

    cloud_spawn = params.get("cloud_spawn")
    if cloud_spawn is not None:
        if not isinstance(cloud_spawn, dict):
            raise ValueError("dispatch.emit cloud_spawn must be an object")
        if plan_path or inventory_path or queue or profile_name or params.get("output_path"):
            raise ValueError(
                "dispatch.emit accepts cloud_spawn alone, not with plan_path/"
                "inventory_path/queue/profile/output_path"
            )
        return {
            "ok": True,
            "create_session": build_cloud_spawn(
                cloud_spawn.get("kind"),
                cloud_spawn.get("source_repo"),
                cloud_spawn.get("parent_session_id"),
                cloud_spawn.get("channel_pr"),
                cloud_spawn.get("question"),
            ),
        }
    is_queue_route = bool(queue) or bool(profile_name)

    if is_queue_route and (plan_path or inventory_path):
        raise QueuePlanConflictError(
            "dispatch.emit accepts either queue/profile or plan_path/"
            f"inventory_path, not both (got queue={queue!r}, "
            f"profile={profile_name!r}, plan_path={plan_path!r}, "
            f"inventory_path={inventory_path!r})"
        )

    if plan_path and inventory_path:
        raise InventoryPathConflictError(
            "dispatch.emit accepts either plan_path or inventory_path, not both "
            f"(got plan_path={plan_path!r}, inventory_path={inventory_path!r})"
        )

    if lanes_requested:
        return _emit_lanes(params, repo_root)

    if plan_path and not inventory_path and not is_queue_route and ask_ctx is None and pipeline_ctx is None:
        respawned = _spent_spine_tranche_params(params, plan_path)
        if respawned is not None:
            params, plan_path, inventory_path = respawned, None, respawned["inventory_path"]

    inventory_review_specs: list = []
    inventory_accounting: Optional[dict] = None
    tranche_inventory: dict = {}
    if not is_queue_route and ask_ctx is None and pipeline_ctx is None:
        if inventory_path:
            _refuse_inventory_outside_repo(
                inventory_path, params.get("inventory_repo_root") or repo_root
            )
            part = params.get("inventory_part")
            resume_skipped: list = []
            tranche_report: dict = {}
            withheld_plans: dict = {}
            part_items: list = []
            accounting_ledger: dict = {}
            done_unlanded: dict = {}
            accounting_item_ids = [
                _strip_backtick(r["id"])
                for r in parse_chunk_table(read_input_text(Path(inventory_path)))
            ]
            mint_budget = params.get("row_budget")
            while True:
                try:
                    spine_text, spine_path = mint_spine(
                        inventory_path,
                        max_rows=None if params.get("review_only_rows") else (params.get("max_rows") or DEFAULT_MAX_INVENTORY_ROWS),
                        part=(int(part[0]), int(part[1]), *part[2:]) if part else None,
                        skip_landed=bool(params.get("skip_landed")),
                        skipped_out=resume_skipped,
                        row_budget=mint_budget,
                        tranche_out=tranche_report,
                        withheld_out=withheld_plans,
                        tranche_inventory_out=tranche_inventory,
                        part_items_out=part_items,
                        accounting_out=accounting_ledger,
                        done_unlanded_out=done_unlanded,
                        review_rows=frozenset(params.get("review_only_rows") or ()),
                    )
                    break
                except InventoryTooLargeError:
                    if mint_budget is not None or part or params.get("whole_set_probe"):
                        raise
                    mint_budget = DEFAULT_TRANCHE_ROW_BUDGET
                    for out in (resume_skipped, part_items):
                        out.clear()
                    for out in (tranche_report, withheld_plans, accounting_ledger, done_unlanded):
                        out.clear()
            if tranche_report:
                if params.get("row_budget") is None:
                    tranche_report["row_budget_defaulted"] = True
                spine_text = stamp_tranche_state(
                    spine_text,
                    tranche_report["row_budget"],
                    tranche_report["remaining"]["passes_remaining"],
                    tranche_report.get("stall"),
                )
            if part:
                # A part is cut from the inventory's rows, not its record, so
                # the record still lists every plan: scope the review to the
                # part's own plans.
                part_item_set = set(part_items)
                done_unlanded = {
                    k: v
                    for k, v in done_unlanded.items()
                    if (k[: -len(v["chunk"]) - 1] if v.get("chunk") and k.endswith("." + v["chunk"]) else k)
                    in part_item_set
                }
                part_plans = frozenset(
                    _strip_backtick(r["spec path"])
                    for r in parse_chunk_table(read_input_text(Path(inventory_path)))
                    if _strip_backtick(r["id"]) in part_item_set
                )
                only_review_plans = (
                    part_plans if only_review_plans is None else only_review_plans & part_plans
                )
            if tranche_inventory:
                # The tranche is its own inventory record from here on: its
                # landed-reconcile and review specs must see only its plans.
                inventory_path = str(tranche_inventory["path"])
                _writes.write(Path(inventory_path), tranche_inventory["text"])
            guarded_spine_path = contained_path(
                spine_path, [Path(inventory_path).resolve().parent]
            )
            if guarded_spine_path is None:
                raise PathEscapeError(
                    f"minted spine path escapes its inventory record's directory: "
                    f"{spine_path!r} not under {Path(inventory_path).resolve().parent!r}"
                )
            _refuse_spent_overwrite(
                guarded_spine_path,
                spine_text.encode("utf-8"),
                guarded_spine_path.with_name(guarded_spine_path.name.removesuffix(".md") + ".workflow.mjs"),
                _SPENT_HINT_PART if part else _SPENT_HINT_INVENTORY,
            )
            _writes.write(guarded_spine_path, spine_text)
            plan_path = str(guarded_spine_path)
            # A review-only run executes nothing: no landed-flip writes to the
            # plans and no pre-dispatch checks or falsifier reviews.
            review_only_run = params.get("review_only_rows") is not None
            landed_reconciled, landed_unevidenced = (
                ({}, {}) if review_only_run else reconcile_landed_detail(Path(inventory_path))
            )
            noop_by_plan: dict = {}
            for entry in done_unlanded.values():
                if entry["class"] == "no-op" and entry["plan"] and entry["chunk"]:
                    noop_by_plan.setdefault(entry["plan"], {})[entry["chunk"]] = entry["report"]
            if noop_by_plan and not review_only_run:
                for plan_rel, ids in reconcile_done_noop(Path(inventory_path), noop_by_plan).items():
                    seen = landed_reconciled.setdefault(plan_rel, [])
                    seen.extend(i for i in ids if i not in seen)
            inventory_review_specs = (
                []
                if review_only_run
                else _inventory_review_specs(Path(inventory_path), only_review_plans, _writes)
            )

        if not plan_path:
            raise ValueError(f"dispatch.emit requires param: {spellings('plan_path', 'plan')}")

    output_path = aliased_param(params, "output_path", "out_path")
    if not output_path and inventory_path and not is_queue_route:
        output_path = str(guarded_spine_path.with_name(guarded_spine_path.stem + ".workflow.mjs"))
    if not output_path:
        raise ValueError(f"dispatch.emit requires param: {spellings('output_path', 'out_path')}")

    if is_queue_route and not params.get("target_root") and repo_root is None:
        raise QueueRootMissingError(
            "dispatch.emit queue route requires either the request's "
            "repo_root or an explicit target_root param -- neither was "
            "given, and the queue route never defaults to output_path's "
            "own parent directory"
        )

    target_root = (
        params.get("target_root")
        or (str(repo_root) if repo_root is not None else None)
        or str(Path(output_path).resolve().parent)
    )

    guarded_path = contained_path(Path(output_path), [Path(target_root)])
    if guarded_path is None:
        raise PathEscapeError(
            f"output_path escapes target_root: {output_path!r} not under {target_root!r}"
        )

    # Resolved ONCE and shared by both the commit-phase prompt and the
    # emission receipt below.
    emitting_session_id = _receipt_session_id(params)
    params = {**params, "session_id": emitting_session_id}

    # S1-C5/S1-C6 (docs/plans/2026-09-18-doe-holds-no-scripts.md): resolve the
    # host agent-type-host ladder from the CALLER's own env, not the warm
    # server's. `os.environ` here reads the CALLER's carried
    # `COORDINATOR_AGENT_TYPE_HOST`/`CLAUDE_PLUGIN_ROOT` for an isolated warm
    # dispatch -- `warm.entry_seam._environ_identity_borrow` mirrors the
    # caller-declared `CALLER`-mode env set into `os.environ` for the life of
    # this call and restores it after (see that module's docstring) -- and
    # the caller's own real env on a cold spawn. `resolve_agent_type_host`
    # itself reads nothing from the environment; this is the one read.
    agent_type_host = resolve_agent_type_host(
        coordinator_agent_type_host=os.environ.get("COORDINATOR_AGENT_TYPE_HOST"),
        claude_plugin_root=os.environ.get("CLAUDE_PLUGIN_ROOT") or _installed_plugin_root(),
    )

    plan_findings: list = []
    receipt_plan_path: Optional[str] = plan_path
    preamble = params.get("preamble")

    # recorded verbatim, whichever route runs -- the caller (the
    # `--preamble FILE` CLI leg) already read the file and hashed its bytes;
    # this op never opens the file itself, matching the negative-spec every
    # other param here keeps (does not derive facts a caller already holds).
    if params.get("preamble_path") or params.get("preamble_sha256"):
        receipt_extras = {
            **(receipt_extras or {}),
            "preamble_path": params.get("preamble_path"),
            "preamble_sha256": params.get("preamble_sha256"),
        }

    box_terms = tuple(params.get("box_terms") or ())
    if box_terms:
        receipt_extras = {
            **(receipt_extras or {}),
            "box_terms": list(box_terms),
            "box_terms_path": params.get("box_terms_path"),
        }

    review_route = (
        EMIT_ROUTE_QUEUE if is_queue_route
        else EMIT_ROUTE_INVENTORY if inventory_path
        else EMIT_ROUTE_PLAN
    )

    runtime_grants: list = []
    if is_queue_route:
        if not queue:
            raise ValueError("dispatch.emit queue route requires param: queue")
        if not profile_name:
            raise ValueError("dispatch.emit queue route requires param: profile")
        profile_dir = params.get("profile_dir")
        if not profile_dir:
            raise ValueError("dispatch.emit queue route requires param: profile_dir")
        stage_models = _validated_stage_models(params.get("stage_models"))

        review_roster_fragment, review_stage_schemas = _load_review_inputs(review_route)
        target_root_path = Path(target_root)
        emission = emit_queue_script(
            profile_name,
            params.get("appetite") or "standard",
            params.get("overrides"),
            queue=[
                q_path if (q_path := Path(q)).is_absolute() else target_root_path / q_path
                for q in queue
            ],
            profile_dir=Path(profile_dir),
            repo_root=Path(target_root),
            run_dir=guarded_path.parent,
            session_id=emitting_session_id,
            agent_type_host=agent_type_host,
            preamble=preamble,
            commit_trailers=read_host_commit_trailers(target_root_path),
            review_roster_fragment=review_roster_fragment,
            review_stage_schemas=review_stage_schemas,
            stage_models=stage_models,
            tagged_row_ids=_tagged_row_ids,
        )
        script = emission.script
        receipt_extras = {**emission.receipt_extras, **(receipt_extras or {})}
        receipt_plan_path = None
    elif research_ctx is not None:
        from coordinator_core.ops.dispatch_emit import pipeline_stage_roles
        from coordinator_core.ops.dispatch_emit.pipeline_compose import compose_chain_parts

        family_kwargs: dict = {}
        if research_ctx.get("stage_family_binding") is not None:
            try:
                family_kwargs["stage_families"] = pipeline_stage_roles.stage_families(
                    research_ctx["segments"], research_ctx["stage_family_binding"]
                )
            except ValueError as exc:
                raise PipelineEmitRefused([str(exc)]) from exc
        chain_parts = compose_chain_parts(
            research_ctx["segments"],
            run_id=research_ctx["run_id"],
            agent_type_host=agent_type_host,
            next_action=research_ctx["next_action"],
            legs=research_ctx["legs"],
            repo_root=Path(research_ctx["root"]).absolute().as_posix(),
            rag_root=Path(research_ctx["root"]).as_posix(),
            belts=research_ctx.get("belts"),
            rerun_labels=rerun_labels,
            **({"code_lookup": lookup} if lookup is not None else {}),
            **family_kwargs,
            **({**fanout_kwargs, "fanout_group": "split"} if research_ctx.get("scouts_per_question") else fanout_kwargs),
        )
        script = chain_parts[0].script
        _carry_halted_revisions_once(
            Path(research_ctx["root"]),
            ((research_ctx["next_action"] or {}).get("params") or {}).get("sizing")
            or (research_ctx["belts"].sizing_rel if research_ctx.get("belts") else ""),
            research_ctx["segments"][0][0].pipeline,
            research_ctx["run_id"],
        )
        receipt_extras = {
            **(receipt_extras or {}),
            "run_id": research_ctx["run_id"],
            "brief": research_ctx["brief"],
            **research_ctx["shape"],
            **({"labels": list(rerun_labels)} if rerun_labels is not None else {}),
            **({"stage_families": {f"{p}.{s}": f for (p, s), f in family_kwargs["stage_families"].items()}} if family_kwargs else {}),
            **({"code_lookup": _code_lookup_report(
                lookup, research_ctx["root"], research_ctx.get("belts"), research_ctx.get("tshirt"))}
               if lookup is not None else {}),
        }
        receipt_plan_path = None
    elif pipeline_ctx is not None:
        from coordinator_core.ops.dispatch_emit.pipeline_compose import compose_pipeline_script
        from coordinator_core.ops.dispatch_emit.pipeline_manifest import load_manifest, validate

        manifest = load_manifest(_pipeline_content_root(), pipeline_name)
        pipeline_inputs = replace(
            pipeline_ctx["inputs"],
            lists=normalize_lists(
                manifest.lists,
                {
                    **{k: v for k, v in getattr(manifest, "list_defaults", {}).items() if k not in pipeline_ctx["inputs"].lists},
                    **pipeline_ctx["inputs"].lists,
                },
            ),
        )
        pipeline_ctx["inputs"] = pipeline_inputs
        schedule = validate(manifest, pipeline_inputs)
        if pipeline_ctx["resume_missing"]:
            pipeline_inputs, resume_report = _resume_missing_inputs(
                manifest, schedule, pipeline_inputs, pipeline_ctx["root"]
            )
            pipeline_ctx["inputs"] = pipeline_inputs
            pipeline_ctx["resume_report"] = resume_report
        pipeline_belts = _research_belts_for(
            pipeline_ctx["root"],
            sizing_rel=_repo_relative(pipeline_ctx["root"], pipeline_ctx["inputs"].brief),
            tshirt=None,
            ask_text=_repo_relative(pipeline_ctx["root"], pipeline_ctx["inputs"].brief),
            writes=[_repo_relative(pipeline_ctx["root"], pipeline_ctx["inputs"].scratch_dir)],
        )
        script = compose_pipeline_script(
            manifest,
            pipeline_inputs,
            schedule,
            run_id=pipeline_ctx["run_id"],
            agent_type_host=agent_type_host,
            repo_root=Path(pipeline_ctx["root"]).absolute().as_posix(),
            rag_root=Path(pipeline_ctx["root"]).as_posix(),
            belts=pipeline_belts,
            rerun_labels=rerun_labels,
            **({"code_lookup": lookup} if lookup is not None else {}),
            **fanout_kwargs,
        )
        _carry_halted_revisions_once(
            Path(pipeline_ctx["root"]),
            _repo_relative(pipeline_ctx["root"], pipeline_ctx["inputs"].brief),
            manifest.pipeline,
            pipeline_ctx["run_id"],
        )
        receipt_extras = {
            **(receipt_extras or {}),
            "pipeline": pipeline_name,
            "run_id": pipeline_ctx["run_id"],
            "brief": pipeline_ctx["inputs"].brief,
            "manifest_sha256": manifest.sha256,
            "subjects": [subject_key(s) for s in pipeline_ctx["inputs"].subjects],
            **({"validator": pipeline_ctx["inputs"].validator} if pipeline_ctx["inputs"].validator else {}),
            **({"resume_missing": pipeline_ctx["resume_report"]} if pipeline_ctx["resume_missing"] else {}),
            **({"labels": list(rerun_labels)} if rerun_labels is not None else {}),
            **({"code_lookup": _code_lookup_report(lookup, pipeline_ctx["root"], pipeline_belts)}
               if lookup is not None else {}),
        }
        receipt_plan_path = None
    elif ask_ctx is not None:
        from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script

        review_roster_fragment, review_stage_schemas = (
            (None, None) if _mint_only else _load_review_inputs(EMIT_ROUTE_PLAN)
        )
        ask_script_path = _script_path_under(guarded_path, ask_ctx["root"])
        from coordinator_core.ops.dispatch_emit import run_token as _run_token

        # A token outliving a failed emit hands the resubmit a run id whose state/warp dir was never
        # written; roll back token and any dir this emit created unless the run already had a dir
        # (a resume or rebind keeps its token).
        dir_absent_at_entry = ask_ctx.get(
            "dir_absent_at_entry", not record_dir(Path(ask_ctx["root"]), ask_ctx["run_id"]).is_dir()
        )
        rollback_token = False
        _hold_emit_liveness(Path(ask_ctx["root"]), ask_ctx["run_id"])
        try:
            try:
                from coordinator_core.ops.dispatch_emit.run_token_retire import mint_retiring_terminal_holder

                ask_run_token = mint_retiring_terminal_holder(
                    Path(ask_ctx["root"]), ask_ctx["run_id"], ask_script_path or "",
                    caller_session=emitting_session_id or None, params=params,
                    session_id=emitting_session_id, sizing_rel=ask_ctx["sizing_rel"], carry_prior=True,
                    ask_sha256=(
                        ask_identity_hash(ask_ctx["prompt"], params)
                        if ask_ctx["sizing_rel"] is None and ask_ctx["prompt"] else None
                    ),
                )
            except _run_token.RunInFlight as exc:
                from coordinator_core.ops.dispatch_emit import resume_gate as _resume_gate

                raise _resume_gate.run_in_flight_refusal(exc) from exc
            except _run_token.TokenUnreadable as exc:
                from coordinator_core.ops.dispatch_emit import resume_gate as _resume_gate

                raise _resume_gate.token_unreadable_refusal(exc) from exc
            except (OSError, ValueError):
                # No git dir to hold the record, or no repo-relative script to bind it to: the run
                # hands its commit back to the EM.
                ask_run_token = None
            ask_ctx["run_token"] = ask_run_token
            rollback_token = ask_run_token is not None and dir_absent_at_entry
            ask_ctx["token_escrowed"] = bool(
                ask_run_token
                and params.get("launcher_child") is True
                and _run_token.escrow(Path(ask_ctx["root"]), ask_ctx["run_id"], ask_run_token)
            )
            if _mint_only:
                ask_ctx["run_base"] = _ask_run_base(ask_ctx)
                minted_rows = _start_requirements(ask_ctx, all_of_pm_ask=bool(params.get("all_of_pm_ask")))
                record_dir(Path(ask_ctx["root"]), ask_ctx["run_id"]).mkdir(parents=True, exist_ok=True)
                _pin_run_records(
                    Path(ask_ctx["root"]), ask_ctx["run_id"], ask_ctx["sizing_rel"], ask_ctx.get("baton")
                )
                ask_ctx["revisions_inherited"] = _inherited_rows(minted_rows, _live_carried_notes(
                    Path(ask_ctx["root"]), ask_ctx["run_id"], ask_ctx.get("resumes_ask") or ask_ctx.get("resumed_from")
                ), ask_ctx["run_id"])
                return _mint_reply(ask_ctx)
            ask_exact = _ask_exact_pin_list(params, Path(ask_ctx["root"]), ask_ctx["run_id"])
            if ask_exact:
                _pin_exact_tests(Path(ask_ctx["root"]), ask_ctx["run_id"], ask_exact)
            staged_prompts: dict[str, str] = {}
            ask_ctx["carried_notes"] = _live_carried_notes(
                Path(ask_ctx["root"]), ask_ctx["run_id"], ask_ctx.get("resumes_ask") or ask_ctx.get("resumed_from")
            )
            review_only = params.get("review_only") is True or bool(
                ask_ctx["sizing_rel"]
                and _pending_oracle_sizing_scope(Path(ask_ctx["root"]), ask_ctx["sizing_rel"]) == "review-only"
            )
            native_xs = _native_xs_preassembly(ask_ctx, {**params, "review_only": review_only})
            if native_xs is not None:
                ask_ctx["preassembled_sizing"] = native_xs.sizing_rel
                ask_ctx["preassembled_original"] = native_xs.original
            # invariant: the script and the run-base file carry this one read, however HEAD moves.
            ask_ctx["run_base"] = _ask_run_base(ask_ctx)
            headless = params.get("headless_runner") is True
            composed_xs: list = []
            # A native resume or review-only fire keeps the full script's legs.
            xs_minimal = headless or native_xs is not None or not (
                review_only
                or any(ask_ctx.get(k) for k in ("resumes_ask", "resumed_from", "reserved_parent", "rebound"))
            )
            script = _asp.measured_as(
                _agent_types_bound(emitting_session_id, agent_type_host), compose_ask_script
            )(
                staged_out=staged_prompts,
                review_roster_fragment=review_roster_fragment,
                review_stage_schemas=review_stage_schemas,
                repo_root=Path(ask_ctx["root"]).as_posix(),
                prompt=None if native_xs is not None else ask_ctx["prompt"],
                sizing_rel=native_xs.sizing_rel if native_xs is not None else ask_ctx["sizing_rel"],
                gate_reply=native_xs.gate_reply if native_xs is not None else None,
                preassembled_xs=native_xs is not None,
                run_id=ask_ctx["run_id"],
                session_id=emitting_session_id,
                carried_notes=ask_ctx["carried_notes"],
                prior_run_ids=tuple(filter(None, [ask_ctx.get("resumes_ask") or ask_ctx.get("resumed_from")])),
                script_path=ask_script_path,
                plan_blitz_args=ask_ctx.get("plan_blitz_args"),
                writes=(
                    list(dict.fromkeys([*ask_ctx.get("writes", ()), *native_xs.writes]))
                    if native_xs is not None else ask_ctx.get("writes", ())
                ),
                cross_repo_approved=bool(params.get("cross_repo_approved")),
                agent_type_host=agent_type_host,
                baton=ask_ctx.get("baton"),
                accept_pending=bool(ask_ctx.get("accept_pending")),
                preamble=preamble,
                em_brief=ask_ctx.get("em_brief"),
                em_size=ask_ctx.get("em_size"),
                family=ask_ctx.get("family"),
                stop_after=ask_ctx.get("stop_after"),
                in_run_commit=ask_run_token is not None,
                ask_source=ask_ctx["ask_source"],
                route_preference=ask_ctx["route_preference"],
                required_reviewers=ask_ctx["required_reviewers"],
                launcher_child=params.get("launcher_child") is True,
                chain_hop=bool(ask_ctx.get("chain_parent")),
                xs_minimal=xs_minimal,
                xs_native=not headless,
                composed_xs=composed_xs,
                review_only=review_only,
                run_base_sha=ask_ctx["run_base"],
            )
            second_key = (
                str(ask_ctx["root"]), ask_ctx["run_id"], ask_ctx["ask_source"], ask_ctx["prompt"] or ask_ctx["relayed_slice_text"],
            )
            if persisted_ask is None or second_key != persisted_key:
                _write_ask_record(Path(second_key[0]), *second_key[1:])
            if composed_xs:
                from coordinator_core.ops.dispatch_emit import xs_prompt_scope

                staged_prompts = xs_prompt_scope.narrow(staged_prompts, script)
            if staged_prompts:
                _asp.publish_bodies(
                    record_dir(Path(ask_ctx["root"]), ask_ctx["run_id"]) / PROMPTS_DIR, staged_prompts, _write_staged_prompt
                )
            if not ask_ctx["route_preference"].is_empty():
                pref_file = record_dir(Path(ask_ctx["root"]), ask_ctx["run_id"]) / _route_pref.ROUTE_PREFERENCE_FILE
                pref_file.parent.mkdir(parents=True, exist_ok=True)
                pref_file.write_text(_route_pref.to_json(ask_ctx["route_preference"]), encoding="utf-8", newline="\n")
            # trap: tracked only here; a refused duplicate emit must not roll back the base the live run recorded.
            if _recorded_run_base(Path(ask_ctx["root"]), ask_ctx["run_id"]) is None:
                _writes.track(Path(ask_ctx["root"]) / _run_base_rel(ask_ctx["run_id"]))
            bound = _start_requirements(ask_ctx, all_of_pm_ask=bool(params.get("all_of_pm_ask")))
            record_dir(Path(ask_ctx["root"]), ask_ctx["run_id"]).mkdir(parents=True, exist_ok=True)
            ask_ctx["pinned_records"] = _pin_run_records(
                Path(ask_ctx["root"]), ask_ctx["run_id"], ask_ctx["sizing_rel"], ask_ctx.get("baton")
            )
        except BaseException as exc:
            from coordinator_core.ops.dispatch_emit.ask_compose import AskComposeRefused, undo_native_xs

            # An intake sizing is restored whatever the record dir held; a minted one goes with a fresh record dir.
            if ask_ctx.get("preassembled_sizing") and (ask_ctx["preassembled_original"] is not None or dir_absent_at_entry):
                undo_native_xs(ask_ctx["root"], ask_ctx["preassembled_sizing"], ask_ctx["preassembled_original"])
            if (
                isinstance(exc, AskComposeRefused)
                and dir_absent_at_entry
                and ask_ctx["run_id"] == params.get("preminted_run_id")
                and _emit_failure.record(
                    Path(ask_ctx["root"]), ask_ctx["run_id"], sizing_rel=ask_ctx["sizing_rel"], refusal=str(exc),
                    session_id=_receipt_session_id(params) or None,
                )
            ):
                raise
            if rollback_token:
                _run_token.discard(Path(ask_ctx["root"]), ask_ctx["run_id"])
            if dir_absent_at_entry:
                import shutil

                shutil.rmtree(record_dir(Path(ask_ctx["root"]), ask_ctx["run_id"]), ignore_errors=True)
            from coordinator_core.ops.dispatch_emit.requirements_ledger import HandoverPending

            if isinstance(exc, StagedPromptWriteIndeterminate):
                from coordinator_core.session.engine_route_state import record_engine_failure

                record_engine_failure(
                    Path(ask_ctx["root"]), emitting_session_id, "staged_prompt_write_indeterminate",
                    exc.reply["path"], ask_ctx["run_id"],
                )
            if isinstance(exc, (HandoverPending, StagedPromptWriteIndeterminate)):
                return exc.reply
            raise
        ask_ctx["revisions_inherited"] = _inherited_rows(bound, ask_ctx["carried_notes"], ask_ctx["run_id"])
        receipt_plan_path = None
    else:
        # AC22: the plan route loads the roster fragment and DoE's stage
        # schemas itself, through the existing content-root resolution
        # -- never a caller-supplied fragment param, and never a guessed
        # roster on an unresolvable sibling root (refuses instead).
        if not inventory_path:
            _refuse_unapproved_body(plan_path)
        review_roster_fragment, review_stage_schemas = _load_review_inputs(review_route)
        hold_rows = frozenset(params.get("hold_rows") or ())
        if hold_rows and inventory_path:
            raise ValueError("dispatch.emit hold_rows is a plan-route option and does not take inventory_path")
        if params.get("hold_reason") and not hold_rows:
            raise ValueError("dispatch.emit hold_reason requires hold_rows")
        held_out: dict = {}
        prelaunch: dict = {}
        targets_root = repo_root or _repo_root_for_plan(plan_path)
        if emitting_session_id and targets_root is not None:
            # emit_script registers review targets for this session; a refusal after it must undo them.
            from coordinator_core.ops.review_findings_ledger import _session_targets_path

            _writes.track(_session_targets_path(Path(targets_root), emitting_session_id))
        plan_script_path = _terminal_commit_script_path(guarded_path, repo_root, plan_path, target_root)
        if params.get("exact_tests"):
            from coordinator_core.ops.dispatch_emit import emit as _belt_emit

            pin_root = _exact_tests_root(params, repo_root)
            if pin_root is None:
                raise ValueError("dispatch.emit exact_tests: no repo root resolves to pin the list in")
            _pin_exact_tests(pin_root, _belt_emit._belt_run_id(plan_script_path, plan_path), params["exact_tests"])
        try:
            script = emit_script(
                plan_path,
                name=params.get("name"),
                description=params.get("description"),
                repo_root=repo_root or _repo_root_for_plan(plan_path),
                session_id=emitting_session_id,
                review_roster_fragment=review_roster_fragment,
                review_stage_schemas=review_stage_schemas,
                agent_type_host=agent_type_host,
                preamble=preamble,
                box_terms=box_terms,
                script_path=plan_script_path,
                findings_out=plan_findings,
                landed_rows=frozenset(params["landed_rows"]) if params.get("landed_rows") is not None else None,
                owed_test_rows=frozenset(params.get("owed_test_rows") or ()),
                review_only_rows=frozenset(params["review_only_rows"]) if params.get("review_only_rows") is not None else None,
                run_base_sha=params.get("run_base_sha"),
                review_carried_paths=tuple(params.get("review_carried_paths") or ()),
                chatty=bool(params.get("chatty")),
                cross_repo_approved=bool(params.get("cross_repo_approved")),
                predispatch=bool(inventory_path) and params.get("review_only_rows") is None,
                review_specs=inventory_review_specs,
                certified_plans=_certified_plans(inventory_path),
                credit_rows=rows_backed_before_base,
                hold_rows=hold_rows or None,
                hold_reason=params.get("hold_reason"),
                held_out=held_out,
                prelaunch_out=prelaunch,
                auto_split=bool(params.get("auto_split")),
                sibling=params.get("sibling"),
                **fanout_kwargs,
                **(
                    {}
                    if params.get("review_only_rows") is not None
                    else _resume_commit_retry(repo_root or _repo_root_for_plan(plan_path), plan_path)
                ),
            )
        except ScriptOverCapError as over:
            # Part emits re-enter on this tranche record, not a fresh one (`_emit_inventory_parts`).
            if tranche_inventory:
                over.tranche_inventory = inventory_path
            raise
        except NoWavesError as empty:
            from coordinator_core.ops.dispatch_emit.spine_read import describe_exclusions

            dropped = describe_exclusions(plan_path)
            if dropped:
                raise NoWavesError(f"{empty}; read_spine excluded: {dropped}") from empty
            raise
        # A held, landed or review-only row is given no worker, so it gets no write grant.
        runtime_grants = [] if params.get("review_only_rows") is not None else _plan_runtime_grants(
            plan_path, repo_root or _repo_root_for_plan(plan_path),
            skip={str(i) for i in (*(params.get("hold_rows") or ()), *(params.get("landed_rows") or ()))},
        )
        if inventory_path and params.get("review_only_rows") is None:
            inventory_accounting = _account_inventory(
                plan_path,
                accounting_item_ids,
                accounting_ledger,
                landed_rows=params.get("landed_rows"),
                sibling=params.get("sibling"),
            )
            if done_unlanded:
                inventory_accounting["done_unlanded"] = list(done_unlanded.values())
        if prelaunch.get("parked"):
            receipt_extras = {**(receipt_extras or {}), "prelaunch": prelaunch}
        if held_out:
            receipt_extras = {
                **(receipt_extras or {}),
                "hold": {
                    **held_out,
                    "by": emitting_session_id,
                    "at": datetime.now().isoformat(timespec="seconds"),
                },
            }

    def _declare_output_root() -> None:
        nonlocal pipeline_output_root
        if runtime_grants:
            from coordinator_core.bash_guards._write_bump_applicability import declare_run_output_root

            for row_id, index, path in runtime_grants:
                declare_run_output_root(f"{_runtime_grant_run_id(plan_path)}.rw.{row_id}.{index}", path)
        if pipeline_ctx is None:
            return
        from coordinator_core.bash_guards._write_bump_applicability import declare_run_output_root

        pipeline_output_root = (Path(pipeline_ctx["root"]) / pipeline_ctx["inputs"].scratch_dir).resolve()
        declare_run_output_root(pipeline_ctx["run_id"], str(pipeline_output_root))

    pipeline_output_root = None
    split_parts = len(chain_parts) > 1 if research_ctx is not None else False
    if split_parts:
        stem = str(guarded_path)
        stem = stem[: -len(".workflow.mjs")] if stem.endswith(".workflow.mjs") else guarded_path.with_suffix("").as_posix()
        emitted = []
        for index, part in enumerate(chain_parts, start=1):
            label = "+".join(part.pipelines)
            emitted.append((part, _emit_script_file(
                Path(f"{stem}-{label}.workflow.mjs"),
                part.script,
                receipt_plan_path=receipt_plan_path,
                params=params,
                receipt_extras={
                    **(receipt_extras or {}),
                    "part": f"{index}/{len(chain_parts)}",
                    "pipelines": list(part.pipelines),
                },
                plan_findings=plan_findings,
                session_id=emitting_session_id,
                agent_type_host=agent_type_host,
                before_write=_declare_output_root,
                tranche_record=inventory_path if tranche_inventory else None,
            )))
        written = emitted[0][1]
        # plan_findings ride on every part; count each distinct finding once.
        finding_dicts = list({json.dumps(f, sort_keys=True): f for _, e in emitted for f in e["findings"]}.values())
        error_count = sum(1 for f in finding_dicts if f["severity"] == Severity.ERROR.value)
        warn_count = sum(1 for f in finding_dicts if f["severity"] == Severity.WARN.value)
    else:
        written = _emit_script_file(
            guarded_path,
            script,
            receipt_plan_path=receipt_plan_path,
            params=params,
            receipt_extras=receipt_extras,
            plan_findings=plan_findings,
            session_id=emitting_session_id,
            agent_type_host=agent_type_host,
            before_write=_declare_output_root,
            ask_run=ask_ctx is not None,
            run_owned=ask_ctx is not None and bool(ask_ctx.get("rebound") or ask_ctx.get("reserved_parent")),
            tranche_record=inventory_path if tranche_inventory else None,
        )
        error_count = written["error_count"]
        warn_count = written["warn_count"]
        finding_dicts = written["findings"]

    if rerun_labels is not None and (research_ctx is not None or pipeline_ctx is not None):
        from coordinator_core.ops.dispatch_emit import scout_carry

        carry_ctx = research_ctx if research_ctx is not None else pipeline_ctx
        carry_scratch = (
            research_ctx["segments"][0][1].scratch_dir
            if research_ctx is not None
            else pipeline_ctx["inputs"].scratch_dir
        )
        try:
            carry_record = scout_carry.resolve(Path(carry_ctx["root"]), carry_scratch)
        except ValueError:
            carry_record = None
        if carry_record is not None:
            scout_carry.write(Path(carry_ctx["root"]), carry_ctx["run_id"], carry_record)

    reply = {
        "path": str(written["path"]),
        "receipt": written["receipt"],
        # The bytes-on-disk digest; a `--fire` caller compares THIS against the
        # script it is about to fire, never the receipt file (best-effort, may be None).
        "sha256": written["sha256"],
        "ok": error_count == 0,
        "findings": finding_dicts,
        "error_count": error_count,
        "warn_count": warn_count,
    }
    # A split chain has one script per part: each part reports its own fanout, none is summed.
    if not split_parts:
        reply["fanout"] = read_fanout(script)
    if split_parts:
        reply["parts"] = [
            {
                "pipeline": "+".join(part.pipelines),
                "path": str(e["path"]),
                "sha256": e["sha256"],
                "receipt": e["receipt"],
                "part": f"{i}/{len(emitted)}",
                "fanout": read_fanout(part.script),
            }
            for i, (part, e) in enumerate(emitted, start=1)
        ]

    if receipt_extras and NOT_ADMITTED_EXTRA_KEY in receipt_extras:
        reply[NOT_ADMITTED_EXTRA_KEY] = receipt_extras[NOT_ADMITTED_EXTRA_KEY]
    if receipt_extras and "hold" in receipt_extras:
        reply["hold"] = receipt_extras["hold"]
    if receipt_extras and "prelaunch" in receipt_extras:
        reply["prelaunch"] = receipt_extras["prelaunch"]
    if receipt_extras and "code_lookup" in receipt_extras:
        reply["code_lookup"] = receipt_extras["code_lookup"]

    if ask_ctx is not None:
        reply["run_id"] = ask_ctx["run_id"]
        reply["ask_source"] = ask_ctx["ask_source"]
        if ask_ctx.get("pm_verification"):
            reply["pm_verification"] = ask_ctx["pm_verification"]
        if ask_ctx.get("pm_advisory"):
            reply["pm_advisory"] = ask_ctx["pm_advisory"]
            reply["pm_turn_recorded"] = ask_ctx.get("pm_turn_recorded")
        if ask_ctx.get("output_redirect"):
            from coordinator_core.ops.dispatch_emit.ask_contract import OUTPUT_PATH_REDIRECT_KEY

            reply[OUTPUT_PATH_REDIRECT_KEY] = ask_ctx["output_redirect"]
        if ask_ctx.get("chatty"):
            ask_root = Path(ask_ctx["root"])
            reply.update(
                _em_mailbox(ask_root, record_dir(ask_root, ask_ctx["run_id"]).relative_to(ask_root).as_posix())
            )
        if "batons" in ask_ctx:
            reply["batons"] = ask_ctx["batons"]
            reply["uncommitted"] = ask_ctx["uncommitted"]

    if pipeline_ctx is not None:
        reply["run_id"] = pipeline_ctx["run_id"]
        reply["brief"] = pipeline_ctx["inputs"].brief
        reply["scratch_dir"] = pipeline_ctx["inputs"].scratch_dir
        reply["run_output_root"] = pipeline_output_root.as_posix()
        reply.update(_em_mailbox(Path(pipeline_ctx["root"]), pipeline_ctx["inputs"].scratch_dir))
        if pipeline_ctx["resume_missing"]:
            reply["resume_missing"] = pipeline_ctx["resume_report"]
        legacy_tier = _LEGACY_RESEARCH_TIER.get(str(pipeline_name or ""))
        if research_ctx is None and legacy_tier:
            from coordinator_core.ops.dispatch_emit import research_emit

            reply["next_action"] = {
                "op": "research.close",
                "params": {
                    "scratch_dir": (Path(pipeline_ctx["root"]) / pipeline_ctx["inputs"].scratch_dir).as_posix(),
                    "tier": legacy_tier,
                    "value_class": legacy_tier,
                    "run_id": pipeline_ctx["run_id"],
                    "topic_slug": research_emit.topic_slug("", pipeline_ctx["inputs"].brief),
                },
            }

    if research_ctx is not None:
        reply.update(research_ctx["shape"])
        reply["next_action"] = research_ctx["next_action"]
        if research_ctx["multi_repo"]:
            reply["multi_repo"] = research_ctx["multi_repo"]
        if research_ctx["websearch_budget_warning"]:
            reply["websearch_budget_warning"] = research_ctx["websearch_budget_warning"]

    if inventory_path:
        reply["landed_reconciled"] = landed_reconciled
        if landed_unevidenced:
            reply["landed_unevidenced"] = landed_unevidenced
        if inventory_accounting is not None:
            reply["inventory_accounting"] = inventory_accounting
        if params.get("skip_landed"):
            reply["resume_skipped_landed"] = resume_skipped
        if tranche_report:
            reply["tranche"] = tranche_report
        if withheld_plans:
            reply["withheld_plans"] = withheld_plans

    if not is_queue_route:
        anchor_root = repo_root or (
            ask_ctx["root"] if plan_path is None else _repo_root_for_plan(plan_path)
        )
        if anchor_root is not None:
            reply["fire_args"] = {"repoRoot": Path(anchor_root).as_posix()}
        if reply.get("path"):
            from coordinator_core.ops.workflow_fire.receipt import verify_fire_receipt

            emitted_script = Path(reply["path"])
            if not emitted_script.is_absolute() and anchor_root is not None:
                emitted_script = Path(anchor_root) / emitted_script
            reply["receipt_verdict"] = verify_fire_receipt(emitted_script)
        if ask_ctx is not None and ask_ctx.get("run_token") and not ask_ctx.get("token_escrowed"):
            # The run's commit token rides the launch args only: never the script's bytes.
            # Trap: an escrowed launcher child's token stays out of the reply, so the launcher holds
            # no token and the child hands its commit back like a tokenless run; the stage-time twin
            # write reads the token from escrow. A failed escrow keeps this reply.
            reply.setdefault("fire_args", {})["runToken"] = ask_ctx["run_token"]
        if ask_ctx is not None and ask_ctx.get("revisions_inherited"):
            reply["revisions_inherited"] = list(ask_ctx["revisions_inherited"])
        if ask_ctx is not None and ask_ctx.get("rebound") and ask_ctx.get("pinned_records"):
            reply["pinned_records"] = ask_ctx["pinned_records"]

    return reply


_HEADROOM_STEP = 0.05
_HEADROOM_FLOOR = 0.1


def _resplit_tightening(headroom: float, resplit: Callable[[float], Optional[str]]) -> tuple:
    """`(first_new_part_id, attempts)` from tightening `headroom` by `_HEADROOM_STEP` per try until `resplit` yields a part.

    The retry ends on the estimate reaching `_HEADROOM_FLOOR`, never on a try count; returns `(None, attempts)` when the floor is reached with no resplit."""
    attempt = 0
    while True:
        attempt += 1
        tightened = round(headroom - _HEADROOM_STEP * attempt, 4)
        if tightened < _HEADROOM_FLOOR:
            return None, attempt - 1
        first_new = resplit(tightened)
        if first_new is not None:
            return first_new, attempt


def _inventory_repo_root(inventory: Path) -> Path:
    """The repo root an inventory record's relative paths resolve against, as
    ``inventory_mint`` resolves spec paths."""
    parents = inventory.resolve().parents
    if len(parents) < (4 if is_month_dir(inventory.resolve().parent.name) else 3):
        raise ValueError(
            f"inventory {str(inventory)!r} is not under <repo>/state/mise-inventory/"
        )
    return record_repo_root(inventory)


def _has_live_row(chunk_rows: list) -> bool:
    kinds = _resolve_dep_kinds(chunk_rows)
    return any(kinds[_strip_backtick(r["id"])] == _DEP_KIND_LIVE for r in chunk_rows)


def _live_spec_paths(chunk_rows: list) -> list:
    kinds = _resolve_dep_kinds(chunk_rows)
    return sorted(
        {
            _strip_backtick(r["spec path"])
            for r in chunk_rows
            if kinds[_strip_backtick(r["id"])] == _DEP_KIND_LIVE and _strip_backtick(r["spec path"])
        }
    )


def _existing_plans(spec_paths, root: Path) -> list:
    return [p for p in spec_paths if (root / p).is_file()]


def _inventory_review_specs(
    inventory: Path, only: Optional[frozenset], writes: Optional[_EmitWrites] = None
) -> list:
    """Blinded falsifier-integrity review specs for the plans the live rows of
    ``inventory`` cite; writes each plan's can-report-red JSON beside the record."""
    from coordinator_core.ops.dispatch_emit import lanes

    root = _inventory_repo_root(inventory)
    run_id = read_frontmatter_field(str(inventory), "run_id") or inventory.stem
    plans = sorted(
        _existing_plans(
            _live_spec_paths(parse_chunk_table(inventory.read_text(encoding="utf-8"))), root
        )
    )
    if only is not None:
        plans = [p for p in plans if p in only]
    inputs = review_inputs(
        plans, repo_root=root,
        report_dir=Path(f"{lanes.sidecar_dir(inventory.resolve().as_posix())}/{run_id}.can-report-red"),
    )
    for item in inputs:
        if item.report_path is None:
            continue
        target = contained_path(root / item.report_path, [root])
        if target is None:
            raise PathEscapeError(f"can-report-red path escapes the repo root: {item.report_path!r}")
        if writes is not None:
            writes.write(target, item.report_json)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(item.report_json, encoding="utf-8", newline="\n")
    return review_specs(inputs)


def _wave_row_of(chunk_row: dict):
    from coordinator_core.ops.dispatch_emit.wave_map import WaveRow

    row_id = _strip_backtick(chunk_row["id"])
    writes, writes_under = _split_footprint(row_id, chunk_row["footprint"])
    summary = chunk_row["summary"]
    return WaveRow(
        id=row_id,
        title=summary,
        surface=(writes or writes_under or [summary])[0],
        writes=writes,
        reads=[],
        depends_on=_split_id_list(chunk_row["deps"]),
        body=_row_body(
            row_id,
            _strip_backtick(chunk_row["spec path"]),
            summary,
            chunk_row["verification"],
            chunk_row["complexity"],
        ),
        writes_under=tuple(writes_under),
    )


def _read_lane_map(path: Path) -> Optional[dict]:
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _write_lane_map(path: Path, lane_map: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(lane_map, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")


def _runtime_grant_run_id(plan_path: Optional[str]) -> str:
    """One safe path segment naming the plan's runtime-write declarations."""
    stem = re.sub(r"[^A-Za-z0-9._-]", "-", Path(str(plan_path or "plan")).stem).lstrip("-.") or "plan"
    return f"emit-{stem}"


def _plan_runtime_grants(plan_path: Optional[str], root: Optional[Path], skip: Collection[str] = ()) -> list:
    """`(row_id, index, resolved path)` for every open row's `runtime_writes:`; a refusal or an unreadable plan propagates.

    Row ids are sanitised into the declaration id; `index` keeps them distinct per root.
    """
    from coordinator_core.ops.dispatch_emit import runtime_writes
    from coordinator_core.ops.plan_tasks_render import load_rows

    if not plan_path:
        return []
    path = Path(plan_path)
    if not path.is_absolute() and root is not None:
        path = Path(root) / path
    grants: list = []
    for raw in load_rows(path.read_text(encoding="utf-8")).rows:
        if not isinstance(raw, dict) or not raw.get("runtime_writes") or raw.get("disposition") not in (None, "open"):
            continue
        row_id = str(raw.get("id"))
        if row_id in skip:
            continue
        paths = runtime_writes.resolve(row_id, runtime_writes.parse(row_id, raw["runtime_writes"]))
        safe_id = re.sub(r"[^A-Za-z0-9._-]", "-", row_id)
        grants.extend((safe_id, index, p) for index, p in enumerate(paths))
    return grants


def _plan_probe_bytes(
    probe, spec: str, *, root: Path, fragment, schemas, preamble: Optional[str], row_bytes: int
) -> Optional[int]:
    """Bytes of a one-row script composed over plan ``spec`` itself, less the probe row's
    own bytes; ``None`` when the plan is not on disk or its probe does not compose.
    A probe over the cap measures as that over-cap size."""
    from coordinator_core.ops.dispatch_emit import emit
    from coordinator_core.ops.plan_tasks_render import load_rows

    try:
        text = (root / spec).read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        raw_by_id = {
            r["id"]: emit.with_leg_slot(r)
            for r in load_rows(text).rows
            if isinstance(r, dict) and isinstance(r.get("id"), str)
        }
        shell = emit.compose_script(
            [[probe]],
            name="lane-probe",
            description="lane-probe",
            repo_root=root,
            plan_path=spec,
            plan_text=text,
            belts=emit.resolve_plan_belts(text, root, plan_path=spec),
            plan_context=emit.derive_plan_context(
                text, fallback_title=Path(spec).stem, repo_root=root.as_posix(), plan_path=spec
            ),
            seam=emit.seam_inputs_for({spec: [probe.id]}, spec, text, raw_by_id, root),
            review_roster_fragment=fragment,
            review_stage_schemas=schemas,
            predispatch=True,
            preamble=preamble,
        )
    except emit.ScriptOverCapError as over:
        return over.script_size - row_bytes
    except Exception:
        return None
    return len(shell.encode("utf-8")) - row_bytes


def _cost_model(
    chunk_rows: list,
    *,
    root: Path,
    run_id: str,
    preamble: Optional[str],
    source_inventory: Optional[str] = None,
    plan_cache: Optional[dict] = None,
) -> tuple:
    """``(row_bytes, fixed_bytes, plan_bytes)`` for ``chunk_rows``: per-row estimates from
    ``emit.row_block_bytes``, the script shell measured off one composed probe row, and per
    distinct plan the bytes its material adds over that shell (one composed probe per plan,
    memoised in ``plan_cache``; a plan not on disk adds none)."""
    from coordinator_core.ops.dispatch_emit import emit, lanes

    wave_rows = [_wave_row_of(r) for r in chunk_rows]
    context = {
        "plan_path": f"{lanes.sidecar_dir(source_inventory)}/{run_id}.spine.md",
        "repo_root": root,
        "preamble": preamble,
    }
    row_bytes = emit.row_block_bytes(wave_rows, predispatch=True, **context)
    fragment, schemas = _load_review_inputs(EMIT_ROUTE_INVENTORY)
    probe = wave_rows[0]
    shell = emit.compose_script(
        [[probe]],
        name="lane-probe",
        description="lane-probe",
        plan_path=context["plan_path"],
        belts=emit.resolve_plan_belts(None, root, plan_path=context["plan_path"]),
        review_roster_fragment=fragment,
        review_stage_schemas=schemas,
        predispatch=True,
        preamble=preamble,
    )
    fixed_bytes = max(0, len(shell.encode("utf-8")) - row_bytes[probe.id])
    cache = plan_cache if plan_cache is not None else {}
    first_row: dict = {}
    for chunk_row, wave_row in zip(chunk_rows, wave_rows):
        first_row.setdefault(_strip_backtick(chunk_row["spec path"]), wave_row)
    plan_bytes: dict = {}
    for spec, wave_row in first_row.items():
        if not spec:
            continue
        if spec not in cache:
            measured = _plan_probe_bytes(
                wave_row, spec, root=root, fragment=fragment, schemas=schemas,
                preamble=preamble, row_bytes=row_bytes[wave_row.id],
            )
            cache[spec] = None if measured is None else max(0, measured - fixed_bytes)
        if cache[spec]:
            plan_bytes[spec] = cache[spec]
    return row_bytes, fixed_bytes, plan_bytes


def _build_lane_map(
    chunk_rows: list,
    *,
    root: Path,
    inventory: Path,
    run_id: str,
    start_sha: Optional[str],
    lane_count: int,
    hot_files: int,
    preamble: Optional[str],
    plan_cache: Optional[dict] = None,
) -> dict:
    from coordinator_core.ops.dispatch_emit import emit, lanes

    source_inventory = inventory.resolve().relative_to(root).as_posix()
    row_bytes, fixed_bytes, plan_bytes = _cost_model(
        chunk_rows, root=root, run_id=run_id, preamble=preamble, source_inventory=source_inventory,
        plan_cache=plan_cache,
    )
    params = lanes.LaneParams(
        lanes=lane_count,
        hot_files=hot_files,
        byte_cap=emit._WORKFLOW_SCRIPT_BYTE_CAP,
    )
    bound = plans_with_falsifier(
        _existing_plans(sorted({_strip_backtick(r["spec path"]) for r in chunk_rows}), root),
        repo_root=root,
    )
    return lanes.partition(
        chunk_rows,
        params=params,
        row_bytes=row_bytes,
        fixed_bytes=fixed_bytes,
        plan_bytes=plan_bytes,
        bound_plans=bound,
        run_id=run_id,
        source_inventory=source_inventory,
        start_sha=start_sha,
    )


def _resplit_part(
    lane_map: dict,
    part_id: str,
    chunk_by_id: dict,
    *,
    root: Path,
    preamble: Optional[str],
    headroom: float,
    plan_cache: Optional[dict] = None,
) -> Optional[str]:
    """Repack one over-cap part at a tightened ``headroom``, in place: the part
    becomes several sequential parts of its lane and later parts of that lane
    are renumbered. Returns the id of the first resulting part, or ``None``
    when the part holds one row that the tightened estimate still fits. A
    part the estimate fits anyway was measured over the cap, so it is cut in
    two, at a plan boundary when it has one and at its middle row otherwise;
    the caller re-measures each result and splits again until the written
    script fits or one row alone does not. Only a never-emitted part is split."""
    from coordinator_core.ops.dispatch_emit import lanes

    lane = next(l for l in lane_map["lanes"] if any(p["id"] == part_id for p in l["parts"]))
    idx = next(i for i, p in enumerate(lane["parts"]) if p["id"] == part_id)
    if any(p["script"] for p in lane["parts"][idx:]):
        raise lanes.RowOverBudgetError(
            f"part {part_id!r} or a later part of lane {lane['id']!r} is already emitted; "
            f"delete {lanes.lane_map_path(lane_map['run_id'], lane_map.get('source_inventory'))} to re-partition"
        )
    part_rows = lane["parts"][idx]["rows"]
    row_bytes, fixed_bytes, plan_bytes = _cost_model(
        [chunk_by_id[r] for r in part_rows],
        root=root,
        run_id=lane_map["run_id"],
        preamble=preamble,
        source_inventory=lane_map.get("source_inventory"),
        plan_cache=plan_cache,
    )
    plan_of = {r: _strip_backtick(chunk_by_id[r]["spec path"]) for r in part_rows}
    chunks = lanes.pack_rows(
        part_rows,
        plan_of=plan_of,
        row_bytes=row_bytes,
        plan_bytes=plan_bytes,
        fixed_bytes=fixed_bytes,
        budget=lane_map["params"]["byte_cap"] * headroom,
    )
    if len(chunks) == 1:
        chunks = lanes.split_at_plan_boundary(part_rows, plan_of)
        if chunks is None:
            if len(part_rows) < 2:
                return None
            mid = len(part_rows) // 2
            chunks = [part_rows[:mid], part_rows[mid:]]
    tail_rows = [p["rows"] for p in lane["parts"][idx + 1:]]
    rebuilt = lane["parts"][:idx]
    for rows in [*chunks, *tail_rows]:
        pid = f"{lane['id']}-p{len(rebuilt) + 1}"
        rebuilt.append(
            {
                "id": pid,
                "after": [rebuilt[-1]["id"]] if rebuilt else [],
                "rows": rows,
                "inventory": f"{lanes.sidecar_dir(lane_map['source_inventory'])}/{lane_map['run_id']}-{pid}.md",
                "script": None,
                "bytes": 0,
            }
        )
    lane["parts"] = rebuilt
    plan_of = {r: _strip_backtick(chunk_by_id[r]["spec path"]) for r in chunk_by_id}
    review: dict = {}
    for l in lane_map["lanes"]:
        for p in l["parts"]:
            for r in p["rows"]:
                if plan_of[r] in lane_map["falsifier_review_part"]:
                    review.setdefault(plan_of[r], p["id"])
    lane_map["falsifier_review_part"] = dict(sorted(review.items()))
    return rebuilt[idx]["id"]


def _int_param(params: dict, name: str, default: int, *, minimum: int = 1) -> int:
    value = params.get(name)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"dispatch.emit {name} must be an integer >= {minimum}, got {value!r}")
    return value


def _waiting_on(lane_map: dict, dispositions: dict, part_id: str) -> list:
    from coordinator_core.ops.dispatch_emit import lanes
    from coordinator_core.ops.dispatch_emit.inventory_mint import _raw_disposition_kind

    parts = lanes._parts_by_id(lane_map)
    return sorted(
        p
        for p in lanes._after_closure(parts, part_id)
        if any(
            _raw_disposition_kind(r, dispositions[r]) == _DEP_KIND_LIVE
            for r in parts[p]["rows"]
        )
    )


def _part_already_emitted(root: Path, part: dict) -> bool:
    """True when the lane map records ``part``'s script and that file is on disk."""
    script = part.get("script")
    return bool(script) and (root / script).is_file()


def _emit_lanes(params: dict, repo_root: Optional[Path]) -> dict:
    """The ``--lanes`` flow: pin or load the lane map, then emit one script per
    ready part holding a live row. Returns ``{"ok", "lane_map", "parts", "not_ready", ...}``."""
    from coordinator_core.ops.dispatch_emit import lanes

    inventory = Path(params["inventory_path"])
    _refuse_inventory_outside_repo(
        str(inventory), params.get("inventory_repo_root") or repo_root
    )
    root = _inventory_repo_root(inventory)
    master_text = inventory.read_text(encoding="utf-8")
    run_id = read_frontmatter_field(str(inventory), "run_id") or inventory.stem
    start_sha = read_frontmatter_field(str(inventory), "start_sha") or None
    chunk_rows = parse_chunk_table(master_text)
    dispositions = {_strip_backtick(r["id"]): r["disposition"] for r in chunk_rows}
    map_path = root / lanes.lane_map_path(run_id, inventory.resolve().as_posix())
    lane_map = _read_lane_map(map_path)
    pinned = lane_map is not None
    plan_cache: dict = {}
    if not pinned:
        lane_map = _build_lane_map(
            chunk_rows,
            plan_cache=plan_cache,
            root=root,
            inventory=inventory,
            run_id=run_id,
            start_sha=start_sha,
            lane_count=_int_param(params, "lane_count", lanes.LaneParams.lanes),
            hot_files=_int_param(params, "hot_files", lanes.LaneParams.hot_files, minimum=0),
            preamble=params.get("preamble"),
        )
        _write_lane_map(map_path, lane_map)

    inner = {
        k: v
        for k, v in params.items()
        if k
        not in ("lanes", "part", "lane_count", "hot_files", "inventory_path", "output_path", "inventory_part")
    }
    wanted = params.get("part")
    chunk_by_id = {_strip_backtick(r["id"]): r for r in chunk_rows}
    resplits = 0
    emitted: dict = {}
    skipped: list = []
    while True:
        ready = lanes.ready_parts(lane_map, dispositions)
        parts_by_id = lanes._parts_by_id(lane_map)
        if wanted:
            if wanted not in parts_by_id:
                raise ValueError(
                    f"lane map {map_path.name} has no part {wanted!r}; parts: {sorted(parts_by_id)}"
                )
            if wanted not in ready:
                raise lanes.PartNotReadyError(
                    f"part {wanted!r} is not ready: waiting on "
                    f"{_waiting_on(lane_map, dispositions, wanted)}"
                )
            targets = [wanted]
        else:
            targets = ready
        pending_files: list = []
        try:
            for part_id in targets:
                if part_id in emitted or part_id in skipped:
                    continue
                part = parts_by_id[part_id]
                sub_text = lanes.render_part_inventory(master_text, lane_map, part_id)
                if not _has_live_row(parse_chunk_table(sub_text)):
                    skipped.append(part_id)
                    continue
                if not wanted and _part_already_emitted(root, part):
                    continue
                sub_path = root / part["inventory"]
                sub_path.parent.mkdir(parents=True, exist_ok=True)
                sub_path.write_text(sub_text, encoding="utf-8", newline="\n")
                script_path = sub_path.with_name(sub_path.stem + ".workflow.mjs")
                pending_files = [sub_path, sub_path.with_name(sub_path.stem + ".spine.md")]
                review_here = frozenset(
                    plan
                    for plan, owner in lane_map["falsifier_review_part"].items()
                    if owner == part_id
                )
                whole_created = _EXACT_CREATED_EXTRA.set(
                    _declared_test_writes(params, root) if params.get("exact_tests") else ()
                )
                try:
                    reply = _dispatch_emit(
                        {**inner, "inventory_path": str(sub_path), "output_path": str(script_path)},
                        repo_root,
                        only_review_plans=review_here,
                    )
                finally:
                    _EXACT_CREATED_EXTRA.reset(whole_created)
                part["script"] = script_path.relative_to(root).as_posix()
                part["bytes"] = script_path.stat().st_size
                emitted[part_id] = {"part": part_id, **reply}
        except ScriptOverCapError as exc:
            for stale in pending_files:
                stale.unlink(missing_ok=True)
            headroom = lane_map["params"]["headroom"]
            first_new, tried = _resplit_tightening(
                headroom,
                lambda tightened: _resplit_part(
                    lane_map,
                    part_id,
                    chunk_by_id,
                    root=root,
                    preamble=params.get("preamble"),
                    headroom=tightened,
                    plan_cache=plan_cache,
                ),
            )
            if first_new is not None:
                resplits += 1
                if wanted == part_id:
                    wanted = first_new
            else:
                raise lanes.RowOverBudgetError(
                    f"part {part_id!r} composes over the byte cap after {tried} "
                    f"headroom reductions to the {_HEADROOM_FLOOR} floor: {exc}"
                ) from exc
            continue
        break

    _write_lane_map(map_path, lane_map)
    not_ready = [
        {"part": p, "waiting_on": _waiting_on(lane_map, dispositions, p)}
        for p in sorted(parts_by_id)
        if p not in ready
    ]
    for item in not_ready:
        print(
            f"dispatch.emit: part {item['part']} not ready, waiting on {item['waiting_on']}",
            file=sys.stderr,
        )
    return {
        "ok": all(e["ok"] for e in emitted.values()),
        "lane_map": map_path.relative_to(root).as_posix(),
        "lane_map_pinned": pinned,
        "part_resplits": resplits,
        "parts": list(emitted.values()),
        "skipped_closed_parts": skipped,
        "not_ready": not_ready,
        "fire_args": {"repoRoot": Path(repo_root or root).as_posix()},
    }


def _served_ask_receipt_extras(
    sizing_path: object, sizing_doc: Optional[dict], pm_turn_recorded: Optional[int]
) -> dict:
    """Receipt extras naming the sizing a run serves and the ask rows it owes.

    With a sizing: ``sizing_path`` as given, ``serves.ask_rows`` the requirement_register row ids
    whose status is not ``met`` and whose origin (``origin``, else ``anchor``) is ``ask`` or
    ``relayed``, ``serves.pm_turn`` the first such row's ``pm_turn`` (null for a relayed row).
    Without one (a raw ask): no ``sizing_path``, ``serves`` empty with the recorded PM turn.
    """
    if not sizing_path:
        return {"serves": {"ask_rows": [], "pm_turn": pm_turn_recorded}}
    register = (sizing_doc or {}).get("requirement_register")
    rows = register.get("rows") if isinstance(register, dict) else None
    served = [
        r for r in (rows if isinstance(rows, list) else [])
        if isinstance(r, dict) and r.get("id")
        and str(r.get("status") or "") != "met"
        and str(r.get("origin") or r.get("anchor") or "") in ("ask", "relayed")
    ]
    turn = served[0].get("pm_turn") if served else None
    return {
        "sizing_path": str(sizing_path),
        "serves": {"ask_rows": [str(r["id"]) for r in served], "pm_turn": turn},
    }


def _read_baton_ids(root: Path, baton: Optional[str], deliverable_id: Optional[str]) -> Optional[dict]:
    """`{"path", "deliverable_id"}` read in-process from an existing baton, or None when neither
    flag is given. Refuses a missing file, a null id, or a `deliverable_id` the baton disagrees with."""
    from coordinator_core.frontmatter.primitives import read_fm_field_unquoted, split_frontmatter
    from coordinator_core.ops.dispatch_emit.sizing_fire import SizingFireRefused

    if baton is None and deliverable_id is None:
        return None
    if baton is None:
        raise SizingFireRefused(["--deliverable-id needs --baton"])
    rel = str(baton).replace("\\", "/")
    prefix = Path(home_dir("", "handoffs")).as_posix() + "/"
    if not rel.startswith(prefix) or ".." in rel.split("/"):
        raise SizingFireRefused([f"baton must be repo-relative under {prefix}: {rel}"])
    target = Path(root) / rel
    if not target.is_file():
        from coordinator_core.ops.dispatch_emit.sizing_fire import RESUME_PIN_RUN_ID

        pin_run = RESUME_PIN_RUN_ID.get()
        pinned = _run_pins.resolve(Path(root), pin_run, rel) if pin_run else None
        if pinned is None:
            raise SizingFireRefused([f"baton not found on disk: {rel}"])
        target = pinned
    split = split_frontmatter(target.read_text(encoding="utf-8"))
    fm = split.fm_text if split else ""
    handoff_id = read_fm_field_unquoted(fm, "handoff_id")
    baton_dlv = read_fm_field_unquoted(fm, "deliverable_id")
    if not handoff_id or handoff_id == "null":
        raise SizingFireRefused([f"baton {rel} carries no handoff_id"])
    if not baton_dlv or baton_dlv == "null":
        raise SizingFireRefused([f"baton {rel} carries a null deliverable_id"])
    if deliverable_id is not None and deliverable_id != baton_dlv:
        raise SizingFireRefused(
            [f"--deliverable-id {deliverable_id!r} differs from baton {rel}'s {baton_dlv!r}"]
        )
    return {"path": rel, "deliverable_id": baton_dlv}


_BATON_REQUIRED_SECTIONS = (
    "## Specification",
    "## Reference materials (read first)",
    "## Acceptance criteria",
)


def _empty_baton_sections(path: Path) -> list:
    """Required baton sections with no non-whitespace before the next ``## `` heading."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    bodies: dict = {}
    current = None
    for line in text.splitlines():
        if line.startswith("## "):
            current = line.strip()
            bodies.setdefault(current, [])
        elif current is not None:
            bodies[current].append(line)
    return [h for h in _BATON_REQUIRED_SECTIONS if h in bodies and not "".join(bodies[h]).strip()]


def _resolve_plan_blitz_args(sizing_abs: Optional[str], chatty_run_id: Optional[str] = None) -> dict:
    """planBlitz launch args for an emit whose script carries a planBlitz branch.

    Raises ``SizingFireRefused`` when provisionSidecarCli is unresolved: plan-blitz refuses
    every baton without it, so a script emitted here would halt every M+ run with "no ready
    plan". Fail at emit, never later.
    """
    from coordinator_core.ops.dispatch_emit import plan_blitz_args
    from coordinator_core.ops.dispatch_emit.sizing_fire import SizingFireRefused
    from coordinator_core.warm.caller_context import resolve_caller_context

    plugin_root = resolve_caller_context().plugin_root
    args = plan_blitz_args.resolve(
        plugin_root=Path(plugin_root) if plugin_root else None,
        engine_root=Path(__file__).resolve().parents[3],
        sizing_abs=sizing_abs,
        chatty_run_id=chatty_run_id,
    )
    if not args.get("provisionSidecarCli"):
        raise SizingFireRefused(
            [
                "provisionSidecarCli unresolved: no provision-sidecar launcher under the "
                "settings home, on PATH, or at <engine>/coordinator/bin/provision-sidecar.py; "
                "plan-blitz would refuse every baton. Install the coordinator settings home "
                "or set COORDINATOR_SETTINGS_HOME, then re-emit."
            ]
        )
    return args


_dispatch_emit.__doc__ = _dispatch_emit_body.__doc__


def _writes_needing_cross_repo_check(writes: list, root: Path) -> list:
    """``writes`` minus the plain relative paths whose first segment already proved not to name a
    sibling repo: that verdict is per segment, so one probe answers a recorded footprint of
    thousands of paths under one directory. Absolute, drive-lettered, dotted and ``..`` paths and
    every path of a flagged segment pass through for the full check."""
    from coordinator_core.ops.dispatch_emit.cross_repo_write_refusal import paths_outside_repo_root

    clear: set[str] = set()
    out: list = []
    for p in writes:
        parts = p.replace("\\", "/").split("/") if isinstance(p, str) else ()
        seg = parts[0] if parts else ""
        plain = bool(seg) and ":" not in seg and seg not in (".", "..") and ".." not in parts
        if plain and seg in clear:
            continue
        if plain and not paths_outside_repo_root([p], root):
            clear.add(seg)
            continue
        out.append(p)
    return out


def _merge_scoped_writes(root: Path, writes: list) -> list:
    """``writes`` narrowed to what a live merge leaves the ask owning (unchanged when no merge is in progress).

    A merge that leaves no owned path, or git failing to answer, is a ``SizingFireRefused``."""
    from coordinator_core.ops.dispatch_emit.merge_ask_scope import MergeOverlapEmpty, merge_overlap_writes
    from coordinator_core.ops.dispatch_emit.sizing_fire import SizingFireRefused

    try:
        return merge_overlap_writes(Path(root), writes)
    except (MergeOverlapEmpty, RuntimeError) as exc:
        raise SizingFireRefused([str(exc)]) from exc


def _gate_sizing_at_emit(
    root: Path,
    sizing_rel: str,
    writes: list,
    baton: Optional[dict] = None,
    cross_repo_approved: bool = False,
) -> dict:
    """Run the in-run gate and the footprint check before any script is composed.

    Returns ``plan_blitz_args``, ``writes``, ``batons`` and ``uncommitted`` for the emit, plus
    ``baton`` and ``accept_pending`` when they apply; raises ``SizingFireRefused`` on any halt.
    A ``touchpoint`` halt on a sizing whose mode is in ``APM_ADMISSIBLE_MODES``, or whose route and
    size skip sizing acceptance (``sizing_acceptance_skipped``), is non-fatal:
    the script embeds the accept phase and re-gates in-run. In-process only; ``uncommitted``
    is derived from whether the sizing already named a baton, never from git.
    """
    from coordinator_core.ops.dispatch_emit.ask_gate import RUN_TIME_FOOTPRINT_PLACEHOLDER, gate
    from types import SimpleNamespace

    from coordinator_core.ops.dispatch_emit.ask_contract import HALT_TOUCHPOINT
    from coordinator_core.ops.dispatch_emit.cross_repo_write_refusal import CrossRepoWriteError, check_cross_repo_writes
    from coordinator_core.ops.dispatch_emit.sizing_fire import (
        ARM_M_PLUS,
        ARM_ROADMAP,
        SizingFireRefused,
        SizingHandBack,
        load_sizing_effective,
        resolve_arm,
    )
    from coordinator_core.ops.sizing_acceptance import APM_ADMISSIBLE_MODES, sizing_acceptance_skipped

    if not writes:
        from coordinator_core.ops.dispatch_emit.sizing_xs_mint import recorded_xs_writes

        writes = recorded_xs_writes(Path(root), sizing_rel)
    else:
        writes = _merge_scoped_writes(Path(root), writes)
    try:
        to_check = _writes_needing_cross_repo_check(writes, Path(root))
        check_cross_repo_writes(
            [SimpleNamespace(id="--writes", writes=to_check, writes_under=())],
            Path(root), approved=cross_repo_approved,
        )
    except CrossRepoWriteError as exc:
        raise SizingFireRefused([str(exc)]) from exc
    sizing = load_sizing_effective(root, sizing_rel)
    had_baton = bool(sizing.get("baton"))
    # An XS footprint is authored at run time when --writes is absent; the gate's
    # "XS needs writes" check re-runs in-run against the seeded set.
    verdict = gate(
        root,
        sizing_rel,
        writes=writes or [RUN_TIME_FOOTPRINT_PLACEHOLDER],
        baton=baton["path"] if baton else None,
    )
    accept_pending = False
    if (
        verdict.halt is not None
        and verdict.halt.get("kind") == HALT_TOUCHPOINT
        and (
            sizing.get("interaction_mode") in APM_ADMISSIBLE_MODES
            or sizing_acceptance_skipped(
                sizing.get("route"), (sizing.get("estimate") or {}).get("tshirt")
            )
        )
    ):
        accept_pending = True
        verdict = replace(verdict, arm=resolve_arm(sizing), halt=None)
    if verdict.halt is not None:
        halt = verdict.halt
        if halt.get("handback"):
            raise SizingHandBack(halt["handback"])
        line =f"{halt['kind']}: {halt['reason']}"
        if halt.get("touchpoint"):
            line += f" — run: {halt['touchpoint']}"
        elif halt.get("fire"):
            line += f" — run: {halt['fire'][0]}"
        raise SizingFireRefused([line], locations=halt.get("locations"))
    minted = verdict.baton or baton
    if minted:
        empty = _empty_baton_sections(Path(root) / minted["path"])
        if empty:
            raise SizingFireRefused([f"baton {minted['path']} has empty sections: {', '.join(empty)}"])
    out: dict = {"writes": writes, "batons": [], "uncommitted": []}
    if baton:
        out["baton"] = baton
    if accept_pending:
        out["accept_pending"] = True
    if verdict.arm in (ARM_M_PLUS, ARM_ROADMAP):
        out["plan_blitz_args"] = _resolve_plan_blitz_args((Path(root) / sizing_rel).as_posix())
        if verdict.baton:
            baton_path = verdict.baton["path"]
            out["batons"] = [baton_path]
            out["uncommitted"] = [] if had_baton else [baton_path, sizing_rel]
        elif accept_pending and baton:
            out["batons"] = [baton["path"]]
    return out


def _pin_run_records(root: Path, run_id: str, sizing_rel: Optional[str], baton: Optional[dict]) -> dict:
    """Pin the run's sizing, cited plan and handoff baton into its record; `{kind: {"rel", "path"}}` of what the record holds, `path` repo-relative.

    Never raises: a record that cannot be pinned leaves the run as it was. A source the tree no longer holds
    keeps its earlier pin."""
    if not sizing_rel:
        return {}
    from coordinator_core.ops.dispatch_emit.sizing_fire import SizingFireRefused, load_sizing, resolve_plan_edge

    try:
        sizing = load_sizing(root, sizing_rel, run_id=run_id)
    except (SizingFireRefused, OSError):
        sizing = {}
    edge = sizing.get("plan")
    handoff = baton["path"] if baton else sizing.get("baton")
    try:
        held = _run_pins.pin(root, run_id, {
            "sizing": sizing_rel,
            "plan": resolve_plan_edge(root, edge) if isinstance(edge, str) and edge.strip() else None,
            "handoff": handoff if isinstance(handoff, str) else None,
        })
    except (OSError, ValueError):
        return {}
    out: dict = {}
    for kind, entry in held.items():
        try:
            shown = Path(entry["path"]).relative_to(root).as_posix()
        except ValueError:
            shown = Path(entry["path"]).as_posix()
        out[kind] = {"rel": entry["rel"], "path": shown}
    return out


def _repoint_fire_holds(root: Path, batons: "list[str]", script: Path) -> None:
    """Point each reused baton's fire hold at this emission's receipt, the canonical one.

    The lobby's earlier emit stamped the hold citing a script that will now never fire.
    """
    from coordinator_core.roadmap.blitz_land import repoint_fire_hold

    receipt = script.with_name(script.name + ".emitted.json")
    try:
        cite = receipt.resolve().relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        return
    for baton in batons:
        repoint_fire_hold(Path(root), baton, cite)


def _ue_run_block_refusal(params: dict, repo_root: Optional[Path]) -> Optional[str]:
    """The run-block refusal for the repo this emit composes for (`target_root`, else the request root, else the
    `.git` ancestor of the plan, sizing or inventory path), or None. Never the engine's own checkout."""
    from coordinator_core.ops.dispatch_emit import ue_mandatory_belt

    target = params.get("target_root") or repo_root
    if not target:
        for value in (aliased_param(params, "plan_path", "plan"), params.get("sizing_path"), params.get("from_sizing"), params.get("inventory_path")):
            if isinstance(value, str) and value.strip():
                target = _repo_root_for_plan(value)
                break
    if not target:
        return None
    return ue_mandatory_belt.run_block_refusal(target)


def _sizing_root(params: dict, repo_root: Optional[Path], sizing_path: str) -> Path:
    """Repo root a ``sizing_path`` resolves against: the request root, an explicit
    ``target_root``, or the ``.git`` ancestor of the sizing file."""
    if repo_root is not None:
        return Path(repo_root)
    if params.get("target_root"):
        return Path(params["target_root"])
    found = _repo_root_for_plan(sizing_path)
    if found is None:
        raise ValueError(
            f"dispatch.emit sizing_path {sizing_path!r} has no .git ancestor; "
            "pass target_root"
        )
    return found
