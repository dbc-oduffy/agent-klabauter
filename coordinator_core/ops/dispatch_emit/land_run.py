"""``dispatch.land_run``: land a run's product and its run record in one scoped commit.

``land_run`` is the successor of the run-end commit op. The landing set is closed, in three kinds:
(i) the declared writes of every credited row that differ from HEAD, with the files a row's own report
claims under its declared prefix; (ii) ``run_artifacts.candidate_paths`` (the run's record dir and what
it authored); (iii) the record dirs of superseded predecessor runs; (iv) a product file in the run's stored
review-prep whole diff (``reviewed_sha256``) that no credited row declares, a pure-shrink edit included,
which passes the same holds as a declared path and is otherwise named in ``withheld``. Nothing else
enters: no tree scan, no prefix expansion, no peer's dirt. Differences from HEAD are read in process from the object store,
and the commit is ``git.commit.commit_paths`` (zero spawns, a CAS ref move).

A credited row's changed declared path either lands or is named: a peer-held, never-commit,
sibling-repo or EM-withheld path stays out of the commit, rides a ``Row-Unlanded: <row> <path> <reason>``
trailer and the reply's ``stranded``. Such a row is not in ``Lands-Chunks:`` and stays open. A path a
senior live run merely declares does not hold a path this run's own ``checkpoint(wave N)`` commit
already landed; a live write claim of another session still holds it. Every held path is named in the
reply's ``peer_held_left``. Under a requirements ledger, a credited row's path a live sibling holds
refuses the landing (``shared-path-sibling-held``); any other withheld credited path clears the
``ledger_met`` observation and the reply names it in ``ledger_withheld_product``.

Everything that can run after the commit is queued to the close job (``close_background``): the review
stamp, coded stamp, implemented flip, sizing ship, cascade, completion entry, baton ship and ledger
writeback. The reply reports those legs ``deferred``/``queued``; ``usage.json`` is stamped here because
``sibling_hold`` reads it at HEAD as the landed marker.

Negative spec: the expectation on the run's own record-named run-artifact paths is dropped through
``run_artifact_ownership.OwnArtifacts.drop_expectations`` and the paths are re-read at commit, named in
``run_artifacts.reread``; the delivery note is never in the expectation here (excluded from the recorded
fingerprints), so it is re-read like the terminal commit's, which keeps its own declared hash. A path
``process_artifact_policy`` withholds (foreign repo, non-coordinator host) is dropped from the landing
set and reported in ``run_artifacts.withheld``; it is never staged and never carries an expectation.

Other record modes (halted, grind, fanout) are lazily imported from ``land_run_contract.MODE_MODULES``.
``landed_on_head`` and ``already_landed_reply`` are public: the mode modules and callers share them.

DR-208 five-question affirmation (MUTATING):
  1. Writes, deletes, or reorders any state file, queue, or git object?   YES. The commit writes git
     objects and moves the branch ref; the run token and sibling status files change.
  2. Writes into rag's relational store?                                  No.
  3. Opens any file for write (including sentinel creation)?              YES. usage.json, the
     completion receipts, the review record and the close-job record.
  4. Mutates shared mutable state outside its own module?                 YES. The landed commit is
     read by every later dispatch against this repo.
  5. Persistent state changes observable across process boundaries?      YES. The sha, the ref move
     and the close-job record persist across the box.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import shlex
import time
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Callable, Collection, Iterable, Mapping, Optional, Sequence

from coordinator_core.git.machine_local_paths import machine_local_paths
from coordinator_core import ipc as _ipc
from coordinator_core.ipc import register_op
from coordinator_core.ops._path_guard import contained_path, safe_id
from coordinator_core.ops.dispatch_emit import land_run_contract as contract
from coordinator_core.ops.dispatch_emit.pre_halt_ancestry import EMPTY_STAGE_RESUME_FIELD
from coordinator_core.ops.dispatch_emit.ask_contract import (
    LEG_FOOTPRINT_FILE,
    OUTSIDE_ROW_FOOTPRINT,
    RECORD_DIR_ROOT,
    RESUME_LEDGER_EM_DISCHARGED_FIELD,
    RUN_DIR_ROOT,
    TERMINAL_RESUME_LEDGER_PARAM,
    measured_rev_record_path,
    read_run_outcome,
    record_dir,
    UNCHANGED_SINCE_HALT_REASON,
    write_run_outcome,
)
from coordinator_core.ops.dispatch_emit.grind_commit_contract import ALREADY_LANDED_KEY
from coordinator_core.ops.dispatch_emit.halt_gap_reverify_closure import closed_by_reverify
from coordinator_core.ops.dispatch_emit.halted_run_route import halted_refusal, route_suffix
from coordinator_core.ops.dispatch_emit.release_halted_path import _release_suffix
from coordinator_core.ops.dispatch_emit.ledger_recovery import (
    RECOVERY_RECORD_PARAM, RECOVERY_WITHHELD_PARAM, _posix as _norm_rel, persist_engine_record,
)
from coordinator_core.ops.dispatch_emit.refire_inherited_scope import (
    ORIGIN_PREDECESSOR_WITHHELD,
    inherited_scope,
    withheld_of as _withheld_of,
)
from coordinator_core.ops.dispatch_emit import (
    land_byte_gate, land_deadline, land_leg_record, landing_halted_view, review_floor, row_returns,
)
from coordinator_core.ops.dispatch_emit import (
    agent_route, credit_gate, edit_guarded, requirements_ledger, run_artifacts, run_token, upstream_behind,
)
from coordinator_core.ops.dispatch_emit.commit_request import MARKER_PREFIX, PREFIX_CLAIM_LABEL
from coordinator_core.ops.dispatch_emit.request_validation import Field, validate_params
from coordinator_core.ops.dispatch_emit.row_returns import CONSUMED_RETURNS_PARAM
from coordinator_core.ops import ceremony as _ceremony  # noqa: F401 -- loaded at engine load, not mid-land
from coordinator_core.ops.review_mint.wave_bookkeeping import bookkeep_wave, landing_run_diff
from coordinator_core.ops.workflow_fire.finalizer import review_owner as _review_owner

_PARAM_FIELDS = (
    Field("script_path", "nonempty_str", required=True),
    Field("incomplete_chunks", "str_list", required=True),
    Field("landed_chunks", "str_list"),
    Field("inline_review", "dict"),
    Field("task_output_path", "nonempty_str"),
    Field("plan_path", "nonempty_str"),
    Field("falsifier_broken", "list"),
    Field("held", "list"),
    Field("release_held", "list"),
    Field("withhold_paths", "list"),
    Field("run_id", "nonempty_str"),
    Field("run_token", "nonempty_str"),
    Field("ledger_verdict", "dict"),
    Field(RECOVERY_WITHHELD_PARAM, "str_list"),
    Field(RECOVERY_RECORD_PARAM, "dict"),
    Field(TERMINAL_RESUME_LEDGER_PARAM, "dict"),
    Field(CONSUMED_RETURNS_PARAM, "dict"),
    Field("doc_paths", "str_list"),
    Field("allow_empty", "bool"),
    Field("declared_reverts", "str_list"),
)

_SHA40 = re.compile(r"[0-9a-f]{40}")
_FILTERED = "?"
_PYTEST_NODE = re.compile(r"[\w./-]+\.py::[\w.\[\]-]+(?:::[\w.\[\]-]+)*")
_UNDONE_CAP = 400
_EVIDENCE_SUFFIX = ".evidence.yaml"
_CLOSE_JOB_WINDOW_MINUTES = 5
_USAGE_FILE = "usage.json"

#: A corpus the run machinery itself writes: a declared write into it is process state, not product.
_PROCESS_STATE_CORPORA = frozenset({"sizings", "warp", "handoffs", "apm-rulings", "queue-grind"})

#: Artifact classes the product landing carries; ``plan`` and ``baton`` only for a manifest (ask) run.
_PRODUCT_ARTIFACT_CLASSES = frozenset({
    "record-dir", "evidence-sidecar", "seam-sidecar", "slice-sizing", "superseded-record",
    "docs-stage", "delivery-note", "sizing",
})
_ASK_ARTIFACT_CLASSES = frozenset({"plan", "baton"})

#: Refusals raised before the run's incomplete set is known: ``stranded`` would read ``{}``.
_STRANDED_UNKNOWN_REFUSALS = frozenset({"missing-run-outcome", "unreviewed"})

_STATUS_FIELD = r'^[ \t>#-]*"?[*_`]{0,2}status[*_`]{0,2}[ \t]*:[ \t]*[*_`]{0,2}[ \t]*'
_DELIVERED_REPORT_RE = re.compile(
    r'^\s*"?[*_`]{0,2}DONE(?:_WITH_CONCERNS)?[*_`]{0,2}:|<exit-status>DONE</exit-status>'
    rf'|(?i:{_STATUS_FIELD}DONE(?:_WITH_CONCERNS)?\b)',
    re.MULTILINE,
)
_UNDELIVERED_REPORT_RE = re.compile(
    r'^\s*"?[*_`]{0,2}(?:PARTIAL|BLOCKED)[*_`]{0,2}:|<exit-status>(?:PARTIAL|BLOCKED)</exit-status>'
    rf'|(?i:{_STATUS_FIELD}(?:PARTIAL|BLOCKED)\b)',
    re.MULTILINE,
)
_PARTIAL_REPORT_RE = re.compile(
    r'^\s*"?[*_`]{0,2}PARTIAL[*_`]{0,2}:|<exit-status>PARTIAL</exit-status>'
    rf'|(?i:{_STATUS_FIELD}PARTIAL\b)',
    re.MULTILINE,
)
_BLOCKED_REPORT_RE = re.compile(
    r'^\s*"?[*_`]{0,2}BLOCKED[*_`]{0,2}:|<exit-status>BLOCKED</exit-status>'
    rf'|(?i:{_STATUS_FIELD}BLOCKED\b)',
    re.MULTILINE,
)
_UNDONE_LINE_RE = re.compile(r"^\s*[-*]?\s*[*_`]{0,2}(?:not done|undone|remaining)", re.IGNORECASE)
_CAUSE_HEADING_RE = re.compile(r"^#{1,6}\s+.*\b(?:why|cause|blocker|blocked|reason)\b", re.IGNORECASE)
_KIND_FIELD = re.compile(r"^(derived_from|scope_mode)[ \t]*:[ \t]*(.*?)[ \t]*$", re.M)
_SIZING_OBJECT_RESOLUTION = re.compile(r"^[0-9a-f]{7,64}$")


#: The first leg checked in the product landing; a halt on it means nothing started or committed.
SCRIPT_READ_LEG = "land_run.script_read"


SUBJECT_DECLARED_UNATTRIBUTED = "subject-declared-write-unattributed"
DECLARED_WRITE_UNATTRIBUTED = "declared-write-unattributed"


def _revise_widened_writes(run_dir: Optional[Path]) -> list:
    """The paths `workflow.revise` added to the run's writes (its widen record), forward-slash; [] when
    the run has no record dir or the record does not read."""
    if run_dir is None:
        return []
    try:
        from coordinator_core.ops.dispatch_emit import in_run_widen

        return [p.replace("\\", "/") for p in in_run_widen.widened_paths(run_dir)]
    except Exception:  # noqa: BLE001 -- no readable record: no widened write to hold
        return []


def _widened_bytes_attributed(root: Path, run_id: Optional[str], rel: str) -> bool:
    """True when the run's write print of `rel` is the bytes now in the tree."""
    from coordinator_core.ops.dispatch_emit import kept_work, run_write_prints

    if not run_id:
        return False
    printed = (run_write_prints.read(root, run_id) or {}).get(rel)
    return printed is not None and printed == kept_work.fingerprint(root, rel)


POST_LAND_TEST_FILE_CAP = 8
POST_LAND_TEST_TIMEOUT_S = 90.0


def _run_post_land_pytest(root: Path, tests: Sequence[str]) -> tuple:
    """Runs `tests` once under `root` with the land's tier deselection: `(returncode, output tail)`, or
    `(None, reason)` when pytest could not run or outran `POST_LAND_TEST_TIMEOUT_S`."""
    import subprocess
    import sys

    from coordinator_core.testing.nested_session_guard import guarded_child_env
    from coordinator_core.win_portability import no_console_creationflags

    try:
        from coordinator_core.ops.dispatch_emit.clean_overlay_verify import tier_marker_expr

        expr = tier_marker_expr(root)
        marker = ["-m", expr] if expr else []
    except Exception:  # noqa: BLE001 -- no tier expression: run unfiltered
        marker = []
    argv = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *marker, *tests]
    try:
        proc = subprocess.run(
            argv, cwd=str(root), capture_output=True, text=True, timeout=POST_LAND_TEST_TIMEOUT_S,
            env=guarded_child_env(os.environ, root),
            **no_console_creationflags(),
        )
    except subprocess.TimeoutExpired:
        return None, f"timed out after {POST_LAND_TEST_TIMEOUT_S:.0f}s"
    except OSError as exc:
        return None, f"could not spawn pytest: {exc}"
    return proc.returncode, (proc.stdout or "")[-600:]


def _post_land_scoped_tests(
    root: Path, run_id: str, plan_rel: Optional[str], sha: str, paths: Sequence[str],
    runner: Optional[Callable] = None,
) -> dict:
    """Runs the landed test files (at most `POST_LAND_TEST_FILE_CAP`) in the land call, the tree carrying
    the landed bytes: `{status: passed}` on a green run, `{status: red, red_head: True}` on a red one.
    A run that did not give a verdict (no spawn, timeout, over the cap) opens the owed
    `post-land-scoped-tests` leg instead and reads `status: owed`. `{}` when the landing carries no test
    file; never raises. `runner(root, tests) -> (returncode | None, text)` replaces the real pytest run."""
    tests = sorted(
        p for p in paths
        if p.endswith(".py") and Path(p).name.startswith("test_") and (root / p).is_file()
    )
    if not tests:
        return {}
    item: dict = {"sha": sha, "files": tests, "command": "pytest " + shlex.join(tests)}
    code, text = None, f"{len(tests)} test files exceed the in-call cap of {POST_LAND_TEST_FILE_CAP}"
    if len(tests) <= POST_LAND_TEST_FILE_CAP:
        try:
            code, text = (runner or _run_post_land_pytest)(root, tests)
        except Exception as exc:  # noqa: BLE001 -- the landing stands; an unrun check stays owed
            code, text = None, f"runner failed: {exc}"
    if code == 0:
        item["status"] = "passed"
        return item
    if code is None:
        item["status"] = "owed"
        item["reason"] = text
    else:
        item.update(status="red", red_head=True, returncode=code, tail=text)
    try:
        from coordinator_core.ops.dispatch_emit import owed_leg_queue

        detail = (
            f"landed tests red at {sha} (rc {code}): a red HEAD" if code is not None
            else f"run the landed tests at {sha}; a red result is a red HEAD ({text})"
        )
        owed_leg_queue.write_owed_legs(root, run_id, plan_rel or "", [{
            "id": "post-land-scoped-tests", "reason": "post-land-scoped-tests", "kind": "post_land_scoped_tests",
            "recheck": item["command"], "detail": detail,
        }])
    except Exception:  # noqa: BLE001 -- the landing stands; the reply still names the check
        pass
    return item


def _error(message: str, **extra: object) -> dict:
    return {"committed": False, "sha": None, "error": message, **extra}


TEST_LEG_AGENT_TYPE = "dispatch.test_leg"


def test_leg_failure(inline_review: object) -> Optional[str]:
    """``"<agent_type> <reason>"`` of the first ``wave_not_run`` entry the test leg left (no review
    returned, rejected or skipped); None when the test leg produced a review or the review is absent."""
    entries = inline_review.get("wave_not_run") if isinstance(inline_review, dict) else None
    for entry in entries if isinstance(entries, list) else ():
        if isinstance(entry, dict) and entry.get("agent_type") == TEST_LEG_AGENT_TYPE:
            return f"{TEST_LEG_AGENT_TYPE} {entry.get('reason') or 'did not run'}"
    return None


_STALE_MEASURE_PREFIXES = ("measured-rev-drift", "measure_unavailable")


def test_leg_superseded_by_reverify(reason: str, inline_review: object) -> bool:
    """True when ``reason`` is a ``measured-rev-drift`` or ``measure_unavailable`` reason, the test leg left
    no review, and the run's re-verify record reads pass with nothing red: the re-verify is then the
    measurement and the stale or unknown hash needs no refusal. Without a green re-verify the leg
    failure stays the ``test-infra`` refusal."""
    return (
        isinstance(inline_review, dict)
        and test_leg_failure(inline_review) is not None
        and reason.startswith(_STALE_MEASURE_PREFIXES)
        and _reverify_passed(inline_review.get("reverify"))
    )


def remeasure_stale_gap(reason: str, inline_review: object, run_dir: Path, root: Path) -> Optional[str]:
    """When the only gap is a stale measurement (the test leg left no review and ``reason`` is a
    ``measured-rev-drift`` / ``measure_unavailable`` one), re-measure in-process: None when the paths now
    measure clean, else the surviving reason. Any other ``reason`` comes back unchanged."""
    if test_leg_failure(inline_review) is None or not reason.startswith(_STALE_MEASURE_PREFIXES):
        return reason
    from coordinator_core.ops.dispatch_emit import measured_rev

    return measured_rev.remeasure_reason(run_dir, root)


def test_infra_refusal(reason: str, inline_review: object) -> Optional[dict]:
    """A ``refused="test-infra"`` refusal (no ledger failures) when ``reason`` is a ``measured-rev-drift``
    reason and the test leg left no review: the stale measurement is the leg's failure, and the remedy is
    re-arming ``dispatch.test_leg``. None for an unreadable-record reason or a leg that ran."""
    leg_failure = test_leg_failure(inline_review)
    if not leg_failure or not reason.startswith(_STALE_MEASURE_PREFIXES):
        return None
    from coordinator_core.ops.dispatch_emit import measured_rev

    overlap = measured_rev.parse_live_overlap(reason)
    if overlap:
        return _error(
            f"test-leg-error: {leg_failure}; {reason}; a live peer run also writes the path, so the file is "
            "mid-write, not a stale measurement. Re-arm once that run ends or its rows land",
            refused="test-infra",
            test_infra={"leg": leg_failure, "reason": reason, "rearm": TEST_LEG_AGENT_TYPE, "live_overlap": overlap},
        )
    return _error(
        f"test-leg-error: {leg_failure}; {reason}; the measurement is stale, not the requirement. "
        f"Re-arm {TEST_LEG_AGENT_TYPE} and re-run the ledger check",
        refused="test-infra",
        test_infra={"leg": leg_failure, "reason": reason, "rearm": TEST_LEG_AGENT_TYPE},
    )


#: ``cause`` a refusal carries when the test leg itself failed (no review returned): an infrastructure
#: fault with a retry path, never a verdict on a requirement.
TEST_LEG_INFRA_CAUSE = "test_leg_infra"
TEST_LEG_INFRA_RETRY = (
    "the test leg returned no review, so the measurement is stale and no requirement is judged unmet. "
    "Re-run the review stage's test leg (re-fire the run's review-only emit) and land again"
)


def leg_stale_met_failures(
    items: object, reason: str, inline_review: object, resume: object = None
) -> list:
    """``[{id, reason}]`` (plus ``cause`` when the test leg left no review) of the ``met`` ``items`` a
    drifted measurement stales. When the test leg left no review, a ``met`` item an EM-performed row
    discharged (``_em_discharged_rows``) stands on that discharge, not on the lost measurement, so it
    is not staled. No I/O."""
    rows = [i for i in (items if isinstance(items, list) else []) if isinstance(i, dict)]
    leg = test_leg_failure(inline_review) is not None
    exempt = _em_discharged_rows(resume, rows) if leg else frozenset()
    cause = {"cause": TEST_LEG_INFRA_CAUSE} if leg else {}
    return [
        {"id": i.get("id"), "reason": reason, **cause}
        for i in rows
        if i.get("status") == "met" and str(i.get("id")) not in exempt
    ]


def held_revision_refusal(root: Path, ledger: object, run_dir: Path) -> Optional[dict]:
    """Refusal (``refused="held-revision-unconsumed"``) when a ``workflow.revise`` held for the
    ledger's sizing was never folded into the run; else None. One indexed read, shared by both commit gates."""
    from coordinator_core.ops.dispatch_emit import held_revisions

    sizing_rel = getattr(ledger, "sizing_rel", None)
    if not sizing_rel:
        return None
    held = held_revisions.unconsumed(root, sizing_rel, run_dir.name)
    if not held:
        return None
    names = ", ".join(f"{h.get('id')} (run {h.get('run_id')}, {h.get('at')})" for h in held)
    return _error(
        f"held revision unconsumed for {sizing_rel}: {names}. Re-fire the sizing so bind folds it",
        refused="held-revision-unconsumed",
        held=[{"id": h.get("id"), "run_id": h.get("run_id"), "at": h.get("at")} for h in held],
    )


def _untracked_chunk_paths(root: Path, request: object) -> list:
    """Paths, tracked at HEAD and present on disk, of each commit-request chunk whose plan spine row's
    acceptance asks ``untracked`` (``hunk_stage.asks_untracked``): the landing removes them from the
    index and never stages a blob. Empty when no plan is named; None when the plan's spine cannot be read
    (the caller refuses rather than stage a blob for a row that may ask ``untracked``)."""
    from coordinator_core.ops.dispatch_emit import untrack_rows

    text = _read_rel(root, getattr(request, "plan_path", None))
    return untrack_rows.untrack_row_paths(root, text, getattr(request, "chunks", ()))


def _read_rel(root: Path, rel: Optional[str]) -> Optional[str]:
    """Text of ``root/rel`` when it resolves under ``root``, else None."""
    if not rel:
        return None
    target = contained_path(root / rel, [root])
    if target is None:
        return None
    try:
        return target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


# ---- the handler ------------------------------------------------------------------------------


from coordinator_core.ops.workflow_fire.finalizer import terminal_action as _private_terminal_action


@register_op("dispatch.land_run")
@_private_terminal_action('dispatch.land_run')
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """Land a run's product and record in one scoped commit; reply keys are ``REPLY_KEYS``. A joint call replies at once with a receipt (``joint-land-started``) and lands in a detached worker.

    Product mode params: ``script_path``, ``incomplete_chunks`` and ``inline_review`` (or a
    ``task_output_path`` supplying them), plus ``run_id``/``run_token``, ``ledger_verdict``,
    ``resume_ledger``, ``landed_chunks``, ``held``, ``doc_paths``, ``declared_reverts``,
    ``allow_empty``, ``session_id``. A call carrying ``halted_by``, ``fanout`` or ``grind`` is one of
    the record modes. A repeat call whose first call landed answers ``already_landed``.
    """
    from coordinator_core.git.call_io_scope import call_io_scope
    from coordinator_core.git.git_state import index_read_cache_scope
    from coordinator_core.ops.dispatch_emit.land_run_refusal_shape import ensure_fact_and_next

    with call_io_scope(), index_read_cache_scope():
        return ensure_fact_and_next(_dispatch(params, repo_root), params)


def _stamp_withheld_prints(root: Path, reply: object) -> None:
    """Halted mode stamps ``run_artifacts.withheld`` without ``WITHHELD_PRINTS_FILE``; write it so a
    later run of the same sizing credits those paths (``predecessor_withheld`` credits only printed
    ones). The file lands with the record's next commit, not this halt's."""
    if not isinstance(reply, dict) or reply.get("committed") is not True:
        return
    withheld, record_dir_rel = reply.get("withheld"), reply.get("record_dir")
    if isinstance(record_dir_rel, str) and record_dir_rel and (withheld is None or isinstance(withheld, dict)):
        withheld = withheld or {}
        from coordinator_core.ops.dispatch_emit.halted_record_ledger import _record_withheld_prints

        _record_withheld_prints(root, record_dir_rel, withheld, [])


def _stamp_push_state(root: Path, reply: dict) -> None:
    """Name on a committing reply whether its commit reached the owned remote.

    Sets `push_state` (the `push.state` readback dict) and `push_line` (its one-line
    summary). A readback failure never fails the landing.
    """
    try:
        from coordinator_core.ops.push_state import push_state

        state = push_state(root)
    except Exception:  # noqa: BLE001 -- a landed commit is never failed by its readback
        return
    reply["push_state"] = state
    reply["push_line"] = state.get("line")


def _gate_holder_label(params: dict) -> str:
    """The run id a landing holds the byte gate under: `params.run_id`, else the id the halted
    record carries (`halted_by.run_id`), else "" (which never re-enters a holder)."""
    run_id = params.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        halted = params.get("halted_by")
        run_id = halted.get("run_id") if isinstance(halted, dict) else None
    return run_id if isinstance(run_id, str) else ""


def _dispatch(params: dict, repo_root: Optional[Path]) -> dict:
    if repo_root is None:
        return _error(
            f"{contract.OP_NAME} requires a common_dir-keyed dispatch; repo_root (git common dir) "
            "was not supplied"
        )
    try:
        mode = contract.mode_of(params)
    except contract.ModeAmbiguous as exc:
        return _error(str(exc), refused=exc.refused)
    from coordinator_core.lifecycle import main_worktree_root

    root = main_worktree_root(repo_root)
    from coordinator_core.ops.dispatch_emit import run_cancel

    cancel_run_id = _gate_holder_label(params)
    if cancel_run_id:
        stop = run_cancel.cancelled_stop(root, cancel_run_id)
        if stop is not None:
            return _error(stop["error"], refused="cancelled", cancelled=True)
    # A halt landing is the run leaving its record in the tree; the leg budget refusing it strands
    # run state uncommitted, so only the dispatcher and server-window clamps bound it.
    budget = float("inf") if mode == "halted" else None
    try:
        from coordinator_core.ops.dispatch_emit.engine_falsifier import one_run_per_call

        with land_byte_gate.admit(root, holder_label=_gate_holder_label(params)), one_run_per_call():
            return _dispatch_admitted(mode, root, repo_root, params, budget)
    except land_byte_gate.LandGateParked as exc:
        return _gate_parked_reply(mode, params, exc)
    except land_byte_gate.LandAdmissionTimeout as exc:
        return _error(
            f"landing queued: {exc}; nothing committed, retry the landing", refused="queued",
            waited_secs=round(exc.waited_secs, 1),
        )
    except land_deadline.LandDeadlineExceeded as exc:
        return _halt_or_park(mode, root, params, exc)
    finally:
        if isinstance(params.get("run_id"), str):
            _REACH_DONE.pop(params["run_id"], None)
            _GATE_DONE.pop(params["run_id"], None)


def _gate_parked_reply(mode: str, params: dict, exc: land_byte_gate.LandGateParked) -> dict:
    """The reply for a landing the byte gate's step parked behind a live foreign holder: nothing was
    read or committed. A product landing with a run id is queued on `land_resume` after
    `GATE_RESUME_DELAY_SECS` (`queued_for_resume`); a halted-mode landing keeps the `queued` retry
    answer. No `land_leg_record` is written: waiting on another process is not a halt."""
    waited = round(exc.waited_secs, 1)
    if mode != "product":
        return _error(
            f"landing queued: {exc}; nothing committed, retry the landing", refused="queued",
            waited_secs=waited,
        )
    holder = exc.holder if isinstance(exc.holder, dict) else {}
    who = holder.get("holder") or holder.get("pid") or "unknown"
    queued = _enqueue_gate_resume(params)
    reply = _error(
        f"land byte gate held by {who} past the {land_byte_gate.GATE_STEP} step; nothing committed; "
        + (f"queued for resume behind holder {who}" if queued else f"re-send the landing once holder {who} releases"),
        refused="gate-parked", status="not-started", parked=True, step=land_byte_gate.GATE_STEP,
        holder=holder, waited_secs=waited,
    )
    if queued:
        reply["queued_for_resume"] = True
    return reply


def _enqueue_gate_resume(params: dict) -> bool:
    """Enqueue a gate-parked product landing for `GATE_RESUME_DELAY_SECS` later; True when a live,
    unexpired entry now exists. Never raises."""
    run_id = params.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        return False
    try:
        from coordinator_core.ops.dispatch_emit import land_resume

        if not land_resume.enqueue(
            None, run_id, params, land_byte_gate.GATE_STEP, land_byte_gate.GATE_RESUME_DELAY_SECS, None
        ):
            return False
        entry = land_resume.load(None, run_id)
        return entry is not None and not land_resume.expired(entry, time.time())
    except Exception:  # noqa: BLE001 -- queueing never changes the parked reply
        return False


def _dispatch_admitted(mode: str, root: Path, repo_root: Path, params: dict, budget: Optional[float]) -> dict:
    """The landing body, run while this process holds the repo's byte gate: the land clock starts here."""
    retried = False
    flagged: Optional[dict] = None
    attempt_budget = budget
    if mode == "product":
        _warm_land_imports()
    while True:
        try:
            with land_deadline.scope(budget_secs=attempt_budget):
                if mode == "halted":
                    reply = _dispatch_halted_bounded(root, repo_root, params)
                    _commit_owed_record(root, repo_root, params, reply)
                    return reply
                if mode == "product":
                    land_deadline.check("land_run.dispatch")
                reply = _dispatch_mode(mode, root, repo_root, params)
                if mode == "product" and isinstance(reply, dict) and reply.get("committed") is True:
                    if flagged is not None:
                        reply["land_deadline_overrun"] = flagged
                    land_leg_record.write(
                        root, params.get("run_id"),
                        outcome=reply.get("land_outcome") or land_leg_record.OUTCOME_LANDED,
                        leg=flagged["leg"] if flagged else None,
                        bound_by=flagged["bound_by"] if flagged else None,
                        legs=land_deadline.leg_costs(),
                        withheld_reasons=reply.get("withheld_reasons") or {},
                    )
                    _chain_landed_tranche(root, params, reply)
                    _stamp_push_state(root, reply)
                if mode == "product":
                    _commit_owed_record(root, repo_root, params, reply)
                return reply
        except land_deadline.LandDeadlineExceeded as exc:
            if not retried and _gate_stall_retryable(mode, exc):
                retried = True
                attempt_budget = land_deadline.LAND_BUDGET_SECS + _gate_measured_secs(exc)
                continue
            if flagged is None and _reviewed_overrun_flaggable(mode, params, exc):
                flagged = {"leg": exc.leg, "bound_by": exc.bound_by, "spent_by": exc.spent_by}
                attempt_budget = float("inf")
                continue
            return _halt_or_park(mode, root, params, exc)


#: Which land-deadline bounds are safe to commit through once review has passed: the op's own leg
#: budget and a step's own cap. The dispatcher, server-window and wall-hang clamps mean the caller is gone.
_FLAGGABLE_BOUNDS = (land_deadline.BOUND_STEP, land_deadline.BOUND_BUDGET)


def _reviewed_overrun_flaggable(mode: str, params: dict, exc: land_deadline.LandDeadlineExceeded) -> bool:
    """True when `exc` is a budget or step overrun of a product landing whose green gate receipt is
    held and whose commit has not begun: the remaining landing re-runs without the leg budget (the
    outer clamps stay) and its commit carries `land_deadline_overrun`. Integrity and the reach refusal
    run again in that re-run, so a flagged commit never skips them."""
    return (
        mode == "product"
        and exc.bound_by in _FLAGGABLE_BOUNDS
        and _GATE_DONE.get(params.get("run_id")) is not None
        and not _commit_started()
    )


_RECORD_COMMIT_SKIPPED_CODES = frozenset({
    "queued", "gate-parked", "halted-run", "mode-ambiguous", "run-id-unsafe", "no-record-of-a-run-write",
    "halt-read-indeterminate",
    # trap: a commit on a branch that is behind diverges it, and the advised fast-forward can no longer run.
    "land-ref-behind-upstream",
})


def _commit_owed_record(root: Path, repo_root: Path, params: dict, reply: object) -> None:
    """Commit what the run still owes the tree after a product or halted terminal and put the outcome under `reply["record_commit"]` (`{sha, paths}` or `{error, paths}`); nothing is added when nothing is owed.

    A landed reply owes only the stamps written after its landing commit. A refused, uncommitted reply owes the whole record set, except when the caller has not proven it is the run (no safe `run_id`, a `run-token*` refusal) or another call owns the terminal. Never raises; never changes `committed` or `refused`."""
    if not isinstance(reply, dict) or "record_commit" in reply:
        return
    run_id = _gate_holder_label(params)
    if not safe_id(run_id):
        return
    if reply.get("committed") is not True:
        refused = reply.get("refused")
        if not refused or refused in _RECORD_COMMIT_SKIPPED_CODES or str(refused).startswith("run-token"):
            return
    from coordinator_core.ops.dispatch_emit.run_record_set import commit_run_record

    got = commit_run_record(root, repo_root, run_id)
    if got:
        reply["record_commit"] = got


if TYPE_CHECKING:
    from coordinator_core.bounded_io import IoIndeterminate
    from coordinator_core.ops.dispatch_emit.commit_request import CommitRequest
    from coordinator_core.ops.dispatch_emit.refire_own_delta_union import Union
    from coordinator_core.ops.dispatch_emit.run_token import HaltWriteIndeterminate

HALT_READ_REFUSED = "halt-read-indeterminate"


def _dispatch_halted_bounded(root: Path, repo_root: Path, params: dict) -> dict:
    """The halted landing with every file read bounded; a read that stalls ends it as a typed
    retry-safe reply (`_halt_read_reply`), never an op timeout. HEAD is read at entry so the reply
    can tell a stall before any ref moved from one after."""
    from coordinator_core.bounded_io import IoIndeterminate
    from coordinator_core.git import call_io_scope
    from coordinator_core.git.git_state import head_sha
    from coordinator_core.ops.dispatch_emit import halt_resume_record, run_token
    from coordinator_core.ops.dispatch_emit.run_token import HaltWriteIndeterminate

    head_before: Optional[str] = None
    started = False
    _warm_test_leg_checkin(root, params)
    warmed_again = False
    while True:
        with call_io_scope.bounded_reads():
            try:
                head_before = head_sha(root, fresh=True)
                started = True
                with halt_resume_record.write_budget(run_token.HALT_WRITE_DEADLINE_MS):
                    return _dispatch_mode("halted", root, repo_root, params)
            except IoIndeterminate as exc:
                if not warmed_again and started and _head_after_stall(root) == head_before:
                    warmed_again = True
                    _await_read_drain(exc.path)
                else:
                    return _halt_read_reply(root, params, exc, head_before, started)
            except HaltWriteIndeterminate as exc:
                from coordinator_core.ops.dispatch_emit import land_run_halt

                return land_run_halt.resend_reply(root, params, _halt_write_reply(exc))
        _warm_test_leg_checkin(root, params)


HALT_WRITE_REFUSED = "halt-write-indeterminate"


def _halt_write_reply(exc: "HaltWriteIndeterminate") -> dict:
    """The reply for a halted landing whose commit landed but whose receipt write stalled."""
    sha = exc.landed.get("sha")
    return {
        "committed": True, "sha": sha, "paths": list(exc.landed.get("paths") or []),
        "refused": HALT_WRITE_REFUSED, "retry_safe": True, "path": exc.path,
        "next_action": "re-send the same dispatch.land_run",
        "error": (
            f"{HALT_WRITE_REFUSED}: write of {exc.path} outlived its deadline; commit {sha} landed."
            if exc.started
            else f"{HALT_WRITE_REFUSED}: write of {exc.path} not started (a write is already outstanding); commit {sha} landed."
        ),
    }


#: Longest the one halt-read stall retry waits for the stalled worker to finish; a wedged read outlasts it and parks.
LEG_STALL_DRAIN_SECS = 0.3


def _await_read_drain(path: str, *, clock=None, sleep=None) -> None:
    """Wait up to `LEG_STALL_DRAIN_SECS` for the stalled bounded read of `path` to finish.

    Trap: `bounded_io.run_bounded` answers a stalled key at once until its worker returns, so a retry
    started while a merely slow read is still running stalls again without reading.
    The wait is a 10ms sleep poll (no spawn, no CPU); it bounds the retry path at one read deadline plus
    this dial plus one more bounded pass, and only the first stall of a call with HEAD unmoved takes it."""
    import time

    from coordinator_core import bounded_io

    clock = clock or time.monotonic
    sleep = sleep or time.sleep
    end = clock() + LEG_STALL_DRAIN_SECS
    key = f"read:{path}"
    while clock() < end:
        if not bounded_io.is_stalled(key):
            return
        sleep(0.01)


def _warm_test_leg_checkin(root: Path, params: dict) -> None:
    """Fill this land's scope with `test-leg.json`'s check-in form before the bounded halt reads begin.

    Trap: a CR-bearing leg under `text=auto` makes the check-in read the git index and an object (located
    by `commit._index_entry_sha`, not a whole-index parse); landing inside a halt read's 500ms
    deadline on a loaded box stalled the landing. It is paid once here, outside any per-read deadline,
    and the bounded hash hits the memo.
    A missing or unreadable leg is a no-op."""
    run_id = params.get("run_id")
    if not (isinstance(run_id, str) and safe_id(run_id)):
        return
    from coordinator_core.git import call_io_scope, commit

    rel = f"{RECORD_DIR_ROOT}/{run_id}/test-leg.json"
    try:
        data = call_io_scope.bounded_path_read(root / rel)
        if data is not None:
            commit.checkin_form(root, rel, data)
    except Exception:  # noqa: BLE001 -- warming is advisory (a stalled read included); the bounded landing decides
        return


def _head_after_stall(root: Path) -> Optional[str]:
    """HEAD now, or None when it cannot be read inside the bounded scope: unknown is never "unmoved"."""
    from coordinator_core.git import call_io_scope
    from coordinator_core.git.git_state import head_sha

    try:
        with call_io_scope.bounded_reads():
            return head_sha(root, fresh=True) or None
    except Exception:  # noqa: BLE001 -- an unreadable HEAD stays unknown
        return None


def _halt_read_reply(root: Path, params: dict, exc: "IoIndeterminate", head_before: Optional[str], started: bool = True) -> dict:
    """The reply for a halted landing whose file read stalled (`exc` is a `bounded_io.IoIndeterminate`).

    HEAD unchanged since entry (or the stall was the entry HEAD read, `started` False):
    `land_deadline.parked_fields`-shaped not-started answer, token live.
    HEAD moved or unreadable: a commit may exist, so never not-started; a moved HEAD whose commit
    carries this run's halt subject is reconciled as landed, else the re-send reconciles."""
    now = _head_after_stall(root) if started else head_before
    stalled = {
        "refused": HALT_READ_REFUSED, "retry_safe": True, "stalled_path": exc.path,
        "stalled_ms": exc.waited_ms, "next_action": "re-send the same dispatch.land_run",
    }
    if not started or (now is not None and now == head_before):
        return {
            "committed": False, "sha": None, "status": "not-started", "parked": True,
            "step": HALT_READ_REFUSED, "bound_by": "halt-read-deadline", "left_secs": None, "spent_by": None,
            "legs": [],
            "error": f"{HALT_READ_REFUSED}: read of {exc.path} stalled {exc.waited_ms}ms; parked, not started: nothing committed.",
            **stalled,
        }
    landed = _halt_commit_on_head(root, params, now) if now is not None else None
    if landed is not None:
        return landed
    return {
        "committed": False, "sha": None, "status": "unknown", "parked": False,
        "error": f"{HALT_READ_REFUSED}: read of {exc.path} stalled {exc.waited_ms}ms; a commit may exist.",
        **stalled,
    }


def _halt_commit_on_head(root: Path, params: dict, head: str) -> Optional[dict]:
    """The landed reply (through `land_run_halt._reconcile_landing`) when HEAD is this run's halt
    record commit, else None."""
    run_id, token = params.get("run_id"), params.get("run_token")
    from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM, halted_run_id

    halted = params.get(HALTED_RECORD_PARAM)
    try:
        from coordinator_core.git import call_io_scope, commit_walk
        from coordinator_core.git.git_dir import resolve_git_common_dir
        from coordinator_core.ops.dispatch_emit import land_run_halt

        with call_io_scope.bounded_reads():
            meta = commit_walk.commit_meta(resolve_git_common_dir(root), head)
        subject = ((meta or {}).get("message") or "").split("\n", 1)[0]
        if not (isinstance(run_id, str) and run_id and token is not None and isinstance(halted, dict)
                and halted_run_id(subject) == run_id):
            return None
        return land_run_halt.resend_reply(root, params, land_run_halt._reconcile_landing(
            root, run_id, token, params.get("script_path"), halted,
            {"committed": True, "sha": head, "error": None, "refused": None, "paths": []},
        ))
    except Exception:  # noqa: BLE001 -- an unreconciled answer falls back to the retry-safe reply
        return None


def _halt_or_park(mode: str, root: Path, params: dict, exc: land_deadline.LandDeadlineExceeded) -> dict:
    """The reply for a landing a deadline ended. A step breach with no commit begun is a parked
    not-started answer naming the step; any other breach, and a step breach after the commit began,
    keeps `_deadline_halt`'s answer."""
    reply = _deadline_halt(root, params, exc)
    if exc.step and reply.get("refused") == land_deadline.REFUSED:
        reply.update(land_deadline.parked_fields(exc))
    gate = _GATE_DONE.get(params.get("run_id")) if mode == "product" else None
    if gate is not None and not _commit_started():
        reply["green_verdict"] = gate["receipt"]
    if _queue_for_resume(mode, root, params, exc):
        reply["queued_for_resume"] = True
    return reply


def _commit_started() -> bool:
    """True once this process's land record reads `committing` or later: a commit may exist."""
    from coordinator_core.ops.dispatch_emit import land_intent

    held = land_intent.current()
    return held is not None and held[2].get("phase") in (land_intent.PHASE_COMMITTING, land_intent.PHASE_COMMITTED)


REACH_LEG = "reach_gate"
#: run_id -> {"key", "summary"} of the reach gate's last passing result in this process.
_REACH_DONE: dict = {}


def _reach_checkpoint_key(
    note_text: object, paths: object, deleted: object, withheld: object, head: object, root: Optional[Path] = None
) -> str:
    """Digest of what a reach verdict depends on: the note text, the landing, deleted and withheld
    paths, the HEAD sha and, under `root`, each landing path's current bytes."""
    import hashlib

    def _content(rel: str) -> str:
        try:
            return hashlib.sha256((Path(root) / rel).read_bytes()).hexdigest()
        except OSError:
            return "absent"

    note_digest = hashlib.sha256(str(note_text).encode("utf-8", "replace")).hexdigest()
    landing = sorted(map(str, paths or ()))
    tree = json.dumps(
        [landing, sorted(map(str, deleted or ())), sorted(map(str, withheld or ())), str(head),
         [_content(p) for p in landing] if root is not None else None],
        separators=(",", ":"),
    )
    return note_digest + ":" + hashlib.sha256(tree.encode("utf-8", "replace")).hexdigest()


def _checkpoint_reach(run_id: object, key: str, refusal: object, summary: object) -> None:
    """Record a passing, fully judged reach result for `run_id`; a refusal or a summary with `owed` legs is never recorded."""
    if refusal is None and isinstance(run_id, str) and run_id and not (isinstance(summary, dict) and summary.get("owed")):
        _REACH_DONE[run_id] = {"key": key, "summary": summary}
    elif isinstance(run_id, str):
        _REACH_DONE.pop(run_id, None)


def _reused_reach(run_id: object, key: str) -> Optional[dict]:
    """The reach summary a parked land of `run_id` checkpointed under `key`, else None (re-judge)."""
    if not isinstance(run_id, str) or not run_id:
        return None
    try:
        from coordinator_core.ops.dispatch_emit import land_resume

        entry = land_resume.load(None, run_id)
        leg = (entry or {}).get("completed_legs", {}).get(REACH_LEG)
        if isinstance(leg, dict) and leg.get("key") == key and isinstance(leg.get("summary"), dict):
            return leg["summary"]
    except Exception:  # noqa: BLE001 -- an unreadable checkpoint re-judges
        pass
    return None


GATE_LEG = "land_run._integrity.landing_test_gate"
#: run_id -> {"key", "receipt", "deleted_note", "foreign_evidence"} of this process's last green test gate.
_GATE_DONE: dict = {}


def _gate_checkpoint_key(root: Path, run_id: object, live: Sequence[str], deleted: Sequence[str]) -> Optional[str]:
    """Digest of what a green test-gate verdict depends on: HEAD, the run's measured rev, the landing and
    deleted paths and each landing path's bytes; None without a run id or a readable HEAD."""
    if not isinstance(run_id, str) or not run_id:
        return None
    from coordinator_core.git.git_state import head_sha

    try:
        head = head_sha(root)
        measured = _gate_measured_rev(root, run_id)
    except Exception:  # noqa: BLE001 -- no readable HEAD: the gate runs every time
        return None
    return _reach_checkpoint_key(f"landing_test_gate:{measured}", live, deleted, (), head, root)


def _gate_clear_ruled(root: Path, params: Mapping, run_id: object, tested: Sequence, check: str) -> tuple:
    """`(tested, check)`, with a refusing test gate cleared to `pre-existing-only` when every failing node it
    names is ruled pre_existing on the run (`reverify_delivery.ruled_pre_existing_ids`). Any unruled node,
    no named node, or a read fault leaves the gate as it was."""
    unknown = list(getattr(tested, "unknown_ids", ()) or ())
    if not tested and not unknown:
        return tested, check
    if not isinstance(run_id, str) or not run_id or not isinstance(params, Mapping):
        return tested, check
    try:
        from coordinator_core.ops.dispatch_emit import landing_integrity as li
        from coordinator_core.ops.dispatch_emit.reverify_delivery import ruled_pre_existing_ids
        from coordinator_core.ops.dispatch_emit.landing_targeted_tests import _finding_node_ids

        nodes = [
            *li._failed_nodes(params, li.targeted_test_verdict(params)), *li._recorded_failed_nodes(root, run_id),
            *li.reverify_failing_nodes(params), *unknown,
            *(n for f in tested if getattr(f, "reason", "") == li.TARGETED_TESTS_FAILED for n in _finding_node_ids(f)),
        ]
        nodes = list(dict.fromkeys(n for n in nodes if isinstance(n, str) and n))
        if not nodes or any(getattr(f, "reason", "") != li.TARGETED_TESTS_FAILED for f in tested):
            return tested, check
        ruled = ruled_pre_existing_ids(root, run_id, nodes)
    except Exception:  # noqa: BLE001 -- an unreadable ruling clears nothing
        return tested, check
    if not ruled or any(n not in ruled for n in nodes):
        return tested, check
    cleared = li.GateFindings()
    cleared.foreign_evidence = {n: [li.FAILING_AT_BASE] for n in nodes}
    return cleared, "pre-existing-only"


def _gate_measured_rev(root: Path, run_id: str) -> str:
    from coordinator_core.ops.dispatch_emit import landing_integrity as li

    record = li._measured_record(root, run_id) or {}
    sha = record.get("sha")
    return sha if isinstance(sha, str) else ""


def _reused_gate(run_id: object, key: Optional[str]) -> Optional[dict]:
    """The green gate record a parked land of `run_id` checkpointed under `key`, else None (run the gate)."""
    if key is None or not isinstance(run_id, str):
        return None
    held = _GATE_DONE.get(run_id)
    if isinstance(held, dict) and held.get("key") == key:
        return held
    try:
        from coordinator_core.ops.dispatch_emit import land_resume

        entry = land_resume.load(None, run_id)
        leg = (entry or {}).get("completed_legs", {}).get(GATE_LEG)
        if isinstance(leg, dict) and leg.get("key") == key:
            return leg
    except Exception:  # noqa: BLE001 -- an unreadable checkpoint runs the gate
        pass
    return None


def _checkpoint_gate(run_id: object, key: Optional[str], root: Path, tested: Sequence, check: str, live: Sequence[str]) -> bool:
    """Record a green gate (no findings) for `run_id` under `key`; True when recorded. A red gate drops any record."""
    if not isinstance(run_id, str) or not run_id:
        return False
    if key is None or tested:
        _GATE_DONE.pop(run_id, None)
        return False
    from coordinator_core.git.git_state import head_sha

    foreign = getattr(tested, "foreign_evidence", None) or None
    _GATE_DONE[run_id] = {
        "key": key,
        "check": check,
        "deleted_note": getattr(tested, "deleted_note", "") or "",
        "foreign_evidence": json.loads(json.dumps(foreign, default=str)) if foreign else None,
        "leak_advisory": json.loads(json.dumps(list(getattr(tested, "leak_advisory", ()) or ()), default=str)),
        "receipt": {
            "gate": "landing_test_gate", "check": check, "head": head_sha(root),
            "measured_rev": _gate_measured_rev(root, run_id), "paths": len(live),
            "nodes": sorted(foreign) if foreign else [],
        },
    }
    return True


def _queue_for_resume(mode: str, root: Path, params: dict, exc: land_deadline.LandDeadlineExceeded) -> bool:
    """Enqueue a product landing whose deadline fired before any commit, for a later land_run; True
    when a live, unexpired entry now exists. Never after the commit phase began; never raises."""
    run_id = params.get("run_id")
    if mode != "product" or not isinstance(run_id, str) or not run_id or _commit_started():
        return False
    try:
        import time

        from coordinator_core.ops.dispatch_emit import land_resume

        from coordinator_core.ops.dispatch_emit.clean_overlay_verify import (
            REVERIFY_RESUME_DELAY_SECS, REVERIFY_STEP,
        )

        delay = REVERIFY_RESUME_DELAY_SECS if exc.leg == REVERIFY_STEP else 0.0
        done = _REACH_DONE.pop(run_id, None)
        legs = None
        if done is not None:
            try:
                legs = {REACH_LEG: json.loads(json.dumps(done, default=str))}
            except (TypeError, ValueError):
                legs = None
        gate = _GATE_DONE.pop(run_id, None)
        if gate is not None:
            legs = {**(legs or {}), GATE_LEG: gate}
        if not land_resume.enqueue(None, run_id, params, exc.leg, delay, legs):
            return False
        entry = land_resume.load(None, run_id)
        return entry is not None and not land_resume.expired(entry, time.time())
    except Exception:  # noqa: BLE001 -- queueing never changes the halt reply
        return False


def _gate_measured_secs(exc: land_deadline.LandDeadlineExceeded) -> float:
    """Seconds the land gate that spent this halt's budget measured (0.0 when no gate did or none was timed)."""
    defect = land_deadline.budget_defect(exc)
    measured = None if defect is None else defect.get("measured_secs")
    return float(measured) if measured else 0.0


def _gate_stall_retryable(mode: str, exc: land_deadline.LandDeadlineExceeded) -> bool:
    """True for a product halt before any commit began, on the first leg (``land_run.script_read``) or
    spent by a land gate (`land_deadline.budget_defect`), while the dispatcher window still holds a
    fresh leg budget widened by the gate's measured cost plus the reply margin."""
    if mode != "product" or _commit_started():
        return False
    if exc.leg != SCRIPT_READ_LEG and land_deadline.budget_defect(exc) is None:
        return False
    from coordinator_core import dispatch_abandon

    left = dispatch_abandon.remaining()
    need = land_deadline.LAND_BUDGET_SECS + _gate_measured_secs(exc) + dispatch_abandon.REPLY_MARGIN_SECS
    return left is None or left >= need


PARTIAL_COMMIT_REFUSED = "land-deadline-partial-commit"


def _committing_evidence(
    root: Path, run_base: object, run_id: Optional[str], commit_set: Sequence[str],
    commit_deleted: Sequence[str], settled_blobs: dict, expected: dict,
) -> dict:
    """`mark` kwargs for the committing phase: the base and the value each landed path must hold
    (`{"blob"}` for a supplied blob, `{"sha256"}` for a fingerprinted path, None for a deletion).
    Built from what the commit is built with, never the worktree; empty outside a keyed dispatch."""
    from coordinator_core.ops.dispatch_emit import land_intent

    if land_intent.current() is None:
        return {}
    base = _close_job_run_base(root, run_base, run_id)
    if base is None:
        from coordinator_core.git.git_state import head_sha

        base = head_sha(root, fresh=True)  # the commit is not made yet: HEAD now precedes it
    wanted: dict = {}
    for path in commit_set:
        blob, digest = settled_blobs.get(path), expected.get(path)
        if isinstance(blob, str) and blob:
            wanted[path] = {"blob": blob}
        elif isinstance(digest, str) and digest:
            wanted[path] = {"sha256": digest}
    for path in commit_deleted:
        wanted[path] = None
    return {"base": base, "expected_blobs": wanted}


def _git_verdict_after_commit_began() -> dict:
    """`reconcile_landing` over the base and expected map the committing mark recorded; `unknown`
    when no commit began or the record carries no map."""
    from coordinator_core.ops.dispatch_emit import land_intent
    from coordinator_core.ops.dispatch_emit.land_reconcile import reconcile_landing

    held = land_intent.current()
    if not _commit_started() or held is None:
        return {"verdict": "unknown"}
    body = held[2]
    expected = body.get("expected_blobs")
    root = body.get("repo_root")
    if not isinstance(expected, dict) or not expected or not root:
        return {"verdict": "unknown"}
    return reconcile_landing(Path(str(root)), body.get("base"), expected)


def _own_product_unlanded(own: Iterable[str], landed: Collection[str], dirty: Optional[Collection[str]] = None) -> list:
    """The run's own code paths (`own`, bookkeeping excluded) a commit of `landed` leaves out, when it
    carries none of the run's product; `[]` when any product landed or the run owns none. Test paths
    count as product, but a commit of tests alone does not carry the run's non-test paths. With `dirty`
    given, an own path outside it already equals HEAD and counts as landed."""
    from coordinator_core.attribution.detector import is_test_path

    code = sorted(
        p for p in set(own)
        if not p.startswith(_bookkeeping_prefixes()) and (dirty is None or p in dirty or p in landed)
    )
    product = [p for p in code if not is_test_path(p)] or code
    if not product or any(p in landed for p in product):
        return []
    return [p for p in code if p not in landed]


NOT_LANDED_REFUSED = "land-not-landed"


def _halted_held_not_landed(held: Mapping, root: Path) -> dict:
    """Not-landed reply keys for a landing with nothing to commit because halted holders withhold `held`
    (`{path: holder run id}`): the paths are `unlanded_paths` and each holder is named in `provenance`,
    with its release call when one applies."""
    from coordinator_core.ops.dispatch_emit import landing_integrity, peer_hunk_gate

    findings = [
        landing_integrity.Finding(
            p, peer_hunk_gate.PEER_HUNKS_CO_DECLARED,
            f"{h}: a halted run's record could not be read, so the path is held" if h == UNREADABLE_HALT_RECORD
            else f"{h}: withheld by that halted run{_release_suffix(root, h, p)}",
        )
        for p, h in sorted(held.items())
    ]
    return {
        "ok": False, "retry_safe": True, "refused": NOT_LANDED_REFUSED, "unlanded_paths": sorted(held),
        "provenance": landing_integrity.provenance_entries(findings),
        "error": (
            f"{NOT_LANDED_REFUSED}: nothing to commit; unlanded: {', '.join(sorted(held))}. "
            "Re-fire the landing once the hold named in provenance is cleared."
        ),
    }


def _not_landed_product(
    reply: dict, sha: str, paths: Sequence[str], unlanded: Sequence[str], refused: str = NOT_LANDED_REFUSED,
) -> dict:
    """`reply` rewritten as a not-landed refusal: the commit that did land is `halt_commit`, the run's
    own product `unlanded_paths`, and the landing is safe to re-fire."""
    reply = {k: v for k, v in reply.items() if k not in ("committed", "sha", "reconciled_from")}
    reply.update(
        committed=False, sha=None, ok=False, retry_safe=True, refused=refused,
        halt_commit={"committed": True, "sha": sha, "paths": list(paths)},
        unlanded_paths=list(unlanded),
        error=(
            f"{refused}: commit {sha} carries none of the run's own product; "
            f"unlanded: {', '.join(unlanded)}. Re-fire the landing."
        ),
    )
    return reply


def _deadline_halt(root: Path, params: dict, exc: land_deadline.LandDeadlineExceeded) -> dict:
    from coordinator_core.ops.dispatch_emit import land_intent

    reply = land_deadline.halt_reply(exc, root, params.get("run_id"), _halt_landing_paths(root, params))
    verdict = _git_verdict_after_commit_began()
    held = land_intent.current()
    unlanded = list((held[2].get("unlanded_product") if held is not None else None) or ())
    if verdict.get("verdict") == "committed" and verdict.get("sha") and unlanded:
        return _not_landed_product(reply, verdict["sha"], [], unlanded, land_deadline.REFUSED)
    if verdict.get("verdict") == "committed" and verdict.get("sha"):
        reply = {
            "committed": True, "sha": verdict["sha"], "reconciled_from": "git",
            "leg_costs": reply["leg_costs"],
        }
        rel = land_leg_record.write(
            root, params.get("run_id"), outcome=land_leg_record.OUTCOME_LANDED,
            leg=None, bound_by=None, legs=reply["leg_costs"],
        )
        if rel:
            reply["leg_record"] = rel
        return reply
    if verdict.get("verdict") == "partial":
        missing = ", ".join(verdict.get("missing") or ())
        reply["refused"] = PARTIAL_COMMIT_REFUSED
        reply["error"] = (
            f"land-deadline-partial-commit: commit {verdict.get('sha')} carries part of the landing; "
            f"missing: {missing}. Reconcile by hand before any re-fire."
        )
    rel = land_leg_record.write(
        root, params.get("run_id"), outcome=land_leg_record.OUTCOME_HALT,
        leg=exc.leg, bound_by=exc.bound_by, legs=reply["leg_costs"],
        budget_defect_gate=(reply.get("budget_defect") or {}).get("gate"),
    )
    if rel:
        reply["leg_record"] = rel
    return reply


def _halt_landing_paths(root: Path, params: dict) -> list:
    """The paths a hand-land of this run names: the held land record's commit-set blobs and unlanded
    product, else the stage manifest's declared writes; `[]` when neither is readable."""
    from coordinator_core.ops.dispatch_emit import land_intent

    held = land_intent.current()
    body = held[2] if held is not None else {}
    named = [*(body.get("expected_blobs") or {}), *(body.get("unlanded_product") or ())]
    if not named:
        try:
            from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

            named = _manifest_declared(record_dir(root, params.get("run_id")) / "manifest.json")[0]
        except (OSError, ValueError, TypeError):
            named = []
    return sorted({p for p in named if isinstance(p, str) and p})


def _chain_landed_tranche(root: Path, params: dict, reply: dict) -> None:
    """Hand a fully landed run to ``tranche_chain.chain_after_land`` (one detached spawn when its
    inventory family owes a tranche). Never on a repeat call, a partial land (incomplete rows or
    stranded paths) or a refusal; never raises into the land."""
    try:
        run_id, script = params.get("run_id"), params.get("script_path")
        if (
            reply.get(ALREADY_LANDED_KEY) or reply.get("refused") or params.get("incomplete_chunks")
            or any((reply.get("stranded") or {}).values())
            or not isinstance(run_id, str) or not run_id or not isinstance(script, str) or not script
        ):
            return
        from coordinator_core.ops.dispatch_emit import tranche_chain

        tranche_chain.chain_after_land(root, run_id, root / script)
    except Exception:  # noqa: BLE001 -- the chain never fails the land
        return


def _dispatch_mode(mode: str, root: Path, repo_root: Path, params: dict) -> dict:
    if mode != "product":
        import importlib

        from coordinator_core.ops.dispatch_emit import halted_hold_release

        # One scope per land: the halted path's sibling-claim reads (record dirs, index parse) are shared, not per call.
        with halted_hold_release.release_scope():
            reply = importlib.import_module(contract.MODE_MODULES[mode]).land(root, repo_root, params)
        if mode == "halted":
            _stamp_withheld_prints(root, reply)
        return reply
    from coordinator_core.ops.dispatch_emit import halted_hold_release

    token_state: dict = {}
    try:
        with halted_hold_release.release_scope():
            return _land_product(root, repo_root, params, token_state)
    finally:
        _settle_token(token_state, landed=bool(token_state.get("landed")))


def _settle_token(token_state: dict, *, landed: bool, receipt: Optional[dict] = None) -> None:
    """Spend the claimed run token when a commit landed, release it for every other end."""
    claim = token_state.pop("claim", None)
    if claim is None:
        return
    from coordinator_core.ops.dispatch_emit import run_token

    root, run_id, token, script_path = claim
    if landed:
        run_token.consume(root, run_id, landed=receipt)  # the commit landed: spent whoever holds the claim now
    elif _claim_adopted(token_state.pop("identity", None), claim):
        return  # an adopter holds the claim; releasing would revive a token it is using
    else:
        run_token.release(root, run_id, token, script_path)


def _claim_adopted(identity: Optional[dict], claim: tuple) -> bool:
    """True when this call's claim (`identity`, from `run_token.redeem_claim`) no longer stands on disk."""
    if identity is None:
        return False
    from coordinator_core.ops.dispatch_emit import run_token

    root, run_id, token, script_path = claim
    return not run_token.holds_claim(root, run_id, token, script_path, identity)


class _UnrecordedWrites(Exception):
    """The final commit set holds ``paths`` no record shows the run wrote."""

    def __init__(self, paths: set) -> None:
        super().__init__(", ".join(sorted(paths)))
        self.paths = paths


class _ClaimAdopted(Exception):
    """The run token claim was adopted by a later call; this call commits nothing."""


def _claim_budget_secs() -> float:
    """The land_run op budget a claim's `deadline` is measured against."""
    return float(_ipc._timeout_for(contract.OP_NAME))


# ---- params -----------------------------------------------------------------------------------


def with_run_session(repo_root: Path, params: dict) -> dict:
    """``params`` with ``session_id`` filled from the run's emission receipt when it lacks one.

    The run id is ``params['run_id']``; a run with no receipt, or a caller-supplied
    ``session_id``, leaves ``params`` unchanged."""
    run_id = params.get("run_id")
    if params.get("session_id") or not isinstance(run_id, str) or not run_id or "/" in run_id or "\\" in run_id:
        return params
    from coordinator_core.ops.dispatch_emit.halted_run import recorded_emitter
    from coordinator_core.ops.dispatch_emit.resume_gate import is_engine_placeholder

    session = recorded_emitter(repo_root, run_id)
    if session and is_engine_placeholder(session):
        session = _stage_owner_session(repo_root, run_id) or session
    return {**params, "session_id": session} if session else params


def _stage_owner_session(repo_root: Path, run_id: str) -> Optional[str]:
    """The canonical-UUID session the run's `run-stage.json` names as its owner (submitter, session, then
    driver sessions), else None."""
    from coordinator_core.git.commit_trailers import _UUID_RE
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, SUBMITTER_FIELD

    try:
        stage = json.loads((Path(repo_root) / RECORD_DIR_ROOT / run_id / "run-stage.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(stage, dict):
        return None
    drivers = stage.get("driver_session_ids")
    for cand in (stage.get(SUBMITTER_FIELD), stage.get("session_id"), *(drivers if isinstance(drivers, list) else ())):
        if isinstance(cand, str) and _UUID_RE.fullmatch(cand):
            return cand
    return None


def bookkeeping_session(raw_session: object, canonical: Optional[str]) -> Optional[str]:
    """The folder label ``bookkeep_wave`` places a record under: the canonical-UUID session, else the
    engine placeholder the run's emitter recorded (its review sidecars sit under that label), else None
    (a missing or garbage id keeps the refusal)."""
    from coordinator_core.ops.dispatch_emit.resume_gate import is_engine_placeholder

    if canonical:
        return canonical
    return raw_session if is_engine_placeholder(raw_session) else None


def params_from_task_output(path_raw: str, repo_root: Optional[Path] = None, run_id: Optional[str] = None) -> dict:
    """``next_action.params`` out of a Workflow task-output file, bare or ``{result}``-wrapped.

    A launcher envelope (``runs``) yields the digest of the run ``run_id`` selects; ``run_id`` may be
    omitted only when the envelope holds one run. With ``repo_root`` the params gain the run's
    ``session_id`` (``with_run_session``).
    Raises ValueError naming the file when no ``next_action.params`` dict is found."""
    path = Path(path_raw)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot read params.task_output_path {path_raw!r}: {exc}") from exc
    if isinstance(data, dict) and "next_action" not in data and isinstance(data.get("result"), dict):
        data = data["result"]
    if isinstance(data, dict) and "next_action" not in data and isinstance(data.get("runs"), list):
        from coordinator_core.ops.dispatch_emit.terminal_commit_refusals import _launcher_run_digest

        data = _launcher_run_digest(data, path_raw, run_id)
    action = data.get("next_action") if isinstance(data, dict) else None
    found = action.get("params") if isinstance(action, dict) else None
    if not isinstance(found, dict):
        raise ValueError(
            f"{path_raw!r} carries no next_action.params: neither a digest nor a "
            "task-output envelope wrapping one"
        )
    return with_run_session(repo_root, found) if repo_root is not None else found


def _reclose_params(root: Path, params: object) -> Optional[dict]:
    """``{plan_path, run_id, criterion?, ...}`` when the call re-pays a landed run's close legs, else None.

    Two shapes: a ``task_output_path`` whose ``next_action.kind`` is ``close_job`` (its params carry
    ``run_id``, never a run outcome), or a ``script_path`` with no run outcome and no task output whose
    run already has a close-job record. Both need that record to name the plan; none -> None, so the
    ordinary refusal answers. ``criterion`` is the call's own judge verdict (``inline_review.criterion``,
    else the task output's). Product is never re-landed on this route."""
    if not isinstance(params, dict) or params.get("incomplete_chunks") is not None:
        return None
    from coordinator_core.ops.dispatch_emit import run_close

    run_id = None
    criterion = None
    review = params.get("inline_review")
    if isinstance(review, dict) and isinstance(review.get("criterion"), dict):
        criterion = review["criterion"]
    task_output = params.get("task_output_path")
    if isinstance(task_output, str):
        try:
            data = json.loads(Path(task_output).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if isinstance(data, dict) and "next_action" not in data and isinstance(data.get("result"), dict):
            data = data["result"]
        action = data.get("next_action") if isinstance(data, dict) else None
        if not isinstance(action, dict) or action.get("kind") != "close_job":
            return None
        found = action.get("params")
        run_id = found.get("run_id") if isinstance(found, dict) else None
        digest_review = data.get("inline_review")
        if criterion is None and isinstance(digest_review, dict) and isinstance(digest_review.get("criterion"), dict):
            criterion = digest_review["criterion"]
    elif isinstance(params.get("script_path"), str) and params.get("inline_review") is None:
        run_id = PurePosixPath(params["script_path"].replace("\\", "/")).stem
    if not isinstance(run_id, str) or not run_id or "/" in run_id or "\\" in run_id:
        return None
    stem = run_close.resolve_close_job_stem(root, run_id)
    record = run_close._load(root, stem) if stem else None
    plan = params.get("plan_path") or (record or {}).get("plan_rel")
    if not isinstance(plan, str) or not plan:
        return None
    out = {"plan_path": plan, "run_id": run_id}
    for key in ("task_output_path", "session_id"):
        if params.get(key) is not None:
            out[key] = params[key]
    if criterion:
        out["criterion"] = criterion
    return out


def _recorded_rejudge_met(root: Path, plan_rel: str, terminal_sha: str) -> Optional[dict]:
    """The ``met`` criterion (with its record as ``sidecar``) of the newest ``criterion-rejudge`` or
    delivery-verdict record bound to the plan and recorded after the terminal commit, else None.
    Never raises."""
    try:
        from datetime import datetime

        import yaml

        from coordinator_core.frontmatter.primitives import split_frontmatter
        from coordinator_core.git.run import git_out
        from coordinator_core.ops.dispatch_emit.verdict_supersession import latest_criterion_record

        text = _read_rel(root, plan_rel)
        split = split_frontmatter(text.replace("\r\n", "\n")) if text is not None else None
        plan_id = str((yaml.safe_load(split.fm_text) or {}).get("plan_id") or "") if split else ""
        stamp = git_out(["-C", str(root), "log", "-1", "--format=%cI", terminal_sha])
        if not plan_id or not stamp:
            return None
        found = latest_criterion_record(root, plan_id, datetime.fromisoformat(stamp.strip()))
        verdict = found["criterion"] if found else None
        if verdict and verdict.get("status") == "met" and str(verdict.get("observation") or "").strip():
            return {**verdict, "sidecar": found["record_path"]}
        return None
    except Exception:  # noqa: BLE001 -- no re-judge read leaves the held verdict standing
        return None


def _reclose(root: Path, reclose: dict) -> dict:
    """Answer a repeat call for a run whose landing receipt sha is on HEAD: ``already_landed``.

    The close-job record takes the call's ``criterion`` when it differs, and the record's unfinished
    legs are re-queued to ``close.background``. ``criterion_status`` is read back from the record,
    never judged here; the other close keys read ``deferred``. Writes no product and no commit."""
    from coordinator_core.ops.dispatch_emit import run_close

    run_id = reclose["run_id"]
    stem = run_close.resolve_close_job_stem(root, run_id)
    record = run_close._load(root, stem) if stem else None
    if stem is None or record is None:
        return _error(
            f"no close-job record at {run_close.close_job_path(run_id)} or "
            f"{run_close.close_job_path(run_id + '.workflow')}. A run that has not landed closes "
            f"through {contract.OP_NAME} with script_path.",
            refused="no-close-job",
        )
    plan = reclose["plan_path"]
    if str(record.get("plan_rel") or "").replace("\\", "/").removeprefix("./") != plan.replace("\\", "/").removeprefix("./"):
        return _error(
            f"{run_close.close_job_path(stem)} belongs to plan {record.get('plan_rel')!r}, not {plan!r}. "
            "Pass that plan's path.",
            refused="close-job-plan-mismatch",
        )
    sha = record.get("terminal_sha")
    if not isinstance(sha, str) or not landed_on_head(root, sha):
        return _error(
            f"terminal_sha {sha!r} is absent or not an ancestor of HEAD. Land the run's terminal commit first.",
            refused="terminal-commit-not-landed",
        )
    criterion = reclose.get("criterion")
    standing = criterion if isinstance(criterion, dict) else record.get("criterion")
    if not isinstance(standing, dict) or standing.get("status") != "met":
        criterion = _recorded_rejudge_met(root, plan, sha) or criterion
    from coordinator_core.ops.dispatch_emit.completion_gate import engine_run_owed

    unrun = engine_run_owed(record)
    target = criterion if isinstance(criterion, dict) else (record.get("criterion") if unrun else None)
    engine_run = None
    if isinstance(target, dict) or unrun:
        from coordinator_core.ops.dispatch_emit.engine_falsifier import apply_engine_verdict

        judged = dict(target) if isinstance(target, dict) else {}
        engine_run = apply_engine_verdict(
            root, run_close.bare_run_id(stem), plan, {"criterion": judged},
            _close_kind(_read_rel(root, plan)) == ("xs-s-run", False),
        )
        if isinstance(target, dict):
            criterion = judged
        else:
            run_close.amend_close_job(root, stem, inputs={"engine_run": engine_run})
    _requeue_close(root, {}, key=stem, criterion=criterion)
    refreshed = run_close._load(root, stem) or record
    held = refreshed.get("criterion")
    reply: dict = {
        "committed": True, "sha": sha, ALREADY_LANDED_KEY: True, "rows": [], "paths": [],
        "error": None, "refused": None, "close": None,
        "review_stamp": "deferred", "plan_status": "deferred",
    }
    if isinstance(held, dict) and held.get("status"):
        reply["criterion_status"] = held["status"]
    from coordinator_core.ops.dispatch_emit.completion_gate import engine_run_summary

    if engine_run_summary(engine_run):
        reply["engine_falsifier"] = engine_run_summary(engine_run)
    return reply


def _missing_run_outcome(params: object, task_output: Optional[str] = None) -> Optional[dict]:
    """Refusal naming every run-outcome param the caller omitted, else None."""
    if not isinstance(params, dict) or not isinstance(params.get("script_path"), str):
        return None
    absent = [n for n in ("incomplete_chunks", "inline_review") if params.get(n) is None]
    if "incomplete_chunks" not in absent:
        return None
    if task_output:
        return _error(
            f"params {absent} not passed and task_output_path {task_output!r} supplies none: its "
            "next_action.params carries no run outcome (a close_job action names a landed run's close "
            "legs; re-pay them with a run_id that has a close-job record, no incomplete_chunks). Pass "
            "the run's own task-output file, or incomplete_chunks and inline_review from its digest",
            refused="missing-run-outcome",
            missing=absent,
        )
    return _error(
        f"params {absent} not passed. The run outcome is not derivable from script_path "
        f"{params['script_path']!r} and no params.task_output_path was given. Pass "
        "task_output_path=<the run's task-output file>, or incomplete_chunks and inline_review "
        "from the digest; a run that died before its review stage is re-emitted review-only "
        "(emit-dispatch-workflow --inventory <inv> --review-only --rows <DONE ids> --run-base <sha>)",
        refused="missing-run-outcome",
        missing=absent,
    )


def _delivery_not_rostered(inline_review: dict, root: Optional[Path] = None) -> bool:
    from coordinator_core.ops.review_mint.roster import DELIVERY_NOT_ROSTERED, delivery_not_run_reason

    return (
        not isinstance(inline_review.get("delivery"), dict)
        and delivery_not_run_reason(inline_review.get("delivery_not_run"), root) == DELIVERY_NOT_ROSTERED
    )


def _anchor_request(root: Path, params: dict, inline_review: Optional[dict]) -> Optional[CommitRequest]:
    """The zero-chunk request for a marker-less run whose review delivered PASS with no product
    file: it still owes the plan an ``Inline-Review`` record commit. None for any other shape."""
    from coordinator_core.ops.dispatch_emit.commit_request import CommitRequest, plan_deliverable_id

    plan_rel = params.get("plan_path")
    if not isinstance(plan_rel, str) or not isinstance(inline_review, dict):
        return None
    delivery = inline_review.get("delivery")
    if _delivery_not_rostered(inline_review, root):
        delivery = inline_review.get("prep")
    elif not isinstance(delivery, dict) or delivery.get("verdict") != "PASS":
        return None
    if not isinstance(delivery, dict):
        return None
    files = delivery.get("product_files")
    if isinstance(files, bool) or not isinstance(files, int) or files != 0:
        return None
    plan_text = _read_rel(root, plan_rel)
    if plan_text is None:
        return None
    return CommitRequest(chunks=(), plan_path=plan_rel, deliverable_id=plan_deliverable_id(plan_text))


def _derive_judge_status(inline_review: object) -> Optional[str]:
    """Re-derive ``inline_review.criterion.status`` from its ``clauses``, in place: a clause that is
    not met downgrades a ``met`` reply, never the other way. Returns the deviation text or None."""
    criterion = inline_review.get("criterion") if isinstance(inline_review, dict) else None
    if not isinstance(criterion, dict) or criterion.get("status") != "met":
        return None
    clauses = criterion.get("clauses")
    if not isinstance(clauses, list):
        return None
    statuses = [c.get("status") if isinstance(c, dict) else None for c in clauses]
    if "not_met" in statuses:
        derived, why = "not_met", "a clause is not_met"
    elif any(s != "met" for s in statuses):
        derived, why = "indeterminate", "a clause is not met or indeterminate"
    elif not statuses:
        derived, why = "indeterminate", "met reply carries no clauses"
    elif "observed" in criterion and not criterion["observed"]:
        derived, why = "indeterminate", "met reply observed nothing"
    else:
        return None
    note = f"judge reply status 'met' disagrees with its clauses: derived {derived} ({why})"
    criterion["status"] = derived
    criterion["reason"] = note
    criterion["deviations"] = [*(criterion.get("deviations") or []), note]
    return note


_RETHINK_EXITS = {
    "impossible": ("impossible", "impossible"),
    "first_officer": ("doctrine_conflict", "first_officer"),
    "doctrine_conflict": ("doctrine_conflict", "first_officer"),
    "ceiling": ("doctrine_conflict", "ceiling"),
}
#: Outcomes the workflow's terminal gate records in run-outcome.json that no loop-file line carries.
_RECORDED_EXIT_OUTCOMES = ("impossible", "doctrine_conflict")


def _read_loop_lines(path: Path) -> list:
    """The loop file's JSON object lines; an unreadable file or a bad line contributes nothing."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    out = []
    for raw in text.splitlines():
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _objective_gate(root: Path, run_id: object, inline_review: object) -> Optional[dict]:
    """Terminal objective gate for a run whose record dir holds objective.json, else None.

    Folds the loop with ``close_verdict``: done only on a passing last check; otherwise the close is
    the loop's recorded exit (impossible, or doctrine_conflict), an empty loop being doctrine_conflict
    (no-check); an unmet fold with no recorded exit reports exhausted, never done. Trap: no op appends
    `rethink` or `reacher` loop lines, so an impossible or doctrine_conflict exit reaches here only through
    the `objective_loop` the workflow wrote to run-outcome.json, which is read before it is overwritten.
    Settles ``inline_review.criterion.status`` in place to met or not_met, overriding any derived
    indeterminate. Returns ``{status, outcome, exit_reason, unmet_axes, summary, objective_loop}``.
    """
    from coordinator_core.ops.dispatch_emit import objective_contract as oc

    try:
        rdir = record_dir(root, run_id)
    except (ValueError, TypeError):
        return None
    objective_path = rdir / oc.OBJECTIVE_FILE
    if not objective_path.is_file():
        return None
    objective_readable = True
    try:
        axis_ids = [a.id for a in oc.Objective.from_json(json.loads(objective_path.read_text(encoding="utf-8"))).axes]
    except (OSError, ValueError, TypeError, AttributeError):
        axis_ids, objective_readable = [], False
    lines = _read_loop_lines(rdir / oc.LOOP_FILE)
    verdict = oc.close_verdict(lines, axis_ids)
    if not objective_readable:  # no declared axes to hold the last check to: never done
        verdict = {"status": oc.STATUS_NOT_MET, "unmet": verdict["unmet"], "reason": "objective-unreadable"}
    rethinks = [
        oc.Rethink(
            trigger=str(ln.get("trigger") or ""), approach_path=ln.get("approach_path") or ln.get("delta_plan_path"),
            verdict=str(ln.get("verdict") or ln.get("reason") or ""),
        )
        for ln in lines if ln.get("kind") == oc.LINE_RETHINK
    ]
    outcome = exit_reason = None
    if verdict["status"] != oc.STATUS_DONE:
        if verdict.get("reason") == oc.REASON_NO_CHECK:
            outcome, exit_reason = oc.OUTCOME_DOCTRINE_CONFLICT, "no-check"
        else:
            for rethink in reversed(rethinks):
                if rethink.verdict in _RETHINK_EXITS:
                    outcome, exit_reason = _RETHINK_EXITS[rethink.verdict]
                    break
            if outcome is None:
                recorded = (read_run_outcome(root, run_id) or {}).get("objective_loop")
                if isinstance(recorded, dict) and recorded.get("outcome") in _RECORDED_EXIT_OUTCOMES:
                    outcome, exit_reason = recorded["outcome"], recorded.get("exit_reason")
                    rethinks = [r for r in (recorded.get("rethinks") or []) if isinstance(r, dict)] or rethinks
            if outcome is None:
                outcome, exit_reason = oc.OUTCOME_EXHAUSTED, oc.EXIT_UNRESOLVED
    calibration = next((ln.get("calibration") for ln in reversed(lines) if ln.get("kind") == oc.LINE_CALIBRATION), None)
    result = oc.objective_loop_result(
        lines, calibration, rethinks=rethinks, outcome=outcome, exit_reason=exit_reason, axis_ids=axis_ids,
    )
    spends = [ln.get("spend_usd") for ln in lines if isinstance(ln.get("spend_usd"), (int, float))]
    summary = {
        "checks": sum(1 for ln in lines if ln.get("kind", oc.LINE_CHECK) == oc.LINE_CHECK),
        "reacher_iterations": sum(1 for ln in lines if ln.get("kind") == oc.LINE_REACHER),
        "spend_usd": max(spends) if spends else 0.0,
    }
    status = "met" if verdict["status"] == oc.STATUS_DONE else "not_met"
    if isinstance(inline_review, dict):
        crit = inline_review.get("criterion")
        crit = crit if isinstance(crit, dict) else {}
        # A judged not_met is never softened by a passing falsifier; its own reason stays.
        if status == "not_met" or crit.get("status") != "not_met":
            crit["status"] = status
        crit["unmet_axes"] = list(result["unmet_axes"])
        if status == "not_met":
            crit["reason"] = f"objective not met ({result['exit_reason']}): {', '.join(result['unmet_axes']) or 'no axes'}"
        inline_review["criterion"] = crit
        inline_review["objective_gate"] = {
            "outcome": result["outcome"], "exit_reason": result["exit_reason"],
            "unmet_axes": list(result["unmet_axes"]), **summary,
        }
    return {
        "status": status, "outcome": result["outcome"], "exit_reason": result["exit_reason"],
        "unmet_axes": list(result["unmet_axes"]), "summary": summary, "objective_loop": result,
    }


def _record_objective_outcome(root: Path, run_id: object, inline_review: object, gate: dict) -> None:
    """Write ``objective_loop`` (and the settled review) into run-outcome.json; best-effort."""
    if not isinstance(inline_review, dict):
        return
    try:
        existing = read_run_outcome(root, run_id) or {}
        write_run_outcome(root, run_id, {**existing, "inline_review": inline_review, "objective_loop": gate["objective_loop"]})
    except (ValueError, OSError):
        return


def _stage_returns(inline_review: dict, root: Optional[Path] = None) -> Optional[dict]:
    """The run record's stage-return fields out of the digest's ``inline_review``; None when the
    digest carries no ``prep`` block. ``delivery_not_run`` is stored as the stated reason."""
    from coordinator_core.ops.review_mint.roster import delivery_not_run_reason

    if not isinstance(inline_review.get("prep"), dict):
        return None
    out: dict = {k: inline_review.get(k) for k in ("prep", "delivery", "tests", "criterion")}
    if isinstance(inline_review.get("objective_gate"), dict):
        out["objective_gate"] = inline_review["objective_gate"]
    not_run = delivery_not_run_reason(inline_review.get("delivery_not_run"), root)
    if isinstance(not_run, str) and not_run:
        out["delivery_not_run"] = not_run
    wave_not_run = inline_review.get("wave_not_run")
    if isinstance(wave_not_run, list) and wave_not_run:
        out["wave_not_run"] = wave_not_run
    fixes = inline_review.get("fixes")
    if isinstance(fixes, int) and not isinstance(fixes, bool):
        out["fixes_applied"] = fixes
    integration = inline_review.get("integration")
    if isinstance(integration, dict):
        out["integration_sidecar"] = integration.get("sidecar")
        out["unresolved"] = integration.get("unresolved") or []
        out["confinement_violations"] = integration.get("confinement_violations") or 0
    return out


def _close_kind(plan_text: Optional[str]) -> tuple[str, bool]:
    """``(close kind, plan_governs)`` off the plan's frontmatter: a minted inventory spine is
    ``mise-run``, a minted XS spine ``xs-s-run`` with no governing plan, an S spec-dispatch plan
    ``xs-s-run`` with one, anything else ``plan-run``."""
    if plan_text is None:
        return "plan-run", True
    from coordinator_core.frontmatter.primitives import split_frontmatter
    from coordinator_core.ops.dispatch_emit.plan_row_coding import MINTED_SPINE_ORIGIN

    split = split_frontmatter(plan_text.replace("\r\n", "\n"))
    if split is None:
        return "plan-run", True
    fields: dict = {}
    for name, raw in _KIND_FIELD.findall(split.fm_text):
        fields.setdefault(name, re.sub(r"[ \t]+#.*$", "", raw).strip().strip("\"'"))
    origin = fields.get("derived_from")
    if origin == MINTED_SPINE_ORIGIN:
        return "mise-run", False
    if origin == "sizing object":
        return "xs-s-run", False
    if fields.get("scope_mode") == "spec-dispatch":
        return "xs-s-run", True
    return "plan-run", True


def _cited_sizing(root: Path, plan_path: Optional[str]) -> Optional[str]:
    """Repo-relative path of the sizing the plan cites as ``sizing_object:`` when it is an existing
    file under the sizings home."""
    text = _read_rel(root, plan_path)
    if text is None:
        return None
    from coordinator_core.frontmatter.primitives import read_fm_field_unquoted, split_frontmatter
    from coordinator_core.session.record_homes import home_dir

    split = split_frontmatter(text)
    cited = read_fm_field_unquoted(split.fm_text, "sizing_object") if split else None
    if not cited:
        return None
    guarded = contained_path(root / cited, [Path(home_dir(str(root), "sizings"))])
    if guarded is None or not guarded.is_file():
        return None
    return guarded.relative_to(root.resolve()).as_posix()


def _end_belt(root: Path, run_id: str, manifest, request) -> Optional[dict]:
    from coordinator_core.ops.dispatch_emit import research_belts, ue_mandatory_belt

    slot = research_belts.SLOT_END_OF_RUN
    writes = list(dict.fromkeys([
        *(path for row in manifest.rows for path in row.writes),
        *(path for chunk in request.chunks for path in chunk.paths),
        *(manifest.review_declared_paths if request.review_only else ()),
    ]))
    providers = research_belts.resolve(slot, root, writes=writes)["providers"]
    if not providers and slot not in ue_mandatory_belt.mandatory_slots(root, None, writes):
        return None

    from coordinator_core.ops.warp_run_deliverable import record_sizing_rel
    from coordinator_core.ops.dispatch_emit.research_belt_gate_op import _gate, _sizing_tshirt

    sizing = record_sizing_rel(root, run_id)
    sizing_path = contained_path(root / sizing, [root]) if sizing else None
    if sizing_path is None or not sizing_path.is_file():
        sizing = _cited_sizing(root, request.plan_path) or ""
    tshirt = _sizing_tshirt(sizing, root)
    providers = [p for p in providers if research_belts.size_allows(p, tshirt)]
    if not providers and slot not in ue_mandatory_belt.mandatory_slots(root, tshirt, writes):
        return None
    return _gate({
        "run_id": run_id, "slot": slot, "sizing": sizing, "tshirt": tshirt,
        "writes": writes, "providers": providers,
    }, repo_root=root)


def _resolving_sizing(root: Path, plan_path: Optional[str]) -> Optional[dict]:
    """``{id, tshirt}`` for the run's cited sizing, else None."""
    rel = _cited_sizing(root, plan_path)
    text = _read_rel(root, rel)
    if text is None:
        return None
    import yaml

    try:
        doc = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        return None
    if not isinstance(doc, dict):
        return None
    estimate = doc.get("estimate") if isinstance(doc.get("estimate"), dict) else {}
    return {
        "id": doc.get("deliverable_id") or PurePosixPath(rel).stem,
        "tshirt": estimate.get("tshirt") or "?",
    }


# ---- run token and repeat calls ---------------------------------------------------------------


def landed_on_head(root: Path, sha: str) -> bool:
    """True when ``sha`` is HEAD or an ancestor of HEAD; in process, False on anything unreadable."""
    try:
        from coordinator_core.git import commit_walk
        from coordinator_core.git.git_dir import resolve_git_common_dir
        from coordinator_core.git.git_state import head_sha

        head = head_sha(root, fresh=True)
        if not (isinstance(sha, str) and sha and head):
            return False
        if head == sha:
            return True
        common_dir = resolve_git_common_dir(root)
        target = commit_walk.commit_meta(common_dir, sha)
        if target is None:
            return False
        return any(found == sha for found, _c in commit_walk.walk_since(common_dir, head, target["committer_epoch"]))
    except Exception:  # noqa: BLE001 -- an unreadable object store answers "not landed"
        return False


def already_landed_reply(root: Path, run_id: object, token: object, script_path: object) -> Optional[dict]:
    """The reply for a repeat call whose first call landed (its spent receipt's sha is on HEAD), else
    None. Writes nothing."""
    from coordinator_core.ops.dispatch_emit import run_token

    receipt = run_token.spent_receipt(root, run_id, token, script_path)
    if receipt is None:
        return None
    sha = receipt.get("sha")
    if not isinstance(sha, str) or not landed_on_head(root, sha):
        return None
    return {
        "committed": True,
        "sha": sha,
        ALREADY_LANDED_KEY: True,
        "rows": list(receipt.get("rows") or []),
        "paths": list(receipt.get("paths") or []),
        "error": None,
        "refused": None,
        "close": None,
    }


_SHA40_RE = re.compile(r"[0-9a-f]{40}")


def _chain_run_ids(root: Path, run_id: str) -> Optional[list]:
    """``run_id`` then its ``resumed_from`` predecessors, nearest first; None when a present run ledger does not parse."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    ids = [run_id]
    for _ in range(rl.CARRIED_HOP_CAP):
        try:
            rdir = rl.run_dir(root, ids[-1])
        except rl.LedgerRefused:
            return None
        if not (rdir / rl.RUN_FILE).exists():
            break
        ledger = rl.read_run(rdir)
        if ledger is None:
            return None
        prev = ledger.get(rl.RESUMED_FROM_FIELD)
        if not (isinstance(prev, str) and safe_id(prev)) or prev in ids:
            break
        ids.append(prev)
    return ids


def _chain_record_blobs(rdir: Path) -> Optional[dict]:
    """``{rel: blob}`` of a record's ``evicted.json`` then ``kept.json`` (chunk and post-checkpoint paths); None when a present file does not parse."""
    from coordinator_core.ops.dispatch_emit import halt_tree_evict, kept_work

    out: dict = {}
    for name in (halt_tree_evict.EVICTED_FILE, kept_work.KEPT_FILE):
        try:
            doc = json.loads((rdir / name).read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            return None
        if not isinstance(doc, dict):
            return None
        if name == halt_tree_evict.EVICTED_FILE:
            pairs = []
            for rel, entry in doc.items():
                if not (isinstance(entry, dict) and isinstance(entry.get("blob"), str)):
                    return None
                pairs.append((rel, entry["blob"]))
        else:
            chunks, post = doc.get("chunks") or {}, doc.get(kept_work.POST_CHECKPOINT_KEY) or {}
            if not (isinstance(chunks, dict) and isinstance(post, dict)):
                return None
            pairs = list(post.items())
            for chunk in chunks.values():
                paths = chunk.get("paths") if isinstance(chunk, dict) else None
                if not isinstance(paths, dict):
                    return None
                pairs += list(paths.items())
        for rel, blob in pairs:
            if isinstance(rel, str) and isinstance(blob, str) and blob:
                out.setdefault(rel, blob)
    return out


def _chain_blob_bytes(root: Path, common, rdir: Path, rel: str, blob: str) -> Optional[bytes]:
    """The bytes of kept or evicted ``blob``: the record's ``withheld-blobs/``, else the object store, else the tree file that still fingerprints to it."""
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.ops.dispatch_emit import halt_tree_evict, kept_work

    if not _SHA40_RE.fullmatch(blob):
        return None
    try:
        return (rdir / halt_tree_evict.BLOBS_DIR / blob).read_bytes()
    except OSError:
        pass
    try:
        obj = read_object(common, blob)
    except (OSError, ValueError):
        obj = None
    if obj is not None and obj[0] == "blob":
        return obj[1]
    if kept_work.fingerprint(root, rel) == blob:
        try:
            return (root / rel).read_bytes()
        except OSError:
            return None
    return None


def _chain_run_base(rdir: Path) -> Optional[str]:
    """The run's base sha: its halt marker's ``run_base_sha``, else its manifest's ``head_sha``."""
    for name, field in (("halted.json", "run_base_sha"), ("manifest.json", "head_sha")):
        try:
            doc = json.loads((rdir / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        base = doc.get(field) if isinstance(doc, dict) else None
        if isinstance(base, str) and _SHA40_RE.fullmatch(base):
            return base
    return None


def _chain_hunks_at_head(root: Path, common, rdir: Path, rel: str, blob: str, head_sha: str) -> bool:
    """True when every hunk the kept bytes add over the run's base is already in HEAD's bytes. In-process; an unreadable side is False."""
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.ops.dispatch_emit import halted_hold_release

    base_sha = _chain_run_base(rdir)
    kept = _chain_blob_bytes(root, common, rdir, rel, blob)
    head = read_object(common, head_sha)
    if base_sha is None or kept is None or head is None or head[0] != "blob":
        return False
    spec = f"{base_sha}:{rel}"
    base = halted_hold_release._blob_fetch_local(root, [spec])
    if base is None:
        return False
    base_text = (base[spec] or b"").decode("utf-8", "replace")
    kept_text = kept.decode("utf-8", "replace")
    head_text = head[1].decode("utf-8", "replace")
    if halted_hold_release._hunks_present(base_text, kept_text, head_text):
        return True
    own_texts = [kept_text]
    derived = _chain_derived_image(root, rdir.name, rel)
    if derived is not None and derived != kept_text:
        if halted_hold_release._hunks_present(base_text, derived, head_text):
            return True
        own_texts.insert(0, derived)
    return any(_hunks_contained(base_text, own, head_text) for own in own_texts)


_CONTAINMENT_MAX_LINES = 5000


def _chain_derived_image(root: Path, run_id: str, rel: str) -> Optional[str]:
    """The run's derived own image of ``rel`` (``own_delta_live.derive_own_delta``) as text; None when none derives."""
    from coordinator_core.ops.dispatch_emit import own_delta_live

    try:
        delta = own_delta_live.derive_own_delta(
            root, run_id, [rel], declared=own_delta_live.declared_paths(root, run_id)
        ).get(rel.replace("\\", "/"))
    except Exception:  # noqa: BLE001 -- an underivable image falls back to the recorded blob
        return None
    return delta.image.decode("utf-8", "replace") if delta is not None and delta.image is not None else None


def _hunks_contained(base: str, own: str, head: str) -> bool:
    """Per-hunk containment of ``own``'s change over ``base`` in ``head``, for a head a later merge changed beside the hunks.

    Each block ``own`` adds appears contiguously in ``head`` (whitespace-insensitive); each block it removes is absent
    from the ``head`` lines between the two ``base`` lines around the hunk that ``head`` kept (a removed line may recur
    elsewhere in ``head``). A file past ``_CONTAINMENT_MAX_LINES`` lines is False."""
    import difflib

    from coordinator_core.ops.dispatch_emit import halted_hold_release

    squash = halted_hold_release._squash
    base_l, own_l, head_l = base.splitlines(), own.splitlines(), head.splitlines()
    if max(len(base_l), len(own_l), len(head_l)) > _CONTAINMENT_MAX_LINES:
        import sys

        print(f"[land-run] advisory: containment not checked, file exceeds {_CONTAINMENT_MAX_LINES} lines", file=sys.stderr)
        return False
    hunks = [op for op in difflib.SequenceMatcher(None, base_l, own_l, autojunk=False).get_opcodes() if op[0] != "equal"]
    if not hunks:
        return True
    kept_at: dict = {}
    for tag, i1, i2, j1, _j2 in difflib.SequenceMatcher(None, base_l, head_l, autojunk=False).get_opcodes():
        if tag == "equal":
            kept_at.update({i1 + k: j1 + k for k in range(i2 - i1)})
    squashed_head = squash("\n".join(head_l))
    for _tag, i1, i2, j1, j2 in hunks:
        added = squash("\n".join(own_l[j1:j2]))
        if added and added not in squashed_head:
            return False
        removed = squash("\n".join(base_l[i1:i2]))
        if not removed or removed in added:
            continue
        before = next((kept_at[k] + 1 for k in range(i1 - 1, -1, -1) if k in kept_at), 0)
        after = next((kept_at[k] for k in range(i2, len(base_l)) if k in kept_at), len(head_l))
        if removed in squash("\n".join(head_l[before:max(before, after)])):
            return False
    return True


def chain_blobs_off_head(root: Path, run_id: object) -> list:
    """Sorted paths whose kept or evicted blob in the run's or a predecessor's record is not at HEAD.

    A blob is at HEAD when it equals HEAD's blob in check-in form or every hunk it adds over the run's base
    is present in HEAD's bytes. An unreadable ``kept.json``, ``evicted.json`` or run ledger (a present file
    that does not parse) or an unreadable HEAD names ``<unreadable chain record of {id}>``, never an empty
    list. One batched in-process ``head_blobs`` read; no git spawn."""
    if not (isinstance(run_id, str) and safe_id(run_id)):
        return []
    root = Path(root)
    try:
        from coordinator_core.git import git_state
        from coordinator_core.git.git_dir import resolve_git_common_dir
        from coordinator_core.ops.dispatch_emit import kept_work

        ids = _chain_run_ids(root, run_id)
        if ids is None:
            return [f"<unreadable chain record of {run_id}>"]
        own: dict = {}
        for rid in ids:
            rdir = record_dir(root, rid)
            blobs = _chain_record_blobs(rdir)
            if blobs is None:
                return [f"<unreadable chain record of {rid}>"]
            for rel, blob in blobs.items():
                own.setdefault(rel, (blob, rdir))
        if not own:
            return []
        heads = git_state.head_blobs(root, sorted(own))
        common = resolve_git_common_dir(root)
        off = []
        for rel, (blob, rdir) in own.items():
            if rel in heads:
                if kept_work.matches_committed(root, rel, blob, heads[rel][1]) or _chain_hunks_at_head(
                    root, common, rdir, rel, blob, heads[rel][1]
                ):
                    continue
            off.append(rel)
        return sorted(off)
    except Exception as exc:  # noqa: BLE001 -- an unreadable record or HEAD cannot prove "at HEAD": refuse
        import sys

        print(f"[land-run] advisory: chain blobs not compared with HEAD ({type(exc).__name__}: {exc})", file=sys.stderr)
        return [f"<unreadable chain record of {run_id}>"]


_OVERLAP_REMEDY = (
    "A peer commit changed a path this landing writes; refire after the peer's commit, since the "
    "run's paths changed under it."
)


def _redeem_or_answer(
    root: Path, run_id: object, token: str, script_path: object, token_state: Optional[dict] = None,
    params: Optional[dict] = None,
) -> Optional[dict]:
    """None when this call holds the claim (its identity lands in ``token_state["identity"]``); else the
    reply that ends it: ``already_landed`` from the spent receipt (of a halted run, shaped by
    ``land_run_halt.resend_reply`` against ``params``), ``run-token-in-flight`` for a claim a
    live, in-budget first call still holds (a dead or over-budget holder's claim is adopted by
    ``redeem_claim``), else ``run-token``."""
    from coordinator_core.ops.dispatch_emit import run_token

    budget = _claim_budget_secs()
    try:
        won = run_token.redeem_claim(root, run_id, token, script_path, budget_secs=budget, report_denial=True)
        if won is None and _readmitted_reviewed(root, run_id, token, script_path):
            won = run_token.redeem_claim(root, run_id, token, script_path, budget_secs=budget, report_denial=True)
    except PermissionError:
        return _error(
            "The run token matches, but this process cannot write the claim in the engine records. "
            "Continue the issued landing on the owning host.",
            refused="run-token-claim-denied",
        )
    except run_token.TokenUnreadable as exc:
        return _error(str(exc), refused="run-token-unreadable")
    if won is not None:
        if token_state is not None:
            token_state["identity"] = won
        return None
    landed = already_landed_reply(root, run_id, token, script_path)
    if landed is not None:
        carried = {str(p).replace("\\", "/") for p in landed.get("paths") or []}
        off_head = [p for p in chain_blobs_off_head(root, run_id) if p not in carried]
        if off_head:
            return _error(
                f"The run is not at HEAD: its kept or evicted blob differs from HEAD for {', '.join(off_head)}. "
                "Refire the run so its successor adopts that work.",
                refused="chain-kept-off-head",
            )
        from coordinator_core.ops.dispatch_emit.halted_run_route import _halted_marker

        if params is not None and _halted_marker(root, run_id) is not None:
            from coordinator_core.ops.dispatch_emit import land_run_halt

            return land_run_halt.resend_reply(root, params, landed)
        return landed
    if run_token.claim_pending(root, run_id, token, script_path):
        if _own_ended_claim_released(root, run_id, token, script_path):
            try:
                won = run_token.redeem_claim(root, run_id, token, script_path, budget_secs=budget)
            except run_token.TokenUnreadable as exc:
                return _error(str(exc), refused="run-token-unreadable")
            if won is not None:
                if token_state is not None:
                    token_state["identity"] = won
                return None
        return _error(
            "a first call of this run's landing still holds the run token claim and has not finished; "
            "this call committed nothing",
            refused="run-token-in-flight",
        )
    return _error(
        "params.run_token does not match a live, unspent token minted for params.run_id and this "
        "script (a token admits one landed commit). A run cut after review: pass params.run_id with "
        "--from-task-output <the run's task-output file>; its recorded land params are used",
        refused="run-token",
    )


def _own_ended_claim_released(root: Path, run_id: object, token: str, script_path: object) -> bool:
    """True when the run is halted and the pending claim is this thread's own, left by an earlier
    call that ended without settling it: released here so the halting run's commit can redeem."""
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.dispatch_emit.halted_run_route import _halted_marker

    return _halted_marker(root, run_id) is not None and run_token.release_own_ended_claim(
        root, run_id, token, script_path
    )


def _readmitted_reviewed(root: Path, run_id: object, token: str, script_path: object) -> bool:
    """True when the run's recorded land params carry this token and script and its retired
    receipt was restored to a live record, ready for one more `redeem`."""
    from coordinator_core.ops.dispatch_emit import run_token, terminal_commit_params_channel

    recorded = terminal_commit_params_channel.recorded_land_params(root, run_id)
    if recorded is None or recorded.get("run_token") != token or recorded.get("script_path") != script_path:
        return False
    return run_token.readmit_reviewed(root, run_id, token, script_path)


# ---- in-process tree reads --------------------------------------------------------------------


def _hashed_blob(root: Path, rel: str) -> Optional[str]:
    """The check-in blob sha of ``rel``'s worktree bytes (one read); ``_FILTERED`` when the file
    exists but its checkin filter cannot be reproduced (it then counts as differing); None when
    the file is absent."""
    from coordinator_core.git.commit import checkin_blob_sha

    try:
        sha = checkin_blob_sha(root, rel)
    except Exception:  # noqa: BLE001 -- unreadable bytes are settled below, never raised
        sha = None
    if sha is not None:
        return sha
    return _FILTERED if os.path.lexists(root / rel) else None


def _index_identities(root: Path, literals: Sequence[str]) -> dict:
    """``{path: IndexIdentity}`` for ``literals`` from one in-process index walk (no spawn); ``{}``
    when the index cannot be parsed, which sends every literal down the hash path."""
    from coordinator_core.git import git_index

    try:
        located = git_index.locate_selective(root, literals)
        return located if located is not None else git_index.scoped_index_identity(root, wanted=literals)
    except (git_index.IndexParseError, OSError):
        return {}


def _stat_first_blob(root: Path, rel: str, identity) -> Optional[str]:
    """``_hashed_blob``'s answer, reading no bytes when ``identity`` (the path's index entry) matches
    the worktree stat on size and nanosecond mtime: git's own hash of those bytes then stands in.
    A stat mismatch, a zero stored nanosecond field or a missing entry is always hashed."""
    if identity is not None and identity.mtime_nsec:
        try:
            st = os.stat(root / rel)
        except OSError:
            return None
        if (
            st.st_size & 0xFFFFFFFF == identity.size
            and st.st_mtime_ns // 1_000_000_000 == identity.mtime
            and st.st_mtime_ns % 1_000_000_000 == identity.mtime_nsec
        ):
            return identity.sha
    return _hashed_blob(root, rel)


_HEAD_SPINES = landing_halted_view._SPINES


def _head_entries(root: Path, paths: Sequence[str]) -> dict:
    """``{path: (mode, sha)}`` for ``paths`` in HEAD's tree, same answer as ``git_state.head_blobs``.
    HEAD's directory trees are kept per ``(root, HEAD sha)`` and a call reads only the directories
    no earlier call of the landing loaded, so a tree is read and parsed once however many path sets
    ask. Falls back to ``head_blobs`` when HEAD or a tree is unreadable."""
    from coordinator_core.git.git_state import head_blobs, head_sha

    wanted = list(dict.fromkeys(p for p in paths if p))
    if not wanted:
        return {}
    head = head_sha(root)
    found = landing_halted_view.tree_entries(root, head, wanted) if head is not None else None
    return head_blobs(root, wanted) if found is None else found


def _run_record_paths(root: Path, ask_run_dir: Optional[Path], anchor_only: bool) -> list:
    if ask_run_dir is None or anchor_only:
        return []
    from coordinator_core.git.ignore_match import IgnoreMatcher
    from coordinator_core.ops.dispatch_emit import process_artifact_policy
    from coordinator_core.ops.dispatch_emit.run_record_set import run_record_set

    if not process_artifact_policy.hosts_coordinator_state(root):
        return []

    def _ignored(paths: list) -> list:
        matcher = IgnoreMatcher(root)
        return [p for p in paths if matcher.ignored(p, False) is not False]

    got = run_record_set(root, ask_run_dir.name, ignored_among=_ignored)
    return [*got.untracked, *got.dirty_tracked]


def _dirty_among(root: Path, paths: Sequence[str]) -> tuple[set, set, dict]:
    """``(changed, ignored, head)``: ``changed`` are the literals differing from HEAD (present with
    other bytes, absent from HEAD, or tracked and gone); ``ignored`` the changed untracked ones a
    gitignore pattern covers; ``head`` the HEAD ``{path: (mode, sha)}`` entries."""
    from coordinator_core.git.ignore_match import IgnoreMatcher

    literals = list(dict.fromkeys(p for p in paths if p))
    head = _head_entries(root, literals)
    changed: set = set()
    index = _index_identities(root, literals)
    for p in literals:
        if (root / p).is_dir():
            continue
        now = _stat_first_blob(root, p, index.get(p))
        entry = head.get(p)
        if now is None:
            if entry is not None:
                changed.add(p)
        elif now == _FILTERED or entry is None or now != entry[1]:
            changed.add(p)
    ignored: set = set()
    untracked = [p for p in changed if p not in head and (root / p).exists()]
    if untracked:
        matcher = IgnoreMatcher(root)
        ignored = {p for p in untracked if matcher.ignored(p, False) is not False}
    return changed, ignored, head


# ---- the marker -------------------------------------------------------------------------------


def _own_prefix_files(root: Path, chunk, cache: dict) -> Optional[list]:
    """Files ``chunk``'s own report claims under its own declared prefixes (whole path segments).

    None when the chunk declares prefixes but its report is unreadable or carries no list."""
    if not chunk.prefixes:
        return []
    if chunk.report not in cache:
        cache[chunk.report] = _read_rel(root, chunk.report)
    text = cache[chunk.report]
    from coordinator_core.ops.dispatch_emit.commit_request import parse_prefix_claims

    claims = parse_prefix_claims(text) if text is not None else None
    if claims is None:
        return None
    bounded = [(p, p if p.endswith("/") else p + "/") for p in chunk.prefixes]
    return [c for c in claims if any(c == p or c.startswith(under) for p, under in bounded)]


def _zero_path_prefix_dirty(root: Path, chunks: Sequence, landing: Collection[str], cache: dict) -> dict:
    """``{chunk id: dirty files under its prefixes}`` for a credited chunk that declares prefixes yet lands nothing.

    Only such chunks pay for one scoped status read over their prefixes; ignored files are dropped.
    A status read that cannot answer leaves the refusal unfired (the dirty set is unknowable)."""
    from coordinator_core.ops.dispatch_emit import credit_gate
    from coordinator_core.ops.dispatch_emit.worktree_snapshot import worktree_snapshot

    landing = set(landing)
    zero: dict = {}
    for chunk in chunks:
        if not chunk.prefixes:
            continue
        bounds = [p.rstrip("/") + "/" for p in chunk.prefixes]
        own = [*chunk.paths, *(_own_prefix_files(root, chunk, cache) or [])]
        if any(p in landing for p in own) or any(p.startswith(u) for p in landing for u in bounds):
            continue
        zero[chunk.id] = list(chunk.prefixes)
    if not zero:
        return {}
    prefixes = sorted({p.rstrip("/") for ps in zero.values() for p in ps})
    snap = worktree_snapshot(root, [], prefixes, [])
    if snap is None:
        return {}
    found = sorted(p for p in snap.changed - landing if (root / p).is_file())
    dirty = set(found) - set(snap.ignored_among(found))
    return credit_gate.zero_path_prefix_credit(zero, {}, dirty)


def _unlanded_pairs(root: Path, chunks: Sequence, withhold_reason: Mapping, cache: dict) -> list:
    """``[(row id, path, reason)]`` for each credited chunk path ``withhold_reason`` keeps out of the commit.

    Read it again after every late withhold: a hold set after the credit gate leaves its row credited otherwise."""
    pairs: list = []
    for chunk in chunks:
        for p in [*chunk.paths, *(_own_prefix_files(root, chunk, cache) or [])]:
            reason = withhold_reason.get(p)
            if reason is not None and (chunk.id, p, reason) not in pairs:
                pairs.append((chunk.id, p, reason))
    return pairs


def _landing_contents(
    root: Path, request, credited_chunks: Sequence, unfinished: Collection[str], landed_ids: Collection[str],
    unlanded: Sequence, unlanded_rows: Collection[str], withhold_reason: Mapping, landing: Collection[str],
    held_ids: Collection[str],
) -> dict:
    """``{"holds", "left_out", "rows_left"}`` of a normal landing (`halt_commit_contents.contents`): the declared code
    files not in `landing` with their reasons, and each row of the run that did not land. Reads only; a failed
    dirty read adds no unfinished-row file."""
    from coordinator_core.ops.dispatch_emit import halt_commit_contents as hcc

    why: dict = {}
    for row, p, reason in unlanded:
        if reason != "reverted" and p not in landing:
            why.setdefault(p, str(reason))
    credited_ids = {c.id for c in credited_chunks}
    other = [c for c in request.chunks if c.id in unfinished and c.id not in credited_ids]
    other_paths = list(dict.fromkeys(p for c in other for p in c.paths))
    if other_paths:
        try:
            changed, ignored, _head = _dirty_among(root, other_paths)
            dirty = changed - ignored
        except Exception:  # noqa: BLE001 -- the landing stands; an unreadable store names no unfinished file
            dirty = set()
        for c in other:
            for p in c.paths:
                if p in dirty and p not in landing and p not in why:
                    why[p] = str(withhold_reason.get(p) or f"row {c.id} did not finish")
    rows_left: dict = {}
    for row in sorted(unlanded_rows):
        rows_left[row] = next((str(r) for rw, _p, r in unlanded if rw == row), "did not land")
    for c in request.chunks:
        if c.id not in credited_ids and c.id not in landed_ids and c.id not in rows_left:
            rows_left[c.id] = "held" if c.id in held_ids else "did not finish"
    return hcc.contents(landing, why, why, rows_left)


def _subject_rows_left(contributing: Sequence, manifest, left_paths: Sequence[str], unlanded: Sequence) -> list:
    """``[(row id, path, reason)]`` for each subject-named row whose declared path in ``left_paths`` stayed
    dirty after the commit and is not already reported unlanded. A row owns a path through its chunk paths
    or the manifest row's writes. Pure over the porcelain read already taken."""
    known = {(row, p) for row, p, _r in unlanded}
    rows = _subject_owned(contributing, manifest)
    reason = "declared write left dirty after the commit"
    return [
        (row, p, reason) for row, owned in sorted(rows.items()) for p in left_paths
        if p in owned and (row, p) not in known
    ]


def _subject_owned(contributing: Sequence, manifest) -> dict:
    """``{row id: owned paths}`` for each subject-named row: its chunk paths plus the manifest row's writes."""
    rows: dict = {c.id: set(c.paths) for c in contributing}
    for mrow in (manifest.rows if manifest is not None else ()):
        if mrow.id in rows:
            rows[mrow.id] |= set(mrow.writes)
    return rows


def _process_state(rel: str) -> bool:
    """True for a path in a corpus the run machinery itself writes."""
    if not rel.startswith("state/"):
        return False
    parts = rel.split("/")
    return len(parts) < 3 or parts[1] in _PROCESS_STATE_CORPORA


def _subject_product_paths(contributing: Sequence, manifest) -> set:
    """Every product path (not run record, process state or never-commit) a subject-named row owns."""
    from coordinator_core.ops.ceremony.commit_gates import is_never_commit

    skip = (RECORD_DIR_ROOT.rstrip("/") + "/", RUN_DIR_ROOT.rstrip("/") + "/")
    return {
        p for ps in _subject_owned(contributing, manifest).values() for p in ps
        if p and not p.startswith(skip) and not _process_state(p) and not is_never_commit(p)
    }


def _subject_dirty_left(
    root: Path, contributing: Sequence, manifest, landing: Collection[str], barred: Collection[str],
) -> list:
    """Sorted product paths a subject-named row owns that are dirty, present, and neither in ``landing`` nor
    in ``barred`` (a named withhold or a peer's hold)."""
    owned = sorted(p for p in _subject_product_paths(contributing, manifest) if p not in landing and p not in barred)
    if not owned:
        return []
    changed, ignored, _head = _dirty_among(root, owned)
    return [p for p in owned if p in changed and p not in ignored and (root / p).is_file()]


def _manifest_declared(manifest_abs: Optional[Path]) -> tuple[list, Optional[str]]:
    """``(declared product paths, staging head)`` from the stage manifest: its rows' ``writes`` minus
    run-record paths and process state; ``([], None)`` when unreadable."""
    if manifest_abs is None:
        return [], None
    try:
        data = json.loads(Path(manifest_abs).read_text(encoding="utf-8"))
        rows = data.get("rows")
    except (OSError, ValueError, AttributeError):
        return [], None
    skip = (RECORD_DIR_ROOT.rstrip("/") + "/", RUN_DIR_ROOT.rstrip("/") + "/")

    paths: list = []
    for row in rows if isinstance(rows, list) else ():
        writes = row.get("writes") if isinstance(row, dict) else None
        for w in writes if isinstance(writes, list) else ():
            if isinstance(w, str) and w and not w.startswith(skip) and not _process_state(w) and w not in paths:
                paths.append(w)
    head = data.get("head_sha")
    return paths, head if isinstance(head, str) and _SHA40.fullmatch(head) else None


# ---- the ledger gate and #60 ------------------------------------------------------------------


def _verified_only(resume: object) -> dict:
    raw = resume.get("verified_only") if isinstance(resume, dict) else None
    out: dict = {}
    for row_id, ev in (raw.items() if isinstance(raw, dict) else ()):
        if isinstance(ev, dict):
            command, observed = ev.get("command"), ev.get("observed")
            if isinstance(command, str) and command.strip() and isinstance(observed, str) and observed.strip():
                out[str(row_id)] = {"command": command.strip(), "observed": observed.strip()}
    return out


def _path_changed(common: Path, root: Path, base: str, rel: str) -> Optional[bool]:
    """Whether ``rel``'s worktree blob differs from its blob at commit ``base``; None when the tree
    object cannot be read."""
    from coordinator_core.git.rollback_check import ABSENT, _blob_at_commit

    at_base = _blob_at_commit(common, base, rel)
    if at_base is None:
        return None
    now = _worktree_blob(root, rel)
    if now is None:
        return at_base is not ABSENT
    return at_base is ABSENT or now == _FILTERED or now != at_base


def _halt_base(root: Path, resume: dict, plan_rel: Optional[str], stage_head: Optional[str]) -> tuple:
    """``(base, source)`` from ``halt_baseline.since_halt_base``: the first halt of the resume's
    chain, never the halt commit the fire itself wrote."""
    from coordinator_core.ops.dispatch_emit.halt_baseline import since_halt_base

    return since_halt_base(root, resume, plan_rel, stage_head)


def _fence_reply(fence: dict) -> dict:
    """Reply keys for a ledger resume's fence: ``footprint_breach`` when paths were withheld,
    ``footprint: "unrecorded"`` when the resume has no footprint artifact; ``{}`` off a resume."""
    if fence.get("breach"):
        return {"footprint_breach": list(fence["breach"])}
    if fence and not fence.get("recorded"):
        return {"footprint": "unrecorded"}
    return {}


def _widen_unguarded_breach(root: Path, ask_run_dir: Path, fence: dict) -> dict:
    """``fence`` with ``breach`` narrowed to the edit-guarded paths; each other breach path lands and
    is recorded as a widen of the run, so a footprint never withholds an ordinary edit."""
    from coordinator_core.ops.dispatch_emit.edit_guarded import is_edit_guarded
    from coordinator_core.ops.dispatch_emit.in_run_widen import record_widen

    breach = list(fence.get("breach") or ())
    guarded = [p for p in breach if is_edit_guarded(p, root)]
    for p in breach:
        if p not in guarded:
            record_widen(ask_run_dir, "landing", p)
    return {**fence, "breach": guarded} if breach else fence


def _leg_footprint_writes(root: Path, run_dir: Path) -> Optional[list]:
    """The string ``writes`` of the run's ``LEG_FOOTPRINT_FILE`` (record dir first, then the run
    dir), or ``None`` when no readable file carries a ``writes`` list."""
    data = None
    for home in (record_dir(root, run_dir.name) if safe_id(run_dir.name) else run_dir, run_dir):
        try:
            data = json.loads((home / LEG_FOOTPRINT_FILE).read_text(encoding="utf-8"))
            break
        except (OSError, ValueError):
            continue
    writes = data.get("writes") if isinstance(data, dict) else None
    if not isinstance(writes, list):
        return None
    return [w.replace("\\", "/") for w in writes if isinstance(w, str) and w]


def _remnant_record(root: Path, run_dir: Optional[Path]) -> Optional[dict]:
    """The run's ``recovery.json`` ``remnant`` object (its manifest dir, else its record dir); None when absent."""
    from coordinator_core.ops.dispatch_emit import ledger_recovery as lr

    if run_dir is None:
        return None
    for d in (run_dir, root / RECORD_DIR_ROOT / run_dir.name):
        try:
            remnant = json.loads((d / lr.RECOVERY_RECORD_FILE).read_text(encoding="utf-8")).get("remnant")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(remnant, dict):
            return remnant
    return None


def _remnant_breach(root: Path, run_dir: Path) -> list:
    """Paths the run's ``recovery.json`` ``remnant`` record shows the remnant-complete leg wrote
    outside its recorded footprint (``ledger_recovery.remnant_breach``); ``[]`` when absent."""
    from coordinator_core.ops.dispatch_emit import ledger_recovery as lr

    remnant = _remnant_record(root, run_dir)
    return lr.remnant_breach(remnant, root) if remnant is not None else []


def _resume_recorded_paths(root: Path, run_dir: Path, inline_review: object) -> list:
    """Repo-relative paths the run's earlier legs and review recorded as edited: the leg footprint's
    ``writes`` plus the review test-runner's ``edited``/``created`` where present."""
    from coordinator_core.ops.dispatch_emit.in_run_widen import widened_paths

    found = list(_leg_footprint_writes(root, run_dir) or ()) + widened_paths(run_dir)
    tests = inline_review.get("tests") if isinstance(inline_review, dict) else None
    if isinstance(tests, dict):
        for key in ("edited", "created"):
            listed = tests.get(key)
            if isinstance(listed, list):
                found.extend(p.replace("\\", "/") for p in listed if isinstance(p, str) and p)
    contained = (
        p for p in found
        if not PurePosixPath(p).is_absolute() and ".." not in PurePosixPath(p).parts and not re.match(r"^[A-Za-z]:", p)
    )
    return list(dict.fromkeys(contained))


def _footprint_fence(
    root: Path, run_dir: Path, resume: object, manifest_abs: Optional[Path], plan_rel: Optional[str],
) -> dict:
    """The ledger-resume footprint fence: ``{"recorded": False}`` when the run's record dir holds no
    readable ``LEG_FOOTPRINT_FILE``, else ``{"recorded": True, "breach": [paths]}`` naming each
    manifest-declared path changed since the halt base that the allowed set omits. The allowed set is
    the artifact's recorded ``writes`` plus the ``writes`` of the plan rows serving the blocking ids,
    read at landing (the re-plan leg appends rows after the artifact is written). No spawn: it reuses
    the in-process tree read of ``_work_since_halt``."""
    if not isinstance(resume, dict):
        return {"recorded": False}
    writes = _leg_footprint_writes(root, run_dir)
    if writes is None:
        return {"recorded": False}
    from coordinator_core.ops.dispatch_emit import footprint_breach
    from coordinator_core.ops.dispatch_emit.in_run_widen import widened_paths

    from coordinator_core.ops.dispatch_emit.write_baseline import predecessor_withheld

    allowed = set(writes) | set(widened_paths(run_dir)) | set(
        footprint_breach.serving_writes(root / plan_rel if plan_rel else None, resume.get("blocking") or [])
    ) | predecessor_withheld(root, _cited_sizing(root, plan_rel), run_dir)
    paths, stage_head = _manifest_declared(manifest_abs)
    base, _source = _halt_base(root, resume, plan_rel, stage_head)
    if base is None:
        return {"recorded": True, "breach": []}
    from coordinator_core.git.git_dir import resolve_git_common_dir

    common = resolve_git_common_dir(root)
    breach = [p for p in paths if p not in allowed and _path_changed(common, root, base, p)]
    return {"recorded": True, "breach": breach}


def _work_since_halt(root: Path, base: str, declared: Sequence[str], withheld: dict) -> Optional[str]:
    """How a refire's declared product relates to the halt commit ``base``: ``"changed"`` when a
    declared path's worktree blob differs from the blob at ``base``; ``"withheld-pending"`` when none
    does but a path the halt withheld is dirty against HEAD (the halt left it with the halt state's own
    bytes, so it reads unchanged against ``base`` while it is the work to land); ``"unchanged"``
    otherwise; None when a tree object cannot be read."""
    from coordinator_core.git.git_dir import resolve_git_common_dir

    common = resolve_git_common_dir(root)
    for p in declared:
        moved = _path_changed(common, root, base, p)
        if moved is None:
            return None
        if moved:
            return "changed"
    return "withheld-pending" if _withheld_pending(root, declared, withheld) else "unchanged"


def _withheld_pending(root: Path, declared: Sequence[str], withheld: dict) -> bool:
    """True when a declared path the halt withheld is dirty against HEAD. Independent of the halt
    base, so a caller can answer it before resolving the base."""
    pending = [p for p in declared if p in withheld]
    if not pending:
        return False
    head = _head_entries(root, pending)
    index = _index_identities(root, pending)
    for p in pending:
        now = _stat_first_blob(root, p, index.get(p))
        entry = head.get(p)
        if now is None:
            if entry is not None:
                return True
        elif entry is None or now == _FILTERED or now != entry[1]:
            return True
    return False


UNREADABLE_HALT_RECORD = "unreadable-halt-record"
HOLDERS_UNKNOWN = "holder list unavailable, repeat"
HOLD_REASON = "hold-reason"  # `holders_out` key of the refusal text behind an `UNREADABLE_HALT_RECORD` hold


def _read_markers_strict(root: Path, exclude_run: Optional[str], skip: frozenset = frozenset()) -> None:
    """Read every in-TTL sibling record dir's `halted.json` strictly, bar the run ids in `skip` (runs whose
    index entry already shows they withhold none of the landing); ValueError on a corrupt or
    unreadable one (absent is fine). `_unlanded_run_ids` cannot list such a run, so it is scanned here.
    Cost: one stat per in-TTL record dir outside `skip`, plus one read where a marker exists that no claim row
    was derived from; the record-dir listing and stamps come from `halted_hold_release.record_stamps`, read once
    per `release_scope`."""
    import os
    import time

    from coordinator_core.ops.dispatch_emit import halted_hold_release, halted_run, halted_withheld_index, run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    now = time.time()
    base = Path(root) / RECORD_DIR_ROOT
    for name, stamp in halted_hold_release.record_stamps(root):
        if name == exclude_run or name in skip or (stamp is not None and now - stamp > run_token.TTL_SECONDS):
            continue
        try:
            st = os.stat(os.path.join(base, name, halted_withheld_index.HALTED_FILE))
        except FileNotFoundError:
            continue
        except OSError:
            st = None
        if st is None or not halted_withheld_index.marker_was_read(root, name, st):
            halted_run.read_strict(base / name)


# `minted_before` no token-only run precedes: `_unlanded_run_ids` lists halted runs alone, as `foreign_halted_withheld` keeps only those.
_NO_SENIOR_TOKEN_RUN = (float("-inf"), "")


def _hold_unknown(wanted: Sequence[str], reason: str, holders_out: Optional[dict]) -> dict:
    """Every wanted path held by an unknown holder; `reason` tells the operator the way out."""
    import logging

    logging.getLogger(__name__).warning("%s: %s", reason, ", ".join(sorted(wanted)))
    if holders_out is not None:
        holders_out[HOLD_REASON] = reason
    return {p: UNREADABLE_HALT_RECORD for p in wanted}


def foreign_halted_withheld(
    root: Path, run_id: Optional[str], plan_rel: Optional[str], paths: Sequence[str],
    holders_out: Optional[dict] = None,
) -> dict:
    """`{path: holding run id}` for each of `paths` another still-held halted run withholds.
    `holders_out`, when given, receives `{path: [every holding run id]}` for the returned paths,
    or `{HOLD_REASON: text}` when the holders are unknown.

    A landing run's own declaration never overrides this: the other run's hunks sit in the path. A halted
    run the landing releases (`halted_hold_release`) holds nothing; `_unlanded_run_ids` already drops it.
    A corrupt or unreadable `halted.json` (absent is not) in any unlanded run's record dir holds every
    wanted path (`UNREADABLE_HALT_RECORD`), as does an unknown run list and an OSError or ValueError; any other
    exception propagates.
    """
    wanted = [p for p in paths if p]
    if not wanted:
        return {}
    try:
        from coordinator_core.ops import warp_run_deliverable
        from coordinator_core.ops.dispatch_emit import run_ownership, sibling_claims

        from coordinator_core.ops.dispatch_emit import halted_hold_release

        # One batched cat-file for the kept blobs of halted runs withholding a wanted path: unscoped, release_reason spawns git per run.
        with halted_hold_release.blob_scope(root):
            _read_markers_strict(root, run_id, sibling_claims.index_clear_runs(root, wanted))
            halted_hold_release.prefetch_kept_blobs(root, sibling_claims.halted_records(root, run_id, wanted))
            try:
                unlanded = list(sibling_claims._unlanded_run_ids(
                    root, run_id, plan_rel, minted_before=_NO_SENIOR_TOKEN_RUN, covering=wanted,
                ))
            except sibling_claims.LiveIndexUnavailable:  # unknown is not "nobody holds"
                return _hold_unknown(wanted, HOLDERS_UNKNOWN, holders_out)
            # held_paths frees a withheld path whose kept hunks are already at HEAD (hand-committed).
            live = {
                rid: run_ownership.LiveRun(withheld=halted_hold_release.held_paths(root, rid, run_id, plan_rel))
                for rid in unlanded
                if warp_run_deliverable._halted(root, rid)
            }
        if run_id and live:
            # A holder in the landing run's own lineage (resumed_from chain, same sizing) is its own earlier attempt, not a peer.
            from coordinator_core.ops.dispatch_emit import run_hunk_claims

            kin = run_hunk_claims.own_lineage(root, run_id, {rid: True for rid in live})
            live = {rid: r for rid, r in live.items() if rid not in kin}
        if not any(r.withheld for r in live.values()):
            return {}
        every = run_ownership.foreign_withheld_holders(run_id or "", wanted, live)
        out = {p: owners[0] for p, owners in every.items()}
        if out:
            # A phantom or criterion-met holder is released here, before its withhold is applied.
            from coordinator_core.ops.dispatch_emit import peer_hunk_gate

            kept = set(peer_hunk_gate._release_criterion_met(
                root, sorted(out.items()), landing_run_id=run_id, landing_plan=plan_rel,
            ))
            out = {p: rid for p, rid in out.items() if (p, rid) in kept}
        if holders_out is not None:
            holders_out.update({p: every[p] for p in out})
        return out
    except (OSError, ValueError) as exc:  # a hold that cannot be computed holds
        return _hold_unknown(wanted, f"{UNREADABLE_HALT_RECORD} ({exc}): repair or restore it, then repeat", holders_out)


def _measured_released_holds(
    root: Path, measured: Optional[dict], foreign_held: Mapping, holders: Mapping,
) -> dict:
    """`{path: [halted holder ids]}` of the `foreign_held` paths whose worktree blob is the blob the run's
    measured-rev record carries: the verified tree already contains the halted holders' hunks, so the
    path lands whole. A path whose bytes differ from the record, or a record that is absent or
    unreadable, stays held. Hash-only: spawns nothing."""
    blobs = measured.get("blobs") if isinstance(measured, dict) and not measured.get("unreadable") else None
    if not isinstance(blobs, dict) or not foreign_held:
        return {}
    from coordinator_core.git.commit import checkin_blob_sha

    out: dict = {}
    for p in foreign_held:
        want = blobs.get(p)
        if not want or foreign_held[p] == UNREADABLE_HALT_RECORD:
            continue
        try:
            same = checkin_blob_sha(root, p) == want
        except Exception:  # noqa: BLE001 -- unknown bytes keep the hold
            same = False
        if same:
            out[p] = list(holders.get(p) or [foreign_held[p]])
    return out


def _merge_in_progress(root: Path) -> bool:
    """A merge commit cannot carry own-hunk staging, so a narrowed halted hold is not attempted over one."""
    try:
        from coordinator_core.git.git_dir import resolve_git_dir

        return (resolve_git_dir(root) / "MERGE_HEAD").exists()
    except Exception:  # noqa: BLE001 -- unknown keeps the whole-path hold
        return True


def _released_holder_clear(root: Path, run_id: str, paths: Sequence[str]) -> dict:
    """`{path: (own hunks, halted run id, True)}`, the `halted_clear` shape, for each path no hold covers whose
    tree still carries lines a halted run recorded: its hold was released, its lines were not landed.

    A path is absent when any excluded line has a live, unknown or unhalted owner, when an owner released that
    path by name (its lines were adopted on purpose), when no whole hunk is the run's own, or when the own lines
    share a hunk with the peer's. Never raises."""
    out: dict = {}
    try:
        from coordinator_core.ops.dispatch_emit import co_declared_settle, co_tenant_owner, own_hunk_stage
        from coordinator_core.ops.dispatch_emit.halted_hold_release import released_path_reasons
        from coordinator_core.ops.dispatch_emit.halted_record_commit import _candidate_for

        named = co_tenant_owner.peer_hunk_runs_many(root, paths, exclude_run_id=run_id) if paths else {}
        for path in (p for p in paths if named.get(p)):
            res = _candidate_for(root, run_id, path, declared=True)
            excluded = res.get("excluded") or []
            owners = {e.get("owner") for e in excluded}
            if "bytes" not in res or not owners or res.get("ambiguous") or not all(
                isinstance(o, str) and safe_id(o) and co_declared_settle.sibling_halted(root, o)
                and path not in released_path_reasons(root, o) for o in owners
            ):
                continue
            diff = own_hunk_stage.read_diff(root, [path]).get(path)
            if diff is None:
                continue
            head_lines = diff.head_bytes.splitlines(keepends=True)
            kept = own_hunk_stage._hunks_of(path, head_lines, res["bytes"].splitlines(keepends=True))
            anchors = {(h.old_start, h.old_len, h.new_len) for h in kept}
            own = [h for h in diff.hunks if (h.old_start, h.old_len, h.new_len) in anchors]
            if own and own_hunk_stage.splice_hunks(
                path, head_lines, own_hunk_stage._worktree_lines(root, path),
                sorted((h.old_start, h.old_len, h.new_start, h.new_len) for h in own),
            ) == res["bytes"]:
                out[path] = (own, sorted(owners)[0], True)
    except Exception:  # noqa: BLE001 -- unread evidence names no peer: the path lands as it did before
        return out
    return out


def _halted_only_release(
    root: Path, run_id: Optional[str], plan_rel: Optional[str], foreign_held: dict, declared: Sequence[str],
    minted_before: Optional[tuple],
) -> Optional[list]:
    """Ids of the halted runs whose hold on `foreign_held` the landing run `run_id` may override, else None.

    Armed only when `run_id` itself carries a halted marker (the door `record_halted_run_landed` takes),
    `halted_hold_release.halted_only_withholders` names every withholder and each is a halted run. A
    peer's claim never gates it (DR-474: claims are provenance; a halted run holds nothing). Whole paths
    only: the caller lands the held paths as ordinary candidates. Never raises; None keeps the exclusion.
    """
    if not foreign_held or not run_id:
        return None
    try:
        from coordinator_core.ops.dispatch_emit import halted_hold_release, halted_run
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        marker = halted_run._read(record_dir(root, run_id))
        if not marker or marker.get("status") != halted_run.STATUS_HALTED:
            return None
        holders = halted_hold_release.halted_only_withholders(root, run_id)
        if not holders or not set(foreign_held.values()) <= set(holders):
            return None
        return list(holders)
    except Exception:  # noqa: BLE001 -- unknown claim: the refusal stands
        return None


def _record_halted_auto_landed(root: Path, run_id: str, sha: str, session_id: Optional[str]) -> dict:
    """Close `run_id` as landed at `sha` through `dispatch.record_halted_run_landed`, in process. Never raises."""
    try:
        from coordinator_core.ops.dispatch_emit import halted_run_landed

        params = {"run_id": run_id, "sha": sha, **({"session_id": session_id} if session_id else {})}
        out = halted_run_landed._handler(params, root)
        return {"run_id": run_id, "ok": bool(out.get("ok")), **({"error": out["error"]} if out.get("error") else {})}
    except Exception as exc:  # noqa: BLE001 -- the commit stands
        return {"run_id": run_id, "ok": False, "error": f"{type(exc).__name__}: {exc}"}


def _em_discharged_rows(resume: object, items: Sequence) -> frozenset:
    """Ids of ``met`` verdict items an EM-performed row discharged between halts: the resume's
    ``em_discharged`` map ``{plan row id: text}`` links to an item when the item's ``met_by`` names a
    discharged row id, or a discharge text names the item's id, as a whole token. The EM's landed
    commit is the work since the halt, so the row owes no diff. No git, no I/O. The same item
    must be ``blocking`` to be judged at all, so a discharge never credits a row outside the resume."""
    raw = resume.get(RESUME_LEDGER_EM_DISCHARGED_FIELD) if isinstance(resume, dict) else None
    if not isinstance(raw, dict) or not raw:
        return frozenset()

    def names(text: object, token: str) -> bool:
        return re.search(rf"(?<![\w-]){re.escape(token)}(?![\w-])", str(text)) is not None

    out: set = set()
    for item in items:
        if not isinstance(item, dict) or item.get("status") != "met":
            continue
        rid, met_by = str(item.get("id")), item.get("met_by")
        met_text = " ".join(str(m) for m in met_by) if isinstance(met_by, (list, tuple)) else str(met_by or "")
        if any(names(met_text, str(row)) or names(text, rid) for row, text in raw.items()):
            out.add(rid)
    return frozenset(out)


def _halt_gap_lines(root: Path, resume: object) -> dict:
    """``{row_id: {"remaining": [str]}}`` of a ledger resume's halt gap lines: the payload's
    ``remaining`` mapping when present, else the halt record's. File reads only; ``{}`` when unknown."""
    from coordinator_core.ops.dispatch_emit import ask_contract as ac

    if not isinstance(resume, dict):
        return {}
    payload = resume.get(ac.RESUME_LEDGER_REMAINING_FIELD)
    if isinstance(payload, dict) and payload:
        return payload
    run_id, halt_sha = resume.get("run_id"), resume.get("halt_sha")
    if not isinstance(run_id, str):
        return {}
    record = ac.read_halt_record(root, run_id, halt_sha if isinstance(halt_sha, str) else None)
    return dict(record.remaining) if record is not None else {}


_POST_LAND_LINE = re.compile(
    r"\bEM\b[^.\n]*post[- ]land|post[- ]land[^.\n]*\bEM\b|\bafter the\b[^.]*\broll\b|\binstalled[- ]build\b[^.]*\blive\b|\blive\b[^.]*\binstalled[- ]build\b",
    re.IGNORECASE,
)
_POST_COMMIT_LIVE_LINE = re.compile(r"\blive[- ](?:proof|measure)", re.IGNORECASE)


def _is_post_land_gap(line: str, status: object) -> bool:
    """True when a halt gap line is an EM post-land step: it names the EM's post-land work, a roll, or an
    installed-build live proof, or the item is ``post_commit`` and the line is a live proof/measure."""
    return bool(_POST_LAND_LINE.search(line)) or (status == "post_commit" and bool(_POST_COMMIT_LIVE_LINE.search(line)))


def _post_land_gaps(resume: object, verdict: object, gap_lines: object) -> list:
    """``[{id, gap}]`` for each blocking met/post_commit verdict row's halt gap line that is an EM post-land
    step: discharged by landing, owed to the EM afterwards. Pure; a line the verdict closed is not listed."""
    blocking = resume.get("blocking") if isinstance(resume, dict) else None
    items = verdict.get("items") if isinstance(verdict, dict) else None
    if not isinstance(blocking, list) or not isinstance(items, list) or not isinstance(gap_lines, dict):
        return []
    out: list = []
    for item in items:
        if not isinstance(item, dict) or item.get("id") not in blocking or item.get("status") not in ("met", "post_commit"):
            continue
        entry = gap_lines.get(str(item["id"]))
        lines = entry.get("remaining") if isinstance(entry, dict) else entry
        for line in lines if isinstance(lines, (list, tuple)) else ():
            if isinstance(line, str) and line.strip() and _is_post_land_gap(line.strip(), item.get("status")):
                out.append({"id": str(item["id"]), "gap": line.strip()})
    return out


def record_post_land_gaps(root: Path, run_id: str, plan_rel: Optional[str], resume: object, verdict: object) -> list:
    """Open one owed item per EM post-land gap line through ``owed_leg_queue.write_owed_legs`` (id
    ``<row>-post-land-<n>``, reason ``post-land-gap``, detail the gap line). Returns the written paths;
    never raises: a failed write leaves the landing to stand."""
    try:
        from coordinator_core.ops.dispatch_emit import owed_leg_queue

        gaps = _post_land_gaps(resume, verdict, _halt_gap_lines(root, resume))
        owed = [
            {"id": f"{g['id']}-post-land-{n}", "reason": "post-land-gap", "detail": g["gap"]}
            for n, g in enumerate(gaps, 1)
        ]
        return owed_leg_queue.write_owed_legs(root, run_id, plan_rel or "", owed) if owed else []
    except Exception:  # noqa: BLE001 -- the landing stands
        return []


def record_published_checks(root: Path, run_id: str, plan_rel: Optional[str], verdict: object) -> list:
    """Open one owed item per normalized ``post_commit`` verdict item naming ``PUBLISHED_CHECK_ACT``
    through ``owed_leg_queue.write_owed_legs`` (id ``<row>-published-check``, reason
    ``published-entry-check``, detail the item's evidence or requirement). Returns the written paths;
    never raises: a failed write leaves the landing to stand.

    Trap: ``apply_verdict`` registers such an item ``met``; this record is its only open trace."""
    try:
        from coordinator_core.ops.dispatch_emit import owed_leg_queue, requirements_ledger

        items = requirements_ledger.normalize_verdict(verdict)
        items = items.get("items") if isinstance(items, dict) else None
        owed = []
        for item in items if isinstance(items, list) else ():
            if not isinstance(item, dict) or item.get("status") != "post_commit" or not item.get("id"):
                continue
            acts = item.get("post_commit_acts")
            if requirements_ledger.PUBLISHED_CHECK_ACT not in (acts if isinstance(acts, list) else ()):
                continue
            detail = item.get("evidence") or item.get("requirement") or ""
            owed.append({"id": f"{item['id']}-published-check", "reason": "published-entry-check", "detail": str(detail)})
        return owed_leg_queue.write_owed_legs(root, run_id, plan_rel or "", owed) if owed else []
    except Exception as exc:  # noqa: BLE001 -- the landing stands
        import sys

        print(f"record_published_checks: run {run_id}: owed published check not recorded: {exc}", file=sys.stderr)
        return []


_SERVING_CHECK_RE = re.compile(
    r"\b(?:serving|serves|served)\b[^.\n]*\b(?:daemon|build|commit|sha)\b|\b(?:daemon|server)\b[^.\n]*\bserv(?:ing|es|ed)\b",
    re.IGNORECASE,
)
_POST_LANDING_DONE = frozenset({"done", "landed", "discharged", "withdrawn", "cancelled"})


def _post_landing_rows(plan_text: Optional[str]) -> list:
    """``[{id, register_rows, recheck}]`` for each open ``em_run`` spine row whose check needs the landed
    build: its acceptance names the installed build, a reinstall, or the serving daemon/build. ``recheck``
    is the first acceptance line starting ``coordinator-invoke`` or ``python``, else the first line. Pure;
    an unreadable plan yields ``[]``."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    if not plan_text:
        return []
    try:
        spine = rl._spine_rows(plan_text) or []
    except Exception:  # noqa: BLE001 -- an unreadable plan owes nothing
        return []
    out: list = []
    for row in spine:
        if not (isinstance(row, dict) and row.get("id") and row.get("em_run") is True):
            continue
        if str(row.get("disposition") or "open") in _POST_LANDING_DONE:
            continue
        acceptance = row.get("acceptance")
        if not (isinstance(acceptance, str) and (rl.is_installed_build_proof(row) or _SERVING_CHECK_RE.search(acceptance))):
            continue
        lines = [ln.strip() for ln in acceptance.splitlines() if ln.strip()]
        recheck = next((ln for ln in lines if rl._RECHECK_LINE_RE.match(ln)), lines[0] if lines else "")
        regs = row.get("register_rows")
        out.append({"id": str(row["id"]), "register_rows": [str(r) for r in regs] if isinstance(regs, list) else [], "recheck": recheck})
    return out


def owed_post_landing(plan_text: Optional[str], sha: str, extra: object = ()) -> list:
    """``[{sha, command, row}]``: the post-landing verification debt a landing at ``sha`` owes, one item
    per ``_post_landing_rows`` row plus each ``extra`` ``{id, recheck}`` proof not already named. Pure."""
    seen: dict = {}
    extras = [e for e in extra if isinstance(e, dict)] if isinstance(extra, (list, tuple)) else []
    for p in [*_post_landing_rows(plan_text), *extras]:
        if p.get("id") and p.get("recheck") and str(p["id"]) not in seen:
            seen[str(p["id"])] = {"sha": sha, "command": str(p["recheck"]), "row": str(p["id"])}
    return list(seen.values())


def record_owed_post_landing(
    root: Path, run_id: str, plan_rel: Optional[str], plan_text: Optional[str], sha: str, extra: object = (),
) -> list:
    """Compute ``owed_post_landing`` for the landing at ``sha`` and open one owed item per entry (the
    ``post-land-proof`` record, its detail naming the landed sha). Returns the items for the landing
    reply; never raises: a failed write leaves the landing to stand and still returns the items."""
    try:
        items = owed_post_landing(plan_text, sha, extra)
    except Exception:  # noqa: BLE001 -- the landing stands
        return []
    if not items:
        return items
    try:
        from coordinator_core.ops.dispatch_emit import owed_leg_queue

        stamp = _landed_stamp(root, sha)
        owed_leg_queue.write_owed_legs(root, run_id, plan_rel or "", [
            {
                "id": f"{i['row']}-post-land-proof", "reason": "post-land-proof", "kind": "post_land_proof",
                "recheck": i["command"],
                "detail": f"{i['row']}: check against the build serving {i['sha']}",
                **stamp,
            }
            for i in items
        ])
    except Exception:  # noqa: BLE001 -- the landing stands
        pass
    return items


def _landed_stamp(root: Path, sha: Optional[str]) -> dict:
    """``{landed_sha, landed_tree}`` for the checkpoint commit ``sha`` (full hex, lowercase), or ``{}``
    when ``sha`` is unknown or malformed. ``landed_tree`` is omitted when git cannot resolve it (the
    receipt check then refuses, fail closed)."""
    if not (isinstance(sha, str) and re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", sha.strip())):
        return {}
    from coordinator_core.ops.dispatch_emit import post_commit_observation

    full = sha.strip().lower()
    tree = post_commit_observation.tree_of(root, full)
    return {"landed_sha": full, **({"landed_tree": tree} if tree else {})}


def record_post_land_proofs(
    root: Path, run_id: str, plan_rel: Optional[str], proofs: object, landed_sha: Optional[str] = None,
) -> list:
    """Open one typed owed item per installed-build proof row (``proofs`` = ``[{id, recheck}]``) through
    ``owed_leg_queue.write_owed_legs`` (id ``<row>-post-land-proof``, reason ``post-land-proof``, kind
    ``post_land_proof``, ``recheck`` the row's acceptance command). ``landed_sha``, once the checkpoint
    commit exists, stamps ``landed_sha`` and ``landed_tree`` on each leg. Returns the written paths; never
    raises: a failed write leaves the landing to stand."""
    try:
        from coordinator_core.ops.dispatch_emit import owed_leg_queue

        stamp = _landed_stamp(root, landed_sha) if isinstance(proofs, (list, tuple)) and proofs else {}
        owed = [
            {
                "id": f"{p['id']}-post-land-proof", "reason": "post-land-proof", "kind": "post_land_proof",
                "recheck": p["recheck"],
                "detail": f"{p['id']}: needs the landed commit measured on a running local checkout (reinstall it first) before its re-check can run",
                **stamp,
            }
            for p in proofs if isinstance(p, dict) and p.get("id") and p.get("recheck")
        ] if isinstance(proofs, (list, tuple)) else []
        return owed_leg_queue.write_owed_legs(root, run_id, plan_rel or "", owed) if owed else []
    except Exception as exc:  # noqa: BLE001 -- the landing stands
        import sys

        print(f"record_post_land_proofs: run {run_id}: owed proof not recorded: {exc}", file=sys.stderr)
        return []


def installed_build_proof_items(verdict: object) -> list:
    """The verdict's ``post_commit`` items naming ``installed_build_proof``: each owes an observation."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger

    normalized = requirements_ledger.normalize_verdict(verdict)
    items = normalized.get("items") if isinstance(normalized, dict) else None
    return [
        item for item in (items if isinstance(items, list) else ())
        if isinstance(item, dict) and item.get("status") == "post_commit" and item.get("id")
        and requirements_ledger.INSTALLED_BUILD_PROOF_ACT in (
            item["post_commit_acts"] if isinstance(item.get("post_commit_acts"), list) else ()
        )
    ]


def record_post_commit_observations(
    root: Path, run_id: str, plan_rel: Optional[str], verdict: object, landed_sha: Optional[str],
    skip_ids: Collection[str] = (),
) -> list:
    """Open one SHA-stamped ``post_land_proof`` leg per verdict item with status ``post_commit`` whose
    ``post_commit_acts`` names ``installed_build_proof`` (id ``<item>-post-land-proof``, ``recheck`` the
    item's evidence or requirement), skipping ``skip_ids`` already opened by the plan-row path. Returns the
    written paths; never raises: a failed write leaves the landing to stand."""
    try:
        from coordinator_core.ops.dispatch_emit import owed_leg_queue

        proof_items = installed_build_proof_items(verdict)
        if not proof_items:
            return []
        stamp = _landed_stamp(root, landed_sha)
        if not stamp:
            return []
        owed = []
        for item in proof_items:
            leg_id = f"{item['id']}-post-land-proof"
            if leg_id in skip_ids:
                continue
            detail = str(item.get("evidence") or item.get("requirement") or "")
            owed.append({
                "id": leg_id, "reason": "post-land-proof", "kind": "post_land_proof",
                "recheck": detail or f"measure the landed commit for {item['id']}",
                "detail": f"{item['id']}: needs the landed commit measured on a running box", **stamp,
            })
        return owed_leg_queue.write_owed_legs(root, run_id, plan_rel or "", owed) if owed else []
    except Exception as exc:  # noqa: BLE001 -- the landing stands
        import sys

        print(f"record_post_commit_observations: run {run_id}: observation not recorded: {exc}", file=sys.stderr)
        return []


def _owe_installed_build_proofs(result: dict, verdict: object, plan_text: Optional[str]) -> tuple[dict, list]:
    """``(result, proofs)``: every ``not_met`` verdict item whose register id is served only by
    installed-build proof rows leaves the blocking failures (``result`` passes when none remain) and
    returns in ``open``; ``proofs`` is the ``[{id, recheck}]`` of the proof rows to owe. A register id
    any other plan row serves keeps blocking."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger

    items = verdict.get("items") if isinstance(verdict, dict) else None
    if not (plan_text and result.get("failures") and isinstance(items, list)):
        return result, []
    try:
        spine = requirements_ledger._spine_rows(plan_text) or []
        proofs = _post_landing_rows(plan_text)
    except Exception:  # noqa: BLE001 -- an unreadable plan owes nothing
        return result, []
    proof_ids = {p["id"] for p in proofs}
    by_register: dict = {}
    for p in proofs:
        for reg in p["register_rows"]:
            by_register.setdefault(reg, []).append(p)
    served_elsewhere = {
        str(reg) for row in spine
        if isinstance(row, dict) and str(row.get("id")) not in proof_ids
        for reg in (row.get("register_rows") or ()) if isinstance(row.get("register_rows"), list)
    }
    owed_ids = {
        str(i["id"]) for i in items
        if isinstance(i, dict) and i.get("status") == "not_met" and str(i.get("id")) in by_register
        and str(i.get("id")) not in served_elsewhere
    }
    if not owed_ids:
        return result, []
    failures = [f for f in result["failures"] if not (isinstance(f, dict) and str(f.get("id")) in owed_ids)]
    if len(failures) == len(result["failures"]):
        return result, []
    owed_proofs = list({p["id"]: {"id": p["id"], "recheck": p["recheck"]} for i in sorted(owed_ids) for p in by_register[i]}.values())
    opened = [{"id": i, "reason": "owed-post-land-proof " + ", ".join(p["id"] for p in by_register[i])} for i in sorted(owed_ids)]
    out = {**result, "failures": failures, "open": [*(result.get("open") or []), *opened]}
    if not failures:
        out["pass"] = True
    return out, owed_proofs


def _unclosed_halt_gaps(resume: object, verdict: object, gap_lines: object, reverify: object = None) -> list:
    """``[{id, reason}]`` for each blocking row the verdict calls met or post_commit while one of its
    halt gap lines (stripped, exact) has no ``gaps_closed`` entry of the same gap with a non-empty
    ``how``. Pure; rows with no gap lines owe nothing.

    A gap line that is ``commit`` or one of the item's ``post_commit_acts`` is discharged by the commit itself.

    Trap: checks coverage only; ``how`` is the judge's prose and its truth is not verified here."""
    from coordinator_core.ops.dispatch_emit.ask_contract import GAPS_CLOSED_FIELD, HALT_GAP_UNCLOSED_REASON

    blocking = resume.get("blocking") if isinstance(resume, dict) else None
    items = verdict.get("items") if isinstance(verdict, dict) else None
    if not isinstance(blocking, list) or not isinstance(items, list) or not isinstance(gap_lines, dict):
        return []
    failures: list = []
    for item in items:
        if not isinstance(item, dict) or item.get("id") not in blocking or item.get("status") not in ("met", "post_commit"):
            continue
        entry = gap_lines.get(str(item["id"]))
        lines = entry.get("remaining") if isinstance(entry, dict) else entry
        if not isinstance(lines, (list, tuple)):
            continue
        closed = item.get(GAPS_CLOSED_FIELD)
        covered = {
            str(c.get("gap")).strip() for c in (closed if isinstance(closed, list) else [])
            if isinstance(c, dict) and isinstance(c.get("gap"), str) and isinstance(c.get("how"), str) and c["how"].strip()
        }
        acts = item.get("post_commit_acts")
        discharged = {"commit", *(str(a).strip().lower() for a in (acts if isinstance(acts, list) else []))}
        for line in lines:
            if (
                isinstance(line, str) and line.strip() and line.strip() not in covered
                and line.strip().lower() not in discharged and not closed_by_reverify(line, reverify)
                and not _is_post_land_gap(line.strip(), item.get("status"))
            ):
                failures.append({"id": item["id"], "reason": f"{HALT_GAP_UNCLOSED_REASON}: {line.strip()}"})
                break
    return failures


def _holder_hunk_uncarried(root: Path, path: str, holders: Sequence[str]) -> bool:
    """True when a halted holder's kept hunk on `path` is neither at HEAD nor carried by the worktree
    (no worktree hunk of the same HEAD span), so a landing cannot leave the holder's hunks in the tree.
    Unreadable state answers True: the hold stands whole."""
    try:
        from coordinator_core.git.git_dir import resolve_git_common_dir
        from coordinator_core.ops.dispatch_emit import halted_hold_release, own_hunk_stage

        diff = own_hunk_stage.read_diff(root, [path]).get(path)
        if diff is None:
            return True
        head_lines = diff.head_bytes.splitlines(keepends=True)
        carried = {(h.old_start, h.old_len, h.new_len) for h in diff.hunks}
        common = resolve_git_common_dir(root)
        for rid in holders:
            kept = halted_hold_release._holder_hunks(root, rid, path, head_lines, common)
            if kept is None or any((h.old_start, h.old_len, h.new_len) not in carried for h in kept):
                return True
        return False
    except Exception:  # noqa: BLE001 -- unknown state holds the path whole
        return True


def _unchanged_since_halt(
    root: Path, resume: object, verdict: object, manifest_abs: Optional[Path],
    plan_rel: Optional[str], detail: dict, exclude: Sequence[str] = (), leg_paths: Sequence[str] = (),
) -> list:
    """``[{id, reason}]`` for each blocking row of a ledger resume the verdict calls met or
    post_commit while no declared product path counts as work since the halt commit.

    Base: ``halt_baseline.since_halt_base`` (the first halt of the chain). A
    ``verified_only`` row with a command and observation, and a resume whose ``unlanded`` is an empty
    list, owe no diff. ``detail`` receives ``{base, base_source, outcome}`` when rows are refused."""
    blocking = resume.get("blocking") if isinstance(resume, dict) else None
    items = verdict.get("items") if isinstance(verdict, dict) else None
    if not isinstance(blocking, list) or not isinstance(items, list):
        return []
    from coordinator_core.ops.dispatch_emit.pre_halt_credit import credited_rows

    credited = credited_rows(resume, verdict)
    post_commit = {
        str(i["id"]) for i in items
        if isinstance(i, dict) and str(i.get("id")) in credited and i.get("status") == "post_commit"
    }
    exempt = {*_verified_only(resume), *(credited - post_commit), *_em_discharged_rows(resume, items)}
    judged = [
        str(i["id"]) for i in items
        if isinstance(i, dict) and i.get("id") in blocking and i.get("status") in ("met", "post_commit")
        and str(i["id"]) not in exempt
    ]
    unlanded = resume.get("unlanded")
    if not judged or (isinstance(unlanded, list) and not unlanded):
        return []
    paths, stage_head = _manifest_declared(manifest_abs)
    if not paths and isinstance(resume, dict) and resume.get(EMPTY_STAGE_RESUME_FIELD) is True:
        # A stage that staged no row declares nothing: the run's leg footprint is what its rows may have landed.
        skip = (RECORD_DIR_ROOT.rstrip("/") + "/", RUN_DIR_ROOT.rstrip("/") + "/")
        paths = [p for p in leg_paths if not p.startswith(skip) and not _process_state(p)]
    paths = [p for p in paths if p not in exclude]
    # Withheld work pending against HEAD clears every row whatever the chain base is, so the
    # base's `git log` walk is skipped; a resume with no base candidate still resolves it below.
    from coordinator_core.ops.dispatch_emit.halt_baseline import _sha

    if paths and (stage_head or _sha(resume.get("since_sha")) or _sha(resume.get("halt_sha"))) and _withheld_pending(
        root, paths, _withheld_of(root, resume)
    ):
        return []
    base, source = _halt_base(root, resume, plan_rel, stage_head)
    if post_commit and base is not None:
        from coordinator_core.ops.dispatch_emit.pre_halt_ancestry import verified_post_commit_credit

        verified = verified_post_commit_credit(root, base, items, sorted(post_commit & set(judged)))
        judged = [i for i in judged if i not in verified]
        if not judged:
            return []
    outcome = "no-base" if base is None else "no-declared-paths" if not paths else "unchanged"
    if outcome == "unchanged":
        state = _work_since_halt(root, base, paths, _withheld_of(root, resume))
        if state in ("changed", "withheld-pending"):
            return []
        outcome = "tree-unreadable" if state is None else "unchanged"
        if outcome == "unchanged" and not exclude:  # a footprint breach is dirty work: never "already landed"
            from coordinator_core.ops.dispatch_emit.pre_halt_ancestry import CITED_DETAIL_KEY, cited_at_or_before

            cited = cited_at_or_before(root, base, items, judged)
            if cited and all(i in cited for i in judged):
                shas = set(cited.values())
                detail[CITED_DETAIL_KEY] = cited
                detail["landed_sha"] = next(iter(shas)) if len(shas) == 1 else base
                detail["landed_paths"] = list(paths)
            else:
                from coordinator_core.ops.dispatch_emit.halt_landing import landed_before_halt

                owners = [x for x in (plan_rel, resume.get("plan"), resume.get("run_id")) if isinstance(x, str)]
                landed = landed_before_halt(root, base, paths, owners)
                if landed:
                    detail["landed_sha"] = landed
                    detail["landed_paths"] = list(paths)
    from coordinator_core.ops.dispatch_emit.pre_halt_ancestry import (
        CITED_DETAIL_KEY,
        landed_met_credit,
        met_by_paths_at_head_credit,
    )

    if not exclude:  # a footprint breach is dirty work: a cited commit never credits it
        landed = landed_met_credit(root, items, judged, detail)
        judged = [i for i in judged if i not in landed]
        if judged and paths and outcome == "unchanged" and CITED_DETAIL_KEY not in detail:
            # Rows stay refused here: with detail filled, since_halt_close turns them into the close.
            met_by_paths_at_head_credit(root, items, judged, paths, detail)
    if not judged:
        return []
    detail.update(base=base, base_source=source if base else None, outcome=outcome)
    return [{"id": i, "reason": UNCHANGED_SINCE_HALT_REASON} for i in judged]


def _recovery_chunks(root: Path, ask_run_dir: Optional[Path]) -> dict:
    """The ``chunks`` map of the run's ``recovery.json`` (its manifest dir, else its record dir); ``{}`` when absent."""
    from coordinator_core.ops.dispatch_emit import ledger_recovery as lr

    if ask_run_dir is None:
        return {}
    for d in (ask_run_dir, root / RECORD_DIR_ROOT / ask_run_dir.name):
        try:
            chunks = json.loads((d / lr.RECOVERY_RECORD_FILE).read_text(encoding="utf-8")).get("chunks")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(chunks, dict):
            return chunks
    return {}


def _recovery_backing(chunks: dict, ids: Sequence[str]) -> tuple[dict, list]:
    """``({chunk: open-row reason}, unbacked ids)`` for ``params.recovery_withheld``. A chunk is backed when
    ``recovery.json`` records it exhausted (no pass closed a gap), blocked or held. The record is written by
    the re-verify agent: this catches a param the record does not support, not an agent misreporting its
    own attempts."""
    from coordinator_core.ops.dispatch_emit import ledger_recovery as lr

    reasons: dict = {}
    unbacked: list = []
    for cid in ids:
        entry = chunks.get(cid)
        status = entry.get("status") if isinstance(entry, dict) else None
        attempts = entry.get("attempts") if isinstance(entry, dict) else None
        last = str(entry.get("last_reason") or "") if isinstance(entry, dict) else ""
        if status == lr.STATUS_EXHAUSTED and type(attempts) is int and attempts >= 1:
            reasons[cid] = f"{lr.NO_PROGRESS_HELD} ({attempts} attempts): {last}"
        elif status == lr.STATUS_BLOCKED and isinstance(attempts, int):
            reasons[cid] = f"{lr.FIX_BLOCKED} ({attempts} attempts): {last}"
        elif status == lr.STATUS_HELD:
            reasons[cid] = f"{lr.HELD}: {last}"
        else:
            unbacked.append(cid)
    return reasons, unbacked


_IMPORT_TARGET = re.compile(r"; (\S+) is (?:uncommitted in the worktree|absent from HEAD|deleted by this commit)")


def _recovery_dependents(root: Path, request, incomplete: set, backed: dict, chunks: dict) -> dict:
    """``{chunk: import-closure-open}`` for every other finished chunk whose ``.py`` imports a path a
    recovery-withheld chunk owns, transitively. Edges come from the landing import scan over the chunks
    still landing, rescanned until no chunk is added (a dependent's own importers leave the landing too)."""
    from coordinator_core.ops.dispatch_emit import ledger_recovery as lr
    from coordinator_core.ops.dispatch_emit import landing_integrity as li

    rows = [{"id": c.id, "writes": list(c.paths)} for c in request.chunks]
    status = {cid: chunks.get(cid) for cid in backed}
    found: dict = {}
    while True:
        live = sorted({
            p for c in request.chunks if c.id not in incomplete and c.id not in found
            for p in c.paths if p.endswith(".py") and (root / p).is_file()
        })
        if not live:
            return found
        edges = []
        for f in li.import_closure_findings(root, live, []):
            m = _IMPORT_TARGET.search(f.detail)
            if f.path and m:
                edges.append((f.path, m.group(1)))
        owners = {**status, **{cid: lr.STATUS_HELD for cid in found}}
        added = {
            cid: why for cid, why in lr.landing_withheld(owners, rows, edges).items()
            if why == lr.IMPORT_CLOSURE_OPEN and cid not in incomplete and cid not in found
        }
        if not added:
            return found
        found.update(added)


def _caller_measurements(root: Path, run_dir: Path, ledger) -> tuple[set[str], list[dict]]:
    from coordinator_core.ops.dispatch_emit import objective_check, objective_contract as oc, requirements_ledger as rl

    declared = {}
    path = run_dir / oc.OBJECTIVE_FILE
    if path.is_file():
        try:
            objective = oc.Objective.from_json(json.loads(path.read_text(encoding="utf-8")))
            declared = {a.id: a for a in objective.axes if type(a.threshold) in (int, float)}
        except (OSError, ValueError, TypeError, AttributeError):
            return set(), [{"id": None, "reason": "cannot read declared objective measurements"}]

    required = []
    for item in ledger.items:
        if not isinstance(item, rl.Item):
            continue
        expected = rl.exact_return(item)
        axis = declared.get(item.id)
        if expected is not None or (axis and axis.claim == item.text):
            required.append((item, expected, axis))
    if not required:
        return set(), []

    candidate = objective_check.checked_revision(run_dir, root)
    checks = oc._check_lines(_read_loop_lines(run_dir / oc.LOOP_FILE))
    check = checks[-1] if checks else {}
    rows = check.get("axes")
    verified = set()
    failures = []
    for item, expected, axis in required:
        matching = [r for r in rows if isinstance(r, dict) and r.get("axis") == item.id] if isinstance(rows, list) else []
        measured = matching[0] if len(matching) == 1 else {}
        if (candidate and check.get("measured_sha") == candidate and axis and axis.claim == item.text
                and measured.get("claim") == item.text and measured.get("pass") is True
                and measured.get("kind") == oc.KIND_MEASURE and measured.get("command")
                and oc.measure_matches(measured, axis.threshold)
                and (expected is None or (measured.get("comparator") == "=="
                     and rl.matches_return(expected, measured.get("now"))))):
            verified.add(item.id)
            continue
        failures.append({"id": item.id, "reason": "missing matching public-caller measurement for the current "
                         "candidate; measure the candidate and run its pinned objective check"})
    return verified, failures


def _only_stale_tests(result: Mapping) -> bool:
    """True when `result` fails and every failure is the stale-tests reason."""
    from coordinator_core.ops.dispatch_emit.ledger_test_freshness import STALE_TESTS_REASON

    failures = result.get("failures") or []
    return bool(failures) and all(
        isinstance(f, dict) and str(f.get("reason") or "").startswith(STALE_TESTS_REASON) for f in failures
    )


def _stale_row_writes(item_id: object, manifest_data: object, plan_text: Optional[str]) -> list[str]:
    """Writes of the rows claiming `item_id`: the plan spine's (what judge measured) plus the manifest rows'."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger

    out: list[str] = []
    if plan_text:
        out.extend(requirements_ledger._spine_writes(plan_text, str(item_id), all_rows=False))
    rows = manifest_data.get("rows") if isinstance(manifest_data, dict) else None
    for r in rows if isinstance(rows, list) else []:
        if isinstance(r, dict) and str(item_id) in map(str, r.get("register_rows") or []):
            out.extend(w for w in r.get("writes") or [] if isinstance(w, str))
    return list(dict.fromkeys(out))


def _rerun_stale_then_rejudge(
    root: Path, run_dir: Path, ledger: object, result: dict, judged: Callable[[], dict],
    manifest_data: object, plan_text: Optional[str],
) -> dict:
    """`result` when every failure is stale-tests: rerun the scoped tests once and re-judge on green; a red
    or unmeasured rerun returns the original failures with the cause appended. On the warm path the rerun is a
    detached child (no pytest inside the op) the land waits on briefly; a rerun still running answers the
    original failures plus a `stale_rerun_pending` field the commit stage waits on, then re-sends to re-judge."""
    run_id = getattr(ledger, "run_id", None) or run_dir.name
    from coordinator_core.ops.dispatch_emit import ledger_stale_rerun

    writes: list[str] = []
    for f in result["failures"]:
        writes.extend(_stale_row_writes(f.get("id"), manifest_data, plan_text))
    writes = list(dict.fromkeys(writes))
    warm = _on_warm_request_path()
    with land_deadline.excepted():
        rerun = (
            ledger_stale_rerun.rerun_deferred(root, run_dir, run_id, writes) if warm
            else ledger_stale_rerun.rerun_stale_tests(root, run_dir, run_id, writes)
        )
    if rerun.get("pending"):
        note = f" (engine rerun of run {run_id} still running; the commit stage waits on it and re-judges)"
        return {
            **result,
            "failures": [{**f, "reason": f"{f['reason']}{note}"} for f in result["failures"]],
            ledger_stale_rerun.PENDING_REPLY_KEY: {
                "run_id": run_id, "writes": ledger_stale_rerun._python_writes(writes),
                "retry_after_s": ledger_stale_rerun.WARM_WAIT_S,
            },
        }
    if not rerun.get("green"):
        ids = ", ".join(rerun.get("failing") or []) or "none named"
        exit_code, stderr_tail = rerun.get("exit_code"), rerun.get("stderr_tail")
        note = f" (engine rerun not green: {rerun.get('detail')}; failing: {ids}; exit {exit_code}; stderr: {stderr_tail})"
        out = {**result, "failures": [{**f, "reason": f"{f['reason']}{note}"} for f in result["failures"]]}
        if rerun.get("process_error"):
            out[_STRANDED_GREEN_KEY] = {
                "run_id": run_id, "writes": ledger_stale_rerun._python_writes(writes),
                "cause": rerun.get("zero_run_cause"), "exit_code": exit_code, "stderr_tail": stderr_tail,
                "failing": list(rerun.get("failing") or []),
            }
        return out
    return judged()


_STRANDED_GREEN_KEY = "stranded_green"


def _stranded_green_field(result: dict) -> dict:
    """`{stranded_green: {run_id, writes, cause}}` when the stale rerun could not measure (a pytest process
    error, not a red test), else `{}`; the leg had passed before it went stale."""
    stranded = result.get(_STRANDED_GREEN_KEY)
    return {_STRANDED_GREEN_KEY: stranded} if stranded else {}


def _stale_rerun_pending_field(result: dict) -> dict:
    """`{stale_rerun_pending: {...}}` when `result` carries a still-running rerun, else `{}`."""
    from coordinator_core.ops.dispatch_emit import ledger_stale_rerun

    pending = result.get(ledger_stale_rerun.PENDING_REPLY_KEY)
    return {ledger_stale_rerun.PENDING_REPLY_KEY: pending} if pending else {}


def _ledger_gate(
    root: Path, run_dir: Path, verdict: object, manifest_abs: Optional[Path], gated: Sequence[str],
    operator: dict, plan_text: Optional[str], inline_review: dict, resume_ledger: object,
    plan_rel: Optional[str], fence: Optional[dict] = None, recovery_reasons: Optional[dict] = None,
    code_paths: Sequence[str] = (), advisories: Optional[list] = None, owed_out: Optional[list] = None,
) -> tuple[Optional[dict], object, list]:
    """``(refusal or None, ledger, open rows)`` for a ledger-bearing ask run: the refusal when the
    verdict does not pass ``requirements_ledger.judge`` against the live register rows (a not_met row a
    gated chunk withholds passes and returns in ``open``), or when a ledger resume has no work since its
    halt. A run emitted without a ledger is not gated. ``recovery_reasons`` is ``{chunk: reason}`` of the
    chunks ``recovery.json`` backs (``_recovery_backing``): they extend ``gated`` and their open rows carry
    that reason. ``advisories`` (out-param) receives the judge's ignored-verdict-id advisory line."""
    from coordinator_core.ops.dispatch_emit.pre_halt_ancestry import refire_futile_fields
    from coordinator_core.ops.dispatch_emit import requirements_ledger
    from coordinator_core.ops.dispatch_emit.engine_owned_rows import routed_roots

    try:
        ledger = requirements_ledger.read_ledger(root, run_dir)
    except requirements_ledger.LedgerRefused as exc:
        return _error(
            f"the run's bound sizing is unreadable: {exc}. Restore the sizing and re-fire",
            refused="ledger-unreadable",
        ), None, []
    if ledger is None:
        return None, None, []
    held_refusal = held_revision_refusal(root, ledger, run_dir)
    if held_refusal is not None:
        return held_refusal, ledger, []
    if not isinstance(verdict, dict):
        return _error(
            "the run is ledger-bearing but params.ledger_verdict is absent: the final ledger "
            "checker's verdict gates this commit. Re-run the run's ledger check and pass its "
            "verdict, or revise with workflow.revise and re-run the check",
            refused="ledger-unjudged",
        ), ledger, []
    try:
        manifest_data = json.loads(Path(manifest_abs).read_text(encoding="utf-8")) if manifest_abs else None
        routed = routed_roots(manifest_data) if manifest_abs else {}
    except (OSError, ValueError):
        manifest_data, routed = None, {}
    recovery_reasons = recovery_reasons or {}
    measured_ids, measurement_failures = _caller_measurements(root, run_dir, ledger)
    from coordinator_core.ops.dispatch_emit.terminal_commit_ledger import _land_em_blocked_rows, _parked_row_ids

    gated = [*gated, *_parked_row_ids(root, run_dir)]

    def judged() -> dict:
        out = requirements_ledger.judge(
            ledger, verdict, routed, measured_ids=measured_ids, gated=[*gated, *recovery_reasons], operator=operator, repo_root=root, plan_text=plan_text,
            wave_reviews=[w for w in inline_review.get("wave_reviews") or [] if isinstance(w, dict)],
            noted_paths=requirements_ledger.noted_paths(root, run_dir),
            code_paths=code_paths, review_verdicts=review_floor.verdict_count(inline_review, root),
            note_ids=requirements_ledger.note_ids(run_dir), inline_review=inline_review,
            reopen_closed_at=requirements_ledger.reopen_closed_at_of(run_dir),
            verdict_basis=requirements_ledger.verdict_basis_of(run_dir),
            arrivals=requirements_ledger.row_arrivals_of(run_dir),
        )
        out = _land_em_blocked_rows(out, verdict, [*gated, *recovery_reasons], operator)
        if out["pass"] and measurement_failures:
            out.update({"pass": False, "failures": measurement_failures})
        return out

    result = judged()
    if not result["pass"] and _only_stale_tests(result):
        result = _rerun_stale_then_rejudge(
            root, run_dir, ledger, result, judged, manifest_data, plan_text,
        )
    from coordinator_core.ops.dispatch_emit import measured_rev

    try:
        drifted = measured_rev.foreign_drift(run_dir, root)
        drift_reason = f"measured-rev-drift: {', '.join(drifted)}"
    except measured_rev.MeasureUnavailable as exc:
        drifted, drift_reason = exc.paths, exc.reason()
    except (OSError, ValueError):
        drifted, drift_reason = ["<record>"], "measured-rev-record-unreadable"
    if drifted and not test_leg_superseded_by_reverify(drift_reason, inline_review):
        fresh = remeasure_stale_gap(drift_reason, inline_review, run_dir, root)
        drifted, drift_reason = ([], "") if fresh is None else ([fresh], fresh)
    if drifted and not test_leg_superseded_by_reverify(drift_reason, inline_review):
        infra = test_infra_refusal(drift_reason, inline_review)
        if infra is not None:
            return infra, ledger, []
        stale_met = leg_stale_met_failures(verdict.get("items"), drift_reason, inline_review, resume_ledger)
        if stale_met:
            result = {**result, "pass": False, "failures": [*result["failures"], *stale_met]}
    baseline = manifest_data.get("write_baseline") if isinstance(manifest_data, dict) else None
    if baseline and result["pass"]:
        from coordinator_core.ops.dispatch_emit import own_checkpoint_paths
        from coordinator_core.ops.dispatch_emit.write_baseline import (
            pre_existing_dirt,
            predecessor_withheld,
            predecessor_wrote,
            prior_attempt_reported,
            prior_pass_written,
            unwritten,
        )

        mrows = [r for r in manifest_data.get("rows") or [] if isinstance(r, dict)]
        prep = inline_review.get("prep")
        base = prep.get("run_base_sha") if isinstance(prep, dict) else None
        dirt: list = []
        prior_credit: list = []

        def prior() -> frozenset:
            """Credit from earlier passes and same-sizing halts; read only once a path shows as dirt."""
            if not prior_credit:
                prior_credit.append(
                    prior_pass_written(root, run_dir)
                    | predecessor_withheld(root, _cited_sizing(root, plan_rel), run_dir)
                    | predecessor_wrote(root, run_dir, baseline)
                    | prior_attempt_reported(
                        root, plan_rel, [(r.get("id"), r.get("writes") or []) for r in mrows]
                    )
                )
            return prior_credit[0]

        for it in verdict.get("items") or []:
            if not isinstance(it, dict) or it.get("status") not in ("met", "post_commit"):
                continue
            claimed = [r for r in mrows if str(it.get("id")) in (r.get("register_rows") or [])]
            if not claimed or any(r.get("kept_from") or r.get("adopts_stranded") for r in claimed):
                continue
            writes = {w for r in claimed for w in r.get("writes") or [] if isinstance(w, str)}
            if not writes:
                continue
            if len(unwritten(root, baseline, writes)) != len(writes):
                continue
            foreign = pre_existing_dirt(root, baseline, writes, frozenset())
            if foreign:
                try:
                    own = own_checkpoint_paths.checkpoint_landed_paths(
                        root, plan_rel, base if isinstance(base, str) else None, sorted(writes),
                    )
                except Exception:  # noqa: BLE001 -- unreadable history proves no own pass
                    own = frozenset()
                foreign = pre_existing_dirt(root, baseline, writes, own) if own else foreign
            if foreign:
                foreign = pre_existing_dirt(root, baseline, writes, {*own, *prior()})
            if foreign:
                from coordinator_core.ops.dispatch_emit.write_baseline import delivered_at_head

                delivered = delivered_at_head(root, plan_rel, foreign)
                foreign = [p for p in foreign if p.replace("\\", "/") not in delivered]
            if foreign:
                dirt.append({"id": it.get("id"), "reason": "pre-existing-dirt: " + ", ".join(sorted(foreign))})
        if dirt:
            result = {**result, "pass": False, "failures": [*result["failures"], *dirt]}
    since_halt: dict = {}
    remnant_breach = _remnant_breach(root, run_dir)
    fenced: dict = {}
    if resume_ledger is None and remnant_breach:
        fenced = {"recorded": True, "breach": remnant_breach}
        if fence is not None:
            fence.update(fenced)
    if resume_ledger is not None:
        from coordinator_core.ops.dispatch_emit.halt_landing import blocking_rows_downgraded
        from coordinator_core.ops.dispatch_emit.pre_halt_credit import with_notes
        from coordinator_core.ops.dispatch_emit.terminal_commit_ledger import _credit_evidence_discharges

        resume_ledger = with_notes(resume_ledger, requirements_ledger.read_notes(run_dir))
        fenced = _footprint_fence(root, run_dir, resume_ledger, manifest_abs, plan_rel)
        fenced = {**fenced, "breach": list(dict.fromkeys([*(fenced.get("breach") or ()), *remnant_breach]))} if remnant_breach else fenced
        if fence is not None:
            fence.update(fenced)
        stale = _unchanged_since_halt(
            root, resume_ledger, verdict, manifest_abs, plan_rel, since_halt, fenced.get("breach") or (),
            leg_paths=(_leg_footprint_writes(root, run_dir) or ()) if resume_ledger.get(EMPTY_STAGE_RESUME_FIELD) is True else (),
        )
        stale = [*stale, *_unclosed_halt_gaps(
            resume_ledger, verdict, _halt_gap_lines(root, resume_ledger), inline_review.get("reverify"),
        )]
        downgraded = {"failures": blocking_rows_downgraded(resume_ledger, result)}
        stale = [*stale, *_credit_evidence_discharges(root, plan_rel, downgraded)["failures"]]
        if stale:
            result = {**result, "pass": False, "failures": [*result["failures"], *stale]}
    if fenced.get("breach"):
        from coordinator_core.ops.dispatch_emit import footprint_breach

        rows = manifest_data.get("rows") if isinstance(manifest_data, dict) else None
        row_writes = {
            str(r["id"]): [w for w in r.get("writes") or () if isinstance(w, str)]
            for r in rows if isinstance(r, dict) and r.get("id") is not None
        } if isinstance(rows, list) else {}
        items = verdict.get("items")
        on_breach = footprint_breach.met_on_breach(
            items if isinstance(items, list) else [], fenced["breach"], row_writes,
        )
        if on_breach:
            result = {**result, "pass": False, "failures": [*result["failures"], *on_breach]}
    result, owed_proofs = _owe_installed_build_proofs(result, verdict, plan_text)
    advisory = requirements_ledger.advisory_text(result)
    if advisory is not None and advisories is not None:
        advisories.append(advisory)
    if result["pass"]:
        if resume_ledger is not None:
            record_post_land_gaps(root, run_dir.name, plan_rel, resume_ledger, verdict)
        record_published_checks(root, run_dir.name, plan_rel, verdict)
        record_post_land_proofs(root, run_dir.name, plan_rel, owed_proofs)
        if owed_out is not None:
            owed_out.extend(owed_proofs)
        return None, ledger, [
            {**r, "reason": recovery_reasons.get(str(r["reason"])[len("withheld_by "):], r["reason"])}
            if str(r.get("reason", "")).startswith("withheld_by ") else r
            for r in result.get("open") or []
        ]
    from coordinator_core.ops.dispatch_emit.terminal_commit_ledger import _judgeable_refusal, _unmet_message

    message = _unmet_message(result["failures"])
    from coordinator_core.ops.dispatch_emit.halt_landing import since_halt_close

    landed = since_halt_close(since_halt, result["failures"], verdict)
    if landed:
        return {
            "committed": True, "sha": landed, ALREADY_LANDED_KEY: True,
            "paths": since_halt["landed_paths"], "since_halt": since_halt,
            "error": None, "refused": None, "close": None,
        }, ledger, []
    judgeable = _judgeable_refusal(
        result["failures"],
        judge_call=lambda: requirements_ledger.judge_call(run_dir, run_dir.name, root, ledger.sizing_rel),
        accountable_run=run_dir.name, ledger_items=len(ledger.items),
        all_of_pm_ask=ledger.all_of_pm_ask,
        awaiting_operator=[
            {"id": r["id"], "row": r["row"], "command": r["command"]} for r in result["open"] if "command" in r
        ],
        **({"since_halt": since_halt} if since_halt else {}),
    )
    if judgeable is not None:
        return judgeable, ledger, []
    infra = {"cause": TEST_LEG_INFRA_CAUSE, "retry": TEST_LEG_INFRA_RETRY} if any(
        isinstance(f, dict) and f.get("cause") == TEST_LEG_INFRA_CAUSE for f in result["failures"]
    ) else {}
    return _error(
        message,
        refused="ledger-unmet",
        **infra,
        ledger_failures=result["failures"],
        accountable_run=run_dir.name,
        ledger_items=len(ledger.items),
        all_of_pm_ask=ledger.all_of_pm_ask,
        awaiting_operator=[
            {"id": r["id"], "row": r["row"], "command": r["command"]} for r in result["open"] if "command" in r
        ],
        **({"since_halt": since_halt} if since_halt else {}),
        **refire_futile_fields(result["failures"]),
        **_stale_rerun_pending_field(result),
        **_stranded_green_field(result),
    ), ledger, []


def _ledger_met_ids(verdict: object) -> list:
    items = verdict.get("items") if isinstance(verdict, dict) else None
    return [
        str(i["id"]) for i in (items if isinstance(items, list) else [])
        if isinstance(i, dict) and i.get("status") == "met" and i.get("id") is not None
    ]


# ---- grading ----------------------------------------------------------------------------------


def _undone_summary(text: str) -> str:
    lines = text.splitlines()
    picked = [ln.strip() for ln in lines if _UNDONE_LINE_RE.match(ln)]
    if not picked:
        for i, ln in enumerate(lines):
            if _CAUSE_HEADING_RE.match(ln.strip()):
                body = []
                for nxt in lines[i + 1:]:
                    if nxt.lstrip().startswith("#"):
                        break
                    if nxt.strip():
                        body.append(nxt.strip())
                picked = [ln.strip().lstrip("#").strip() + ":"] + body if body else []
                break
    if not picked:
        picked = [
            ln.strip() for ln in lines
            if re.match(r'\s*"?[*_`]{0,2}PARTIAL', ln) or re.match(_STATUS_FIELD + "PARTIAL", ln, re.I)
        ]
    return " | ".join(picked)[:_UNDONE_CAP]


_TESTS_NOT_RUN_RE = re.compile(
    r"\b(?:tests?|pytest|test suite|verification)\b.{0,80}\b(?:not run|not been run|never run|denied|barred|fenced|forbidden|unable to run|could not run|cannot run|did not run)\b"
    r"|\b(?:not run|could not run|cannot run|unable to run|did not run)\b.{0,40}\b(?:tests?|pytest|test suite)\b"
    r"|\b(?:pytest|tests?) fence\b",
    re.IGNORECASE,
)


def _undone_blocks(text: str) -> list:
    """Each ``not done`` / ``undone`` / ``remaining`` line with the lines continuing it up to a blank line
    or heading."""
    lines = text.splitlines()
    out: list = []
    for i, ln in enumerate(lines):
        if not _UNDONE_LINE_RE.match(ln):
            continue
        block = [ln.strip()]
        for nxt in lines[i + 1:]:
            if not nxt.strip() or nxt.lstrip().startswith("#"):
                break
            block.append(nxt.strip())
        out.append(" ".join(block))
    return out


def _partial_for_no_tests(text: str) -> bool:
    """A PARTIAL report whose every undone item says only that tests were not run."""
    blocks = _undone_blocks(text)
    clauses = [c for b in blocks for c in re.split(r"[;.](?:\s+|$)", b) if c.strip()]
    return bool(clauses) and all(_TESTS_NOT_RUN_RE.search(c) for c in clauses)


def _reverify_clean_at(record: object, status: str) -> bool:
    if not isinstance(record, dict) or str(record.get("reverify_error") or "").strip():
        return False
    after = record.get("status_after")
    if (after if after is not None else record.get("status_before")) != status:
        return False
    return not any(record.get(k) for k in ("failing", "pre_existing", "unattributed", "foreign", "foreign_unverified"))


def _reverify_passed(record: object) -> bool:
    """The run's re-verify record reads pass with nothing red, indeterminate or errored. ``not_run`` is no
    evidence of green and never reads as pass."""
    return _reverify_clean_at(record, "pass")


def _reverify_no_test_ran(record: object) -> bool:
    """The re-verify ran no test (``not_run``) and found nothing red: neither green evidence nor a refusal."""
    return _reverify_clean_at(record, "not_run")


def _is_delivered(text: str) -> bool:
    return bool(_DELIVERED_REPORT_RE.search(text)) and not _UNDELIVERED_REPORT_RE.search(text)


def _reviewed_files(inline_review: dict, *, need_pass: bool) -> Optional[set]:
    """``prep.slice_files`` when the review carries an integration verdict with no unresolved finding or
    confinement violation (and, with ``need_pass``, a PASS delivery verdict); None otherwise. An absent
    integration verdict (key missing or null) credits nothing, even beside a PASS delivery verdict."""
    prep = inline_review.get("prep")
    delivery = inline_review.get("delivery")
    integration = inline_review.get("integration")
    unrostered = need_pass and _delivery_not_rostered(inline_review)
    if not (isinstance(prep, dict) and isinstance(integration, dict)):
        return None
    if need_pass and not (unrostered or isinstance(delivery, dict)):
        return None
    files = prep.get("slice_files")
    if (
        (need_pass and not unrostered and delivery.get("verdict") != "PASS")
        or integration.get("unresolved") or integration.get("confinement_violations")
        or not isinstance(files, list)
    ):
        return None
    return {f for f in files if isinstance(f, str)}


def _grade(
    root: Path, request, incomplete: set, inline_review: dict, ledger, verdict: object, held: set,
    artifacts, record_dir_rel: Optional[str], run_dir: Optional[Path], sizing_rel: Optional[str],
    cache: dict, manifest=None, plan_text: Optional[str] = None, artifact_refusals: Optional[dict] = None,
    artifact_pending: Optional[dict] = None,
) -> dict:
    """``{chunk id: reason}`` for incomplete chunks the run's own evidence clears: ``outside-footprint``
    (the executor's ``gate-blocker: outside-footprint`` line, every file in a passed review's slices),
    ``ledger-met`` (a passed ledger plus a clean review, report readable and not BLOCKED) and
    ``credited:`` (the EM's ``workflow.revise credit_chunks``; a hold still bars it) and
    ``reverify-covered`` (PARTIAL only because tests were not run, a passing re-verify, a clean review
    covering the chunk's files)."""
    from coordinator_core.ops.dispatch_emit import credit_gate, gate_owed, preexisting_blocker

    out: dict = {}
    reviewed = _reviewed_files(inline_review, need_pass=True)
    clean = _reviewed_files(inline_review, need_pass=False)
    met = _ledger_met_ids(verdict)
    ledger_ids: list = []
    ledger_files: dict = {}
    blocked = set(held)
    for chunk in request.chunks:
        if chunk.id not in incomplete or not chunk.report:
            continue
        text = _read_rel(root, chunk.report)
        prefix_files = _own_prefix_files(root, chunk, cache)
        if reviewed is not None and text is not None and _PARTIAL_REPORT_RE.search(text) and prefix_files is not None:
            blocker = gate_owed.match(text, gate_owed.KIND_OUTSIDE_FOOTPRINT)
            files = set(chunk.paths) | set(prefix_files)
            if blocker is not None and files and files <= reviewed:
                out[chunk.id] = f"outside-footprint{blocker[1].rstrip()}"[:_UNDONE_CAP]
                continue
        if (
            text is not None and prefix_files is not None and chunk.id not in held
            and _PARTIAL_REPORT_RE.search(text) and not _BLOCKED_REPORT_RE.search(text)
        ):
            blocker = gate_owed.match(text, gate_owed.KIND_OUTSIDE_FOOTPRINT)
            if blocker is not None:
                red = preexisting_blocker.red_at_head(root, run_dir.name if run_dir is not None else None, blocker[1])
                if red:
                    out[chunk.id] = red[:_UNDONE_CAP]
                    continue
        if (
            clean is not None and text is not None and prefix_files is not None and chunk.id not in held
            and _PARTIAL_REPORT_RE.search(text) and not _BLOCKED_REPORT_RE.search(text)
            and _partial_for_no_tests(text)
            and (_reverify_passed(inline_review.get("reverify")) or _reverify_no_test_ran(inline_review.get("reverify")))
            and (set(chunk.paths) | set(prefix_files)) <= clean
            and (chunk.paths or prefix_files)
        ):
            out[chunk.id] = "reverify-covered: tests not run by the executor"[:_UNDONE_CAP]
            continue
        if ledger is None:
            continue
        ledger_ids.append(chunk.id)
        if text is None or prefix_files is None:
            blocked.add(chunk.id)
            continue
        own = set(chunk.paths) | set(prefix_files)
        if _BLOCKED_REPORT_RE.search(text) and not credit_gate.remnant_supersedes_blocked(
            own, _remnant_record(root, run_dir)
        ):
            blocked.add(chunk.id)
        else:
            ledger_files[chunk.id] = own
    reason = ("ledger-met: " + ", ".join(met))[:_UNDONE_CAP]
    if clean is not None:
        from coordinator_core.ops.review_stamp import PRODUCT_FILE_EXCLUDED_PREFIXES

        # review.prep's slice_files never list a non-product path, so a review cannot cover one.
        clean = clean | {
            f for fs in ledger_files.values() for f in fs if f.startswith(PRODUCT_FILE_EXCLUDED_PREFIXES)
        }
    for cid in credit_gate.ledger_regradable(ledger_ids, blocked, ledger_files, clean):
        out.setdefault(cid, reason)

    credits = _read_credits(root, artifacts, record_dir_rel, run_dir, sizing_rel)
    if credits:
        known = []
        for chunk in request.chunks:
            if chunk.id not in incomplete or chunk.id not in credits or chunk.id in out:
                continue
            text = _read_rel(root, chunk.report) if chunk.report else None
            if text is None or not _is_delivered(text):
                known.append(chunk.id)
        for cid, evidence in credit_gate.credit_regradable(known, credits, held).items():
            out[cid] = f"credited: {evidence}"[:_UNDONE_CAP]
    if ledger is not None:
        for cid in _writes_empty_ledger_met(root, request, incomplete, verdict, held, manifest):
            out.setdefault(cid, reason)
    delivered, refused = _artifact_delivered(root, request, incomplete, held, plan_text, run_dir, artifact_pending)
    for cid, why in delivered.items():
        if cid in incomplete and not _chunk_writes(request, cid):
            out.setdefault(cid, why)
    if artifact_refusals is not None:
        artifact_refusals.update({cid: why for cid, why in refused.items() if cid not in out})
    return out


def _chunk_writes(request, cid: str) -> bool:
    """True when the chunk commits tracked paths: delivery is additive and never completes such a row."""
    return any(c.id == cid and (c.paths or c.prefixes) for c in request.chunks)


def _emit_sidecar_dir(plan_path: Optional[str], label: str) -> str:
    """The sidecar dir `emit` composes for row `label` of `plan_path` (workflow `emit`, run key the plan stem or
    `no-plan`), derived without importing `emit`, whose import closure reaches this module."""
    run_key = PurePosixPath(plan_path.replace("\\", "/")).stem if plan_path else "no-plan"
    from coordinator_core.ops.dispatch_emit import agent_sidecar

    return agent_sidecar.sidecar_dir("emit", run_key, label)


def _artifact_delivered(
    root: Path, request, incomplete: set, held: set, plan_text: Optional[str], run_dir: Optional[Path],
    pending: Optional[dict] = None,
) -> tuple:
    """``(validated, refused)``, each ``{row id: text}``, for incomplete rows that declare ``artifact_outputs``
    (with or without tracked writes): ``artifact_delivery.validate`` runs, reading each produced file from the
    row's sidecar dir, and writes nothing. A refusal leaves the row incomplete with its stable code. Each
    validated row is added to ``pending`` as ``{row id: (entries, run_dir, produce_dir)}`` for
    ``_deliver_pending`` to copy once the commit lands. Runs with or without a ledger."""
    if plan_text is None or run_dir is None:
        return {}, {}
    from types import SimpleNamespace

    from coordinator_core.frontmatter.body_blocks import LocateStatus
    from coordinator_core.ops.dispatch_emit import artifact_delivery
    from coordinator_core.ops.dispatch_emit import artifact_outputs as artifact_outputs_mod
    from coordinator_core.ops.dispatch_emit.spine_read import load_rows_memo

    wanted = {c.id: c for c in request.chunks if c.id not in held}
    if not wanted:
        return {}, {}
    loaded = load_rows_memo(plan_text)
    if loaded.status is not LocateStatus.LOCATED:
        return {}, {}
    delivered: dict = {}
    refused: dict = {}
    for raw in loaded.rows:
        rid = raw.get("id") if isinstance(raw, dict) else None
        if rid not in wanted or raw.get("artifact_outputs") in (None, []):
            continue
        try:
            entries = artifact_outputs_mod.parse(rid, raw.get("artifact_outputs"))
        except artifact_outputs_mod.ArtifactOutputError as exc:
            refused[rid] = f"artifact-delivery-refused: {exc}"[:_UNDONE_CAP]
            continue
        if not entries:
            continue
        produce_dir = _emit_sidecar_dir(getattr(request, "plan_path", None), rid)
        try:
            artifact_delivery.validate(
                SimpleNamespace(id=rid, artifact_outputs=entries), run_dir, root, produce_dir=produce_dir,
            )
        except artifact_delivery.ArtifactDeliveryError as exc:
            refused[rid] = f"artifact-delivery-refused: {exc}"[:_UNDONE_CAP]
            continue
        if pending is not None:
            pending[rid] = (entries, run_dir, produce_dir)
        delivered[rid] = f"artifact-validated: {len(entries)} entr{'y' if len(entries) == 1 else 'ies'} deliver after the commit"
    return delivered, refused


def _deliver_pending(root: Path, pending: dict, reply: dict) -> dict:
    """Copy each validated row's artifacts once the commit reply says ``committed: True``; a reply that
    committed nothing delivers nothing. Records ride ``reply["artifact_delivery"]``; a copy failure or a
    record short of its entries leaves the row open in ``incomplete_reasons`` with the code."""
    if not pending or reply.get("committed") is not True:
        return reply
    from types import SimpleNamespace

    from coordinator_core.ops.dispatch_emit import artifact_delivery

    records: dict = {}
    failed: dict = {}
    for rid, (entries, run_dir, produce_dir) in sorted(pending.items()):
        try:
            got = artifact_delivery.deliver(
                SimpleNamespace(id=rid, artifact_outputs=entries), run_dir, root, produce_dir=produce_dir,
            )
        except (artifact_delivery.ArtifactDeliveryError, OSError) as exc:
            failed[rid] = f"artifact-delivery-refused: {exc}"[:_UNDONE_CAP]
            continue
        if len(got) != len(entries):
            failed[rid] = f"artifact-delivery-refused: {len(got)} of {len(entries)} entries recorded"
            continue
        records[rid] = got
    out = dict(reply)
    if records:
        out["artifact_delivery"] = records
    if failed:
        out["incomplete_reasons"] = {**(out.get("incomplete_reasons") or {}), **failed}
    return out


def _writes_empty_ledger_met(root: Path, request, incomplete: set, verdict: object, held: set, manifest) -> list:
    """Incomplete rows that write nothing (a verification row) whose every register row the ledger marks
    ``met`` with ``met_by`` evidence: the ledger is the only judge of such a row, so it is complete."""
    if manifest is None or not isinstance(verdict, dict):
        return []
    items = verdict.get("items")
    met = {
        str(i["id"]) for i in (items if isinstance(items, list) else [])
        if isinstance(i, dict) and i.get("status") == "met" and i.get("id") is not None and i.get("met_by")
    }
    if not met:
        return []
    rows = {r.id: r for r in manifest.rows}
    out: list = []
    for chunk in request.chunks:
        row = rows.get(chunk.id)
        if (
            chunk.id not in incomplete or chunk.id in held or row is None or chunk.paths or chunk.prefixes
            or row.writes or row.kept_from or row.adopts_stranded or not row.register_rows
            or not set(row.register_rows) <= met
        ):
            continue
        text = _read_rel(root, chunk.report) if chunk.report else None
        if text is not None and _BLOCKED_REPORT_RE.search(text):
            continue
        out.append(chunk.id)
    return out


def _read_credits(root: Path, artifacts, record_dir_rel: Optional[str], run_dir: Optional[Path], sizing_rel: Optional[str]) -> dict:
    """``{row id: evidence}`` the EM credited via ``workflow.revise credit_chunks``: record dirs, the run dir, the sizing."""
    from coordinator_core.ops.dispatch_emit import run_credit

    dirs = list(artifacts.record_dirs) if artifacts is not None else []
    if record_dir_rel and record_dir_rel not in dirs:
        dirs.insert(0, record_dir_rel)
    sources = [root / d for d in reversed(dirs)]
    if run_dir is not None:
        sources.append(run_dir)
    credits = run_credit.read(sources)
    if sizing_rel:
        credits = {**run_credit.credits_for_sizing(root, sizing_rel), **credits}
    return credits


def _credit_absent_siblings(root: Path, request, edited) -> object:
    """``request`` with each declared write that is absent from the worktree and HEAD respelled to
    the one ``edited`` path sharing its basename under the declared directory's parent. Zero or
    several matches, a sibling another chunk declares, or an unreadable HEAD tree leave it as is."""
    declared_all = {p for c in request.chunks for p in c.paths}
    absent = [p for p in sorted(declared_all) if not (root / p).exists()]
    if not absent or not edited:
        return request
    from coordinator_core.git.commit import partition_declared_deletions

    split = partition_declared_deletions(root, absent)
    if split is None:
        return request
    edited_files = [
        e for e in {str(p).replace("\\", "/") for p in edited if isinstance(p, str)}
        if e not in declared_all and (root / e).is_file()
    ]
    found: dict = {}
    for p in split[1]:
        pp = PurePosixPath(p)
        pkg = pp.parent.parent
        if str(pp.parent) == "." or str(pkg) == ".":
            continue
        found[p] = [e for e in edited_files if PurePosixPath(e).name == pp.name and PurePosixPath(e).is_relative_to(pkg)]
    taken = [c[0] for c in found.values() if len(c) == 1]
    credit = {p: c[0] for p, c in found.items() if len(c) == 1 and taken.count(c[0]) == 1}
    if not credit:
        return request

    def _swap(paths):
        return None if paths is None else tuple(credit.get(p, p) for p in paths)

    chunks = tuple(
        dataclasses.replace(c, paths=_swap(c.paths), declared=_swap(c.declared), optional=_swap(c.optional))
        for c in request.chunks
    )
    return dataclasses.replace(request, chunks=chunks)


def _credited_absent_chunks(
    plan_text: Optional[str], request, credits: dict, held: set, incomplete: set
) -> list:
    """``ChunkCommit`` per plan row the EM credited that the request does not carry: a refire's request
    names only the rows it re-ran, so a row credited from the first fire would otherwise never land.
    Rows closed on the spine (``NON_DISPATCHABLE_DISPOSITIONS``) and held rows are skipped; a credited row
    still ``open`` whose files already landed is re-listed, and lands nothing."""
    if not credits or plan_text is None:
        return []
    from coordinator_core.frontmatter.body_blocks import LocateStatus
    from coordinator_core.ops.dispatch_emit import credit_gate
    from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit
    from coordinator_core.ops.dispatch_emit.spine_read import (
        NON_DISPATCHABLE_DISPOSITIONS,
        load_rows_memo,
        with_canonical_disposition,
    )

    loaded = load_rows_memo(plan_text)
    if loaded.status is not LocateStatus.LOCATED:
        return []
    present = {c.id for c in request.chunks}
    out: list = []
    for raw in loaded.rows:
        row = with_canonical_disposition(raw)
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            continue
        rid = row["id"]
        if rid in present or rid in incomplete or row.get("disposition") in NON_DISPATCHABLE_DISPOSITIONS:
            continue
        if rid not in credit_gate.credit_regradable([rid], credits, held):
            continue
        writes = row.get("writes")
        paths = tuple(
            PurePosixPath(p.replace("\\", "/")).as_posix()
            for p in (writes if isinstance(writes, list) else ()) if isinstance(p, str) and p.strip()
        )
        if paths:
            out.append(ChunkCommit(id=rid, title=str(row.get("title") or rid), paths=paths))
    return out


def _partial_chunks(
    root: Path, request, incomplete: set, blockers: dict, inline_review: Optional[dict] = None,
    cache: Optional[dict] = None,
) -> list:
    """Incomplete chunks whose executor itself reported DONE: the row is incomplete only because the
    delivery verdict failed, and its files were reviewed with the wave. A PARTIAL row's undone text is
    recorded in ``blockers``; with ``inline_review`` it also lands (and stays open) when it has files
    and every declared and own-prefix file is a record path or in a clean review's ``slice_files``."""
    from coordinator_core.ops.dispatch_emit.record_paths import is_record_path

    clean = _reviewed_files(inline_review, need_pass=False) if isinstance(inline_review, dict) else None
    cache = cache if cache is not None else {}
    out: list = []
    for chunk in request.chunks:
        if chunk.id not in incomplete or not chunk.report:
            continue
        text = _read_rel(root, chunk.report)
        if text is None:
            continue
        if _is_delivered(text):
            out.append(chunk)
        elif _PARTIAL_REPORT_RE.search(text):
            blockers[chunk.id] = _undone_summary(text)
            if clean is None or _BLOCKED_REPORT_RE.search(text):
                continue
            prefix_files = _own_prefix_files(root, chunk, cache)
            own = set(chunk.paths) | set(prefix_files or ())
            if prefix_files is not None and own and all(is_record_path(p) or p in clean for p in own):
                out.append(chunk)
    return out


def _released_ids(params: dict) -> set:
    """Chunk ids named in ``params.release_held``: held entries dropped from the withholding."""
    rel = params.get("release_held")
    return {r for r in (rel if isinstance(rel, list) else []) if isinstance(r, str)}


def _held_ids(params: dict) -> set:
    held = params.get("held")
    ids = {h["chunk"] for h in (held if isinstance(held, list) else []) if isinstance(h, dict) and isinstance(h.get("chunk"), str)}
    return ids - _released_ids(params)


def _held_reasons(params: dict) -> dict:
    held = params.get("held")
    released = _released_ids(params)
    return {
        h["chunk"]: h.get("reason") or ""
        for h in (held if isinstance(held, list) else [])
        if isinstance(h, dict) and isinstance(h.get("chunk"), str) and h["chunk"] not in released
    }


def _held_write_paths(root: Path, request, held_ids: set) -> dict:
    """``{path: [held chunk ids]}`` of every ``writes:`` path a held chunk declares: the marker's
    chunk paths plus the plan spine row of the same id."""
    out: dict = {}
    for chunk in request.chunks:
        if chunk.id in held_ids:
            for p in chunk.paths:
                out.setdefault(p, []).append(chunk.id)
    text = _read_rel(root, request.plan_path)
    if text is not None:
        import yaml

        from coordinator_core.frontmatter.body_blocks import LocateStatus, locate_fenced_block

        located = locate_fenced_block(text.replace("\r\n", "\n"))
        try:
            rows = (yaml.safe_load(located.body) or []) if located.status == LocateStatus.LOCATED else []
        except yaml.YAMLError:
            rows = []
        for row in rows if isinstance(rows, list) else ():
            if isinstance(row, dict) and str(row.get("id")) in held_ids:
                for p in row.get("writes") or ():
                    if isinstance(p, str):
                        ids = out.setdefault(PurePosixPath(p.replace("\\", "/")).as_posix(), [])
                        if str(row["id"]) not in ids:
                            ids.append(str(row["id"]))
    return out


def _reverted_paths(params: dict, inline_review: object) -> frozenset:
    """Paths the run's test-runner or review recorded as reverted; a reverted path absent from the
    worktree is a revert, never a declared deletion."""
    holders: list = [params.get("targeted_tests")]
    if isinstance(inline_review, dict):
        holders += [inline_review.get("tests"), inline_review.get("integration")]
    found: set = set()
    for holder in holders:
        listed = holder.get("reverted") if isinstance(holder, dict) else None
        if isinstance(listed, list):
            found.update(p.replace("\\", "/") for p in listed if isinstance(p, str) and p)
    return frozenset(found)


# ---- peer holds -------------------------------------------------------------------------------


def _own_run_seniority(root: Path, run_id: object, script_path: object) -> Optional[tuple]:
    """``(minted_at, run_id)`` of the landing run's claimed token, else its emission receipt's
    ``emitted_at`` (same wall clock as a token's ``minted_at``); None when neither resolves. Never a
    file mtime. Seniority drops only a junior peer's declaration."""
    from coordinator_core.ops.dispatch_emit import run_token

    if isinstance(run_id, str):
        record = run_token._read(run_token._record_path(root, run_id, claimed=True))
        if record is not None and isinstance(record.get("minted_at"), (int, float)):
            return (record["minted_at"], run_id)
    if not isinstance(script_path, str) or not script_path:
        return None
    script = Path(script_path)
    script = script if script.is_absolute() else root / script
    key = run_id if isinstance(run_id, str) else script.stem
    from datetime import datetime

    from coordinator_core.ops.dispatch_emit.emission_receipt import _read_receipt

    receipt = _read_receipt(script)
    try:
        return (datetime.fromisoformat(receipt["emitted_at"]).timestamp(), key)
    except (TypeError, KeyError, ValueError):
        return None


def _submitter_session(root: Path, run_id: object) -> str:
    """The session that submitted the run (its stage record's ``session_id``), else ``""``. One read."""
    if not isinstance(run_id, str):
        return ""
    try:
        from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

        sid = (read_run_stage(root, run_id) or {}).get("session_id")
    except Exception:  # noqa: BLE001 -- an unreadable stage record names no submitter
        return ""
    return sid if isinstance(sid, str) else ""


def _fired_driver_sessions(root: Path, run_id: str) -> set:
    """Sessions of the headless drivers the engine fired for `run_id`: a record's `driver_session_id`, else, for a
    driver still alive, the session in the harness registry entry `<pid>.json` (the id is recorded only once the
    outcome is classified). A pid whose birth no longer matches the record names nobody."""
    from coordinator_core.ops.dispatch_emit.staged_stall import fire_records_for_run
    from coordinator_core.ops.workflow_fire import fire
    from coordinator_core.session import harness_registry

    out = set()
    for _path, record in fire_records_for_run(root, run_id):
        sid = record.get("driver_session_id")
        if isinstance(sid, str) and sid:
            out.add(sid)
            continue
        pid = record.get("pid")
        if type(pid) is not int or pid <= 0 or record.get("state") not in ("running", "pending"):
            continue
        if record.get("pid_birth") is not None and not fire._birth_matches(pid, record["pid_birth"]):
            continue
        found = harness_registry.record_for_pid(pid)
        if found and isinstance(found[0], str) and found[0]:
            out.add(found[0])
    return out


def _firing_sessions(root: Path, run_id: object, session_id: Optional[str]) -> set:
    """Sessions that are this landing's own hand: the landing caller, the run's submitting session, the session on the run's token, the run's recorded emitter and every driver the engine fired for the run."""
    own = {session_id} if session_id else set()
    from coordinator_core.ops.workflow_fire.finalizer import observed_sizing_session
    scout = observed_sizing_session(root, run_id)
    if scout:
        own.add(scout)
    submitter = _submitter_session(root, run_id)
    if submitter:
        own.add(submitter)
    if isinstance(run_id, str):
        try:
            from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

            stage = read_run_stage(root, run_id) or {}
            for key in ("adopted_from", "driver_session_ids"):
                own.update(s for s in stage.get(key) or () if isinstance(s, str) and s)
        except Exception:  # noqa: BLE001 -- an unreadable stage record names no resuming session
            pass
        try:
            own.update(_fired_driver_sessions(root, run_id))
        except Exception:  # noqa: BLE001 -- an unreadable fire registry names no fired driver
            pass
        try:
            from coordinator_core.ops.dispatch_emit import run_token
            from coordinator_core.ops.dispatch_emit.halted_run import recorded_emitter

            emitter = recorded_emitter(root, run_id)
            if emitter:
                own.add(emitter)

            for claimed in (True, False):
                record = run_token._read(run_token._record_path(root, run_id, claimed=claimed))
                sid = record.get("session_id") if isinstance(record, dict) else None
                if isinstance(sid, str) and sid:
                    own.add(sid)
        except Exception:  # noqa: BLE001 -- an unreadable token names no extra self session
            pass
    return own


def _prior_pass_sessions(root: Path, run_id: object) -> set:
    """Sessions the run's own records name as having acted for it in an earlier pass: the stage-record
    session (and its ``adopted_from``), token session and recorded emitter of the run and of each
    ``resumed_from`` predecessor. One small read per hop, capped by the ledger hop cap; no spawn."""
    out: set = set()
    if not isinstance(run_id, str):
        return out
    try:
        from coordinator_core.ops.dispatch_emit import run_token
        from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage, record_dir
        from coordinator_core.ops.dispatch_emit.halted_run import recorded_emitter

        chain: tuple = ()
        try:
            # `_resumed_chain` reads only `run.json`: no ledger file, no predecessors, and no ledger import.
            if (record_dir(root, run_id) / "run.json").is_file():
                from coordinator_core.ops.dispatch_emit.landing_integrity import _resumed_chain

                chain = tuple(_resumed_chain(root, run_id))
        except ValueError:  # an unsafe id names no ledger
            chain = ()
        for rid in (run_id, *chain):
            stage = read_run_stage(root, rid) or {}
            out.update(s for s in (stage.get("session_id"), *(stage.get("adopted_from") or ())) if isinstance(s, str) and s)
            emitter = recorded_emitter(root, rid)
            if emitter:
                out.add(emitter)
            for claimed in (True, False):
                record = run_token._read(run_token._record_path(root, rid, claimed=claimed))
                sid = record.get("session_id") if isinstance(record, dict) else None
                if isinstance(sid, str) and sid:
                    out.add(sid)
    except Exception:  # noqa: BLE001 -- an unreadable record names no extra self session
        pass
    return out


def _peer_held_left(peer_held: dict) -> dict:
    """``{"peer_held_left": [{path, sessions}]}`` for every peer-held path, sorted; empty when none."""
    if not peer_held:
        return {}
    return {"peer_held_left": [{"path": p, "sessions": sorted(s)} for p, s in sorted(peer_held.items())]}


PEER_CLAIM_LOOKUP_DEADLINE_S = 0.3

_RECENCY_ONLY_BASES = frozenset({"recency-window", "recency-window-mtime"})
_SPAWN_LINEAGE_HOPS = 4


def _spawn_parent(sid: str) -> str:
    """``parent_session_id`` on ``sid``'s host-session row, exited or not; ``""`` when none is recorded."""
    import json
    import uuid

    from coordinator_core.session import host_session_registry

    try:
        if str(uuid.UUID(sid)) != sid.lower():
            return ""
        for provider in host_session_registry.PROVIDERS:
            path = host_session_registry.registry_dir(provider=provider) / f"{sid.lower()}.json"
            if not path.is_file():
                continue
            try:
                row = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                continue
            parent = row.get("parent_session_id") if isinstance(row, dict) and row.get("session_id") == sid.lower() else None
            return parent if isinstance(parent, str) else ""
        row = host_session_registry.archived_row(sid.lower())
        parent = row.get("parent_session_id") if row is not None else None
        return parent if isinstance(parent, str) else ""
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    return ""


def _spawned_by(sid: str, selves: Collection, cache: dict) -> bool:
    """True when ``sid``'s recorded parent lineage (at most ``_SPAWN_LINEAGE_HOPS`` hops) reaches one of ``selves``."""
    if sid in cache:
        return cache[sid]
    walked, current, found = [], sid, False
    for _ in range(_SPAWN_LINEAGE_HOPS):
        walked.append(current)
        current = _spawn_parent(current)
        if not current or current in walked:
            break
        if current in selves or cache.get(current):
            found = True
            break
    for hop in walked:
        cache[hop] = found
    return found


def _foreign_peers(peers, own_sid: str) -> list:
    """``peers`` less any session whose host-session parent lineage reaches ``own_sid`` (a subagent it spawned)."""
    cache: dict = {}
    return [s for s in peers if not _spawned_by(s, {own_sid}, cache)]


def _live_pid_backed(liveness, root: Path, sid: str) -> bool:
    """True when ``sid`` reads live and not on Layer-2 recency alone: a host-session row with a verified pid is pid evidence too."""
    from coordinator_core.session import host_session_registry

    live, basis = liveness.session_live_with_basis(sid, str(root))
    return live and (basis not in _RECENCY_ONLY_BASES or host_session_registry.lookup(sid) is not None)


def _bounded_claim_lookup(claim_index, paths: list, cwd: str) -> dict:
    """`claim_index.lookup` on a daemon thread held to `PEER_CLAIM_LOOKUP_DEADLINE_S` of wall time;
    a stalled read answers every path UNANSWERABLE (no hold) while the thread finishes on its own."""
    import threading

    box: list = []
    done = threading.Event()

    def work() -> None:
        try:
            box.append(claim_index.lookup(paths, cwd=cwd))
        except BaseException as exc:  # noqa: BLE001 -- re-raised on the caller's thread
            box.append(exc)
        finally:
            done.set()

    threading.Thread(target=work, daemon=True).start()
    if not done.wait(PEER_CLAIM_LOOKUP_DEADLINE_S):
        return {path: [claim_index.UNANSWERABLE] for path in paths}
    if isinstance(box[0], BaseException):
        raise box[0]
    return box[0]


def _without_landed_claimants(root: Path, held: dict) -> dict:
    """``held`` (``{path: [session ids]}``) minus each claimant whose newest recorded touch hash for the
    path equals the HEAD blob's content hash: its bytes are at HEAD, nothing of it is in flight. A hashless
    claimant, a path absent from HEAD, or a failed read keeps the hold. One batched blob read over the held
    paths, none when nothing is held; never mutates a claim."""
    if not held:
        return held
    try:
        from coordinator_core.git.content_hash import eol_folded_sha256
        from coordinator_core.ops.dispatch_emit import halted_hold_release
        from coordinator_core.session import touch_record

        blobs = halted_hold_release._blob_fetch(root, ["HEAD:" + p for p in held])
        if blobs is None:
            return held
        head_hash = {
            p: eol_folded_sha256(blobs["HEAD:" + p]) for p in held if blobs.get("HEAD:" + p) is not None
        }
        seen: dict = {}
        kept: dict = {}
        for path, sids in held.items():
            expect = head_hash.get(path)
            if not sids:
                kept[path] = []
            for sid in sids:
                if expect is not None:
                    if sid not in seen:
                        seen[sid] = touch_record.last_seen_hashes(
                            sid, [p for p, ss in held.items() if sid in ss], root
                        )
                    if seen[sid].get(path) == expect:
                        continue
                kept.setdefault(path, []).append(sid)
        return kept
    except Exception:  # noqa: BLE001 -- fail closed: an unanswerable read keeps today's hold
        return held


def _peer_held(
    root: Path, paths: Sequence[str], own_sid: Optional[str], run_id: object, script_path: object,
    *, plan_rel: Optional[str] = None, run_base: Optional[str] = None, minted_before: Optional[tuple] = None,
    self_sessions: Collection = (), declaration_only: Optional[set] = None,
) -> dict:
    """``{path: [peer session ids]}`` (DR-462) a live peer session's touch claim or a senior live peer
    run's declared writes holds over ``paths``; ``minted_before`` is ``_own_run_seniority``'s answer.
    ``declaration_only`` is an out-set: it receives the held paths no live touch claim holds.
    A touch claim holds only while the claimant's folded kind on the path is a write or unknown
    (``claim_index`` ``held_by``): a read never holds, and a later read never lifts an earlier write.
    A touch claim by ``own_sid`` or any of ``self_sessions`` (the run's firing session) is self, never a
    peer, as is a session whose host-session parent lineage reaches one of them (a subagent the run
    spawned, exited or not); a claimant live on Layer-2 recency alone, with no verified pid, never holds.
    Another run's declared writes still hold even from that session, except runs minted under the
    run's submitting session (`_submitter_session`), which are this run's siblings and never hold it.
    A bare declaration never holds a path this run's own checkpoint landed; a live touch claim still
    does. A per-run artifact (`co_declared_settle.is_per_run_artifact`) is never held by a run declaration:
    the hunk gate settles it. A claim read that fails answers no hold."""
    held: dict = {}
    if not paths:
        return held
    try:
        from coordinator_core.session import claim_index, liveness, touch_record

        if own_sid is None:
            from coordinator_core.session import core as session_core

            try:
                own_sid = session_core.resolve_session_id(str(root))
            except Exception:  # noqa: BLE001 -- an unresolved caller holds nothing of its own
                own_sid = None
        found = _bounded_claim_lookup(claim_index, list(paths), str(root))
        selves = {s for s in (own_sid, *self_sessions) if s}
        spawn_cache: dict = {}
        held_by = getattr(found, "held_by", None)
        held_sets = {s: set(keys) for s, keys in held_by.items()} if isinstance(held_by, dict) else None
        for path in paths:
            claimants = found.get(path, [])
            if claim_index.UNANSWERABLE in claimants:
                continue
            kinds = (getattr(found, "recorded_kind", None) or {}).get(path, {})
            for sid in claimants:
                if sid == own_sid or sid in self_sessions:
                    continue
                if held_sets is not None:
                    if claim_index.normalize_key(path) not in held_sets.get(sid, ()):
                        continue
                elif not touch_record.kind_blocks_a_peer_commit(kinds.get(sid)):
                    continue
                if _spawned_by(sid, selves, spawn_cache):
                    continue
                try:
                    live = _live_pid_backed(liveness, root, sid)
                    abandoned = liveness.session_abandoned(sid, str(root)) if live else False
                except Exception:  # noqa: BLE001 -- indeterminate liveness holds nothing
                    continue
                if live and not abandoned:
                    held.setdefault(path, []).append(sid)
    except Exception:  # noqa: BLE001 -- advisory: a failed lookup holds nothing, and no reply key reports the gap
        pass
    held = _without_landed_claimants(root, held)
    try:
        from coordinator_core.ops import warp_run_deliverable
        from coordinator_core.ops.dispatch_emit import own_checkpoint_paths, sibling_claims

        submitter = _submitter_session(root, run_id)
        own_run = run_id if isinstance(run_id, str) else None
        claims = sibling_claims.live_unreleased(
            root,
            warp_run_deliverable.live_run_write_claims(
                root, list(paths), exclude_session=submitter, cwd=str(root), minted_before=minted_before,
                exclude_run=own_run,
            ),
            own_run, minted_before, submitter,
        )
        own = (
            own_checkpoint_paths.checkpoint_landed_paths(root, plan_rel, run_base, list(claims or ()))
            if claims else frozenset()
        )
    except Exception:  # noqa: BLE001 -- see above
        claims = None
        own = frozenset()
    from coordinator_core.ops.dispatch_emit.co_declared_settle import is_per_run_artifact

    for path, sids in sorted((claims or {}).items()):
        if path in own or is_per_run_artifact(path):
            continue
        if declaration_only is not None and path not in held:
            declaration_only.add(path)
        for sid in sids:
            if sid not in held.setdefault(path, []):
                held[path].append(sid)
    return held


# ---- blob drift -------------------------------------------------------------------------------


from coordinator_core.ops.dispatch_emit.terminal_commit_review import (  # noqa: E402 -- the single own-fix helper copy
    _epoch_of,
    _fixes_integrated_at,
    _reviewer_applied_fixes,
    _wave_slice_files,
    review_owed_findings,
    reverified_agent_events,
    run_agent_pin_events,
    verdict_pin_mismatches,
    verdict_pin_refusal,
)


CHANGED_AFTER_REVIEW = "changed-after-review"
VERDICT_PIN_STALE = "verdict-pin-stale"
#: invariant: equals `ask_stage.STAGE_WAIT_PARKED` and `ask_compose._STAGE_WAIT_PARKED`; ask_stage imports this module, so it is restated.
STAGE_WAIT_PARKED_KEY = "parked"
STAGE_WAIT_PARKED = "stage-wait"


def _changed_after_review(root: Path, rel: str, reviewed_hash: object, measured_blob: object = None) -> bool:
    """True when the worktree bytes of a reviewed path match neither its ``reviewed_sha256`` entry nor the
    blob the run's measured-rev record verified for it."""
    from coordinator_core.session import touch_record

    if not isinstance(reviewed_hash, str) or touch_record.compute_content_hash(root / rel) == reviewed_hash:
        return False
    if isinstance(measured_blob, str):
        from coordinator_core.git.commit import checkin_blob_sha

        return checkin_blob_sha(root, rel) != measured_blob
    return True


def _recorded_fingerprints(
    root: Path, session_id: str, candidates: Sequence[str], carried: Sequence[str], *, excluded: set,
    reviewed: Optional[dict], reviewed_at: Optional[float], fixes_integrated_at: Optional[float],
    wave_paths: frozenset, review_events: Optional[dict] = None, run_started_at: Optional[float] = None,
    run_agent_events: Optional[dict] = None,
) -> dict:
    """``{path: sha256}`` the run expects each candidate path (of ``carried``) to carry: the single
    ``terminal_commit_review._recorded_fingerprints`` with no deleted paths."""
    from coordinator_core.ops.dispatch_emit.terminal_commit_review import _recorded_fingerprints as single

    return single(
        root, session_id, candidates, carried, (), excluded=excluded, reviewed=reviewed,
        reviewed_at=reviewed_at, fixes_integrated_at=fixes_integrated_at, wave_paths=wave_paths,
        review_events=review_events, run_started_at=run_started_at, run_agent_events=run_agent_events,
    )


def _submitted_at(root: Path, run_id: Optional[str]) -> Optional[float]:
    """The run's ``submission.json`` ``submitted_at`` epoch, else None."""
    from coordinator_core.ops.dispatch_emit.register_gate import run_started_at

    return run_started_at(root, run_id)


def _review_since(root: Path, run_id: Optional[str], inline_review: object) -> Optional[float]:
    """Epoch seconds the run first began: its ``submission.json`` ``submitted_at`` lowered to the run
    record's first stamp (``earliest_run_start``), else the committer time of its base commit (the
    review prep's ``run_base_sha``, else the recorded run base). None when neither resolves."""
    from coordinator_core.ops.dispatch_emit.register_gate import (
        RESOLUTION_RUN_ID,
        earliest_run_start,
        run_started_at,
    )

    started = run_started_at(root, run_id)
    if started is not None:
        return earliest_run_start(root, run_id, started)
    prep = inline_review.get("prep") if isinstance(inline_review, dict) else None
    base = prep.get("run_base_sha") if isinstance(prep, dict) else None
    if not (isinstance(base, str) and _SIZING_OBJECT_RESOLUTION.match(base)) and run_id and RESOLUTION_RUN_ID.match(run_id):
        from coordinator_core.ops.dispatch_emit.ask_fanout_contract import recorded_run_base

        base = recorded_run_base(root, run_id)
    if not (isinstance(base, str) and _SIZING_OBJECT_RESOLUTION.match(base)):
        return None
    from coordinator_core.git.commit_walk import commit_meta
    from coordinator_core.git.git_dir import resolve_git_common_dir

    epoch = (commit_meta(resolve_git_common_dir(root), base) or {}).get("committer_epoch")
    return float(epoch) if isinstance(epoch, int) and not isinstance(epoch, bool) else None


def _resumed_review_source(root: Path, inline_review: object, run_id: Optional[str], session_id: Optional[str]) -> tuple:
    """``(run_id, session_id)`` whose review writes this landing reads: the halted run named by
    ``inline_review[RESUMED_RUN_ID_KEY]`` with its recorded emitter when that id is safe and its record
    dir exists; else the caller's own pair."""
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit.ask_contract import RESUMED_RUN_ID_KEY, record_dir

    resumed = inline_review.get(RESUMED_RUN_ID_KEY) if isinstance(inline_review, dict) else None
    if not (isinstance(resumed, str) and resumed and safe_id(resumed)):
        return run_id, session_id
    try:
        if not record_dir(root, resumed).is_dir():
            return run_id, session_id
    except ValueError:
        return run_id, session_id
    from coordinator_core.ops.dispatch_emit.halted_run import recorded_emitter

    return resumed, recorded_emitter(root, resumed) or session_id


def _review_write_events(root: Path, session_id: Optional[str], run_id: Optional[str], inline_review: object) -> dict:
    """``{path: (sha256, epoch)}`` of each path a review agent of this run wrote: the newest hashed write
    in that agent's sink, one sink walk per distinct agent. A path whose agent's newest write is hashless,
    or whose source is unreadable, has no entry."""
    if not session_id:
        return {}
    from coordinator_core.ops.dispatch_emit import review_edit_source
    from coordinator_core.session import core, touch_record

    read_run_id, read_session = _resumed_review_source(root, inline_review, run_id, session_id)
    try:
        writes = review_edit_source.session_review_writes(root, read_session, _review_since(root, read_run_id, inline_review))
        hub = core.sessions_dir(str(root)) if writes else None
    except Exception:  # noqa: BLE001 -- an unreadable source is "no agent events", never a refusal
        return {}
    if not writes or not hub:
        return {}
    by_agent: dict = {}
    for path, agent_id in writes.items():
        by_agent.setdefault(agent_id, set()).add(path.replace("\\", "/").removeprefix("./"))
    out: dict = {}
    for agent_id, paths in by_agent.items():
        newest: dict = {}
        try:
            for member in touch_record.discover_family(touch_record.sink_path(Path(hub) / ".agents" / agent_id)):
                for line in touch_record.iter_complete_lines(member.read_bytes()):
                    try:
                        ev = touch_record.decode_line(line)
                    except touch_record.MalformedRecordLine:
                        continue
                    if (
                        ev.verb == touch_record.VERB_TOUCH and ev.kind != touch_record.KIND_READ
                        and ev.path in paths and ev.timestamp >= newest.get(ev.path, (None, float("-inf")))[1]
                    ):
                        newest[ev.path] = (ev.content_hash, ev.timestamp)
        except OSError:
            continue
        out.update({p: v for p, v in newest.items() if v[0]})
    return out


def _reconcile_prep(
    root: Path, session_id: Optional[str], run_id: Optional[str], request, inline_review: object
) -> tuple:
    """Replace the relayed ``inline_review["prep"]`` with the reply ``review.prep`` stored on disk for
    this run, in place: disk truth the engine wrote wins over a review agent's trimmed copy.

    Returns ``(reviewed_sha256, recorded_at_epoch, matched)``: ``matched`` is true only when a stored
    reply replaced the prep; ``({}, None, False)`` otherwise."""
    none: tuple = ({}, None, False)
    if not isinstance(inline_review, dict) or not session_id or not run_id:
        return none
    prep = inline_review.get("prep")
    base = prep.get("run_base_sha") if isinstance(prep, dict) else None
    if not (isinstance(base, str) and _SIZING_OBJECT_RESOLUTION.match(base)):
        from coordinator_core.ops.dispatch_emit.ask_fanout_contract import recorded_run_base

        base = recorded_run_base(root, run_id)
    if not base:
        return none
    from coordinator_core.ops import review_prep

    reply = review_prep.stored_reply_for_run(
        root, session_id, base, run_key=run_id,
        within=[p for c in request.chunks for p in c.paths], covering=True,
    )
    if reply is None:
        return none
    inline_review["prep"] = review_prep.prep_block(reply)
    inline_review["prep_sidecar"] = reply["sidecar_path"]
    reviewed = reply.get("reviewed_sha256")
    return (reviewed if isinstance(reviewed, dict) else {}), _epoch_of(reply.get("recorded_at")), True


# ---- trailers ---------------------------------------------------------------------------------


def _run_closed_lines(root: Path, run_id: object, params: dict, landed_paths: Iterable[str] = ()) -> list:
    """``Checkpoint-Run-Closed:`` lines for every base the landing run's checkpoints carry, plus each earlier
    fire's open checkpoint of the same plan whose withheld paths this landing commits; empty when none resolves.
    Trap: without ``landed_paths`` a refired run's first-fire checkpoint stays open and refuses every publish."""
    from coordinator_core.ops.dispatch_emit.checkpoint_stamp import run_closed_trailer_lines
    from coordinator_core.ops.dispatch_emit.landing_integrity import closing_bases

    rid = run_id if isinstance(run_id, str) else None
    return run_closed_trailer_lines(closing_bases(root, rid, params, landed_paths=list(landed_paths)))


def _review_trailer(record_abs: Optional[Path]) -> list:
    """``["Review: <sha256 of the record>"]`` when the machine-local review record is readable, else ``[]``."""
    if record_abs is None:
        return []
    try:
        return [f"Review: {hashlib.sha256(record_abs.read_bytes()).hexdigest()}"]
    except OSError:
        return []


def _ask_trailers(root: Path, plan_path: Optional[str], record_abs: Optional[Path], receipts: list) -> list:
    """The trailers an ask run's product commit carries in place of the process records it leaves
    out: ``Falsifier: <pytest node>``, ``Review: <sha256>`` of the review record and one
    ``Completion-Receipt: <id>`` each."""
    out = []
    plan_text = _read_rel(root, plan_path)
    if plan_text is not None:
        from coordinator_core.ops.dispatch_emit.emit import _prime_exit_criterion_falsifier

        falsifier = _prime_exit_criterion_falsifier(plan_text) or {}
        node = _PYTEST_NODE.search(str(falsifier.get("how") or ""))
        if node:
            out.append(f"Falsifier: {node.group(0)}")
    out.extend(_review_trailer(record_abs))
    if receipts:
        from coordinator_core.completion_receipts.model import RECEIPT_TRAILER

        out.extend(f"{RECEIPT_TRAILER}: {fm['receipt_id']}" for fm, _prose in receipts)
    return out


def _subject(contributing: list, fallback: str, phrase: str = "") -> str:
    ids = ", ".join(c.id for c in contributing)
    titles = "; ".join(c.title for c in contributing if c.title.strip())
    if not ids:
        return fallback
    if phrase:
        ids = f"{ids} ({phrase})"
    return f"{ids}: {titles}" if titles else ids


# ---- the close job ----------------------------------------------------------------------------


def _leg(status: str, detail: str = "", root=None):
    from coordinator_core.ops.dispatch_emit.run_close import LegResult, scrub_detail

    return LegResult(status, scrub_detail(detail, root))


def _launch_close_job(root: Path, key: str, batons: list, memo: Optional[str]) -> bool:
    from coordinator_core.ops.ceremony.detached_spawn import spawn_detached

    engine = Path(__file__).resolve().parents[3]
    script = engine / "coordinator_core" / "ops" / "ceremony" / "close_background.py"
    params = json.dumps({"claimed_batons": list(batons), "source_memo": memo, "run_id": key})
    return spawn_detached(
        str(engine), str(script), [key, "--root", str(root), "--params", params], site_free=True,
    )


def _close_job_run_base(root: Path, prep_base: object, run_id: Optional[str]) -> Optional[str]:
    """The 40-hex base the close-job record carries: the review prep's ``run_base_sha``, else the base the
    run's first bind recorded. None when neither is a full sha."""
    if isinstance(prep_base, str) and _SHA40.fullmatch(prep_base):
        return prep_base
    if not run_id:
        return None
    from coordinator_core.ops.dispatch_emit.ask_fanout_contract import recorded_run_base

    recorded = recorded_run_base(root, run_id)
    return recorded if isinstance(recorded, str) and _SHA40.fullmatch(recorded) else None


def _close_job(root: Path, ctx: dict) -> dict:
    """Write the run's close-job record, launch the job, and return ``{leg: LegResult}`` for each
    leg: queued ones as the record reads them, preset ones ``not-applicable``."""
    from datetime import datetime, timedelta

    from coordinator_core.ops.ceremony import close_background
    from coordinator_core.ops.dispatch_emit.completion_receipt import _handoff_claims
    from coordinator_core.ops.dispatch_emit.run_close import read_close_job, write_close_job
    from coordinator_core.ops.dispatch_emit.source_memo_ref import resolve_source_memo

    key, presets = ctx["key"], ctx["presets"]
    legs: dict = dict(presets)
    queue = [leg for leg in close_background.BACKGROUND_LEGS if leg not in presets]
    memo = resolve_source_memo(root, ctx["plan_rel"])
    batons = list(_handoff_claims(root, ctx.get("session_id")))
    own = _run_own_baton(root, ctx["sibling_run_id"])
    if own and own not in batons:
        batons.append(own)
    deadline = datetime.now().astimezone() + timedelta(minutes=_CLOSE_JOB_WINDOW_MINUTES)
    try:
        write_close_job(
            root, key, queue, deadline,
            session_id=ctx.get("session_id"), plan_rel=ctx["plan_rel"], source_memo=memo,
            claimed_batons=batons, review_receipt=ctx.get("review_receipt"),
            run_base_sha=ctx.get("run_base_sha"), terminal_sha=ctx["sha"],
            criterion=ctx.get("criterion"), falsifier_broken=ctx.get("falsifier_broken"),
            inputs=ctx["inputs"],
        )
    except (OSError, ValueError) as exc:
        legs.update({leg: _leg("failed", f"close job record not written: {type(exc).__name__}") for leg in queue})
        return legs
    if not _launch_close_job(root, key, batons, memo):
        legs.update({leg: _leg("failed", "close job did not start") for leg in queue})
        return legs
    legs.update(read_close_job(root, key, datetime.now().astimezone(), queue))
    return legs


def _run_own_baton(root: Path, run_id: str) -> Optional[str]:
    """The baton the run's gate minted and recorded, when it is a file inside the handoffs home."""
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_baton
    from coordinator_core.session.record_homes import home_dir

    rel = read_run_baton(root, run_id)
    if rel is None:
        return None
    target = contained_path(root / rel, [Path(home_dir(str(root), "handoffs"))])
    return rel if target is not None and target.is_file() else None


def _still_unlanded(root: Path, inputs: dict) -> list:
    """The record's ``inputs.unlanded`` rows whose recorded paths still differ from HEAD, in one status
    read for every row. A row with no recorded paths, or a status that cannot be read, stays unlanded."""
    rows = [str(r) for r in inputs.get("unlanded") or []]
    recorded = inputs.get("unlanded_paths")
    recorded = recorded if isinstance(recorded, dict) else {}
    paths = sorted({p for r in rows for p in (recorded.get(r) or []) if isinstance(p, str)})
    if not paths:
        return rows
    from coordinator_core.git.scoped_worktree_status import scoped_worktree_status

    snap = scoped_worktree_status(root, paths, [], [])
    if snap is not None:
        dirty = set(snap[0])
    else:
        from coordinator_core.git.run import git_out

        out = git_out(["-C", str(root), "status", "--porcelain", "-z", "--untracked-files=all", "--", *paths])
        if out is None:
            return rows
        dirty = set()
        entries = iter(out.split("\0"))
        for entry in entries:
            if len(entry) > 3:
                dirty.add(entry[3:])
                if entry[0] in "RC":
                    next(entries, None)  # -z rename/copy: the source path is its own NUL field
    return [r for r in rows if not recorded.get(r) or any(p in dirty for p in recorded[r])]


def _repeat_call_criterion(root: Path, params: dict) -> Optional[dict]:
    """The repeat call's ``inline_review.criterion`` carrying the engine's own result, any caller-sent
    ``engine_run`` dropped; None when the call has no criterion or no close job exists. Never raises."""
    review = params.get("inline_review")
    criterion = review.get("criterion") if isinstance(review, dict) else None
    if not isinstance(criterion, dict):
        return None
    judged = dict(criterion)
    held = judged.get("falsifier")
    judged["falsifier"] = {k: v for k, v in held.items() if k != "engine_run"} if isinstance(held, dict) else {}
    try:
        from coordinator_core.ops.dispatch_emit import run_close
        from coordinator_core.ops.dispatch_emit.engine_falsifier import apply_engine_verdict

        key = PurePosixPath(str(params.get("script_path", "")).replace("\\", "/")).stem
        if not (root / run_close.close_job_path(key)).is_file():
            return None
        plan = params.get("plan_path") or (run_close._load(root, key) or {}).get("plan_rel")
        apply_engine_verdict(
            root, run_close.bare_run_id(key), plan, {"criterion": judged},
            bool(plan) and _close_kind(_read_rel(root, plan)) == ("xs-s-run", False),
        )
    except Exception:  # noqa: BLE001 -- the stripped criterion holds the flip
        pass
    return judged


def _requeue_close(root: Path, params: dict, *, key: Optional[str] = None, criterion: Optional[dict] = None) -> None:
    """A repeat call after a landing re-queues the close legs the first call's job never recorded and
    refreshes the record's ``criterion`` when this call carries a different one. ``key`` names the
    close-job record (default: the call's script stem); ``criterion`` the call's own verdict (default:
    ``params.inline_review.criterion``). Never raises."""
    try:
        from datetime import datetime, timedelta

        from coordinator_core.ops.ceremony import close_background
        from coordinator_core.ops.dispatch_emit import run_close

        key = key or PurePosixPath(str(params.get("script_path", "")).replace("\\", "/")).stem
        path = root / run_close.close_job_path(key)
        if not path.is_file():
            return
        record = json.loads(path.read_text(encoding="utf-8"))
        legs = record.get("legs") if isinstance(record.get("legs"), dict) else {}
        if criterion is None:
            review = params.get("inline_review")
            criterion = review.get("criterion") if isinstance(review, dict) else None
        criterion = criterion if isinstance(criterion, dict) else None
        recorded_inputs = record.get("inputs")
        recorded_unlanded = recorded_inputs.get("unlanded") if isinstance(recorded_inputs, dict) else None
        still_unlanded = _still_unlanded(root, recorded_inputs) if recorded_unlanded else None
        cleared = still_unlanded is not None and len(still_unlanded) < len(recorded_unlanded)
        if criterion is not None and still_unlanded:
            criterion = {**criterion, "status": "not_met"}
        unfinished = close_background.owed_on_reclose(
            {leg: v.get("status") for leg, v in legs.items() if isinstance(v, dict)}
        )
        newer = criterion is not None and criterion != record.get("criterion")
        if not unfinished and not newer and not cleared:
            return
        deadline = datetime.now().astimezone() + timedelta(minutes=_CLOSE_JOB_WINDOW_MINUTES)
        run_close.amend_close_job(
            root, key, criterion=criterion if newer else None, queue=unfinished, deadline=deadline,
            unlanded=still_unlanded if cleared else None,
        )
        batons = record.get("claimed_batons") if isinstance(record.get("claimed_batons"), list) else []
        if unfinished:
            _launch_close_job(root, key, batons, record.get("source_memo"))
    except Exception:  # noqa: BLE001 -- the landing stands; the close legs read as failed
        return


# ---- the product landing ----------------------------------------------------------------------


def _recorded_post_checkpoint(
    root: Path, run_ids: Sequence[object], ask_run_dir: Optional[Path]
) -> dict:
    """``{path: run id}`` of the ``post_checkpoint`` hunks recorded in kept.json of each named run's
    record dir (``ask_run_dir`` stands in for the landing run's own). An unsafe or absent dir reads as none."""
    from coordinator_core.ops.dispatch_emit import kept_work
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    out: dict = {}
    for run_id in dict.fromkeys(r for r in run_ids if isinstance(r, str) and r):
        try:
            rdir = ask_run_dir if ask_run_dir is not None and ask_run_dir.name == run_id else record_dir(root, run_id)
        except ValueError:
            continue
        for rel in kept_work.read(rdir)[kept_work.POST_CHECKPOINT_KEY]:
            path = kept_work._norm(rel)
            if path:
                out.setdefault(path, run_id)
    return out


def _stamp_ancestry_gate(root: Path, branch: str, token_state: dict, writes=None) -> None:
    """Advisory only: when the branch lacks the live stamp source, record a stamp-behind advisory with
    its merge route; never refuses and never touches HEAD, index or worktree. The advisory rides
    ``token_state["stamp_advisories"]`` so `_land_product` attaches it to every reply. Never raises."""
    from coordinator_core.ops.dispatch_emit import land_stamp_ancestry as stamp_gate

    try:
        stamp = stamp_gate.live_stamp_sha()
    except Exception:  # noqa: BLE001 -- an unreadable stamp lands with the advisory
        stamp = None
    verdict = stamp_gate.check(root, stamp)
    unknown_reason = None
    if verdict.state == stamp_gate.UNKNOWN:
        unknown_reason = "live stamp source unresolved" if not stamp else f"{stamp} is not an object in this repo"
    elif verdict.state == stamp_gate.BEHIND:
        out = stamp_gate.merge_stamp(root, stamp, branch, writes)
        if out.get("state") == stamp_gate.BEHIND:
            token_state["stamp_advisories"] = [out["advisory"]]
        else:
            unknown_reason = out.get("reason") or "stamp merge trial could not run"
    if unknown_reason is not None:
        token_state["stamp_advisories"] = [f"stamp-ancestry-unknown: {unknown_reason}"]


def _stamp_committing_phase(root: Path, run_id: str, ask_run_dir: Optional[Path]) -> None:
    """Set `phase` `committing` on the run-stage of the landing run and of its ask record dir; a halted,
    landed or absent record is left as it is."""
    from coordinator_core.ops.dispatch_emit.ask_contract import stamp_agent_dispatch_at
    from coordinator_core.ops.dispatch_emit.run_close import bare_run_id

    bare = bare_run_id(run_id)
    homes = [record_dir(root, bare)] if safe_id(bare) else []
    if ask_run_dir is not None and ask_run_dir not in homes:
        homes.append(ask_run_dir)
    for home in homes:
        stamp_agent_dispatch_at(home, "committing")


def _land_product(root: Path, repo_root: Path, params: dict, token_state: dict) -> dict:
    """Land one run's product; see the module. ``token_state`` carries the claimed run token."""
    stranded: dict = {}
    reply = _land_inner(root, repo_root, params, stranded, token_state)
    belt = token_state.pop("research_belt", None)
    if belt is not None:
        reply = {**reply, "research_belt": belt}
    stamp_advisories = token_state.pop("stamp_advisories", None)
    if stamp_advisories:
        reply = {**reply, "advisories": [*(reply.get("advisories") or []), *stamp_advisories]}
    reply = _deliver_pending(root, token_state.pop("artifact_pending", None) or {}, reply)
    close = token_state.pop("since_halt_close", None)
    if close is not None:
        if reply.get("committed"):
            reply = {**reply, "since_halt": close["since_halt"]}
            if not reply.get("paths"):
                reply[ALREADY_LANDED_KEY] = True
        elif reply.get("nothing_to_commit") and not reply.get("refused") and not reply.get("error"):
            reply = {**reply, **close, "nothing_to_commit": False}
    if reply.get("refused") not in _STRANDED_UNKNOWN_REFUSALS and not reply.get(ALREADY_LANDED_KEY):
        reply.setdefault("stranded", {c: sorted(ps) for c, ps in stranded.items()})
    return _with_peer_drift(root, reply)


_PLAIN_REF = re.compile(r"[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)+")


def _peer_ref_present(root: Path, drift_mod) -> bool:
    """False only when the peer-publish ref is a plain ``remote/branch`` name that no loose ref
    file or ``packed-refs`` line carries, so the ``git rev-list`` could only fail (no drift). Any
    other shape, or a reftable store, answers True and leaves the probe to git. Zero spawns."""
    _, common = drift_mod._git_dirs(Path(root))
    ref = drift_mod._configured_ref(Path(root)) or drift_mod.DEFAULT_PEER_PUBLISH_REF
    if common is None or not _PLAIN_REF.fullmatch(ref) or (common / "reftable").exists():
        return True
    names = [f"refs/remotes/{ref}", f"refs/heads/{ref}", f"refs/tags/{ref}", f"refs/{ref}"]
    if any((common / n).is_file() for n in names):
        return True
    try:
        packed = (common / "packed-refs").read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    wanted = set(names)
    return any(line.rsplit(" ", 1)[-1] in wanted for line in packed if line and line[0] not in "#^")


def _with_peer_drift(root: Path, reply: dict) -> dict:
    """Attach ``peer_publish_drift`` and a fold note when HEAD lacks commits on the peer-publish ref.

    Surface only, never a refusal; a failed probe leaves the reply untouched.
    """
    try:
        # Dynamic on purpose: the percolate package is withheld from the OSS mirror, and a static
        # import here makes every bin CLI reaching land_run a publish-deny (publish-allowlist-generate
        # --verify-bin-deny). The ImportError on a clone is absorbed by the except below.
        import importlib

        drift_mod = importlib.import_module("coordinator_core.percolate.peer_publish_drift")
        if not _peer_ref_present(root, drift_mod):
            return reply
        drift = drift_mod.peer_publish_drift(root)
    except Exception:
        return reply
    if drift is None:
        return reply
    return {
        **reply,
        "peer_publish_drift": {"ref": drift.ref, "missing": drift.missing, "sample": list(drift.sample)},
        "peer_publish_drift_note": f"HEAD lacks {drift.missing} commit(s) on {drift.ref}; fold with: git merge {drift.ref}",
    }


LANDING_TREE_DIFFERS = "landing-tree-differs-from-measured"
VERIFY_OVERLAY_RED = "verify-overlay-red"
VERIFY_OVERLAY_UNVERIFIED = "verify-overlay-unverified"
_TRAILER_LINE = re.compile(r"^[A-Za-z][A-Za-z0-9-]*: ")
NEW_RED = "new-red"
COMMIT_SET_NOT_RECORDED_HUNKS = "commit-set-not-recorded-hunks"
_NEW_RED_BUDGET_S = 100.0
_NEW_RED_SHOWN = 10
_TEST_GLOBS = (":(glob)**/test_*.py", ":(glob)**/*_test.py")


def _post_land_commit(
    root: Path, head: str, touched: Sequence[str], deleted: Sequence[str], blobs: Mapping[str, str],
) -> str:
    """A dangling commit on `head` carrying the landing's bytes (`blobs` where supplied, else the worktree bytes
    of each `touched` path; `deleted` removed), built in a throwaway index so neither the real index nor any ref
    moves. Raises `ExportError` on a git failure."""
    import tempfile

    from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov

    git = cov._git_exe()
    with tempfile.TemporaryDirectory(prefix="new-red-") as tmp:
        ident = {f"GIT_{k}_{f}": v for k in ("AUTHOR", "COMMITTER") for f, v in (("NAME", "land-gate"), ("EMAIL", "land-gate@localhost"))}
        env = {**os.environ, **ident, "GIT_INDEX_FILE": str(Path(tmp) / "index")}

        def g(args: list, stdin: Optional[str] = None, n_paths: int = 0) -> str:
            out = cov._run([git, *args], root, cov.export_step_timeout_s(n_paths), env=env, stdin_text=stdin)
            if out.returncode:
                raise cov.ExportError(f"git {args[0]} failed: {out.stderr.strip()[-300:]}")
            return out.stdout.strip()

        g(["read-tree", head], n_paths=len(touched))
        supplied = [p for p in touched if p in blobs]
        worktree = [p for p in touched if p not in blobs and (root / p).is_file()]
        gone = [*deleted, *(p for p in touched if p not in blobs and not (root / p).is_file())]
        if supplied:
            g(["update-index", "-z", "--add", "--index-info"], "".join(f"100644 {blobs[p]}\t{p}\0" for p in supplied), len(supplied))
        if worktree:
            g(["update-index", "-z", "--add", "--replace", "--stdin"], "".join(f"{p}\0" for p in worktree), len(worktree))
        if gone:
            g(["update-index", "-z", "--force-remove", "--stdin"], "".join(f"{p}\0" for p in gone), len(gone))
        tree = g(["write-tree"], n_paths=len(touched))
        return g(["commit-tree", "--no-gpg-sign", tree, "-p", head, "-m", "land-gate post-land tree"])


def _tests_could_run(root: Path, head: str, py: Sequence[str]) -> bool:
    """False only when no touched path is a test file and no tracked test file at `head` names a touched module:
    the leg's target set is then empty, so no test leg runs. A failed scan answers True."""
    from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov

    if any(cov._is_test_path(p) for p in py):
        return True
    stems = sorted(
        {PurePosixPath(p).stem for p in py} - {"__init__", "__main__", "conftest"}
    )
    if not stems:
        return False
    argv = [cov._git_exe(), "grep", "-l", "-q", "-w", "-F", *(a for s in stems for a in ("-e", s)), head, "--", *_TEST_GLOBS]
    return cov._run(argv, root, cov.export_step_timeout_s(len(py))).returncode != 1


def _on_warm_request_path() -> bool:
    from coordinator_core.telemetry.op_latency import ROUTE_ENV, WARM_SERVER

    return os.environ.get(ROUTE_ENV) == WARM_SERVER


def _new_red_gate(
    root: Path, touched: Sequence[str], deleted: Sequence[str], blobs: Mapping[str, str],
    run_id: Optional[str] = None,
) -> dict:
    """The test leg over the landing's python paths: their tests plus each module's direct importers, run in the
    working tree; its reds are re-run at the landing's bytes and at the pre-land tip. `{}` when nothing could run;
    otherwise `new_red` (node ids red post-land and green at the tip, normalized), `pre_existing`,
    `importer_targets`, `targets_run`, and `advisory` when the leg could not measure (setup, timeout,
    interpreter): an unmeasured landing proceeds, never refuses. A bulk test, outside the op budget.
    With `run_id` the leg runs as that run's `exact_run`: importers outside its exact test list are not run and
    come back as `not_run`; an unreadable pin is an `advisory`."""
    from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov

    py = sorted({p.replace("\\", "/") for p in (*touched, *deleted) if p.endswith(".py")})
    if not py:
        return {}
    if _on_warm_request_path():
        # Trap: the stall-watched pytest has no wall clock, and the warm caller abandons the whole
        # land at its own op budget (30s), reconcile reads never-ran, and every run halts at commit
        # (3f7e31, 44259b, 2026-11-17). `land_deadline.excepted` moves only the land's own deadlines.
        return {"new_red": [], "advisory": "new-red gate not run: a test leg does not fit the warm land budget", "base": ""}
    try:
        with land_deadline.excepted():
            head = cov._commit_sha(root, "HEAD")
            if not _tests_could_run(root, head, py):
                return {}
            post = _post_land_commit(root, head, touched, deleted, blobs)
            from coordinator_core.ops import test_leg_run

            result = test_leg_run.run(
                [], base_sha=head, head_sha=post, base_export_out=None, budget_s=_NEW_RED_BUDGET_S,
                cwd=str(root), touched=py, **({"exact_run": run_id} if run_id else {}),
            )
    except Exception as exc:  # noqa: BLE001 -- an unmeasurable gate never refuses a recoverable landing
        return {"new_red": [], "advisory": f"new-red gate not run: {type(exc).__name__}: {exc}"[:300], "base": ""}
    out = {
        "base": head, "new_red": list(result.get("new_red") or []), "pre_existing": list(result.get("pre_existing") or []),
        "importer_targets": list(result.get("importer_targets") or []), "targets_run": list(result.get("targets_run") or []),
    }
    if run_id and result.get("not_run"):
        out["not_run"] = list(result["not_run"])
    if run_id and result.get("zero_run_cause") == "exact-list-pin-unreadable":
        out["advisory"] = ("new-red gate unmeasured: the run's exact test pin is unreadable: "
                           + str((result.get("failing_detail") or [{}])[0].get("message") or ""))[:300]
    if result.get("over_budget") or (result.get("status_after") == "fail" and not out["new_red"] and not out["pre_existing"]):
        detail = result.get("summary") or "; ".join(
            m for m in (str(d.get("message") or "").strip() for d in result.get("failing_detail") or []) if m
        ) or "no failure message recorded (see test sidecar)"
        out["advisory"] = f"new-red gate unmeasured: {detail}"[:300]
    if out["new_red"]:
        with land_deadline.excepted():
            _measure_new_reds(root, out, post)
    return out


def _measure_new_reds(root: Path, gate: dict, post: str) -> None:
    """Keep in `gate["new_red"]` only the ids red at the landing's own bytes (`post`): the others need uncommitted
    edits of others and go to `peer_dirt_reds`. Of the kept ones, those red at the tip too go to `pre_existing`. A
    pass that proves nothing changes nothing; `tip_measured` says whether the tip answered."""
    from coordinator_core.ops import test_leg_run

    deadline = time.monotonic() + _NEW_RED_BUDGET_S
    tests = [i for i in gate["new_red"] if i.split("::", 1)[0].endswith(".py")]
    other = [i for i in gate["new_red"] if i not in tests]
    landing = test_leg_run.failing_at_commit(root, tests, post, deadline - time.monotonic()) if tests else None
    if landing is not None:
        gate["peer_dirt_reds"] = [i for i in tests if i not in landing]
        tests = sorted(landing)
    files = sorted({i.split("::", 1)[0] for i in tests})
    tip = test_leg_run.failing_at_commit(root, files, gate["base"], deadline - time.monotonic()) if files else None
    gate["tip_measured"] = tip is not None
    old = [i for i in tests if i in (tip or ())]
    gate["pre_existing"] = [*gate["pre_existing"], *old]
    gate["new_red"] = [*other, *(i for i in tests if i not in old)]


def _new_red_refusal(gate: dict) -> str:
    ids = gate["new_red"]
    shown = ", ".join(ids[:_NEW_RED_SHOWN]) + (f" (+{len(ids) - _NEW_RED_SHOWN} more)" if len(ids) > _NEW_RED_SHOWN else "")
    return (
        f"landing refused: {len(ids)} test node id(s) red after this landing and "
        f"{'green' if gate.get('tip_measured') else 'not measured'} at the pre-land tip "
        f"{gate['base'][:12]}: {shown}. Fix the change or the test, then re-land."
    )


def _verify_reach_dirt(root: Path, record: dict, product: Sequence[str], deleted: Sequence[str]) -> dict:
    """Dirty tracked paths the landing set's tests can read, outside the landing set: the record's
    ``reach_dirt`` unioned with a land-time check. Attribution is the caller's (`_split_reach_dirt`)."""
    from coordinator_core.ops.dispatch_emit.landing_reach import foreign_dirt, reach_paths, seeds_for_landing

    landing = {*product, *deleted}
    recorded = record.get("reach_dirt") if isinstance(record.get("reach_dirt"), dict) else {}
    dirt = {p: b for p, b in recorded.items() if isinstance(p, str) and p not in landing}
    dirt.update(foreign_dirt(root, reach_paths(root, seeds_for_landing(root, landing)), landing))
    return dirt


def _split_reach_dirt(
    root: Path, reach_dirt: dict, art_run_id: Optional[str], plan_rel: Optional[str], own_sid: Optional[str],
    rid: object, script_path: object, **peer_kw,
) -> tuple[dict, dict]:
    """``(refusing, foreign)``: the reach dirt no run claims, and ``{path: holder}`` for dirt another unlanded
    run holds (live claim or declared writes) or withholds as halted. Only the unattributed remainder refuses."""
    paths = sorted(reach_dirt)
    foreign = {p: str(h) for p, h in foreign_halted_withheld(root, art_run_id, plan_rel, paths).items()}
    held = _peer_held(root, [p for p in paths if p not in foreign], own_sid, rid, script_path, plan_rel=plan_rel, **peer_kw)
    foreign.update({p: ", ".join(sorted(s)) for p, s in held.items() if s})
    return {p: b for p, b in reach_dirt.items() if p not in foreign}, foreign


def _failing_reach_dirt(root: Path, failing: Sequence[str], landing: Sequence[str]) -> dict:
    """``{failing test file: its reach dirt}`` for the failing nodes' python files outside the landing set: the
    uncommitted tracked paths each file can read (in-process reads, run only on a red verdict)."""
    from coordinator_core.ops.dispatch_emit.landing_reach import foreign_dirt, reach_paths

    landed = {p.replace("\\", "/") for p in landing}
    files = sorted(
        {str(n).replace("\\", "/").split("::", 1)[0] for n in failing if str(n)} - landed
    )
    reach = {f: reach_paths(root, [f]) for f in files if f.endswith(".py")}
    dirt = foreign_dirt(root, set().union(*reach.values()) if reach else (), landing)
    return {f: {p: dirt[p] for p in r if p in dirt} for f, r in reach.items()}


def _red_is_foreign_runs(
    failing: Sequence[str], foreign: dict, failing_reach: Optional[dict] = None, landing: Sequence[str] = (),
) -> bool:
    """True when a red overlay verdict names failing nodes and every one is another run's doing: its file is
    one another run holds (``foreign`` maps path to holder, ``unattributed`` excluded), or it is outside the
    landing set and its reach dirt (``failing_reach``) is wholly claimed by other runs. One failing node
    outside both, or reaching a path no run claims, keeps the refusal."""
    files = {str(n).replace("\\", "/").split("::", 1)[0] for n in failing}
    held = {p for p, h in foreign.items() if h and h != "unattributed"}
    landed = {p.replace("\\", "/") for p in landing}

    def _foreign_file(f: str) -> bool:
        if f in held:
            return True
        if failing_reach is None or f in landed:
            return False
        dirt = failing_reach.get(f) or {}
        return bool(dirt) and all(p in held for p in dirt)

    return bool(files) and all(_foreign_file(f) for f in files)


def _red_is_ruled_pre_existing(root: Path, run_key: object, failing: Sequence[str]) -> bool:
    """True when a red overlay verdict names failing nodes and every one (ERROR ids included) is ruled
    pre_existing on run `run_key` (`reverify_delivery.ruled_pre_existing_ids`). No named node, an unruled node
    or a ruling read fault is False, so the VERIFY_OVERLAY_RED refusal stands."""
    nodes = [n for n in dict.fromkeys(failing or ()) if isinstance(n, str) and n]
    if not nodes or not isinstance(run_key, str) or not run_key:
        return False
    try:
        from coordinator_core.ops.dispatch_emit.reverify_delivery import ruled_pre_existing_ids

        ruled = ruled_pre_existing_ids(root, run_key, nodes)
    except Exception:  # noqa: BLE001 -- an unreadable ruling clears nothing
        return False
    return bool(ruled) and all(n in ruled for n in nodes)


def _red_is_foreign_import(detail: object, foreign: dict) -> bool:
    """True when a red overlay verdict is a collection failure alone (no test completed) and every import error
    its detail names is a module whose file another run holds (``foreign`` maps path to holder, ``unattributed``
    excluded): the red is that run's uncommitted hunk, whichever test file imported it. A truncated list
    of collection errors, an import error on any other module, or a test that ran keeps the refusal."""
    from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov

    text = str(detail).replace("\r\n", "\n")
    held = {p.replace("\\", "/") for p, h in foreign.items() if h and h != "unattributed"}
    if not held or cov.completed_a_test(text) or "more collection error" in text:
        return False
    named = [
        (mod.replace(".", "/"), sym) for sym, mod in cov._MISSING_NAME_RE.findall(text)
    ] + [(mod.replace(".", "/"), "") for mod in cov._MISSING_MODULE_RE.findall(text)]
    if not named:
        return False

    def _held(stem: str, symbol: str) -> bool:
        rels = [f"{stem}.py", f"{stem}/__init__.py"] + ([f"{stem}/{symbol}.py"] if symbol else [])
        return any(r in held for r in rels)

    return all(_held(stem, symbol) for stem, symbol in named)


def _halted_on_shared_path(root: Path, run_id: str) -> bool:
    """True when `run_id` carries a `halted` marker whose halt is a shared-path wait: a `co_tenant*` kind or a
    reason naming the `verify-overlay-unverified` land refusal. A live run, or one halted on anything else, is not waiting."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        marker = halted_run.read_strict(record_dir(root, run_id))
    except (ValueError, OSError):
        return False
    if not marker or marker.get("status") != halted_run.STATUS_HALTED:
        return False
    return str(marker.get("halted") or "").startswith("co_tenant") or VERIFY_OVERLAY_UNVERIFIED in str(
        marker.get(halted_run.HALT_REASON_FIELD) or ""
    )


def _mutual_wait_holders(
    root: Path, reach_dirt_foreign: dict, measured_run: object, own_paths: object = (),
) -> list:
    """The claimant run ids when every claimed holder of `reach_dirt_foreign` waits on `measured_run`, else [].
    A holder waits when it is halted on a shared path and either its recorded own delta shares a path with
    `measured_run`'s (or `own_paths`), or `co_tenant_cycle.cycle_through` closes. A live holder, one halted on
    its own red or any other reason, and an unattributed holder keep the refusal."""
    if not reach_dirt_foreign or not isinstance(measured_run, str) or not measured_run:
        return []
    from coordinator_core.ops.dispatch_emit import co_tenant_cycle, hunk_provenance

    holders = sorted({
        h.strip() for v in reach_dirt_foreign.values() for h in str(v).split(",") if h.strip()
    })
    if not holders or "unattributed" in holders:
        return []
    own = set(hunk_provenance.recorded_own_delta(root, measured_run)) | {str(p) for p in own_paths}
    for holder in holders:
        if not _halted_on_shared_path(root, holder):
            return []
        if own & set(hunk_provenance.recorded_own_delta(root, holder)):
            continue
        if co_tenant_cycle.cycle_through(root, measured_run, holder) is None:
            return []
    return holders


def _overlay_refusal_text(
    reach_dirt_foreign: dict, own_withheld: dict, verdict: str, detail: object, remedy: str,
    root: Optional[Path] = None,
) -> str:
    """The clean-overlay red/unverified refusal. Each reach path is named with what is known of it: a path
    this run wrote and withheld (with the reason, which carries the claimant run id), a path a run claims
    (its id), or an uncommitted path no run claims. "Peer dirt" is never asserted of a path the run itself wrote."""
    parts = []
    for p in sorted(reach_dirt_foreign):
        holder = str(reach_dirt_foreign[p])
        claimed = holder and holder != "unattributed"
        if p in own_withheld:
            parts.append(
                f"{p} (this run's own path, withheld from the landing: {own_withheld[p]}"
                f"{'; claimant run ' + holder if claimed else ''})"
            )
        elif claimed:
            parts.append(f"{p} (claimed by run {holder})")
        else:
            parts.append(f"{p} (uncommitted, no run claims it)")
        if root is not None:
            named = {holder if claimed else None, _withholder(own_withheld.get(p))}
            parts[-1] += "".join(_release_suffix(root, run, p) for run in sorted(r for r in named if r))
    own = any(p in own_withheld for p in reach_dirt_foreign)
    return (
        f"landing refused: the clean-overlay verdict is {verdict}: {detail}. Uncommitted paths in the verified "
        f"tests' reach, outside the landing set: {'; '.join(parts)}."
        f"{' A withheld path of this run leaves the overlay partial; land or release it, not the verdict.' if own else ''}"
        f" {remedy}"
    )


def _measured_record(root: Path, run_id: Optional[str]) -> Optional[dict]:
    """The run's measured-rev record; None when it has none, ``{"unreadable": True}`` when it will not parse."""
    if not run_id:
        return None
    try:
        record = measured_rev_record_path(root, run_id)
    except ValueError:
        return None
    if not record.is_file():
        return None
    try:
        data = json.loads(record.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"unreadable": True}
    return data if isinstance(data, dict) else {"unreadable": True}


def _measured_strs(record: Optional[dict], key: str) -> list:
    value = record.get(key) if record else None
    return [p for p in value if isinstance(p, str)] if isinstance(value, list) else []


def _run_owned(root: Path, run_id: Optional[str], *note_ids: Optional[str]):
    """The run's own artifacts (delivery note, sizings, record dir); written after the measured-rev
    record, so never evidence of landing-tree drift. *note_ids* are other run ids whose note the firing writes."""
    from coordinator_core.ops.dispatch_emit import run_artifact_ownership

    if not run_id:
        return run_artifact_ownership.OwnArtifacts()
    return run_artifact_ownership.own_artifact_paths(root, run_id, tuple(i for i in note_ids if i))


def _hunk_blocks(base: list, new: list) -> "collections.Counter":
    import collections

    from coordinator_core.git.since_base_overlap import _opcodes

    return collections.Counter(
        (tuple(base[i1:i2]), tuple(new[j1:j2])) for tag, i1, i2, j1, j2 in _opcodes(base, new) if tag != "equal"
    )


def _own_hunks(root: Path, rel: str, base_blob: str, content: bytes) -> Optional["collections.Counter"]:
    """The run's own hunks in *content*: its changes over the write baseline, minus the changes that
    only revert the baseline's peer dirt toward HEAD. None when a side is unreadable."""
    from coordinator_core.git import git_objects
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.rollback_check import _blob_at_commit
    from coordinator_core.git.since_base_overlap import _head_sha, _lines
    from coordinator_core.ops.dispatch_emit import kept_work

    common = resolve_git_common_dir(root)
    base_obj = git_objects.read_object(common, base_blob)
    head = _head_sha(root)
    head_lines = _lines(common, _blob_at_commit(common, head, rel)) if head else None
    form = kept_work.checkin_form(root, rel, content)
    base_form = None if base_obj is None else kept_work.checkin_form(root, rel, base_obj[1])
    if base_form is None or head_lines is None or form is None:
        return None
    base_lines = base_form.splitlines(keepends=True)
    return _hunk_blocks(base_lines, form.splitlines(keepends=True)) - _hunk_blocks(base_lines, head_lines)


def _landed_bytes(root: Path, rel: str, settled: dict) -> Optional[bytes]:
    from coordinator_core.git import git_objects
    from coordinator_core.git.git_dir import resolve_git_common_dir

    blob = settled.get(rel)
    if blob:
        obj = git_objects.read_object(resolve_git_common_dir(root), blob)
        return None if obj is None else obj[1]
    try:
        return (root / rel).read_bytes()
    except OSError:
        return None


def _own_hunks_agree(root: Path, rel: str, measured_blob: object, baseline: Mapping, settled: dict) -> bool:
    """True when every own hunk measured in *rel* is still landed unchanged, so the blob difference is
    peer edits only (a peer hunk added after measure is not the run's and never refuses it). False on
    a changed or missing own hunk, an unreadable side, or a path with no baseline."""
    from coordinator_core.git import git_objects
    from coordinator_core.git.git_dir import resolve_git_common_dir

    base_blob = baseline.get(rel)
    if not base_blob or not isinstance(measured_blob, str):
        return False
    measured = git_objects.read_object(resolve_git_common_dir(root), measured_blob)
    landed = _landed_bytes(root, rel, settled)
    if measured is None or landed is None:
        return False
    try:
        as_measured = _own_hunks(root, rel, base_blob, measured[1])
        as_landed = _own_hunks(root, rel, base_blob, landed)
        if as_measured is None or as_landed is None:
            return False
        return not (as_measured - as_landed) and (bool(as_measured) or as_measured == as_landed)
    except Exception:
        return False


def _peer_dirt_only(root: Path, rel: str, baseline: Mapping) -> bool:
    """True when the worktree file holds none of the run's own hunks (all of its difference from
    HEAD predates the run), so there is nothing of the run's to measure. False without a baseline."""
    base_blob = baseline.get(rel)
    if not base_blob:
        return False
    try:
        got = _own_hunks(root, rel, base_blob, (root / rel).read_bytes())
    except Exception:
        return False
    return got is not None and not got


def _drop_lost_baseline_verified(root: Path, refusals: list, measured: Optional[Mapping]) -> list:
    """`refusals` minus each path whose only refusal is ``unreadable`` (its baseline blob is gone, so
    no own/other split exists) and whose worktree still checks in to the blob the run measured and
    verified: that path lands as measured, as a path with no baseline does. Any other refusal, or a
    worktree that drifted from the measured blob, stays refused."""
    if not refusals or measured is None or measured.get("unreadable"):
        return refusals
    blobs = measured.get("blobs") if isinstance(measured.get("blobs"), dict) else {}
    from coordinator_core.git.commit import checkin_blob_sha

    other = {p for p, _run, header in refusals if header != "unreadable"}
    kept = []
    for p, run, header in refusals:
        if header == "unreadable" and p not in other:
            want = blobs.get(p)
            try:
                if isinstance(want, str) and checkin_blob_sha(root, p) == want:
                    continue
            except Exception:
                pass
        kept.append((p, run, header))
    return kept


def _registry_surface_own_rows(
    root: Path, run_id: str, commit_set: Collection[str], settled: Mapping, baseline: Optional[Mapping],
) -> dict:
    """`{path: blob}` of HEAD plus only the run's own rows for each registry surface in `commit_set` that
    no settled blob and no write_baseline blob covers: a row naming a module the run does not own is a
    peer's, left dirty; `hunk_provenance.unproduced_hunks` attributes the rows. Never raises: an unreadable
    attribution leaves the path out, landing whole as before."""
    try:
        from coordinator_core.ops.dispatch_emit import hunk_provenance

        paths = [p for p in commit_set if p not in settled and not (baseline or {}).get(p) and hunk_provenance._is_registry_surface(p)]
        if not paths or not run_id:
            return {}
        found: dict = {}
        hunk_provenance.unproduced_hunks(root, run_id, paths, own_plan=None, advisories=[], settled=found)
        return {p: e["blob"] for p, e in found.items()
                if e.get("owner") != hunk_provenance.NO_BASELINE_OWNER and isinstance(e.get("blob"), str)}
    except Exception:  # noqa: BLE001 -- unreadable attribution lands the path as before
        return {}


def _drop_unattributed_overlaps(refusals: list) -> list:
    """`refusals` minus each hunk no run claims (run None, a real header): it shares lines with an own
    hunk and cannot be split out, so its path stages whole and the clean-overlay verify judges it.
    A proven peer's overlap and an ``unreadable`` path stay refused."""
    return [(p, run, header) for p, run, header in refusals if run is not None or header == "unreadable"]


def _verified_preexisting(root: Path, rel: str, measured_blob: object, baseline: Mapping) -> bool:
    """True when *rel* holds none of the run's own hunks and its worktree still checks in to the
    measured blob: pre-existing dirt the run measured and verified, which lands as measured."""
    from coordinator_core.git.commit import checkin_blob_sha

    if not isinstance(measured_blob, str) or not _peer_dirt_only(root, rel, baseline):
        return False
    try:
        return checkin_blob_sha(root, rel) == measured_blob
    except Exception:
        return False


def _measured_own_blobs(record: Mapping, commit_set: Collection[str]) -> dict:
    """The record's ``own_blobs`` (peer-split path -> HEAD plus the run's own hunks) for paths in *commit_set*."""
    raw = record.get("own_blobs")
    if not isinstance(raw, dict):
        return {}
    wanted = set(commit_set)
    return {p: b for p, b in raw.items() if p in wanted and isinstance(p, str) and isinstance(b, str) and b}


REFIRE_UNION_REFUSED = "refire-own-delta-refused"
from coordinator_core.ops.dispatch_emit.write_proof import NO_RECORD_OF_A_WRITE  # noqa: E402 -- beside its reply keys

_FOREIGN_MERGE_OPEN = (
    "the repository is partway through a merge this run does not own, and no landing can commit over it. "
    "Finish the merge (`git commit`) or abandon it (`git merge --abort`), then land again."
)


def _unproven_left(unproven: Collection[str], withhold_reason: Mapping) -> list:
    return sorted(p for p in unproven if withhold_reason.get(p) == NO_RECORD_OF_A_WRITE)


def _unproven_keys(
    root: Path, run_id: Optional[str], unproven: Collection[str], withhold_reason: Mapping, refuse: bool = False,
    union=None,
) -> dict:
    """Reply keys naming the paths withheld as `NO_RECORD_OF_A_WRITE` and how to accept them; empty when none.
    *refuse* marks a landing with nothing else to commit as refused, so no close leg commits for it."""
    from coordinator_core.ops.dispatch_emit import write_proof

    left = _unproven_left(unproven, withhold_reason)
    if not left:
        return {}
    remedy = write_proof.remedy(root, run_id, left, union)
    out = {"unlanded_paths": left, "unlanded_remedy": remedy}
    if refuse:
        out.update(refused=NO_RECORD_OF_A_WRITE, error=f"landing refused: {remedy}")
    return out


def _nothing_landed_keys(held: dict, unproven: dict) -> dict:
    """The reply keys of a landing with nothing to commit: `_halted_held_not_landed`'s and `_unproven_keys`' as one,
    every unlanded path and both reasons named."""
    if not (held and unproven):
        return {**held, **unproven}
    return {
        **held, **unproven,
        "unlanded_paths": sorted({*held["unlanded_paths"], *unproven["unlanded_paths"]}),
        "error": f"{held['error']} {unproven['error']}",
    }


def _refire_union(root: Path, run_id: Optional[str]) -> "Union":
    """The run's recorded writes over every attempt, each imaged as HEAD plus only its change
    (`refire_own_delta_union.own_delta_union`); empty with no run id. Never raises."""
    from coordinator_core.ops.dispatch_emit.refire_own_delta_union import Union, own_delta_union

    if not run_id:
        return Union()
    return own_delta_union(root, run_id)


def _union_refused_reasons(union: "Union") -> dict:
    """`{path: "refire-own-delta-refused: <reason>"}` for each path the union could not image: named in the land
    reply's withheld list, never committed whole."""
    return {p: f"{REFIRE_UNION_REFUSED}: {e.reason}" for p, e in sorted(union.refused.items())}


def _standing_journal_images(root: Path, union: "Union", commit_set: Collection[str]) -> set:
    """The *commit_set* paths whose journal image still stands whole in the worktree: every line it adds over HEAD
    is there and every line it removes is gone. An own line rewritten since is not standing. Never raises."""
    from coordinator_core.authoring_leaks import HeadView
    from coordinator_core.ops.dispatch_emit.own_delta_live import _recorded_blocks_held

    wanted = [p for p, e in union.paths.items() if p in commit_set and e.source == "journal" and e.image is not None]
    try:
        head = HeadView(root, wanted)
        out = set()
        for p in wanted:
            tip = (head.head_bytes(p) or b"").replace(b"\r\n", b"\n") if head.entry(p) is not None else b""
            if _recorded_blocks_held(tip, union.paths[p].image, (root / p).read_bytes().replace(b"\r\n", b"\n")):
                out.add(p)
        return out
    except Exception:  # noqa: BLE001 -- an unreadable side keeps the baseline split
        return set()


def _peer_claimed(root: Path, run_id: str, rel: str) -> bool:
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    return bool(co_tenant_owner.peer_hunk_runs(root, rel, exclude_run_id=run_id))


def _printed_after_measure(root: Path, run_id: Optional[str], paths: Iterable[str]) -> list:
    """The *paths* whose worktree bytes are the run's newest write print, logged after its measured-rev record
    was written, with no other run claiming the path: a later own edit the measurement could not see."""
    if not run_id or not safe_id(run_id):
        return []
    from coordinator_core.ops.dispatch_emit import kept_work, run_write_prints

    try:
        measured_at = measured_rev_record_path(root, run_id).stat().st_mtime
        newest = {e["path"]: e for e in run_write_prints.print_log(root, run_id) if not e["dropped"]}
        return [
            p for p in paths
            if (e := newest.get(p)) is not None and e["at"] is not None and e["at"] > measured_at
            and (root / p).is_file() and kept_work.blob_sha((root / p).read_bytes()) == e["sha"]
            and not _peer_claimed(root, run_id, p)
        ]
    except (OSError, ValueError):
        return []


def _union_split_blobs(root: Path, union: "Union", commit_set: Collection[str], settled: Mapping) -> dict:
    """`{path: blob sha}` of the union image for each union path in *commit_set*, not already settled, whose worktree
    check-in blob is not that image: a peer's hunks sit beside the run's own, and the commit carries HEAD plus
    only the run's change. A path whose worktree already equals its image is left to the worktree. Never raises."""
    if not union.paths:
        return {}
    try:
        from coordinator_core.git.commit import checkin_blob_sha
        from coordinator_core.git.git_dir import resolve_git_common_dir
        from coordinator_core.git.git_objects import write_object
        from coordinator_core.ops.dispatch_emit.kept_work import blob_sha

        common = resolve_git_common_dir(root)
        out: dict = {}
        for p, entry in union.paths.items():
            if p not in commit_set or p in settled or entry.image is None or not (root / p).is_file():
                continue
            sha = blob_sha(entry.image)
            if checkin_blob_sha(root, p) != sha:
                out[p] = write_object(common, b"blob", entry.image)
        return out
    except Exception as exc:  # noqa: BLE001 -- an unreadable image leaves the path to the worktree bytes
        import sys

        print(f"[land-run] advisory: refire own delta images not staged ({type(exc).__name__}: {exc})", file=sys.stderr)
        return {}


def _measured_rev_call(run_id: Optional[str]) -> str:
    """The invoke line that re-measures the run's landing set: `paths` is empty because the op unions
    in the run's own recorded writes."""
    return "coordinator-invoke dispatch.measured_rev '" + json.dumps({"run_id": run_id or "<run_id>", "paths": []}) + "'"


def _byte_cause(old: bytes, new: bytes) -> str:
    """Why two byte strings whose lines compare equal still differ; empty when they are identical."""
    if old == new:
        return ""
    if old.replace(b"\r\n", b"\n") == new.replace(b"\r\n", b"\n"):
        return "line endings differ (CRLF vs LF)"
    if old.rstrip(b"\r\n") == new.rstrip(b"\r\n"):
        return "the trailing newline differs"
    return "bytes differ within the lines"


def _mismatch_detail(
    root: Path, rel: str, blobs: Mapping, settled: Mapping, run_id: Optional[str] = None, omitted: bool = False,
) -> str:
    """One path's refusal line: full measured vs landing blob ids, the first differing line (or, when
    every line is equal, the byte cause or the omission), and the one remedy for the cause. *omitted*:
    the commit does not carry *rel* at all."""
    from coordinator_core.git import git_objects
    from coordinator_core.git.commit import checkin_blob_sha
    from coordinator_core.git.git_dir import resolve_git_common_dir

    measured, landing = blobs.get(rel), settled.get(rel)
    try:
        worktree = checkin_blob_sha(root, rel)
    except Exception:
        worktree = None
    landing = landing or worktree
    common = resolve_git_common_dir(root)

    def raw(blob: object) -> Optional[bytes]:
        obj = git_objects.read_object(common, blob) if isinstance(blob, str) else None
        return None if obj is None else obj[1]

    old_raw, new_raw = raw(measured), raw(landing)
    if new_raw is None and not settled.get(rel):
        try:
            from coordinator_core.ops.dispatch_emit import kept_work

            form = kept_work.checkin_form(root, rel, (root / rel).read_bytes())
            new_raw = None if form is None else form
        except OSError:
            pass
    first = ""
    if measured and measured == landing:
        first = "; the bytes are identical"
    elif old_raw is not None and new_raw is not None:
        old, new = old_raw.splitlines(), new_raw.splitlines()
        at = next((i for i, (a, b) in enumerate(zip(old, new)) if a != b), min(len(old), len(new)))
        if at >= len(old) and at >= len(new):
            cause = _byte_cause(old_raw, new_raw)
            first = f"; every line is equal ({cause})" if cause else "; the bytes are identical"
        else:
            def got(seq: list) -> str:
                return seq[at].decode("utf-8", "replace")[:80] if at < len(seq) else "<end of file>"

            first = f"; first difference at line {at + 1}: measured {got(old)!r}, landing {got(new)!r}"
    if omitted:
        first += "; the commit omits this path, which the measured record carries and HEAD does not hold"
    if measured and worktree == measured:
        remedy = "the worktree still holds the measured bytes, so hand-commit this path whole"
    else:
        remedy = f"re-run dispatch.measured_rev over the landing set with {_measured_rev_call(run_id)} and re-verify"
    return f"{rel}: measured {measured}, landing {landing}{first}; remedy: {remedy}"


def _live_peer_holders(
    root: Path, paths: Sequence[str], own_sid: Optional[str], run_id: object, script_path: object,
    plan_rel: Optional[str], run_base: Optional[str], minted_before: Optional[tuple], self_sessions: Collection,
) -> dict:
    """``{path: "live peer run <id>[, ...]" or "live peer session <sid>[, ...]"}`` for each of *paths* a
    live peer holds (``_peer_held``); empty when none. Run ids come from the one held-token pass."""
    held = _peer_held(
        root, paths, own_sid, run_id, script_path, plan_rel=plan_rel, run_base=run_base,
        minted_before=minted_before, self_sessions=self_sessions,
    )
    if not held:
        return {}
    try:
        from coordinator_core.ops import warp_run_deliverable

        scan = warp_run_deliverable._live_claim_scan(
            root, list(held), "", str(root), minted_before, run_id if isinstance(run_id, str) else None,
        ) or {}
    except Exception:  # noqa: BLE001 -- attribution is advisory; the hold itself is already known
        scan = {}
    out: dict = {}
    for path, sids in held.items():
        runs = sorted({rid for _at, rid, _sid in scan.get(path, ())})
        out[path] = (
            "live peer run " + ", ".join(runs) if runs else "live peer session " + ", ".join(sorted(sids))
        )
    return out


def _worktree_blob(root: Path, rel: str) -> Optional[str]:
    """The check-in blob id of the worktree file, None when unreadable."""
    from coordinator_core.git.commit import checkin_blob_sha

    try:
        return checkin_blob_sha(root, rel)
    except Exception:  # noqa: BLE001 -- unreadable bytes never satisfy the record
        return None


def _eof_only_delta(root: Path, rel: str, measured_blob: object, settled: Mapping) -> bool:
    """True when the landing bytes of *rel* differ from the measured blob only in trailing line
    endings at EOF: the same content, never a refusal. False on a missing object or any content change."""
    from coordinator_core.git import git_objects
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.ops.dispatch_emit import kept_work

    if not isinstance(measured_blob, str):
        return False
    try:
        measured = git_objects.read_object(resolve_git_common_dir(root), measured_blob)
        blob = settled.get(rel)
        if blob:
            obj = git_objects.read_object(resolve_git_common_dir(root), blob)
            landed = None if obj is None else obj[1]
        else:
            landed = kept_work.checkin_form(root, rel, (root / rel).read_bytes())
    except Exception:  # noqa: BLE001 -- unreadable bytes keep the refusal
        return False
    if measured is None or landed is None or measured[1] == landed:
        return False

    def body(data: bytes) -> bytes:
        return data.rstrip(b"\r\n")

    return body(measured[1]) == body(landed)


def _measured_mismatch(
    root: Path, record: dict, product: Sequence[str], deleted: Sequence[str], settled: dict, own=None,
    baseline: Optional[Mapping] = None, owned_now=None, no_change=None,
) -> list:
    """Paths where the product changes a commit would introduce (``product`` path -> blob, ``deleted``
    removals) differ from the record's ``blobs``/``removed``. A record path the commit omits counts
    unless HEAD already holds the recorded blob. A deletion the record does not remove counts only
    while HEAD still holds the path: absent from the record, HEAD and the landing is equal.
    Paths *own* (an ``OwnArtifacts``) covers never count.
    ``owned_now`` (paths -> the subset whose bytes are the run's own last write) drops a landing path
    the run's review/fix leg rewrote after the record; a foreign rewrite stays. ``no_change`` (paths ->
    the subset the run provably never changed, ``_run_made_no_change``) drops a landing path whose
    difference is a peer's alone."""
    from coordinator_core.git.commit import checkin_blob_sha

    blobs = record.get("blobs") if isinstance(record.get("blobs"), dict) else {}
    removed = set(_measured_strs(record, "removed"))
    landing, gone = set(product), set(deleted)
    head = _head_entries(root, [*blobs, *removed, *gone])
    measured_own = _measured_own_blobs(record, landing)
    differing = {
        p for p in landing
        if blobs.get(p) != (settled.get(p) or checkin_blob_sha(root, p))
        and not (p in measured_own and settled.get(p) == measured_own[p])
    }
    differing |= {p for p in gone if p not in removed and p in head}
    differing |= {
        p for p, blob in blobs.items()
        if p not in landing and p not in gone and (head.get(p) or (None, None))[1] != blob
        and _worktree_blob(root, p) != blob
    }
    differing |= {p for p in removed if p not in gone and p in head}
    # a catalog's landed blob is cut per entry from the current HEAD, so it differs from the record by design
    from coordinator_core.contract.landing_render import GENERATED

    differing = {p for p in differing if p in gone or p not in GENERATED}
    if own is not None:
        differing = {p for p in differing if not own.covers(p)}
    differing -= {p for p in differing & landing if _eof_only_delta(root, p, blobs.get(p), settled)}
    if owned_now is not None and differing & landing:
        differing -= set(owned_now(sorted(differing & landing)))
    if no_change is not None and differing & landing:
        differing -= set(no_change(sorted(differing & landing)))
    if baseline:
        differing = {
            p for p in differing
            if not (p in landing and _own_hunks_agree(root, p, blobs.get(p), baseline, settled))
        }
    return sorted(differing)


def _run_made_no_change(root: Path, run_id: Optional[str], baseline: Optional[Mapping], owned_now):
    """A ``paths -> never-changed subset`` callable: those baselined paths where no blob the run's
    record dir holds (kept chunks, post-checkpoint, measured-rev) carries an own hunk over the write
    baseline and ``owned_now`` finds no run write, so any difference from HEAD is a peer's. A missing or
    unreadable record, blob or baseline keeps the path out."""
    from coordinator_core.git import git_objects
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.ops.dispatch_emit import drift_attribution

    def never_changed(paths):
        if not baseline or not run_id or not safe_id(run_id):
            return []
        wanted = [p for p in paths if baseline.get(p)]
        if not wanted:
            return []
        try:
            common = resolve_git_common_dir(root)
            recorded = drift_attribution.run_recorded_blobs(record_dir(root, run_id), wanted)
            written = set(owned_now(wanted)) if owned_now is not None else set()
            out = []
            for p in wanted:
                if p in written:
                    continue
                objs = [git_objects.read_object(common, b) for b in recorded.get(p, [])]
                if not objs or any(o is None for o in objs):
                    continue
                hunks = [_own_hunks(root, p, baseline[p], o[1]) for o in objs]
                if all(h is not None and not h for h in hunks):
                    out.append(p)
            return out
        except Exception:
            return []

    return never_changed


def _own_bytes_now(root: Path, run_dir, session_id, run_id, inline_review, post_measure: bool = False) -> "collections.abc.Callable[[Sequence[str]], list]":
    """A ``paths -> run-owned subset`` callable: those paths whose bytes are the run session's or a
    review agent's last recorded write (``drift_attribution.classify``), not bounded by the run
    record's start. ``post_measure`` also credits the writes of the run's own dispatched agents and
    the blobs its record dir holds (a revise re-execution's chunk rewrite after the measured rev);
    a foreign rewrite changes the bytes and matches neither. Hash-only; the ledgers are read when called."""
    from coordinator_core.ops.dispatch_emit import drift_attribution

    def owned(paths: Sequence[str]) -> list:
        hashes = {p: [sha] for p, (sha, _at) in _review_write_events(root, session_id, run_id, inline_review).items()}
        extra: dict = {}
        if post_measure and run_dir is not None and safe_id(Path(run_dir).name):
            extra = {
                "agent_ids": drift_attribution.session_agent_ids(root, session_id, paths),
                "own_blobs": drift_attribution.run_recorded_blobs(record_dir(root, Path(run_dir).name), paths),
            }
        return drift_attribution.classify(
            root, run_dir if run_dir is not None else root, paths, [], session_id=session_id,
            own_hashes=hashes, run_started_at=0.0, **extra,
        )[drift_attribution.RUN_OWNED]

    return owned


def _reap_measured_export(root: Path, run_id: Optional[str]) -> None:
    if run_id and safe_id(run_id):
        import shutil

        target = root / "scratch" / "measured-rev" / run_id
        if not target.exists():
            return
        try:
            from coordinator_core.ops import kept_runs

            kept = kept_runs.open_pass(root, "land_run._reap_measured_export")
            held = kept.keep_all or kept.holds(target)
            kept.report()
        except Exception:  # noqa: BLE001 -- an unanswered keep list keeps
            return
        if not held:
            shutil.rmtree(target, ignore_errors=True)


#: Spawn sites allowed before the product landing checks `land_run.dispatch`: site name -> reason.
SCOPE_ENTRY_SPAWNS: dict[str, str] = {}

#: Modules the product landing's legs import lazily; `_warm_land_imports` loads them before the land clock starts.
_WARM_MODULES = (
    "coordinator_core.git.commit_trailers", "coordinator_core.git.git_state",
    "coordinator_core.ops.dispatch_emit.ask_contract", "coordinator_core.ops.dispatch_emit.commit_request",
    "coordinator_core.ops.dispatch_emit.landing_remedy", "coordinator_core.ops.dispatch_emit.shipped_claims",
    "coordinator_core.ops.dispatch_emit.halted_hold_release", "coordinator_core.git.commit",
    "coordinator_core.ops.dispatch_emit.halted_record_commit", "coordinator_core.ops.dispatch_emit.halted_run_route",
    "coordinator_core.ops.dispatch_emit.run_script", "coordinator_core.ops.dispatch_emit.run_token",
    "coordinator_core.ops.dispatch_emit.land_intent", "coordinator_core.ops.dispatch_emit.credit_gate",
    "coordinator_core.ops.dispatch_emit.requirements_ledger", "coordinator_core.ops.dispatch_emit.run_artifacts",
    "coordinator_core.ops.dispatch_emit.terminal_commit_ledger", "coordinator_core.ops.dispatch_emit.upstream_behind",
    "coordinator_core.ops.review_mint.wave_bookkeeping", "coordinator_core.ops.workflow_fire.finalizer",
)


def _warm_land_imports() -> None:
    """Import the modules the product landing's legs import lazily, once per process, before `land_deadline.scope`
    opens: a cold first landing otherwise spends its land budget on import work that no leg's own cost explains.
    A module that fails to import is skipped; its leg raises the real error when it reaches that import."""
    import importlib

    for name in _WARM_MODULES:
        try:
            importlib.import_module(name)
        except Exception:  # noqa: BLE001 -- the leg that needs the module reports its own failure
            continue


LANDING_MARKER_WINDOW = 65536


def _landing_marker_text(script: Path) -> Optional[str]:
    """The script's commit-request and ask-manifest marker lines, newline-joined, read from the first and last
    ``LANDING_MARKER_WINDOW`` bytes (the manifest marker sits in the head, the inline request in the tail); the
    whole file when it fits in one window. ``None`` when a larger script shows no marker in either window:
    the caller then reads it whole. OSError propagates."""
    from coordinator_core.ops.dispatch_emit.ask_contract import ASK_MANIFEST_MARKER
    prefixes = (MARKER_PREFIX.encode(), ASK_MANIFEST_MARKER.encode())
    with script.open("rb") as fh:
        head = fh.read(LANDING_MARKER_WINDOW + 1)
        if len(head) <= LANDING_MARKER_WINDOW:
            chunks, found_whole = [head], True
        else:
            head = head[: head.rfind(b"\n", 0, LANDING_MARKER_WINDOW) + 1]
            size = fh.seek(0, os.SEEK_END)
            tail_at = max(size - LANDING_MARKER_WINDOW, len(head))
            fh.seek(tail_at - 1 if tail_at > len(head) else tail_at)
            tail = fh.read()
            if tail_at > len(head):
                tail = tail[tail.find(b"\n") + 1 :]
            chunks, found_whole = [head, tail], False
    lines = [
        ln.decode("utf-8", "replace")
        for chunk in chunks
        for ln in chunk.splitlines()
        if ln.startswith(prefixes)
    ]
    if not lines and not found_whole:
        return None
    return "\n".join(lines)


def _land_inner(root: Path, repo_root: Path, params: dict, stranded: dict, token_state: dict) -> dict:
    land_deadline.mark("land_run.imports")
    from coordinator_core.git.commit_trailers import _UUID_RE
    from coordinator_core.git.git_state import head_branch
    from coordinator_core.ops.dispatch_emit.ask_contract import StageManifest, delivery_note_locate
    from coordinator_core.ops.dispatch_emit.commit_request import (
        MalformedCommitRequestError,
        parse_manifest_marker,
        parse_marker,
        plan_deliverable_id,
        plan_trailer_deliverable_ids,
        valid_deliverable_id,
    )
    from coordinator_core.ops.dispatch_emit.landing_remedy import (
        blob_drift_remedy,
        REVIEW_CARRIED_REASON,
        param_withholds,
        release_held_call,
        review_carried_withholds,
        review_left_out_withholds,
        review_only_anchor,
    )
    from coordinator_core.ops.dispatch_emit.shipped_claims import SELF_APPLIED_WITHHOLDS

    land_deadline.mark("land_run.reclose")
    task_output = params.get("task_output_path") if isinstance(params, dict) else None
    reclose = _reclose_params(root, params)
    if reclose is not None:
        return _reclose(root, reclose)
    land_deadline.mark("land_run.params")
    if isinstance(params, dict) and isinstance(params.get("task_output_path"), str):
        try:
            params = {
                **params_from_task_output(params["task_output_path"], root, params.get("run_id")),
                **{k: v for k, v in params.items() if k != "task_output_path"},
            }
        except ValueError as exc:
            from coordinator_core.ops.dispatch_emit import terminal_commit_params_channel

            recorded = terminal_commit_params_channel.recorded_land_params(root, params.get("run_id"))
            if recorded is None:
                note = "" if isinstance(params.get("run_id"), str) else (
                    "; pass run_id to recover from the run's recorded land params"
                )
                return _error(str(exc) + note)
            params = {**recorded, **{k: v for k, v in params.items() if k != "task_output_path"}}
    if isinstance(params, dict) and not params.get("script_path"):
        from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM
        from coordinator_core.ops.dispatch_emit.halted_record_commit import commit_halted_record
        from coordinator_core.ops.dispatch_emit.halted_run_route import land_only_commit_route

        land_deadline.mark("land_run.halted_route")
        payload = land_only_commit_route(root, params.get("run_id"))
        if payload is not None:
            land_deadline.mark("land_run.halted_commit")
            return commit_halted_record(root, root, {**params, HALTED_RECORD_PARAM: payload})
        halted = halted_refusal(root, params.get("run_id"), "run outcome")
        if halted is not None:
            return _error(halted, refused="halted-run")
    land_deadline.mark("land_run.validate")
    missing = _missing_run_outcome(params, task_output if isinstance(task_output, str) else None)
    if missing is not None:
        return missing
    refusal = validate_params(contract.OP_NAME, params, _PARAM_FIELDS)
    if refusal is not None:
        return _error(refusal["error"])

    script_path = params["script_path"]
    incomplete = set(params["incomplete_chunks"]) - set(params.get("landed_chunks") or [])
    from coordinator_core.ops.dispatch_emit.landing_integrity import with_leg_record

    _leg_run_id = params.get("run_id")
    params = dict(with_leg_record(
        root, params,
        _leg_run_id if isinstance(_leg_run_id, str) and _leg_run_id else PurePosixPath(script_path.replace("\\", "/")).stem,
    ))
    inline_review = params.get("inline_review")
    session_id = params.get("session_id")
    if not (isinstance(session_id, str) and _UUID_RE.fullmatch(session_id)):
        session_id = None

    if params.get("run_token") is not None:
        land_deadline.mark("land_run.token")
        answered = _redeem_or_answer(
            root, params.get("run_id"), params["run_token"], script_path, token_state, params
        )
        if answered is not None:
            if answered.get(ALREADY_LANDED_KEY):
                if not incomplete:
                    from coordinator_core.ops.dispatch_emit.run_close import settle_run_stage

                    settle_run_stage(root, params.get("run_id"))
                _requeue_close(root, params, criterion=_repeat_call_criterion(root, params))
            return answered
        token_state["claim"] = (root, params.get("run_id"), params["run_token"], script_path)
        from coordinator_core.ops.dispatch_emit import land_intent

        land_intent.record(root, params, script_path=script_path)

    land_deadline.mark("land_run.script_locate")
    from coordinator_core.ops.dispatch_emit.run_script import recorded_script_path

    _recorded_rel = recorded_script_path(root, params.get("run_id"), script_path)
    script = contained_path(root / _recorded_rel, [root])
    if script is None:
        return _error(f"params.script_path {script_path!r} does not resolve under the caller's own worktree")
    script_source = "script"
    try:
        script_text = _landing_marker_text(script)
        if script_text is None:
            script_text = script.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        from coordinator_core.ops.dispatch_emit.emission_receipt import receipt_landing_text

        script_text = receipt_landing_text(script)
        if not script_text:
            return _error(
                f"script-missing: {script_path!r} is gone and its receipt carries no landing markers "
                f"({exc}); run: python -m coordinator_core.ops.dispatch_emit.stranded_part_rebuild "
                f"--script {script_path} --task-output <task output path> --inventory <tranche record>",
                refused="script-missing",
            )
        script_source = "receipt"
    except OSError as exc:
        return _error(f"cannot read params.script_path {script_path!r}: {exc}")

    land_deadline.check("land_run.script_read")

    manifest = manifest_abs = ask_run_dir = request = None
    try:
        manifest_rel = parse_manifest_marker(script_text)
        if manifest_rel is not None:
            if any(ln.startswith(MARKER_PREFIX) for ln in script_text.splitlines()):
                return _error(
                    "script carries both an inline commit-request marker and an ask-run-manifest marker; "
                    "emit one",
                    refused="both-markers",
                )
            run_root = root / RUN_DIR_ROOT
            manifest_abs = contained_path(root / manifest_rel, [root / RECORD_DIR_ROOT, run_root])
            if manifest_abs is None:
                return _error(
                    f"ask-run-manifest path {manifest_rel!r} does not resolve under {RECORD_DIR_ROOT} "
                    f"or {RUN_DIR_ROOT}",
                    refused="manifest-escapes-run-root",
                )
            try:
                manifest = StageManifest.from_json(json.loads(manifest_abs.read_text(encoding="utf-8")))
            except (OSError, ValueError, KeyError, TypeError) as exc:
                return _error(f"cannot read ask-run manifest {manifest_rel!r}: {exc!r}")
            ask_run_dir = manifest_abs.parent
            request_abs = contained_path(root / manifest.marker_path, [run_root])
            if request_abs is None:
                return _error(
                    f"manifest marker_path {manifest.marker_path!r} does not resolve under {RUN_DIR_ROOT}",
                    refused="manifest-escapes-run-root",
                )
            try:
                request = parse_marker(request_abs.read_text(encoding="utf-8"))
            except OSError as exc:
                return _error(f"cannot read manifest marker_path {manifest.marker_path!r}: {exc}")
        else:
            request = parse_marker(script_text)
    except MalformedCommitRequestError as exc:
        return _error(f"malformed commit request: {exc}", refused="malformed-request")
    if request is None:
        request = _anchor_request(root, params, inline_review)
    if request is None:
        return {"committed": False, "nothing_to_commit": True}
    set_aside_refused = (
        restore_unlaunched_reports(root, PurePosixPath(manifest.run_dir).name, request, manifest.rows)
        if manifest is not None else {}
    )
    anchor_only = not request.chunks
    withheld_by_gate: dict = {}
    if manifest is not None:
        withheld_by_gate.update({g.id: g.reason for g in manifest.gated})
        withheld_by_gate.update({o.id: f"owed: {o.detail}" for o in manifest.owed})
    recovery_ids = list(dict.fromkeys(params.get(RECOVERY_WITHHELD_PARAM) or ()))
    recovery_chunks: dict = {}
    recovery_reasons: dict = {}
    mended: set = set()
    if recovery_ids:
        if ask_run_dir is not None:
            persist_engine_record(ask_run_dir, recovery_ids, params.get(RECOVERY_RECORD_PARAM))
        recovery_chunks = _recovery_chunks(root, ask_run_dir)
        mended = set(credit_gate.recovery_blocks_superseded(
            recovery_ids, recovery_chunks, {c.id: set(c.paths) for c in request.chunks},
            _remnant_record(root, ask_run_dir),
        ))
        mended -= requirements_ledger.mended_still_withholding(mended, params.get("ledger_verdict"))
        recovery_ids = [i for i in recovery_ids if i not in mended]
    if recovery_ids:
        recovery_reasons, unbacked = _recovery_backing(recovery_chunks, recovery_ids)
        if unbacked:
            return _error(terminal_commit_ledger.recovery_unbacked_error(unbacked), refused="recovery-withheld-unbacked", unbacked=unbacked)
        withheld_by_gate.update(recovery_reasons)
    recovery_dependents: dict = {}

    rid = params.get("run_id")
    sibling_run_id = (
        rid if isinstance(rid, str) and rid
        else ask_run_dir.name if ask_run_dir is not None
        else PurePosixPath(script_path.replace("\\", "/")).stem
    )
    # Ahead of the run-artifact hashing: a later stamp would read as blob drift.
    _stamp_committing_phase(root, sibling_run_id, ask_run_dir)
    _prep = inline_review.get("prep") if isinstance(inline_review, dict) else None
    _slice = _prep.get("slice_files") if isinstance(_prep, dict) else None
    if isinstance(_slice, list):
        request = _credit_absent_siblings(root, request, _slice)
    reviewed_bytes, reviewed_at, prep_from_disk = _reconcile_prep(root, _review_owner(session_id), sibling_run_id, request, inline_review)
    product_only = ask_run_dir is not None
    record_dir_rel: Optional[str] = None
    if ask_run_dir is not None:
        try:
            rel = ask_run_dir.relative_to(root.resolve()).as_posix()
        except ValueError:
            rel = None
        if rel is not None and (rel == RECORD_DIR_ROOT or rel.startswith(RECORD_DIR_ROOT + "/")):
            record_dir_rel = rel
    rows_untouched = anchor_only or request.review_only
    plan_text = _read_rel(root, request.plan_path)
    applies = bool(request.plan_path) and not rows_untouched
    kind, plan_governs = _close_kind(plan_text) if applies else ("plan-run", True)

    if inline_review is None:
        return _error(
            "params.inline_review is absent -- the run carries no review-stage output. Run the "
            "digest's commit line verbatim (or pass task_output_path = the Workflow run's output file, "
            "named in its completion notification); else re-emit "
            "with a review stage and re-fire" + route_suffix(root, params.get("run_id")),
            refused="unreviewed",
        )
    if not inline_review.get("integration_stem") or inline_review.get("slices") is None:
        return _error(
            "params.inline_review is missing integration_stem and/or slices -- no review-stage output "
            f"to land against (got: {inline_review!r}). Use the digest's commit line "
            "verbatim",
            refused="unreviewed",
        )
    if ask_run_dir is not None:
        belt = _end_belt(root, ask_run_dir.name, manifest, request)
        if belt is not None:
            token_state["research_belt"] = belt
            if belt["verdict"] != "ok":
                return _error(belt.get("message") or belt["verdict"], refused="research-belt")
    try:
        review_left_out = review_left_out_withholds(
            root, (sibling_run_id, ask_run_dir.name if ask_run_dir is not None else None), inline_review
        )
    except ValueError as exc:
        return _error(str(exc), refused="unreviewed")
    floor_code = review_floor.floor_code_paths(request, inline_review, prep_from_disk)
    floor_notes = []
    floor_reason = review_floor.floor_reason(floor_code, review_floor.verdict_count(inline_review, root))
    if floor_reason is not None:
        floor_notes.append(floor_reason)
    prep_rev = inline_review.get("prep")
    slice_files = prep_rev.get("slice_files") if isinstance(prep_rev, dict) else None
    if floor_code and isinstance(slice_files, list) and slice_files:
        declared_files = {p for c in request.chunks for p in c.paths}
        gap = review_floor.slice_gap_paths(
            [p for p in floor_code if p in declared_files and p not in review_left_out], slice_files
        )
        gap_reason = review_floor.slice_gap_reason(gap)
        if gap_reason is not None:
            floor_notes.append(gap_reason)

    ledger = None
    open_rows: list = []
    fence: dict = {}
    ledger_advisory: list = []
    owed_gate_proofs: list = []
    if ask_run_dir is not None:
        unmet, ledger, open_rows = _ledger_gate(
            root, ask_run_dir, params.get("ledger_verdict"), manifest_abs,
            [g.id for g in manifest.gated], requirements_ledger.owed_rows(manifest.owed),
            plan_text, inline_review, params.get(TERMINAL_RESUME_LEDGER_PARAM), request.plan_path, fence,
            recovery_reasons, code_paths=floor_code, advisories=ledger_advisory, owed_out=owed_gate_proofs,
        )
        if unmet is not None:
            if not (unmet.get(ALREADY_LANDED_KEY) and unmet.get("committed")):
                return unmet
            token_state["since_halt_close"] = unmet
    ledger_departures = terminal_commit_ledger._ledger_departures(open_rows)
    ledger_met = None
    if ledger is not None and not open_rows:
        met_ids = _ledger_met_ids(params.get("ledger_verdict"))
        ledger_met = ("ledger-met: " + ", ".join(met_ids))[:_UNDONE_CAP] if met_ids else None

    observed_branch = head_branch(root)
    if observed_branch == "HEAD":
        return _error(
            "HEAD is detached; check out a branch and re-fire, or commit by hand",
            refused="detached-head", observed_branch="HEAD",
        )
    if observed_branch is None:
        return _error("HEAD is unreadable; repair the worktree and re-fire, or commit by hand", refused="branch-unreadable")
    if request.expected_branch is not None and request.expected_branch != observed_branch:
        return _error(
            f"run expected branch {request.expected_branch!r} but HEAD is on {observed_branch!r}; check out "
            f"{request.expected_branch} and re-fire, or commit by hand",
            refused="branch-mismatch", expected_branch=request.expected_branch, observed_branch=observed_branch,
        )

    marker_id = request.deliverable_id
    plan_id = plan_deliverable_id(plan_text) if plan_text is not None else None
    if marker_id is not None:
        bad = None
        if valid_deliverable_id(marker_id) is None:
            bad = "is not a valid dlv- id"
        elif request.plan_path and plan_text is None:
            bad = f"cannot be verified: plan_path {request.plan_path!r} is unreadable"
        elif request.plan_path and marker_id != plan_id:
            bad = "differs from the plan's deliverable_id"
        if bad is not None:
            return _error(
                f"marker deliverable_id {marker_id!r} {bad}",
                deliverable_id_marker=marker_id, deliverable_id_plan=plan_id,
            )
    elif request.plan_path and plan_id is not None:
        return _error(
            "marker carries no deliverable_id but the plan's is set",
            deliverable_id_marker=None, deliverable_id_plan=plan_id,
        )

    behind = upstream_behind.check(root, sibling_run_id, self_merge=False, fetch=False)
    land_ref_flag: Optional[dict] = None
    if behind.state == upstream_behind.DIVERGED:
        land_ref_flag = {
            "state": behind.state, "ahead": behind.ahead, "behind": behind.behind,
            "upstream": behind.upstream, "verdict": behind.refusal, "remedy": behind.remedy,
        }
    elif behind.refusal is not None:
        return _error(
            behind.refusal, refused="land-ref-behind-upstream", ahead=behind.ahead, behind=behind.behind,
            upstream=behind.upstream, remedy=behind.remedy,
        )

    # ---- stamp ancestry: advisory only
    stamp_writes = {p for c in request.chunks for p in c.paths}
    if record_dir_rel is not None:
        stamp_writes.add(record_dir_rel)
    _stamp_ancestry_gate(root, observed_branch, token_state, stamp_writes)

    # ---- bookkeeping record and evidence rows, written before the commit so they ride it
    objective_gate: Optional[dict] = None
    if not anchor_only:
        _derive_judge_status(inline_review)
    # An anchor-only rerun can stamp the plan too, so it is not exempt.
    engine_run: Optional[dict] = None
    engine_run_id = ask_run_dir.name if ask_run_dir is not None else sibling_run_id
    if engine_run_id and isinstance(inline_review.get("criterion"), dict):
        from coordinator_core.ops.dispatch_emit.engine_falsifier import apply_engine_verdict

        engine_run = apply_engine_verdict(
            root, engine_run_id, request.plan_path, inline_review,
            _close_kind(plan_text) == ("xs-s-run", False),
        )
    if not anchor_only:
        objective_gate = _objective_gate(root, sibling_run_id, inline_review)
        if objective_gate is not None:
            _record_objective_outcome(root, sibling_run_id, inline_review, objective_gate)
    record: Optional[dict] = None
    record_abs: Optional[Path] = None
    bookkeeping_path: Optional[str] = None
    own_evidence_write: Optional[tuple] = None
    stage_returns = _stage_returns(inline_review, root)
    if (
        inline_review.get("plan_id") and isinstance(inline_review.get("wave_sidecar_paths"), list)
        and (inline_review.get("prep_sidecar") or stage_returns)
    ):
        bk_session = bookkeeping_session(params.get("session_id"), session_id)
        if not bk_session:
            return _error(
                "params.inline_review names a bookkeeping stem (wave_sidecar_paths/plan_id present) but "
                "params.session_id is missing or not canonical-UUID-shaped -- bookkeep_wave needs it to "
                "place the record"
            )
        # The record dir's own withholds only: the superseded predecessors' dirs are read once `artifacts` exists.
        try:
            bk_withheld = {
                **_withhold_reasons(root, None, record_dir_rel),
                **param_withholds(params), **review_carried_withholds(request), **review_left_out,
            }
        except ValueError:
            bk_withheld = dict(param_withholds(params))
        bk_withheld = {p: r for p, r in bk_withheld.items() if r not in SELF_APPLIED_WITHHOLDS}
        try:
            record = bookkeep_wave(
                [root / p for p in inline_review["wave_sidecar_paths"] if isinstance(p, str)],
                repo_root=root, session_id=bk_session, plan_id=inline_review["plan_id"],
                prep_sidecar=inline_review.get("prep_sidecar"),
                record_stem=inline_review["integration_stem"], stage_returns=stage_returns,
                run_diff=landing_run_diff(stage_returns, bk_withheld), withheld=bk_withheld,
            )
        except Exception as exc:  # noqa: BLE001 -- surfaced, never silently dropped
            return _error(f"review_mint.bookkeep_wave failed: {exc}")
        record_abs = Path(record["sidecar_path"])
        try:
            bookkeeping_path = record_abs.relative_to(root).as_posix()
        except ValueError:
            bookkeeping_path = None
        if request.plan_path and record.get("review_firings"):
            own_evidence_write = _append_evidence(root, request.plan_path, record["review_firings"])

    cited_sizing = None if anchor_only else _cited_sizing(root, request.plan_path)

    # ---- the landed marker: sibling_hold reads usage.json at HEAD
    art_run_id = ask_run_dir.name if ask_run_dir is not None else rid
    if ask_run_dir is not None and not anchor_only:
        # Trap: written before the refusal checks below; a refused landing leaves usage.json dirty.
        _stamp_usage(root, ask_run_dir.name)

    artifacts = None
    if not anchor_only and isinstance(art_run_id, str) and art_run_id:
        artifacts = _within_handoffs_home(root, run_artifacts.candidate_paths(
            root, art_run_id, sizing_rel=cited_sizing, plan_rel=request.plan_path,
            doc_paths=params.get(run_artifacts.DOC_PATHS_PARAM) or (),
        ))

    # ---- grading: which chunks are credited
    cache: dict = {}
    inband = row_returns.inband_reports(params)
    row_returns.seed_report_cache(root, request.chunks, inband, cache)
    held_now = _held_ids(params)
    known_ids = {c.id for c in request.chunks}
    sizing_for_credit = cited_sizing or (next(iter(artifacts.by_class.get("sizing", ())), None) if artifacts else None)
    artifact_refusals: dict = {}
    artifact_pending: dict = {}
    regraded = _grade(
        root, request, incomplete, inline_review, ledger, params.get("ledger_verdict"), held_now, artifacts,
        record_dir_rel, ask_run_dir, sizing_for_credit, cache, manifest, plan_text, artifact_refusals,
        artifact_pending,
    )
    token_state["artifact_pending"] = {c: v for c, v in artifact_pending.items() if c not in artifact_refusals}
    incomplete -= set(regraded)
    incomplete |= set(artifact_refusals) & known_ids
    held_ids = held_now
    incomplete |= held_ids & known_ids
    incomplete |= set(recovery_reasons)
    if recovery_reasons:
        recovery_dependents = _recovery_dependents(root, request, incomplete, recovery_reasons, recovery_chunks)
        incomplete |= set(recovery_dependents)
        withheld_by_gate.update(recovery_dependents)
    recovery_out = set(recovery_reasons) | set(recovery_dependents)
    recovery_paths = {
        _norm_rel(p): recovery_reasons[cid]
        for cid in recovery_reasons for p in (recovery_chunks.get(cid) or {}).get("paths") or () if isinstance(p, str)
    }
    recovery_reply: dict = {}
    if recovery_out:
        recovery_open = set(recovery_reasons.values())
        recovery_reply = {
            "recovery": {
                "withheld": {**recovery_reasons, **recovery_dependents},
                "open_rows": [str(r["id"]) for r in open_rows if r.get("reason") in recovery_open],
            },
            "withheld": {**recovery_reasons, **recovery_dependents, **recovery_paths},
        }
    stranded.update({c.id: list(c.paths) for c in request.chunks if c.id in incomplete})
    blockers: dict = {}
    partial = [c for c in _partial_chunks(root, request, incomplete, blockers, inline_review, cache) if c.id not in held_ids | recovery_out]
    done = [c for c in request.chunks if c.id not in incomplete]
    credited_absent = _credited_absent_chunks(
        plan_text, request,
        _read_credits(root, artifacts, record_dir_rel, ask_run_dir, sizing_for_credit), held_ids, incomplete,
    )
    credited_chunks = done + partial + credited_absent

    held_paths = _held_write_paths(root, request, held_ids) if held_ids else {}
    if held_paths:
        overlap: dict = {}
        for chunk in credited_chunks:
            for p in list(chunk.paths) + (_own_prefix_files(root, chunk, cache) or []):
                if p in held_paths:
                    entry = overlap.setdefault(p, {"held": held_paths[p], "landed": []})
                    if chunk.id not in entry["landed"]:
                        entry["landed"].append(chunk.id)
        if overlap:
            shown = "; ".join(
                f"{p} (held {', '.join(e['held'])}; landed {', '.join(e['landed'])})" for p, e in sorted(overlap.items())
            )
            return _error(
                f"path(s) declared by both a held chunk and a landed chunk cannot be committed consistently: "
                f"{shown}. Re-fire to land the landed chunks and release the held chunk(s): "
                f"{release_held_call(contract.OP_NAME, params.get('task_output_path'), {h for e in overlap.values() for h in e['held']})}"
                "; or list the landed chunk in params.held",
                refused="held-landed-overlap", overlap=overlap,
            )

    # ---- membership (i): credited rows' declared writes and their own-prefix files
    owner: dict = {}  # path -> credited chunk ids declaring it
    for chunk in credited_chunks:
        files = _own_prefix_files(root, chunk, cache)
        if chunk.prefixes and sibling_run_id and safe_id(sibling_run_id):
            from coordinator_core.ops.dispatch_emit import hand_edit_record

            unclaimed = [
                p for p in hand_edit_record.new_in_folders(root, sibling_run_id, chunk.prefixes) if p not in (files or ())
            ]
            if unclaimed:
                cache[chunk.report] = (cache.get(chunk.report) or "") + "".join(
                    f"\n{PREFIX_CLAIM_LABEL} {p}" for p in unclaimed
                ) + "\n"
                files = _own_prefix_files(root, chunk, cache)
        if files is None and chunk in done:
            return _error(
                f"chunk {chunk.id!r} declares prefixes {list(chunk.prefixes)} but its report {chunk.report!r} "
                "carries no `created-under-prefix:` list -- list it in params.incomplete_chunks to commit the rest"
            )
        for p in [*chunk.paths, *(files or [])]:
            owner.setdefault(p, [])
            if chunk.id not in owner[p]:
                owner[p].append(chunk.id)
    declared = list(owner)
    inherited: dict = {}
    if ask_run_dir is not None:
        inherited = {
            p: origin for p, origin in inherited_scope(root, params.get(TERMINAL_RESUME_LEDGER_PARAM), Path(ask_run_dir).name).items()
            if (root / p).is_file()
        }
        declared += [p for p in inherited if p not in owner]

    # ---- membership (ii) and (iii): artifacts and superseded predecessors
    recorded: list = []
    if ask_run_dir is not None and isinstance(params.get(TERMINAL_RESUME_LEDGER_PARAM), dict):
        recorded = [p for p in _resume_recorded_paths(root, ask_run_dir, inline_review) if p not in owner and p not in inherited]
    if ask_run_dir is not None:
        recorded += [
            p for p in fence.get("breach") or () if p not in owner and p not in inherited and p not in recorded
        ]
        fence = _widen_unguarded_breach(root, ask_run_dir, fence)
    recorded += [
        p for p in reviewed_bytes
        if isinstance(p, str) and p not in owner and p not in inherited and p not in recorded
    ]
    measured_run = ask_run_dir.name if ask_run_dir is not None else None
    measured = _measured_record(root, measured_run)
    measured_carries = {*_measured_strs(measured, "paths"), *_measured_strs(measured, "removed")}
    recorded += [
        p for p in _measured_strs(measured, "paths") if p not in owner and p not in inherited and p not in recorded
    ]
    recorded += [p for p in _run_record_paths(root, ask_run_dir, anchor_only) if p not in owner and p not in inherited and p not in recorded]
    refire_union = _refire_union(root, measured_run) if not anchor_only else _refire_union(root, None)
    union_refused = _union_refused_reasons(refire_union)
    recorded += [p for p in (*refire_union.paths, *refire_union.refused) if p not in owner and p not in inherited and p not in recorded]
    unmeasured: list = []
    recorded_pc = _recorded_post_checkpoint(
        root, [art_run_id, _resumed_review_source(root, inline_review, rid, session_id)[0]], ask_run_dir,
    )
    widened_writes = _revise_widened_writes(Path(ask_run_dir) if ask_run_dir is not None else None)
    literals = [*declared, *recorded, *(artifacts.paths() if artifacts is not None else ())]
    literals.extend(p for p in widened_writes if p not in literals)
    if bookkeeping_path:
        literals.append(bookkeeping_path)
    literals.extend(recorded_pc)
    land_deadline.mark("land_run.dirty_scan")
    changed, ignored, _head = _dirty_among(root, literals)
    land_deadline.mark("land_run.superseded_scan")
    superseded: tuple = ()
    if artifacts is not None and sizing_for_credit:
        with land_deadline.excepted():
            superseded, extra_changed = _superseded(
                root, art_run_id, sizing_for_credit, artifacts, run_token, land_deadline.SUPERSEDED_SCAN_SECS,
            )
        if superseded:
            artifacts = artifacts.with_superseded(superseded, RECORD_DIR_ROOT)
            changed |= extra_changed
    land_deadline.mark("land_run.landable")
    art_landable = None
    if artifacts is not None:
        landable = run_artifacts.landable(
            root, artifacts, changed, [p for p in ignored if p in set(artifacts.paths())], session_id=session_id,
        )
        classes = _PRODUCT_ARTIFACT_CLASSES | (_ASK_ARTIFACT_CLASSES if product_only else frozenset())
        art_landable = run_artifacts.Landable(
            present=tuple(p for p in landable.present if artifacts.class_of(p) in classes),
            deleted=tuple(p for p in landable.deleted if artifacts.class_of(p) in classes),
            withheld=landable.withheld, contest_unknown=landable.contest_unknown,
        )
        landable_artifacts = run_artifacts.RunArtifacts(
            run_id=artifacts.run_id,
            by_class={c: ps for c, ps in artifacts.by_class.items() if c in classes},
            record_dirs=artifacts.record_dirs, root=artifacts.root,
        )
    else:
        landable_artifacts = None

    # ---- the landing set, with every named withhold
    paths: list = []
    deleted: list = []
    reverted = _reverted_paths(params, inline_review)
    withhold_reason: dict = {}  # declared path -> reason it stays out
    em_withheld = _withhold_reasons(root, artifacts, record_dir_rel)
    # trap: an unfinished chunk's files own no credited row, so the run's own write record would add them back to the commit.
    for chunk in request.chunks:
        if chunk.id in incomplete:
            for p in [*chunk.paths, *(_own_prefix_files(root, chunk, cache) or [])]:
                if p not in owner:
                    em_withheld.setdefault(p, withheld_by_gate.get(chunk.id) or f"row {chunk.id} did not finish")
    for p, ids in held_paths.items():
        if p not in owner:
            em_withheld.setdefault(p, withheld_by_gate.get(ids[0]) or f"row {ids[0]} did not finish")
    for p, why in recovery_paths.items():
        if p not in owner:
            em_withheld.setdefault(p, why)
    try:
        em_withheld.update(param_withholds(params))
        em_withheld.update(unexecuted_withholds(
            root, request, manifest.rows if manifest is not None else (), inband, set_aside_refused
        ))
        upstream_held = upstream_withholds(root, request)
        em_withheld.update(upstream_held)
        carried_paths = review_carried_withholds(request)
        em_withheld.update(carried_paths)
        em_withheld.update(review_left_out)
    except ValueError as exc:
        return _error(f"withhold_paths refused: {exc}")
    from coordinator_core.ops.ceremony.commit_gates import is_never_commit
    from coordinator_core.ops.dispatch_emit.cross_repo_write_refusal import sibling_write

    footprint_breach = set(fence.get("breach") or ())
    declared_changed = [p for p in declared if p in changed and p not in ignored]
    land_deadline.mark("land_run.foreign_withheld_scan")
    foreign_holders: dict = {}
    foreign_held = foreign_halted_withheld(root, art_run_id, request.plan_path, declared_changed, foreign_holders)
    land_deadline.mark("land_run.halted_release_scan")
    own_seniority = _own_run_seniority(root, rid, script_path)
    auto_landed_holders = _halted_only_release(
        root, art_run_id or sibling_run_id, request.plan_path, foreign_held, declared, own_seniority,
    )
    if auto_landed_holders:
        foreign_held = {}
    measured_released = _measured_released_holds(root, measured, foreign_held, foreign_holders)
    for p in measured_released:
        foreign_held.pop(p)
    # A halted holder keeps only its own hunks: the landing's hunks that overlap none of them land.
    halted_clear: dict = {}  # path -> (clear hunks, holder id, some hunk stays withheld)
    if foreign_held and not _merge_in_progress(root):
        from coordinator_core.ops.dispatch_emit import halted_hold_release

        for p, (hunks, partial) in halted_hold_release.hunks_clear_of_holders(
            root, {p: foreign_holders[p] for p in foreign_held if p in foreign_holders},
        ).items():
            if _holder_hunk_uncarried(root, p, foreign_holders.get(p) or ()):
                continue  # a kept hunk neither at HEAD nor in the tree: the holder's hold stands whole
            halted_clear[p] = (hunks, foreign_held.pop(p), partial)
    released_clear: dict = {}
    landing_as = art_run_id or sibling_run_id
    if landing_as and measured is None and not auto_landed_holders and not _merge_in_progress(root):
        released_clear = _released_holder_clear(
            root, str(landing_as), [p for p in declared_changed if p not in foreign_held and p not in halted_clear],
        )
        halted_clear.update(released_clear)
    own_halt_reason = _withheld_of(root, params.get(TERMINAL_RESUME_LEDGER_PARAM) or {}) if inherited else {}

    def _own_inherited(p: str) -> bool:
        return p in inherited and p not in foreign_held

    def _em_held(p: str) -> bool:
        return p in em_withheld and em_withheld[p] not in SELF_APPLIED_WITHHOLDS and not (
            _own_inherited(p) and inherited[p] == ORIGIN_PREDECESSOR_WITHHELD
            and em_withheld[p] == own_halt_reason.get(p)
        )

    engine_written = {
        *_run_record_paths(root, ask_run_dir, anchor_only),
        *(p for p in (artifacts.paths() if artifacts is not None else ()) if artifacts.class_of(p) != "docs-stage"),
    }
    created_in_folder: list = []
    by_claim: set = set()
    from coordinator_core.ops.dispatch_emit import write_proof

    # invariant: the run the proof reads is the run every acceptance call names; params.run_id may be another one.
    proof_run = measured_run if manifest is not None else sibling_run_id
    proof_union = refire_union if manifest is not None else None

    def _unproven_of(targets: Sequence[str], created: Optional[list] = None) -> set:
        # trap: with no manifest no union image is staged, so the file would land whole. A generated catalog is
        # still cut to the run's own entries, and `_final_unproven` judges the bytes the cut leaves.
        from coordinator_core.contract.landing_render import GENERATED

        if anchor_only:
            return set()
        own_bytes = _own_bytes_now(root, ask_run_dir, session_id, sibling_run_id, inline_review)
        found: set = set()
        for cut in (False, True):
            part = [p for p in targets if (p in GENERATED) is cut]
            if part:
                found |= write_proof.unproven(
                    root, proof_run, part, proof_union, whole=manifest is None and not cut,
                    own_bytes=own_bytes, session_id=session_id, created_in_folder=created,
                )
        return found

    unproven = _unproven_of([p for p in declared_changed if p not in engine_written], created_in_folder)
    for p in declared_changed:
        if is_never_commit(p):
            withhold_reason[p] = "never-commit"
        elif p in unproven and p not in foreign_held and p not in carried_paths and not _em_held(p):
            withhold_reason[p] = NO_RECORD_OF_A_WRITE
        elif sibling_write(p, root) is not None:
            withhold_reason[p] = "sibling-repo"
        elif _em_held(p):
            withhold_reason[p] = (
                review_left_out[p] if p in review_left_out
                else REVIEW_CARRIED_REASON if p in carried_paths
                else f"{UPSTREAM_WITHHOLD_REASON}: {em_withheld[p]}" if p in upstream_held
                else "withheld"
            )
        elif p in foreign_held:
            withhold_reason[p] = f"withheld by {foreign_holders.get(HOLD_REASON) or foreign_held[p]}"
        elif p in footprint_breach and not _own_inherited(p) and p not in measured_carries:
            withhold_reason[p] = OUTSIDE_ROW_FOOTPRINT
            if measured is not None:
                unmeasured.append(p)
        elif p in unproven:
            withhold_reason[p] = NO_RECORD_OF_A_WRITE
    recorded_reason: dict = {}  # recorded (chunk-less) path -> reason it stays out
    recorded_changed = [
        p for p in recorded if p in changed and p not in ignored and (root / p).exists()
    ]
    for p in recorded_changed:
        if is_never_commit(p):
            recorded_reason[p] = "never-commit"
        elif sibling_write(p, root) is not None:
            recorded_reason[p] = "sibling-repo"
        elif p in union_refused:
            recorded_reason[p] = union_refused[p]
        elif p in em_withheld and em_withheld[p] not in SELF_APPLIED_WITHHOLDS:
            recorded_reason[p] = (
                review_left_out[p] if p in review_left_out else REVIEW_CARRIED_REASON if p in carried_paths else "withheld"
            )
        elif p in footprint_breach and p not in measured_carries:
            recorded_reason[p] = OUTSIDE_ROW_FOOTPRINT
            if measured is not None:
                unmeasured.append(p)
        elif p in reverted:
            recorded_reason[p] = "reverted"
        elif p in reviewed_bytes and _changed_after_review(
            root, p, reviewed_bytes[p],
            (measured.get("blobs") or {}).get(p)
            if isinstance(measured, dict) and not measured.get("unreadable") and isinstance(measured.get("blobs"), dict)
            else None,
        ):
            recorded_reason[p] = CHANGED_AFTER_REVIEW
    def _undeclared_unproven(targets: Sequence[str]) -> set:
        """The undeclared, not engine-written ``targets`` that no record shows this run wrote."""
        from coordinator_core.ops.dispatch_emit.record_paths import is_record_path

        return _unproven_of([
            p for p in targets if p not in declared and p not in engine_written and not is_record_path(p)
        ])

    for p in _undeclared_unproven([p for p in recorded_changed if p not in recorded_reason or p in union_refused]):
        recorded_reason[p] = withhold_reason[p] = NO_RECORD_OF_A_WRITE
        unproven.add(p)
    candidates = [p for p in declared_changed if p not in withhold_reason]
    candidates += [p for p in recorded_changed if p not in recorded_reason and p not in candidates]
    widened_dirty = [
        p for p in widened_writes
        if p in changed and p not in ignored and p not in declared and p not in recorded_changed
        and p not in em_withheld and not is_never_commit(p) and sibling_write(p, root) is None and (root / p).is_file()
    ]
    widened_unattributed = [
        p for p in widened_dirty
        if not _widened_bytes_attributed(root, art_run_id, p)
        and p not in _own_bytes_now(root, ask_run_dir, session_id, sibling_run_id, inline_review)([p])
    ]
    declared_write_advisory: dict = {}
    if widened_unattributed:
        declared_write_advisory = {
            "reason": DECLARED_WRITE_UNATTRIBUTED,
            "paths": list(widened_unattributed),
            "detail": (
                f"{', '.join(widened_unattributed)} declared by workflow.revise and dirty, with no attributed "
                "bytes: neither the run's write prints nor its own-edit records carry them, so the commit "
                "leaves them in the tree"
            ),
        }
    candidates += [p for p in widened_dirty if p not in candidates and p not in widened_unattributed]
    art_present = [
        p for p in (art_landable.present if art_landable else ()) if p not in candidates and p not in unproven
    ]
    for p in _undeclared_unproven([p for p in art_present if p not in engine_written and not _em_held(p)]):
        withhold_reason[p] = NO_RECORD_OF_A_WRITE
        unproven.add(p)
        art_present.remove(p)
    art_deleted = list(art_landable.deleted) if art_landable else []
    art_dropped: dict = {}
    for p in [*art_present, *art_deleted]:
        if is_never_commit(p):
            art_dropped[p] = "never-commit"
        elif p in em_withheld and em_withheld[p] not in SELF_APPLIED_WITHHOLDS:
            art_dropped[p] = f"withhold_paths: {em_withheld[p]}"
    process_withheld: dict = {}
    if artifacts is not None:
        from coordinator_core.ops.dispatch_emit import process_artifact_policy

        _kept, process_withheld = process_artifact_policy.withhold_process_artifacts(root, artifacts)
        if process_withheld and bookkeeping_path:
            process_withheld[bookkeeping_path] = process_artifact_policy.WITHHELD_REASON
        art_dropped.update(process_withheld)
    art_present = [p for p in art_present if p not in art_dropped]
    art_deleted = [p for p in art_deleted if p not in art_dropped]

    def _exclude_withheld() -> None:
        if process_withheld:
            process_artifact_policy.exclude_locally(root, sorted(process_withheld), artifacts.record_dirs)

    carried_probe = [*candidates, *art_present, *art_deleted]
    prep = inline_review.get("prep")
    run_base = prep.get("run_base_sha") if isinstance(prep, dict) else None
    decl_only: set = set()
    peer_held = _peer_held(
        root, carried_probe, session_id, rid, script_path,
        plan_rel=request.plan_path, run_base=run_base if isinstance(run_base, str) else None,
        minted_before=own_seniority, self_sessions=_firing_sessions(root, rid, session_id),
        declaration_only=decl_only,
    )
    from coordinator_core.ops.dispatch_emit import co_declared_settle as _cds

    # Hold scan repeats inside settle(); eligibility here is advisory, the post-_integrity loop re-withholds.
    deferred = _cds.settle_eligible(
        root, sibling_run_id, [p for p in candidates if p in decl_only and (root / p).is_file()],
        own_declared=declared, own_plan=request.plan_path, minted_before=own_seniority,
    )
    for p in candidates:
        if p in peer_held and p not in deferred:
            withhold_reason[p] = "peer-held"
            if p in recorded_changed:
                recorded_reason[p] = "peer-held"
    candidates = [p for p in candidates if p not in withhold_reason]
    art_withheld = {p: "peer-held" for p in [*art_present, *art_deleted] if p in peer_held}
    art_present = [p for p in art_present if p not in art_withheld]
    art_deleted = [p for p in art_deleted if p not in art_withheld]

    declared_writes = {p for c in credited_chunks for p in c.paths}
    absent = [p for p in candidates if not (root / p).exists()]
    dropped_absent: list = []
    reverted_absent: list = []
    if absent:
        from coordinator_core.git.commit import partition_declared_deletions

        split = partition_declared_deletions(root, absent)
        if split is None:
            return _error(f"cannot resolve HEAD tree spine to classify absent path(s) {absent}")
        tracked_at_head, absent_from_head = split
        undeclared = [p for p in tracked_at_head if p not in declared_writes]
        if undeclared:
            return _error(
                "path(s) gone from the worktree but still tracked at HEAD are not in any DONE chunk's "
                f"declared writes, an undeclared deletion: {undeclared}"
            )
        reverted_absent = [p for p in tracked_at_head if p in reverted]
        deleted = sorted(p for p in tracked_at_head if p not in reverted)
        dropped_absent = list(absent_from_head)
        gone = set(deleted) | set(reverted_absent) | set(dropped_absent)
        candidates = [p for p in candidates if p not in gone]
    paths = list(dict.fromkeys([*candidates, *art_present]))
    deleted = sorted(set(deleted) | set(art_deleted))
    paths = [p for p in paths if p not in deleted]
    returns_rel = row_returns.persist_inband(root, record_dir_rel, params, request.chunks)
    if returns_rel is not None and returns_rel not in paths:
        paths.append(returns_rel)
    run_baseline = manifest.write_baseline if manifest is not None else {}
    if unmeasured:
        own_covers = _run_owned(root, art_run_id, sibling_run_id).covers
        unmeasured = [p for p in unmeasured if not own_covers(p)]
        if unmeasured:
            own_now = set(_own_bytes_now(root, ask_run_dir, session_id, sibling_run_id, inline_review)(unmeasured))
            unmeasured = [p for p in unmeasured if p not in own_now]
        unmeasured = [p for p in unmeasured if not _peer_dirt_only(root, p, run_baseline)]
    if unmeasured:
        unchanged = set(_run_made_no_change(
            root, measured_run, run_baseline, _own_bytes_now(root, ask_run_dir, session_id, sibling_run_id, inline_review),
        )(unmeasured))
        unmeasured = [p for p in unmeasured if p not in unchanged]
    if unmeasured:
        held_now = _peer_held(
            root, unmeasured, session_id, rid, script_path,
            plan_rel=request.plan_path, run_base=run_base if isinstance(run_base, str) else None,
            minted_before=own_seniority, self_sessions=_firing_sessions(root, rid, session_id),
        )
        unmeasured = [p for p in dict.fromkeys(unmeasured) if p not in held_now]
    if unmeasured:
        _reap_measured_export(root, measured_run)
        return _error(
            f"landing refused: {', '.join(unmeasured)} changed outside the declared writes and the run's "
            "measured-rev record does not carry it, so the commit would differ from the tree that was tested. "
            f"Re-measure with {_measured_rev_call(measured_run)} and re-verify, or revert the path",
            refused=LANDING_TREE_DIFFERS, paths=unmeasured,
        )
    if (
        bookkeeping_path and not product_only and bookkeeping_path not in paths
        and bookkeeping_path not in process_withheld
        and not machine_local_paths([bookkeeping_path]) and (root / bookkeeping_path).is_file()
    ):
        paths.append(bookkeeping_path)
    named_out = {
        *withhold_reason, *recorded_reason, *art_withheld, *art_dropped,
        *(p for p, why in em_withheld.items() if why not in SELF_APPLIED_WITHHOLDS),
    }
    unclaimed = sorted(
        p for p in recorded_pc
        if p in changed and p not in ignored and p not in paths and p not in deleted and p not in named_out
    )
    if unclaimed:
        shown = "; ".join(f"{p} (kept.json of {recorded_pc[p]})" for p in unclaimed)
        return _error(
            f"the run's own post-checkpoint hunks are dirty and not in this landing: {shown}. "
            "Re-stage so the kept-review chunk carries them, or withhold them with a reason: "
            "workflow.revise withhold_paths",
            refused="own-post-checkpoint-hunks-unclaimed", paths=unclaimed,
        )
    subject_now = set(paths) | set(deleted)
    subject_left = _subject_dirty_left(
        root,
        [c for c in credited_chunks if any(p in subject_now for p in [*c.paths, *(_own_prefix_files(root, c, cache) or [])])],
        manifest, subject_now, {*named_out, *foreign_held, *halted_clear, *peer_held},
    )
    if subject_left:
        run_covers = _run_owned(root, art_run_id, sibling_run_id).covers
        subject_own = {p for p in subject_left if run_covers(p)}
        subject_own |= set(_own_bytes_now(root, ask_run_dir, session_id, sibling_run_id, inline_review)(
            [p for p in subject_left if p not in subject_own]
        ))
        subject_foreign = [p for p in subject_left if p not in subject_own and not _peer_dirt_only(root, p, run_baseline)]
        if subject_foreign:
            _reap_measured_export(root, measured_run)
            return _error(
                f"landing refused: {', '.join(subject_foreign)} declared by a subject-named row and dirty, "
                "with bytes the run did not write. Revert them or withhold them: workflow.revise withhold_paths",
                refused=SUBJECT_DECLARED_UNATTRIBUTED, paths=subject_foreign,
            )
        paths.extend(p for p in subject_left if p in subject_own)
    if token_state.get("since_halt_close") is not None and not candidates and not (set(deleted) - set(art_deleted)):
        _exclude_withheld()
        return {
            "committed": False, "nothing_to_commit": True, "holds": None,
            "run_artifacts": {"landed": [], "withheld": {**art_withheld, **art_dropped}},
            "stranded": {c: sorted(ps) for c, ps in stranded.items()},
            **_peer_held_left(peer_held),
            **recovery_reply,
            **_unproven_keys(root, proof_run, unproven, withhold_reason, refuse=True, union=refire_union),
        }

    # ---- credit gate and Row-Unlanded
    unlanded: list = _unlanded_pairs(root, credited_chunks, withhold_reason, cache)  # (row id, path, reason)
    landing_now = set(paths) | set(deleted)
    contributing = [
        c for c in credited_chunks
        if any(p in landing_now for p in [*c.paths, *(_own_prefix_files(root, c, cache) or [])])
    ]
    unlanded_rows = {row for row, _p, _r in unlanded}
    absent_dropped = set(dropped_absent)
    landed_ids = set(params.get("landed_chunks") or []) | {
        c.id for c in done
        if c not in contributing and c.id not in unlanded_rows and not (c.paths and set(c.paths) <= absent_dropped)
    }

    if own_evidence_write:
        evidence_rows = _own_evidence_rows(done, own_evidence_write[0])
        landed_ids |= evidence_rows
        for cid in evidence_rows:
            stranded.pop(cid, None)

    if stranded:
        from coordinator_core.ops.dispatch_emit.terminal_commit_ledger import _configured_root_evidence_chunks

        scratch_rows = _configured_root_evidence_chunks(
            root, request, set(stranded), landing_now & {p for ps in stranded.values() for p in ps}, landing_now,
        )
        landed_ids |= scratch_rows
        for cid in scratch_rows:
            stranded.pop(cid, None)

    gate_stranded = {c: list(ps) for c, ps in stranded.items()}
    from coordinator_core.ops.dispatch_emit import shared_path_landing as _spl

    if not set(paths) - set(art_present):  # a commit of only the run record, its product held by another live session
        for row, p, _holders in _spl.sibling_held_product(
            unlanded, peer_held, root=root, own_session=session_id,
            own_run_id=str(sibling_run_id or rid), own_plan=request.plan_path,
            own_sessions=_firing_sessions(root, rid, session_id),
        ):
            if row not in landed_ids:
                gate_stranded.setdefault(row, []).append(p)
    if credit_gate.no_credited_landing(set(gate_stranded), {c.id for c in contributing}, landed_ids):
        shown = "; ".join(f"{cid}: {', '.join(ps)}" for cid, ps in sorted(gate_stranded.items()))
        why = "".join(f" {cid} blocker: {text}." for cid, text in sorted(blockers.items()) if cid in stranded)
        held_now = _live_peer_holders(
            root, sorted({p for ps in gate_stranded.values() for p in ps if p in peer_held}), session_id, rid,
            script_path, request.plan_path, run_base if isinstance(run_base, str) else None, own_seniority,
            _firing_sessions(root, rid, session_id),
        )
        if held_now:
            why += " Held: " + "; ".join(f"{p} by {who}" for p, who in sorted(held_now.items())) + "."
        why += "".join(
            f" {p} is {withhold_reason[p]}{call}."
            for p in sorted({p for ps in gate_stranded.values() for p in ps})
            if (call := _release_suffix(root, _withholder(withhold_reason.get(p)), p))
        )
        return _error(
            f"no product chunk lands in this commit; stranded work stays uncommitted: {shown}.{why} "
            f"Credit one: workflow.revise run_id={sibling_run_id} credit_chunks=[{{chunk, evidence}}], "
            "then re-fire; or finish or land the stranded chunks, then re-fire",
            refused="no-credited-chunk-landed", **recovery_reply,
            **_unproven_keys(root, proof_run, unproven, withhold_reason, union=refire_union),
        )
    for row, p, _reason in unlanded:
        stranded.setdefault(row, [])
        if p not in stranded[row]:
            stranded[row].append(p)

    from coordinator_core.ops.dispatch_emit import shared_path_landing

    withheld_product: list = []
    if ledger is not None:
        held_product = shared_path_landing.sibling_held_product(
            unlanded, peer_held, root=root, own_session=session_id,
            own_run_id=str(sibling_run_id or rid), own_plan=request.plan_path,
            own_sessions=_firing_sessions(root, rid, session_id),
        )
        if held_product:
            return _error(
                shared_path_landing.refusal_message(held_product, str(sibling_run_id or rid), root),
                refused=shared_path_landing.SHARED_PATH_SIBLING_HELD,
                stranded={c: sorted(ps) for c, ps in stranded.items()},
                **_peer_held_left(peer_held),
            )
        withheld_product = shared_path_landing.withheld_product_paths(unlanded)
        if withheld_product:
            ledger_met = None
    ledger_partial: dict = {}

    def _downgrade_ledger(rewrite_note: bool = True) -> None:
        nonlocal ledger_met, ledger_partial
        if not (unlanded and isinstance(params.get("ledger_verdict"), dict)):
            return
        from coordinator_core.ops.dispatch_emit import terminal_commit_ledger as _tcl

        served = {r.id: tuple(r.register_rows) for r in manifest.rows} if manifest is not None else {}
        downgraded = _tcl.downgrade_unlanded_items(params["ledger_verdict"], unlanded, served)
        if downgraded is not params["ledger_verdict"]:
            ledger_partial = {
                str(new["id"]): list(new.get("remaining") or [])
                for old, new in zip(params["ledger_verdict"]["items"], downgraded["items"]) if old is not new
            }
            if ledger_met:
                met_ids = _ledger_met_ids(downgraded)
                ledger_met = ("ledger-met: " + ", ".join(met_ids))[:_UNDONE_CAP] if met_ids else None
            if rewrite_note and ask_run_dir is not None:
                _tcl.rewrite_note_verdicts(
                    root / delivery_note_locate(root, ask_run_dir.name), downgraded, inline_review, root,
                )

    _downgrade_ledger()

    live_path_held: dict = {}
    if ask_run_dir is not None and isinstance(params.get("ledger_verdict"), dict):
        from coordinator_core.ops.dispatch_emit import terminal_commit_ledger as _tcl

        note_abs = root / delivery_note_locate(root, ask_run_dir.name)
        try:
            live_note_text: Optional[str] = note_abs.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            live_note_text = None
        live_verdict, live_path_held = _tcl.live_path_not_performed_unmet(params["ledger_verdict"], live_note_text)
        if live_path_held:
            params["ledger_verdict"] = live_verdict
            if ledger_met:
                met_ids = _ledger_met_ids(live_verdict)
                ledger_met = ("ledger-met: " + ", ".join(met_ids))[:_UNDONE_CAP] if met_ids else None
            _tcl.rewrite_note_verdicts(note_abs, live_verdict, inline_review, root)

    # A review that applied fixes anchors its trailer on the plan path even when the product matches HEAD.
    fixes_anchor = bool(inline_review.get("fixes")) and bool(request.plan_path) and bool(_review_trailer(record_abs))
    if not paths and not deleted:
        if params.get("allow_empty") is True or ((anchor_only or request.review_only or fixes_anchor) and _review_trailer(record_abs)):
            paths = [p for p in declared if p not in absent_dropped and (root / p).is_file()]
            if not paths and request.plan_path and request.plan_path not in process_withheld and (root / request.plan_path).is_file():
                paths = [request.plan_path]
        if not paths and not deleted:
            _exclude_withheld()
            return {
                "committed": False, "nothing_to_commit": True, "holds": None,
                **({ALREADY_LANDED_KEY: True} if declared and not unproven and not foreign_held else {}),
                **_nothing_landed_keys(
                    _halted_held_not_landed(foreign_held, root) if foreign_held else {},
                    _unproven_keys(root, proof_run, unproven, withhold_reason, refuse=True, union=refire_union),
                ),
                "run_artifacts": {"landed": [], "withheld": {**art_withheld, **art_dropped}},
                "stranded": {c: sorted(ps) for c, ps in stranded.items()},
                **_peer_held_left(peer_held),
                **recovery_reply,
                **({"resume_recorded": {"landed": [], "withheld": dict(sorted(recorded_reason.items()))}}
                   if recorded_reason else {}),
            }

    zero_path = _zero_path_prefix_dirty(
        root, [c for c in credited_chunks if c.id not in unlanded_rows], landing_now | set(paths) | set(deleted), cache,
    )
    if zero_path:
        shown = "; ".join(f"{cid}: {', '.join(ps)}" for cid, ps in sorted(zero_path.items()))
        return _error(
            f"credited chunk(s) landed no path while files sit under their prefix: {shown}. "
            "List them under `created-under-prefix:` in the report, or list the chunk in "
            "params.incomplete_chunks, then re-fire",
            refused=credit_gate.REFUSED_CREDITED_PREFIX_ZERO_PATHS,
            unlanded=zero_path,
        )

    # ---- receipts, integrity, drift expectations
    land_deadline.mark("land_run.receipts")
    from datetime import datetime, timezone

    from coordinator_core.git.git_state import head_sha
    from coordinator_core.ops.dispatch_emit.completion_receipt import _remove, build_run_receipts, write_run_receipts

    receipt_paths: list = []
    receipts_built: list = []
    credited_ids = [c.id for c in credited_chunks if c.id not in unlanded_rows]
    try:
        receipts_built = [] if anchor_only else build_run_receipts(
            root, request, done_ids=[c.id for c in done], incomplete_ids=sorted(incomplete),
            record=record, script_path=script_path, session_id=session_id, base_sha=head_sha(root),
            branch=observed_branch, now=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            local=product_only,
        )
        receipt_paths = write_run_receipts(root, receipts_built) if receipts_built else []
    except Exception as exc:  # noqa: BLE001 -- write_run_receipts already removed its partial writes
        return _error(f"completion receipt write failed: {exc}", refused="receipt-write-failed")
    if not product_only:
        paths.extend(p for p in receipt_paths if p not in paths)

    # `changed` covers only dirty declared paths, narrower than terminal_commit's worktree-wide snapshot.
    landing_carried = set(paths) | set(deleted)
    residue_py = sorted(
        p for p in changed if p.endswith(".py") and p not in landing_carried and (root / p).is_file()
    )
    deleted_notes: list = []
    base_red_evidence: dict = {}
    leak_advisory: list = []
    settled_stage: dict = {}
    try:
        land_deadline.check("land_run.integrity")
        findings = _integrity(
            root, params, paths, deleted, record_abs, sibling_run_id, request.plan_path, residue_py=residue_py,
            own_declared=declared, session_id=session_id, minted_before=own_seniority,
            deleted_notes=deleted_notes, foreign_evidence=base_red_evidence, leak_advisory=leak_advisory,
            released_holders=(
                frozenset(auto_landed_holders or ()) | {h for _hunks, h, _p in halted_clear.values()}
                | {h for hs in measured_released.values() for h in hs}
            ),
            settled=settled_stage,
            landing_blobs={
                **_union_split_blobs(root, refire_union, [p for p in paths if p in refire_union.paths], {}),
                **(_measured_own_blobs(measured, set(paths)) if measured is not None else {}),
            },
        )
    except land_deadline.LandDeadlineExceeded:
        _remove(root, receipt_paths)
        raise
    from coordinator_core.contract.landing_render import GENERATED as _CATALOGS

    for p in sorted(deferred):
        if p in settled_stage or p in _CATALOGS:
            peer_held.pop(p, None)
        elif p in paths:
            paths.remove(p)
            withhold_reason[p] = "peer-held"
            named_out.add(p)
            if p in recorded_changed:
                recorded_reason[p] = "peer-held"
    from coordinator_core.ops.dispatch_emit import peer_hunk_gate as _phg

    # A path still co-declared after settle is withheld unless its sibling is halted, so a live peer's
    # hunks never ride this commit; an UNREADABLE_PEER_CLAIMS sibling has unknown halt state and withholds too.
    # A sibling of the landing run's own lineage (resumed_from chain, same sizing) is its earlier attempt, never a peer.
    from coordinator_core.ops.dispatch_emit import run_hunk_claims

    co_siblings = {
        f.detail.partition(":")[0] for f in findings
        if f.reason == _phg.PEER_HUNKS_CO_DECLARED and f.path in paths and f.path not in settled_stage
    } - {_phg.UNREADABLE_PEER_CLAIMS}
    landing_run = art_run_id or sibling_run_id
    own_kin = (
        run_hunk_claims.own_lineage(root, str(landing_run), {s: True for s in co_siblings})
        if landing_run else set()
    )
    co_paths = sorted({
        f.path for f in findings
        if f.reason == _phg.PEER_HUNKS_CO_DECLARED and f.path in paths and f.path not in settled_stage
    })
    own_checkpointed: frozenset = frozenset()
    if co_paths and request.plan_path:
        from coordinator_core.ops.dispatch_emit import own_checkpoint_paths

        try:
            own_checkpointed = own_checkpoint_paths.checkpoint_landed_paths(
                root, request.plan_path, run_base if isinstance(run_base, str) else None, co_paths,
            )
        except Exception:  # noqa: BLE001 -- unreadable history proves no own checkpoint; the co-declaration withholds
            own_checkpointed = frozenset()
    for f in findings:
        if f.reason != _phg.PEER_HUNKS_CO_DECLARED or f.path not in paths or f.path in settled_stage:
            continue
        if f.path in _CATALOGS:  # cut per entry before the commit, so a co-declaring peer's entries never ride
            continue
        if f.path in own_checkpointed:  # the run's own checkpoint landed it: the co-declaration stays provenance
            continue
        sibling = f.detail.partition(":")[0]
        if sibling in own_kin or (sibling != _phg.UNREADABLE_PEER_CLAIMS and _cds.sibling_halted(root, sibling)):
            continue
        reason = "peer-held" if _cds.is_per_run_artifact(f.path) else f"withheld by {sibling}"
        paths.remove(f.path)
        withhold_reason[f.path] = reason
        named_out.add(f.path)
        if f.path in recorded_changed:
            recorded_reason[f.path] = reason
    held_whole: set = set()
    for p, (hunks, holder, _partial) in list(halted_clear.items()):
        if p not in paths:
            continue
        if p in settled_stage and p in released_clear:
            both = [h for h in settled_stage[p] if any(
                h.old_start == o.old_start and h.old_len == o.old_len and o.new_start <= h.new_start
                and h.new_start + h.new_len <= o.new_start + o.new_len for o in hunks
            )]
            if both:
                settled_stage[p] = both
                continue
        if p in settled_stage:  # a second staging claim on the path: the holder's hold stands whole
            paths.remove(p)
            withhold_reason[p] = f"withheld by {holder}"
            foreign_held[p] = holder
            held_whole.add(p)
            del halted_clear[p]
            continue
        settled_stage[p] = hunks
    if foreign_held:
        from coordinator_core.ops.dispatch_emit import landing_integrity as li, peer_hunk_gate

        # Non-retired job: provenance only. The claims a halted holder's withheld path carries are
        # recorded in the reply for the commit agent; they never refuse (DR-474).
        findings += [
            li.Finding(
                p, peer_hunk_gate.PEER_HUNKS_CO_DECLARED,
                (
                    f"{sibling}: a peer's claims could not be read, so the path is held"
                    if sibling == peer_hunk_gate.UNREADABLE_PEER_CLAIMS
                    else f"{sibling}: also declared by that unlanded run, whose hunks a path commit cannot split off"
                ),
            )
            for p, sibling in peer_hunk_gate.co_declared_peer_holds(
                root, sibling_run_id, sorted(foreign_held), declared, own_plan=request.plan_path,
                minted_before=own_seniority,
            )
        ]
    from coordinator_core.ops.dispatch_emit import landing_integrity as _li_claims

    findings, claim_provenance = _li_claims.split_claim_provenance(findings)

    def _unproven_target(targets: Sequence[str]) -> set:
        found = _undeclared_unproven(targets) | {p for p in targets if p in unproven}
        for p in found:
            withhold_reason[p] = NO_RECORD_OF_A_WRITE
        unproven.update(found)
        return found

    carried_targets, tests_without_source = _carry_withheld_symbol_targets(
        root, claim_provenance, paths, deleted,
        barred={*held_paths, *em_withheld, *withhold_reason, *art_withheld, *art_dropped, *recorded_reason},
        session_id=session_id, rid=rid, script_path=script_path, plan_rel=request.plan_path,
        run_base=run_base, minted_before=own_seniority, own_run_ids=(rid, sibling_run_id),
        unproven=_unproven_target,
    )
    paths.extend(carried_targets)
    # A run-edited file a landing file reads a changed name from rides the commit, or the landing refuses:
    # never lands the importer without it.
    # A halted holder's withhold is advisory to the needed-path gate; a holder whose record is unreadable stays a bar.
    halted_hold = {
        p for p, h in foreign_held.items()
        if h != UNREADABLE_HALT_RECORD and p not in held_whole and withhold_reason.get(p) == f"withheld by {h}"
    }
    withhold_why = {
        **{p: "withheld" for p in held_paths}, **em_withheld, **art_withheld, **art_dropped, **recorded_reason,
        **{p: why for p, why in withhold_reason.items() if p not in halted_hold},
    }
    halted_hold_advisory: list = []
    needed_carried, needed_refusal = _needed_path_gate(
        root, paths, deleted,
        {*(p for p in reviewed_bytes if isinstance(p, str)), *declared_changed, *art_withheld, *art_dropped},
        reasons=withhold_why, advisories=halted_hold_advisory,
        barred={
            *held_paths, *em_withheld, *(p for p in withhold_reason if p not in halted_hold),
            *art_withheld, *art_dropped, *recorded_reason,
        },
        session_id=session_id, rid=rid, script_path=script_path, plan_rel=request.plan_path,
        run_base=run_base, minted_before=own_seniority, own_run_ids=(rid, sibling_run_id),
        unproven=_unproven_target,
    )
    for p in needed_carried:
        withhold_reason.pop(p, None)
    if needed_refusal:
        _remove(root, receipt_paths)
        first = needed_refusal[0]
        unrecorded = sorted(
            r["path"] for r in needed_refusal
            if withhold_reason.get(r["path"]) == NO_RECORD_OF_A_WRITE
        )
        return _error(
            f"landing refused {NEEDED_PATH_OMITTED}: {first['path']} is changed by this run and read by "
            f"{first['needed_by'][0]['importer']} ({first['needed_by'][0]['name']}), but is kept out: {_holders_text(first)}; "
            "land after that holder or release the path, then re-fire"
            + (f". {write_proof.remedy(root, proof_run, unrecorded, refire_union)}" if unrecorded else ""),
            refused=NEEDED_PATH_OMITTED, paths=[r["path"] for r in needed_refusal], needed_by=needed_refusal,
        )
    paths.extend(needed_carried)
    tests_without_source = _tests_dropped_to_fixpoint(
        root, paths, deleted, tests_without_source,
        {
            p for p in [*declared_changed, *art_withheld, *art_dropped]
            if p.endswith(".py") and not _is_test_path(p) and p not in paths and p not in deleted
            and (root / p).is_file()
        },
    )
    from coordinator_core.ops.dispatch_emit.shipped_claims import SELF_APPLIED_WITHHOLDS as _SELF_APPLIED

    evicted_import = _tests_importing_dropped_modules(
        root, [p for p in paths if p not in tests_without_source],
        {
            p for p in [
                *held_paths, *withhold_reason, *art_withheld, *art_dropped, *tests_without_source,
                *(p for p, why in recorded_reason.items() if why not in _EVICTION_NOT_A_LOSS),
                *(p for p, why in em_withheld.items() if why not in _SELF_APPLIED),
                *declared_changed,
            ]
            if p.endswith(".py") and p not in paths and p not in deleted
            and withhold_reason.get(p) not in _EVICTION_NOT_A_LOSS and (root / p).is_file()
        },
    )
    if evicted_import:
        _remove(root, receipt_paths)
        evicted = sorted({v.partition(": ")[2] for v in evicted_import.values()})
        first_test = sorted(evicted_import)[0]
        return _error(
            f"landing refused {TEST_PRODUCT_EVICTED}: {first_test} lands but imports "
            f"{evicted_import[first_test].partition(': ')[2]}, a path of this run the landing leaves out; "
            "land the evicted path with it or withhold the test, then re-fire"
            + "".join(_release_suffix(root, _withholder(withhold_reason.get(p)), p) for p in evicted),
            refused=TEST_PRODUCT_EVICTED, paths=evicted,
            integrity=[{"path": t, "reason": TEST_PRODUCT_EVICTED, "detail": v} for t, v in sorted(evicted_import.items())],
        )
    if tests_without_source:
        paths[:] = [p for p in paths if p not in tests_without_source]
        # A live peer's declared module stays the record: the importer's finding names who holds it.
        peer_declared = {
            p for p, _sibling in _phg.co_declared_peer_holds(
                root, sibling_run_id or rid,
                sorted({v.partition(": ")[2] for v in tests_without_source.values()}),
                sorted({v.partition(": ")[2] for v in tests_without_source.values()}),
                own_plan=request.plan_path,
            )
        }
        claim_provenance = [
            f for f in claim_provenance
            if not (
                f.reason == _li_claims.IMPORT_CLOSURE_UNTRACKED and f.path in tests_without_source
                and tests_without_source[f.path].partition(": ")[2] not in peer_declared
            )
        ]
        withhold_reason.update(tests_without_source)
        named_out.update(tests_without_source)
    # Holds set after the credit gate: a row whose declared path they keep out is unlanded, not credited.
    late = [t for t in _unlanded_pairs(root, credited_chunks, withhold_reason, cache) if t not in unlanded]
    if late:
        unlanded.extend(late)
        for row, p, _reason in late:
            stranded.setdefault(row, [])
            if p not in stranded[row]:
                stranded[row].append(p)
        landing_now = set(paths) | set(deleted)
        contributing = [
            c for c in credited_chunks
            if any(p in landing_now for p in [*c.paths, *(_own_prefix_files(root, c, cache) or [])])
        ]
        unlanded_rows = {row for row, _p, _r in unlanded}
        credited_ids = [c.id for c in credited_chunks if c.id not in unlanded_rows]
        if ledger is not None:
            held_product = shared_path_landing.sibling_held_product(
                late, peer_held, root=root, own_session=session_id, own_run_id=str(sibling_run_id or rid),
                own_plan=request.plan_path, own_sessions=_firing_sessions(root, rid, session_id),
            )
            if held_product:
                _remove(root, receipt_paths)
                return _error(
                    shared_path_landing.refusal_message(held_product, str(sibling_run_id or rid), root),
                    refused=shared_path_landing.SHARED_PATH_SIBLING_HELD,
                    stranded={c: sorted(ps) for c, ps in stranded.items()},
                    **_peer_held_left(peer_held),
                )
            withheld_product = shared_path_landing.withheld_product_paths(unlanded)
            ledger_met = None
        _downgrade_ledger()
    if findings:
        _remove(root, receipt_paths)
        first = findings[0]
        remedy = ""
        from coordinator_core.ops.dispatch_emit import peer_hunk_gate

        hold_pairs = [
            (f.path, f.detail.partition(":")[0]) for f in findings
            if f.reason == peer_hunk_gate.PEER_HUNKS_CO_DECLARED
        ]
        if hold_pairs:
            remedy = ". " + peer_hunk_gate.refusal_message(hold_pairs, sibling_run_id, root=root)
        if first.reason == "since-base-overlap":
            from coordinator_core.ops import warp_run_deliverable
            from coordinator_core.ops.dispatch_emit import sibling_claims

            remedy += ". " + sibling_claims.reland_remedy(warp_run_deliverable.record_sizing_rel(root, sibling_run_id))
        from coordinator_core.ops.dispatch_emit.landing_targeted_tests import _is_await, retest_step

        waiting = _li_claims.retest_await(findings, params, root, rid if isinstance(rid, str) else None)
        if waiting and all(_is_await(f) for f in findings):
            return _error(
                f"landing awaiting the run's retest verdict; poll: {waiting['poll']}",
                refused=None, awaiting=waiting, remedy_step=None,
                integrity=[{"path": f.path, "reason": f.reason, "detail": f.detail} for f in findings],
            )
        return _error(
            f"landing refused {first.reason}: {first.path} ({first.detail}){remedy}",
            refused=first.reason,
            integrity=[{"path": f.path, "reason": f.reason, "detail": f.detail} for f in findings],
            remedy_step=retest_step(findings, params),
            **({"awaiting": waiting} if waiting else {}),
        )

    reach_summary: dict = {}
    shipped_summary: dict = {}
    test_count_summary: dict = {}
    if ask_run_dir is not None and token_state.get("since_halt_close") is None:
        try:
            note_text = (root / delivery_note_locate(root, ask_run_dir.name)).read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            note_text = None
        from coordinator_core.ops.dispatch_emit.reach_claims import REACH_CLAIM_REFUSED, reach_gate
        from coordinator_core.ops.dispatch_emit.shipped_claims import refused_code, shipped_gate

        gate_withheld = {
            p: (
                f"held chunk {', '.join(held_paths[p])}" if p in held_paths and why == "withheld"
                else f"withheld by the EM: {em_withheld[p]}" if p in em_withheld and why == "withheld"
                else f"{why}{_release_suffix(root, _withholder(why), p)}"
            )
            for p, why in {
                **{p: "withheld" for p in held_paths}, **art_withheld, **art_dropped, **recorded_reason,
                **withhold_reason,
            }.items()
            if not (_own_inherited(p) and p not in withhold_reason)
        }
        from coordinator_core.git.git_state import head_sha as _reach_head

        reach_run_id = params.get("run_id")
        reach_key = _reach_checkpoint_key(note_text, paths, deleted, gate_withheld, _reach_head(root), root)
        reused = _reused_reach(reach_run_id, reach_key)
        if reused is not None:
            refusal, reach_summary = None, reused
        else:
            refusal, reach_summary = reach_gate(
                root, note_text, landing_paths=paths, deleted_paths=deleted, withheld_paths=gate_withheld,
            )
        _checkpoint_reach(reach_run_id, reach_key, refusal, reach_summary)
        if refusal is not None:
            _remove(root, receipt_paths)
            return _error(refusal, refused=REACH_CLAIM_REFUSED, reach_claims=reach_summary)
        own_run_ids = {r for r in (rid, sibling_run_id) if isinstance(r, str) and r}
        row_of = {
            p: (cid, f"executor PARTIAL: {blockers[cid]}" if cid in blockers else "incomplete")
            for cid, ps in stranded.items() for p in ps
        }

        def _owners(claimed: Sequence[str]) -> dict:
            """``{path: owner}`` for claimed paths another run withholds (halted index) or a live peer holds (``_peer_held``)."""
            wanted = set(claimed)
            from coordinator_core.ops.dispatch_emit import halted_hold_release, halted_withheld_index

            found = halted_hold_release.still_held_by_index(
                root, {
                    p: str(run) for p, run in halted_withheld_index.withheld_by_path(root).items()
                    if p in wanted and run not in own_run_ids
                },
                rid, request.plan_path,
            )
            held = _peer_held(
                root, [p for p in claimed if p not in found], session_id, rid, script_path,
                plan_rel=request.plan_path, run_base=run_base if isinstance(run_base, str) else None,
                minted_before=own_seniority,
            )
            found.update({p: ", ".join(sorted(s)) for p, s in held.items() if s})
            return found

        from coordinator_core.ops.dispatch_emit.in_run_widen import widened_paths

        refusal, shipped_summary = shipped_gate(
            root, note_text, landing_paths=paths, deleted_paths=deleted, withheld_paths=gate_withheld,
            own_paths=set(declared), row_of=row_of, owners=_owners, run_id=sibling_run_id or rid,
            widened=widened_paths(ask_run_dir) if ask_run_dir is not None else (),
        )
        if refusal is not None:
            from coordinator_core.ops.dispatch_emit.landing_refusal_kinds import is_refusal

            code = refused_code(shipped_summary)
            if is_refusal(code):
                _remove(root, receipt_paths)
                return _error(refusal, refused=code, shipped_claims=shipped_summary)
            claim_provenance.append(_li_claims.Finding("", code, refusal))
        from coordinator_core.ops.dispatch_emit.test_count_citation import cited_count_gate

        count_refusal, count_summary = cited_count_gate(root, note_text or "")
        if count_refusal is not None:
            claim_provenance.append(_li_claims.Finding("", count_refusal.split(":", 1)[0], count_refusal))
            test_count_summary = count_summary

    expected: dict = {}
    reread_artifacts: list = []
    if session_id is not None:
        fixes_at, wave_paths = _fixes_integrated_at(root, inline_review)
        if fixes_at is None:
            fixes_at, wave_paths = review_only_anchor(root, request, inline_review)
        note_rel = delivery_note_locate(root, art_run_id) if isinstance(art_run_id, str) and art_run_id else None
        expected = _recorded_fingerprints(
            root, session_id, [p for c in done for p in c.paths], [*paths],
            excluded={*receipt_paths, bookkeeping_path, note_rel},
            reviewed=reviewed_bytes, reviewed_at=reviewed_at, fixes_integrated_at=fixes_at,
            wave_paths=wave_paths,
            review_events=_review_write_events(root, session_id, sibling_run_id, inline_review),
            run_started_at=_submitted_at(root, art_run_id),
            run_agent_events=reverified_agent_events(
                root, session_id, sibling_run_id or art_run_id, inline_review, [p for c in done for p in c.paths],
            ),
        )
        for ev_path, ev_before, ev_after in ([own_evidence_write] if own_evidence_write else []):
            if ev_path in paths and expected.get(ev_path) == ev_before:
                expected[ev_path] = ev_after
        if expected and isinstance(art_run_id, str) and art_run_id:
            from coordinator_core.ops.dispatch_emit import run_artifact_ownership

            owned = run_artifact_ownership.own_artifact_paths(root, art_run_id)
            reread_artifacts = owned.drop_expectations(expected)

    # ---- the message
    landing_contents = _landing_contents(
        root, request, credited_chunks, incomplete | held_ids, landed_ids, unlanded, unlanded_rows,
        withhold_reason, set(paths) | set(deleted), held_ids,
    )
    from coordinator_core.ops.dispatch_emit import halt_commit_contents as _hcc

    subject = (
        f"review anchor: {request.plan_path} -- delivery PASS, no product files" if anchor_only
        else _subject(
            contributing, f"review trail: {inline_review['integration_stem']}",
            _hcc.left_out_phrase(landing_contents["left_out"]),
        )
    )
    paragraphs = [subject]
    if landing_contents["left_out"] or landing_contents["rows_left"]:
        paragraphs.append("\n".join(_hcc.body_lines(
            landing_contents["holds"], landing_contents["left_out"], landing_contents["rows_left"],
        )))
    if deleted:
        paragraphs.append("Removes declared write(s): " + ", ".join(deleted))
    untrack_paths = _untracked_chunk_paths(root, request)
    if untrack_paths is None:
        _remove(root, receipt_paths)
        return _error(
            f"plan spine unreadable: {request.plan_path}; refusing to land without knowing which rows ask untracked",
            refused="untracked-plan-unreadable",
        )
    if untrack_paths:
        paragraphs.append("Untracks (removed from the index, file kept on disk): " + ", ".join(untrack_paths))
    trailers = []
    if untrack_paths:
        from coordinator_core.ops.dispatch_emit import untrack_rows

        trailers.extend(untrack_rows.untrack_trailers(untrack_paths))
    trailers.extend(f"Targeted-Tests-Note: {n}" for n in deleted_notes)
    if request.deliverable_id:
        trailers.append(f"Deliverable-Id: {request.deliverable_id}")
    if plan_text is not None:
        trailers.extend(
            f"Deliverable-Id: {did}" for did in plan_trailer_deliverable_ids(plan_text) if did != request.deliverable_id
        )
    resolves = None if anchor_only or incomplete or unlanded_rows else _resolving_sizing(root, request.plan_path)
    if resolves is not None:
        trailers.append(f"Resolves-Sizing: {resolves['id']} {resolves['tshirt']}")
    if credited_ids:
        trailers.append("Lands-Chunks: " + ", ".join(credited_ids))
    trailers.extend(f"{contract.UNLANDED_ROW_TRAILER}: {row} {p} {reason}" for row, p, reason in unlanded)
    trailers.extend(terminal_commit_ledger._requirement_trailers(open_rows))
    trailers.extend(
        f"Verified-Only: {rid_} -- {' '.join(ev['command'].split())} -> {' '.join(ev['observed'].split())}"
        for rid_, ev in sorted(_verified_only(params.get(TERMINAL_RESUME_LEDGER_PARAM)).items())
    )
    trailers.append(
        f"Inline-Review: applies {inline_review['integration_stem']} -- execute-review: "
        f"{inline_review['slices']} slices, {inline_review.get('fixes')} fixes"
    )
    trailers.extend(review_floor.floor_trailer(n) for n in floor_notes)
    if ledger is not None:
        trailers.append(f"Ledger-Receipt: {review_floor.receipt(review_floor.verdict_count(inline_review, root))}")
    trailers.extend(_run_closed_lines(root, art_run_id or sibling_run_id, params, paths))
    if product_only:
        trailers.extend(_ask_trailers(root, request.plan_path, record_abs, receipts_built))
    else:
        trailers.extend(_review_trailer(record_abs))
    review_trailed = any(t.startswith("Review: ") for t in trailers)
    paragraphs.append("\n".join(trailers))
    message = "\n\n".join(paragraphs)

    # ---- the commit
    from coordinator_core.git.commit import (
        BlobDriftRefused,
        CommitRefused,
        NothingToCommit,
        commit_paths,
        hash_worktree_blobs_via_spawn,
    )
    from coordinator_core.git.index_write import IndexStaleAfterCommit
    from coordinator_core.git.ref_cas_retry import is_ref_moved, retry_ref_moved

    index_stale: list = []

    from coordinator_core.git import merge_owner
    from coordinator_core.ops.dispatch_emit import merge_landing

    commit_set, commit_deleted = paths, deleted
    merge_plan = merge_landing.landing_plan(
        root, paths, deleted, product=set(declared), owner_run_id=sibling_run_id or "",
    )
    merge_artifacts: dict = {}
    merge_keep: set = set()
    if merge_plan is not None and merge_plan.get("refusal"):
        _remove(root, receipt_paths)
        return _error(merge_plan["refusal"], **merge_plan["extra"])
    if merge_plan is not None and not merge_plan.get(merge_landing.FOREIGN_KEY):
        commit_set, commit_deleted = merge_plan["paths"], merge_plan["deleted"]
        merge_artifacts = merge_plan["artifacts"]
        merge_keep = set(commit_set)
    foreign_merge = merge_plan is not None and bool(merge_plan.get(merge_landing.FOREIGN_KEY))
    if foreign_merge:
        merge_plan = None
    if merge_plan is not None and untrack_paths:
        _remove(root, receipt_paths)
        return _error(
            "an open merge cannot land an untrack request: " + ", ".join(untrack_paths),
            refused="untracked-in-merge-landing",
        )
    if untrack_paths:
        commit_set = [p for p in commit_set if p not in untrack_paths]
        commit_deleted = [p for p in commit_deleted if p not in untrack_paths]

    excluded_unmeasured: list = []
    if (
        measured is not None and merge_plan is None and not measured.get("unreadable")
        and not (anchor_only or request.review_only)
    ):
        recorded = {
            *(measured.get("blobs") if isinstance(measured.get("blobs"), dict) else ()),
            *_measured_strs(measured, "removed"),
        }
        carried = {*art_present, *receipt_paths, bookkeeping_path}
        excluded_unmeasured = [p for p in commit_set if p not in carried and p not in recorded]
        if excluded_unmeasured:
            row_writes = {w for row in (manifest.rows if manifest is not None else ()) for w in row.writes}
            excluded_unmeasured = [
                p for p in excluded_unmeasured
                if p not in row_writes or _peer_dirt_only(root, p, run_baseline)
            ]
        if excluded_unmeasured:
            own_covers = _run_owned(root, art_run_id, sibling_run_id).covers
            excluded_unmeasured = [p for p in excluded_unmeasured if not own_covers(p)]
        if excluded_unmeasured:
            own_now = set(_own_bytes_now(root, ask_run_dir, session_id, sibling_run_id, inline_review)(excluded_unmeasured))
            excluded_unmeasured = sorted(p for p in excluded_unmeasured if p not in own_now)
        if excluded_unmeasured:
            commit_set = [p for p in commit_set if p not in excluded_unmeasured]

    unrecorded_writes = sorted(p for p in unproven if withhold_reason.get(p) == NO_RECORD_OF_A_WRITE)
    if unrecorded_writes and not set(declared) & {*commit_set, *commit_deleted}:
        _remove(root, receipt_paths)
        _reap_measured_export(root, measured_run)
        if foreign_merge:
            return _error(_FOREIGN_MERGE_OPEN, refused="commit")
        return _error(
            "landing refused: " + write_proof.remedy(root, proof_run, unrecorded_writes, refire_union),
            refused=NO_RECORD_OF_A_WRITE, unlanded_paths=unrecorded_writes,
        )

    settled_blobs: dict = {}
    # A generated catalog is cut per entry here and skips every hunk step below; a merge lands it whole.
    from coordinator_core.ops.dispatch_emit import hunk_provenance as _hp

    catalog_paths = {p for p in commit_set if _hp.is_generated_catalog(p)}
    catalog_blobs: dict = {}
    catalog_held: dict = {}
    catalog_partial: dict = {}
    if merge_plan is None:
        for p in sorted(catalog_paths):
            cut = _hp.catalog_split(root, str(measured_run or sibling_run_id or rid), p)
            if cut is None:
                continue
            if cut["blob"] is None or cut["blob"] == cut["head"]:
                catalog_held[p] = cut["reason"]
            else:
                catalog_blobs[p] = cut["blob"]
                catalog_partial[p] = cut["reason"]
        if catalog_held:
            commit_set = [p for p in commit_set if p not in catalog_held]
            paths = [p for p in paths if p not in catalog_held]
            expected = {p: h for p, h in expected.items() if p not in catalog_held}
            named_out.update(catalog_held)
    settled_stage = {p: h for p, h in settled_stage.items() if p not in catalog_paths}
    if settled_stage and merge_plan is not None:
        _remove(root, receipt_paths)
        return _error(
            f"own-hunk staging cannot ride a merge commit: {', '.join(sorted(settled_stage))}",
            refused="own-hunk-stage-refused",
        )
    if settled_stage:
        from coordinator_core.ops.dispatch_emit import co_declared_settle, own_hunk_stage

        try:
            diffs = own_hunk_stage.read_diff(root, [p for p in settled_stage if p in commit_set])
            moved = own_hunk_stage.check_head_unchanged(root, diffs)
            if moved is not None:
                _remove(root, receipt_paths)
                return _error(
                    f"{moved} moved in HEAD while its own hunks were staged; re-fire the landing",
                    refused="own-hunk-head-moved",
                )
            settled_blobs = {
                p: co_declared_settle.settled_blob(root, p, d.head_bytes, settled_stage[p]) for p, d in diffs.items()
            }
        except own_hunk_stage.OwnHunkRefused as exc:
            _remove(root, receipt_paths)
            return _error(f"own-hunk staging refused: {exc}", refused="own-hunk-stage-refused")

    # invariant: the baseline split keeps every hunk typed since the stage, a peer's too; a journaled path stages its union image.
    journal_imaged = _standing_journal_images(root, refire_union, commit_set) if merge_plan is None else set()
    unclaimed_base = {
        p: b for p, b in (manifest.write_baseline if manifest is not None else {}).items()
        if b is not None and p in commit_set and p not in settled_blobs and p not in journal_imaged
        and p not in catalog_paths and (root / p).is_file()
    }
    if unclaimed_base:
        from coordinator_core.ops.dispatch_emit import own_hunk_stage, unclaimed_dirt_stage

        try:
            diffs = own_hunk_stage.read_diff(root, list(unclaimed_base))
            own_blobs, own_refusals = unclaimed_dirt_stage.own_only_blobs(
                root, str(sibling_run_id or rid), list(unclaimed_base), unclaimed_base,
            )
            moved = own_hunk_stage.check_head_unchanged(root, diffs)
        except own_hunk_stage.OwnHunkRefused as exc:
            _remove(root, receipt_paths)
            return _error(f"own-hunk staging refused: {exc}", refused="own-hunk-stage-refused")
        if moved is not None:
            _remove(root, receipt_paths)
            return _error(
                f"{moved} moved in HEAD while its own hunks were staged; re-fire the landing",
                refused="own-hunk-head-moved",
            )
        own_refusals = _drop_lost_baseline_verified(root, own_refusals, measured)
        own_refusals = _drop_unattributed_overlaps(own_refusals)
        if own_refusals:
            _remove(root, receipt_paths)
            return _error(
                "own-hunk staging refused: "
                + "; ".join(f"{p} ({run or 'unattributed'}): {header}" for p, run, header in own_refusals),
                refused="own-hunk-stage-refused",
            )
        if own_blobs and measured is not None and not measured.get("unreadable"):
            verified = measured.get("blobs") if isinstance(measured.get("blobs"), dict) else {}
            own_blobs = {
                p: b for p, b in own_blobs.items() if not _verified_preexisting(root, p, verified.get(p), unclaimed_base)
            }
        if own_blobs and merge_plan is not None:
            _remove(root, receipt_paths)
            return _error(
                f"own-hunk staging cannot ride a merge commit: {', '.join(sorted(own_blobs))}",
                refused="own-hunk-stage-refused",
            )
        settled_blobs = {**settled_blobs, **own_blobs}
    if measured_run and merge_plan is None:
        from coordinator_core.ops.dispatch_emit import measured_rev as _mr, unclaimed_dirt_stage as _uds

        touched = [
            p for p in _mr.touched_paths(root, measured_run)
            if p in commit_set and p not in settled_blobs and p not in journal_imaged and p not in catalog_paths
            and (root / p).is_file()
        ]
        for p, e in (_uds.touched_own_split(root, measured_run, touched) if touched else {}).items():
            settled_blobs[p] = e["blob"]
        from coordinator_core.ops.dispatch_emit import own_delta_live as _odl

        own_declared = {*_odl.declared_paths(root, measured_run), *declared}
        settled_blobs.update(_odl.peer_trimmed_blobs(
            root, measured_run,
            [p for p in commit_set if p in own_declared and p not in settled_blobs and p not in catalog_paths
             and (root / p).is_file()],
            own_declared,
        ))
    if measured is not None and merge_plan is None and not measured.get("unreadable"):
        verified = measured.get("blobs") if isinstance(measured.get("blobs"), dict) else {}
        staged_own = dict(settled_blobs)
        settled_blobs = {
            p: b for p, b in settled_blobs.items()
            if not (isinstance(verified.get(p), str) and _worktree_blob(root, p) == verified[p])
        }
        # A peer-split path's worktree equals the measured blob, so the filter above always drops it.
        for p, b in _measured_own_blobs(measured, commit_set).items():
            if p in catalog_paths:
                continue
            if staged_own.get(p, b) != b:
                _remove(root, receipt_paths)
                return _error(
                    f"own-hunk staging refused: {p} stages {staged_own[p]} but the measured own-only blob is {b}",
                    refused="own-hunk-stage-refused",
                )
            settled_blobs[p] = b

    union_staged: list = []
    # Cut against current HEAD, so it outranks any measured or staged image and precedes the union.
    settled_blobs.update(catalog_blobs)

    if merge_plan is None and refire_union.paths:
        from coordinator_core.ops.dispatch_emit.refire_own_delta_union import (
            credit_review_rewords,
            review_sidecar_paths,
            unheld_additions,
            unrecorded_listing,
        )

        refire_union = credit_review_rewords(root, refire_union, review_sidecar_paths(root, measured_run, params))
        unheld = unheld_additions(root, refire_union, commit_set)
        if unheld:
            _remove(root, receipt_paths)
            _reap_measured_export(root, measured_run)
            return _error(
                "landing refused: the commit set is not the run's recorded hunks: " + "; ".join(
                    f"{p}: no record of this run holds added line {lines} (kept.json post_checkpoint alone does not "
                    "show it as the run's)" for p, lines in unheld.items()
                ) + ". Remedy: land the recorded hunks of these paths only (declare each under writes), "
                "then re-land; a peer's hunk never rides this commit"
                + unrecorded_listing(root, refire_union, measured_run, unheld),
                refused=COMMIT_SET_NOT_RECORDED_HUNKS, paths=sorted(unheld),
            )
        staged_images = _union_split_blobs(root, refire_union, commit_set, settled_blobs)
        union_staged = list(staged_images)
        settled_blobs = {**settled_blobs, **staged_images}

    if merge_plan is None:
        settled_blobs = {
            **_registry_surface_own_rows(
                root, str(sibling_run_id or rid), commit_set, settled_blobs,
                manifest.write_baseline if manifest is not None else None,
            ),
            **settled_blobs,
        }

    # A "pre_existing" or "peer_reach" verdict (a red that reached a peer's uncommitted path) or a "missing" one (the engine never
    # produced a verdict) lands with an advisory, as does an "environment_defect" one; red, inconclusive and
    # mismatch refuse.
    reach_dirt_foreign: dict = {}
    reach_dirt_overlay: dict = {}
    co_kept: dict = {}
    if measured is not None and merge_plan is None and not (anchor_only or request.review_only):
        from coordinator_core.git.commit import checkin_blob_sha

        # A print answers only for a landing of the whole file it hashed, never for a split of it.
        non_product = {*art_present, *receipt_paths, bookkeeping_path}
        differing = (
            ["measured-rev.json (unreadable)"] if measured.get("unreadable") else _measured_mismatch(
                root, measured, [p for p in commit_set if p not in non_product],
                [p for p in commit_deleted if p not in set(art_deleted)], settled_blobs,
                own=_run_owned(root, art_run_id, sibling_run_id),
                baseline=manifest.write_baseline if manifest is not None else None,
                owned_now=lambda paths: [
                    *_own_bytes_now(root, ask_run_dir, session_id, sibling_run_id, inline_review, post_measure=True)(paths),
                    *(
                        p for p in _printed_after_measure(root, measured_run, paths)
                        if settled_blobs.get(p) in (None, checkin_blob_sha(root, p))
                    ),
                ],
                no_change=_run_made_no_change(
                    root, measured_run, manifest.write_baseline if manifest is not None else None,
                    _own_bytes_now(root, ask_run_dir, session_id, sibling_run_id, inline_review),
                ),
            )
        )
        if differing:
            _remove(root, receipt_paths)
            _reap_measured_export(root, measured_run)
            mblobs = measured.get("blobs") if isinstance(measured.get("blobs"), dict) else {}
            peers = {} if measured.get("unreadable") else _live_peer_holders(
                root, list(differing), session_id, rid, script_path, request.plan_path,
                run_base if isinstance(run_base, str) else None, own_seniority,
                _firing_sessions(root, rid, session_id),
            )
            from coordinator_core.ops.dispatch_emit.refire_own_delta_union import unrecorded_listing

            listed = unrecorded_listing(root, refire_union, measured_run, set(differing) & set(union_staged))
            return _error(
                "landing refused: the product changes this commit would introduce differ from the measured-rev "
                "record: " + " | ".join(
                    d if measured.get("unreadable") else (
                        f"{d}: measured {mblobs.get(d)}, held by {peers[d]}: land after it; "
                        "the measured blob may carry its unfinished hunks, so commit nothing of this path by hand"
                        if d in peers else _mismatch_detail(
                            root, d, mblobs, settled_blobs, measured_run, omitted=d not in commit_set,
                        )
                    )
                    for d in differing
                ) + listed,
                refused=LANDING_TREE_DIFFERS, paths=differing,
                refused_paths=[
                    {"path": d, "measured": mblobs.get(d), "landing": settled_blobs.get(d) or _worktree_blob(root, d)}
                    for d in differing
                ],
            )
        reach_dirt = (
            {} if measured.get("unreadable") else _verify_reach_dirt(
                root, measured, [p for p in commit_set if p not in non_product],
                [p for p in commit_deleted if p not in set(art_deleted)],
            )
        )
        if reach_dirt:
            reach_dirt, reach_dirt_foreign = _split_reach_dirt(
                root, reach_dirt, art_run_id, request.plan_path, session_id, rid, script_path,
                run_base=run_base if isinstance(run_base, str) else None,
                minted_before=own_seniority, self_sessions=_firing_sessions(root, rid, session_id),
            )
        if reach_dirt:
            reach_dirt_foreign.update({p: "unattributed" for p in reach_dirt})
        if reach_dirt_foreign and safe_id(art_run_id):
            from coordinator_core.ops.dispatch_emit import co_tenant_kept

            co_kept = co_tenant_kept.identical_holders(root, art_run_id, dict(reach_dirt_foreign))
            if co_kept:
                for p in co_kept:
                    reach_dirt_foreign.pop(p, None)
                body = message.rstrip("\n")
                last = body.rsplit("\n\n", 1)[-1].splitlines()
                sep = "\n" if last and all(_TRAILER_LINE.match(ln) for ln in last) else "\n\n"
                message = f"{body}{sep}Co-kept: {', '.join(sorted(set(co_kept.values())))}\n"
        if reach_dirt_foreign:
            from coordinator_core.ops.dispatch_emit import clean_overlay_verify

            overlay = (
                clean_overlay_verify.check_verdict(root, measured_run, measured)
                if measured_run and safe_id(measured_run)
                else clean_overlay_verify.OverlayVerdict("missing", "the landing has no measured run id")
            )
            if overlay.verdict == "mismatch":
                overlay = clean_overlay_verify.reverify_on_mismatch(root, measured_run, measured, overlay)
            reach_dirt_overlay = {"verdict": overlay.verdict, "seeds": list(overlay.seeds)}
            timed_out_reverified = (
                overlay.verdict == "inconclusive" and overlay.timed_out
                and isinstance(inline_review, dict) and _reverify_passed(inline_review.get("reverify"))
            )
            import_red = overlay.red and _red_is_foreign_import(overlay.detail, reach_dirt_foreign)
            foreign_red = overlay.red and (import_red or _red_is_foreign_runs(overlay.failing, reach_dirt_foreign))
            if overlay.red and overlay.failing and not foreign_red:
                landing_set = [
                    *(p for p in commit_set if p not in non_product),
                    *(p for p in commit_deleted if p not in set(art_deleted)),
                ]
                failing_reach = _failing_reach_dirt(root, overlay.failing, landing_set)
                fresh = {p: b for d in failing_reach.values() for p, b in d.items() if p not in reach_dirt_foreign}
                if fresh:
                    unattributed, attributed = _split_reach_dirt(
                        root, fresh, art_run_id, request.plan_path, session_id, rid, script_path,
                        run_base=run_base if isinstance(run_base, str) else None,
                        minted_before=own_seniority, self_sessions=_firing_sessions(root, rid, session_id),
                    )
                    reach_dirt_foreign.update(attributed)
                    reach_dirt_foreign.update({p: "unattributed" for p in unattributed})
                foreign_red = import_red or _red_is_foreign_runs(
                    overlay.failing, reach_dirt_foreign, failing_reach, landing_set,
                )
            ruled_red = (
                overlay.red and not foreign_red and _red_is_ruled_pre_existing(root, measured_run, overlay.failing)
            )
            mutual_wait = (
                [] if overlay.verdict == "green" or overlay.red
                else _mutual_wait_holders(
                    root, reach_dirt_foreign, measured_run,
                    {**art_withheld, **art_dropped, **recorded_reason, **withhold_reason},
                )
            )
            if mutual_wait:
                reach_dirt_overlay["advisory"] = (
                    f"clean-overlay verdict {overlay.verdict} (mutual wait with {', '.join(mutual_wait)}): {overlay.detail}"
                )
                body = message.rstrip("\n")
                last = body.rsplit("\n\n", 1)[-1].splitlines()
                sep = "\n" if last and all(_TRAILER_LINE.match(ln) for ln in last) else "\n\n"
                message = f"{body}{sep}Overlay: unverified — mutual wait with {', '.join(mutual_wait)}\n"
            elif overlay.verdict in ("pre_existing", "peer_reach", "missing", clean_overlay_verify.ENV_DEFECT) or timed_out_reverified or foreign_red or ruled_red:
                claimants = sorted({str(h) for h in reach_dirt_foreign.values() if h and h != "unattributed"})
                reach_dirt_overlay["advisory"] = (
                    f"clean-overlay verdict {overlay.verdict}"
                    f"{' (every failing node is ruled pre_existing on the run)' if ruled_red else ''}"
                    f"{' (timed out; the run reverify passed)' if timed_out_reverified else ''}"
                    f"{' (every failing node is another run uncommitted work; claimant run ' + ', '.join(claimants) + ')' if foreign_red else ''}"
                    f": {overlay.detail}"
                )
                # The landing is recoverable so it proceeds, but unverified: the trailer is what a release
                # gate reads to list the commits the full-tree regate alone covers.
                why = " ".join(str(overlay.detail).split())[:200]
                if foreign_red and claimants:
                    why = f"{why} (claimant run {', '.join(claimants)})"
                body = message.rstrip("\n")
                last = body.rsplit("\n\n", 1)[-1].splitlines()
                # Join an existing trailer block: git parses trailers from the last paragraph only.
                sep = "\n" if last and all(_TRAILER_LINE.match(ln) for ln in last) else "\n\n"
                message = f"{body}{sep}Overlay: {'pre_existing' if ruled_red else overlay.verdict} — {why}\n"
            elif overlay.verdict != "green":
                _remove(root, receipt_paths)
                _reap_measured_export(root, measured_run)
                remedy = (
                    f"Run {clean_overlay_verify.remedy_call(measured_run, root)} in the verify stage, then re-land"
                    if measured_run and safe_id(measured_run)
                    else "This run has no measured run: re-measure it in the verify stage, then re-land"
                )
                return _error(
                    _overlay_refusal_text(
                        reach_dirt_foreign,
                        {**art_withheld, **art_dropped, **recorded_reason, **withhold_reason},
                        overlay.verdict, overlay.detail, remedy, root,
                    ) + ("" if overlay.red else f" [{VERIFY_OVERLAY_UNVERIFIED}]"),
                    refused=VERIFY_OVERLAY_RED if overlay.red else VERIFY_OVERLAY_UNVERIFIED,
                    reach_dirt_foreign=reach_dirt_foreign,
                    paths=sorted(reach_dirt_foreign),
                )

    if (
        measured is not None and merge_plan is None and not measured.get("unreadable")
        and not (anchor_only or request.review_only) and manifest is not None and manifest.write_baseline
    ):
        judged = [p for p, b in manifest.write_baseline.items() if b is not None]
        accounted = {
            *art_present, *receipt_paths, bookkeeping_path, *art_withheld, *art_dropped,
            *recorded_reason, *withhold_reason, *named_out, *(catalog_paths if merge_plan is None else ()),
        }
        owned_bytes = set(_own_bytes_now(root, ask_run_dir, session_id, sibling_run_id, inline_review)(judged))
        owned_bytes |= set(_printed_after_measure(root, measured_run, [p for p in judged if p in commit_set]))
        if union_staged:
            # A union image that drops unclaimed content earns the worktree bytes no own-bytes skip of the hunk gate.
            from coordinator_core.ops.dispatch_emit.refire_own_delta_union import unclaimed_paths

            owned_bytes -= set(unclaimed_paths(root, measured_run, union_staged))
        accounted |= owned_bytes
        unrecorded = _unrecorded_hunk_lines(
            root, set(commit_set), set(commit_deleted), settled_blobs, manifest.write_baseline, measured, accounted,
        )
        if unrecorded:
            _remove(root, receipt_paths)
            _reap_measured_export(root, measured_run)
            refused_on = sorted({u.partition(":")[0] for u in unrecorded})
            union_unrecorded = sorted(set(refused_on) & set(union_staged))
            if union_unrecorded:
                unrecorded.append(
                    f"{', '.join(union_unrecorded)}: no record of this run holds the current wording (read: own-edits.jsonl, "
                    "own-delta-index.jsonl prints, verified review ledger rows, withheld-own-delta.json, "
                    "kept.json post_checkpoint)"
                )
            listing = ""
            if union_unrecorded:
                from coordinator_core.ops.dispatch_emit.refire_own_delta_union import unrecorded_listing

                listing = unrecorded_listing(root, refire_union, measured_run, union_unrecorded)
            return _error(
                "landing refused: the commit set is not the run's recorded hunks: " + "; ".join(unrecorded)
                + ". Remedy: land the recorded hunks of these paths only (declare each under writes), "
                "then re-land; a peer's hunk never rides this commit" + listing,
                refused=COMMIT_SET_NOT_RECORDED_HUNKS, paths=refused_on,
            )

    review_run_id = sibling_run_id or art_run_id
    owed_review = review_owed_findings(
        root, inline_review, [p for p in commit_set if p not in settled_blobs],
        review_run_id if isinstance(review_run_id, str) else None,
    )
    if owed_review is not None:
        _remove(root, receipt_paths)
        return _error(owed_review, refused="review-owed")

    stale_verdict = verdict_pin_mismatches(
        root, inline_review, [p for p in commit_set if p not in settled_blobs],
        run_agent_pin_events(root, session_id, sibling_run_id or art_run_id, inline_review),
    )
    if stale_verdict:
        from coordinator_core.ops.dispatch_emit.comment_only_drift import tolerated_drift
        from coordinator_core.session import touch_record

        # A comment-only edit after the review read the bytes is no different reviewed product: the
        # drift gate below tolerates it, so the pin does not refuse it either.
        pending = [
            {"path": p, "basis": "content-sha256", "expected": (expected.get(p) or reviewed_bytes.get(p)),
             "actual": touch_record.compute_content_hash(root / p)}
            for p in stale_verdict
            if isinstance(expected.get(p) or reviewed_bytes.get(p), str)
        ]
        _, real_stale = tolerated_drift(
            root, inline_review.get("prep_sidecar"), pending, untrusted_paths=[*commit_set, *commit_deleted]
        )
        stale_verdict = [p for p in stale_verdict if p in real_stale or p not in {d["path"] for d in pending}]
    if stale_verdict:
        from coordinator_core.ops.dispatch_emit import verdict_pin_wait

        owners = verdict_pin_wait.live_sibling_owners(root, sibling_run_id, stale_verdict)
        waiting = verdict_pin_wait.park(root, sibling_run_id, owners, stale_verdict) if owners else None
        _remove(root, receipt_paths)
        if waiting is not None:
            return {
                "committed": False, "sha": None, STAGE_WAIT_PARKED_KEY: STAGE_WAIT_PARKED, "paths": stale_verdict,
                "waiting": {
                    "blockers": waiting["blockers"], "deadline": waiting["deadline"],
                    "last_activity": waiting.get("last_activity") or {},
                },
            }
        return _error(verdict_pin_refusal(stale_verdict), refused=VERDICT_PIN_STALE, paths=stale_verdict)
    from coordinator_core.ops.ceremony.commit_gates import abs_path_citation_gate, scratch_input_advisory_gate

    def _worktree_bytes(rel: str) -> Optional[bytes]:
        try:
            return (root / rel).read_bytes()
        except OSError:
            return None

    abs_outcome = abs_path_citation_gate(root, list(commit_set), _worktree_bytes)
    abs_path_advisory: list = [] if abs_outcome.passed else list(abs_outcome.diagnostics[:5])
    scratch_input_advisory = scratch_input_advisory_gate(root, sorted(commit_set), _worktree_bytes).diagnostics

    new_red_gate: dict = {}
    dependent_hunks_landed: list = []
    if merge_plan is None:
        from coordinator_core.ops.dispatch_emit import partial_land_gate

        own_withheld = partial_land_gate.own_withheld_paths(settled_blobs, measured, lambda p: _worktree_blob(root, p))
        peer_holders = {
            **{p: h for p, h in foreign_held.items() if p in settled_blobs and isinstance(h, str)},
            **{p: e[1] for p, e in halted_clear.items() if e[2]},
        }
        if partial_land_gate.is_partial(halted_clear, own_withheld):
            partial_verdict = partial_land_gate.verify(root, settled_blobs, peer_holders, own_withheld)
            for adopted in (partial_verdict or {}).get("dependent_hunks_landed", ()):
                if not partial_land_gate.worktree_is_run_bytes(measured, adopted["path"], lambda p: _worktree_blob(root, p)):
                    partial_verdict = {
                        "refused": partial_land_gate.PARTIAL_DEPENDENT, "path": adopted["path"],
                        "symbols": adopted["symbols"], "next": "land the other run's edit first, then re-land",
                        "message": (
                            f"landing refused: {adopted['path']} lands code that needs {', '.join(adopted['symbols'])} "
                            "from a withheld hunk, and the file also carries another run's edit since this run measured "
                            "it, so landing it whole would land that edit. next: land the other run's edit first, then re-land"
                        ),
                    }
                    break
            if partial_verdict is not None and partial_verdict.get("refused"):
                _remove(root, receipt_paths)
                _reap_measured_export(root, measured_run)
                refusal = _error(partial_verdict["message"], **{k: v for k, v in partial_verdict.items() if k != "message"})
                refusal["message"] = partial_verdict["message"]
                return refusal
            if partial_verdict is not None:
                for p in partial_verdict["adopt"]:
                    settled_blobs.pop(p, None)
                dependent_hunks_landed = partial_verdict["dependent_hunks_landed"]
        new_red_gate = _new_red_gate(
            root, sorted(commit_set), list(commit_deleted), settled_blobs,
            run_id=art_run_id if isinstance(art_run_id, str) and safe_id(art_run_id) else None,
        )
        if new_red_gate.get("new_red"):
            _remove(root, receipt_paths)
            _reap_measured_export(root, measured_run)
            return _error(_new_red_refusal(new_red_gate), refused=NEW_RED, new_red=new_red_gate["new_red"])

    try:
        land_deadline.check("land_run.commit")
    except land_deadline.LandDeadlineExceeded:
        _remove(root, receipt_paths)
        raise

    from coordinator_core.ops.dispatch_emit import run_landing as _run_landing

    registry_refusal = _run_landing._fallback_registry_refusal(
        root, sorted(commit_set), sorted(commit_deleted), dict(settled_blobs or {})
    )
    if registry_refusal is not None:
        _remove(root, receipt_paths)
        _reap_measured_export(root, measured_run)
        return registry_refusal

    def _staged_bytes() -> dict:
        from coordinator_core.git.git_dir import resolve_git_common_dir
        from coordinator_core.git.git_objects import read_object

        got = {p: read_object(resolve_git_common_dir(root), sha) for p, sha in settled_blobs.items()}
        # invariant: an unreadable staged blob reads as empty, so it never passes as the run's image.
        return {p: g[1] if g is not None and g[0] == "blob" else b"" for p, g in got.items()}

    def _final_unproven() -> set:
        """The proof over the commit's final paths, whichever route added them: a blob staged for a path may change
        nothing the run's own image does not, a path taken from the worktree must equal that image."""
        from coordinator_core.ops.dispatch_emit.record_paths import is_record_path

        if anchor_only:
            return set()
        # invariant: a merge's own changes are proven by its other parent, so only what the run adds is judged.
        merged = {*commit_set, *commit_deleted} - {*paths, *deleted} if merge_plan is not None else set()
        skip = {*engine_written, *receipt_paths, bookkeeping_path, *merged}
        final = [
            p for p in (*commit_set, *commit_deleted) if p not in skip and (p in declared or not is_record_path(p))
        ]
        own_bytes = _own_bytes_now(root, ask_run_dir, session_id, sibling_run_id, inline_review)
        union = refire_union if manifest is not None else None
        staged = [p for p in final if p in settled_blobs]
        found = write_proof.unproven(
            root, proof_run, staged, union, whole=False, landing=_staged_bytes(), own_bytes=own_bytes,
            session_id=session_id, by_claim=by_claim,
        ) if staged else set()
        return found | write_proof.unproven(
            root, proof_run, [p for p in final if p not in settled_blobs], union, whole=merge_plan is None,
            own_bytes=own_bytes, session_id=session_id, by_claim=by_claim,
        )

    def _attempt() -> object:
        # Trap: checked once before the commit; an adopter arriving after it is not stopped here.
        if token_state.get("claim") and _claim_adopted(token_state.get("identity"), token_state["claim"]):
            raise _ClaimAdopted()
        late = _final_unproven()
        if late and foreign_merge:
            raise CommitRefused(_FOREIGN_MERGE_OPEN)
        if late:
            raise _UnrecordedWrites(late)
        from coordinator_core.ops.workflow_fire.finalizer import authorize_product
        authorize_product(root, commit_set, commit_deleted, reviewed_bytes,
                          host_metadata={'owned-landable-artifacts': art_present,
                                         'terminal-receipts': receipt_paths,
                                         'bookkeeping-record': [bookkeeping_path]},
                          supplied_blobs=settled_blobs, merging=merge_plan is not None, untracked=untrack_paths)
        from coordinator_core.ops.dispatch_emit import land_intent

        land_intent.mark(
            land_intent.PHASE_COMMITTING,
            **_committing_evidence(
                root, run_base, sibling_run_id, commit_set, commit_deleted, settled_blobs,
                {k: v for k, v in expected.items() if k in merge_keep} if merge_plan is not None else expected,
            ),
            unlanded_product=_own_product_unlanded(
                (declared_writes or measured_carries) | set(refire_union.paths), {*commit_set, *commit_deleted, *untrack_paths}, changed - ignored,
            ),
        )
        try:
            return commit_paths(
                root, commit_set, message, deleted_paths=commit_deleted, untracked_paths=untrack_paths,
                supplied_blobs=settled_blobs or None,
                expected_content_sha256=(
                    {k: v for k, v in expected.items() if k in merge_keep and k not in settled_blobs}
                    if merge_plan is not None else {k: v for k, v in expected.items() if k not in settled_blobs}
                ) or None,
                finish_merge=merge_plan is not None,
                allow_empty=params.get("allow_empty") is True or ((anchor_only or request.review_only or fixes_anchor) and review_trailed),
                blob_fallback=lambda ps: hash_worktree_blobs_via_spawn(ps, cwd=root),
            )
        except CommitRefused as lost_exc:
            if is_ref_moved(lost_exc):
                return lost_exc
            raise

    # Receipt files are run-unique, so no peer commit can have touched them.
    own_receipts = set(receipt_paths)
    overlap_paths = [p for p in [*commit_set, *commit_deleted] if p not in own_receipts]
    drift_moved = False
    own_moved = False
    while True:
        try:
            outcome, overlap = retry_ref_moved(
                root, overlap_paths, _attempt, lambda r: isinstance(r, CommitRefused)
            )
            if isinstance(outcome, CommitRefused):
                if overlap == "ref-moved-overlap":
                    _remove(root, receipt_paths)
                    return _error(f"{outcome} {_OVERLAP_REMEDY}", refused=overlap)
                raise outcome
            break
        except _UnrecordedWrites as exc:
            from coordinator_core.ops.dispatch_emit import hand_edit_record

            _remove(root, receipt_paths)
            _reap_measured_export(root, measured_run)
            staged = {p: data for p, data in _staged_bytes().items() if p in exc.paths}
            if staged:
                hand_edit_record.offer_blobs(record_dir(root, proof_run), {p: settled_blobs[p] for p in staged})
            return _error(
                "landing refused: " + write_proof.remedy(root, proof_run, exc.paths, refire_union, landing=staged),
                refused=NO_RECORD_OF_A_WRITE, unlanded_paths=sorted(exc.paths),
            )
        except _ClaimAdopted:
            return _error(
                "the run token claim was adopted by a later call past this call's op budget; "
                "this call committed nothing",
                refused="run-token-adopted",
            )
        except BlobDriftRefused as exc:
            drift = [
                {"path": d.path, "basis": d.basis, "expected": d.expected, "actual": d.actual} for d in exc.drift
            ]
            real_drift = [d["path"] for d in drift]
            if not own_moved and session_id is not None and expected:
                # An executor's Write/Edit reaches no session ledger: the newest session event is its
                # pre-run read. Paths whose bytes are the run's reviewed, ledgered or recorded blobs
                # are the run's own; the expectation moves to them once, foreign bytes keep refusing.
                from coordinator_core.ops.dispatch_emit.own_drift import _own_drift_actuals, _own_record_dir

                own_moved = True
                own_now = _own_drift_actuals(
                    root, ask_run_dir, drift, declared, session_id, None, reviewed_bytes,
                    _own_record_dir(root, art_run_id, ask_run_dir), sibling_run_id,
                )
                later = set(_printed_after_measure(root, measured_run, real_drift))
                own_now = {**own_now, **{d["path"]: d["actual"] for d in drift if d["path"] in later}}
                if own_now:
                    expected = {**expected, **own_now}
                    continue
            if not drift_moved:
                from coordinator_core.ops.dispatch_emit.comment_only_drift import tolerated_drift

                # A comment-only edit after the review read the bytes is not a different reviewed
                # product: the expectation moves once and the drift rides a trailer.
                tolerated, real = tolerated_drift(
                    root, inline_review.get("prep_sidecar"), drift, untrusted_paths=[*commit_set, *commit_deleted]
                )
                if tolerated and not real:
                    expected = {**expected, **{t["path"]: t["actual"] for t in tolerated}}
                    message = message.rstrip("\n") + "\n" + "\n".join(
                        f"Comment-Only-Drift: {t['path']} {t['expected'][:12]}->{t['actual'][:12]}" for t in tolerated
                    ) + "\n"
                    drift_moved = True
                    continue
                real_drift = real or real_drift
            _remove(root, receipt_paths)
            return _error(
                blob_drift_remedy(
                    str(exc), root, sibling_run_id, contract.OP_NAME, params.get("task_output_path"), real_drift,
                ),
                refused="blob-drift",
                blob_drift=drift,
            )
        except NothingToCommit as exc:
            _remove(root, receipt_paths)
            return _error(str(exc), nothing_to_commit=True)
        except IndexStaleAfterCommit as exc:
            if exc.outcome is None:
                return _error(f"{exc} (the commit landed; resolve its sha with `git log -1`)")
            outcome = exc.outcome
            index_stale = list(exc.paths)
            from coordinator_core.git.commit import _reset_index_paths

            if _reset_index_paths(root, index_stale):
                index_stale = []
            break
        except CommitRefused as exc:
            _remove(root, receipt_paths)
            return _error(str(exc), refused="commit")
        except Exception as exc:  # noqa: BLE001 -- an unreadable index or ref is a refusal, nothing landed
            _remove(root, receipt_paths)
            return _error(f"{type(exc).__name__}: {exc}", refused="commit")

    sha = outcome.sha
    from coordinator_core.ops.dispatch_emit import land_intent

    land_intent.mark(land_intent.PHASE_COMMITTED, sha)
    _reap_measured_export(root, measured_run)
    review_gap: list = []
    declared_left: dict = {}
    gap_dirty: set = set()
    reply_left_rows: list = []
    review_code = list(manifest.review_code_paths) if manifest is not None else []
    subject_paths = _subject_product_paths(contributing, manifest)
    gap_literals = list(dict.fromkeys([*review_code, *sorted(declared_writes), *sorted(subject_paths)]))
    if gap_literals:
        try:
            gap_changed, gap_ignored, _gap_head = _dirty_among(root, gap_literals)
            from coordinator_core.ops.dispatch_emit import write_proof

            gap_dirty = gap_changed - gap_ignored
            # a shared file this commit carries stays dirty with a sibling's recorded lines; the run's own are landed
            gap_dirty -= write_proof.peer_only_remainders(root, str(sibling_run_id or rid), gap_dirty & set(paths))
            review_gap = sorted(p for p in gap_dirty if p in set(review_code))
            declared_left = {
                p: "declared write left dirty after the commit, neither landed nor withheld"
                for p in sorted(gap_dirty)
                if (p in declared_writes or p in subject_paths) and p not in set(review_code) and p not in named_out
                and not (p in halted_clear and p in settled_stage)  # the holder's hunks stay by design
            }
        except Exception:  # noqa: BLE001 -- the commit stands; an unreadable store reports no gap
            review_gap = []
            declared_left = {}
            gap_dirty = set()
    review_gap = sorted({*review_gap, *declared_left})
    if review_gap:
        ledger_met = None
        credited_ids = []
        withheld_product = sorted({*withheld_product, *review_gap})
        left_rows = _subject_rows_left(contributing, manifest, review_gap, unlanded)
        for row, p, reason in left_rows:
            unlanded.append((row, p, reason))
            stranded.setdefault(row, [])
            if p not in stranded[row]:
                stranded[row].append(p)
        if left_rows:
            unlanded_rows = {row for row, _p, _r in unlanded}
            reply_left_rows = sorted({row for row, _p, _r in left_rows})
            _downgrade_ledger(rewrite_note=False)
    merge_artifacts_reply: Optional[dict] = None
    if merge_plan is not None:
        merge_owner.clear(root)
        merge_artifacts_reply = _land_merge_artifacts(root, merge_artifacts, message, sha)
    _exclude_withheld()
    token_state["landed"] = True
    criterion = inline_review.get("criterion")
    criterion_record_error = None
    if isinstance(criterion, dict) and criterion.get("status"):
        if (unlanded_rows or review_gap) and criterion["status"] != "not_met":
            criterion = {
                **criterion, "status": "not_met", "authored_by": "engine:landing",
                "reason": "declared work remained unlanded or unreviewed",
                "judge_at_landing": criterion, "unlanded_rows": sorted(unlanded_rows),
                "review_gap": review_gap,
            }
        # The landed-stage writer supplies a missing-judge fallback. Save the actual
        # decision first, in the manifest's record even when a sibling run is credited.
        outcome_id = ask_run_dir.name if ask_run_dir is not None else sibling_run_id
        try:
            if safe_id(outcome_id) and record_dir(root, outcome_id).is_dir():
                previous = read_run_outcome(root, outcome_id) or {}
                write_run_outcome(root, outcome_id, {
                    **previous, "inline_review": {**inline_review, "criterion": criterion},
                })
        except (OSError, ValueError) as exc:
            criterion_record_error = str(exc)
    if ask_run_dir is not None and not incomplete and not review_gap:
        from coordinator_core.ops.dispatch_emit.ask_contract import stamp_run_stage_at

        stamp_run_stage_at(ask_run_dir, "landed", warp_run=sibling_run_id)
    _settle_token(token_state, landed=True, receipt={"sha": sha, "rows": credited_ids, "paths": list(paths)})
    if sibling_run_id:
        try:
            from coordinator_core.ops.dispatch_emit import halted_withheld_index

            halted_withheld_index.record_declared(root, sibling_run_id, [])
        except Exception:  # noqa: BLE001 -- the commit stands
            pass
    if applies:
        from coordinator_core.ops.dispatch_emit.run_close import kind_presets, sibling_release

        siblings = None
        try:
            siblings = sibling_release(root, sibling_run_id, sha)
        except Exception:  # noqa: BLE001 -- the commit stands
            pass
    else:
        siblings = None
    origin_landed: list = []
    if request.plan_path:
        from coordinator_core.ops.dispatch_emit import halted_hold_release

        # Never raises: the commit stands whatever the marker rewrite does.
        origin_landed = halted_hold_release.mark_plan_origins_landed(
            root, request.plan_path, sha, list(paths), exclude_run=sibling_run_id,
        )

    halted_auto_landed = (
        _record_halted_auto_landed(root, art_run_id or sibling_run_id, sha, session_id)
        if auto_landed_holders else None
    )

    # ---- the reply
    reply: dict = {
        "committed": True, "sha": sha, "error": None, "refused": None,
        "receipts": receipt_paths,
        "review_stamp": "deferred", "plan_status": "deferred", "sizing_shipped": None,
    }
    from coordinator_core.git.commit import sync_report

    reply.update(sync_report(outcome))
    reply["holds"] = landing_contents["holds"]
    # `declared_left` is read after the commit, so it reaches the reply only; the commit message names `landing_contents["left_out"]`.
    reply["left_out"] = {
        **landing_contents["left_out"],
        **{p: why for p, why in declared_left.items() if _hcc._is_code(p)},
    }
    reply["rows_left"] = landing_contents["rows_left"]
    if script_source == "receipt":
        reply["script_source"] = script_source
    if merge_artifacts_reply is not None:
        reply["merge_parent"] = outcome.merge_parent
        reply["merge_artifacts"] = merge_artifacts_reply
        refused = [*reply.get("worktree_sync_refused", ()), *merge_artifacts_reply.get("worktree_sync_refused", ())]
        if refused:
            reply.update(worktree_sync_refused=list(dict.fromkeys(refused)), sync_incomplete=True)
    if reach_summary:
        reply["reach_claims"] = reach_summary
    if shipped_summary:
        reply["shipped_claims"] = shipped_summary
    if test_count_summary:
        reply["test_counts"] = test_count_summary
    if claim_provenance:
        reply["provenance"] = _li_claims.provenance_entries(claim_provenance)
    if needed_carried:
        reply["needed_path_carried"] = needed_carried
    if deleted_notes:
        reply["targeted_tests_note"] = "; ".join(deleted_notes)
    if base_red_evidence or leak_advisory:
        reply["advisory"] = [
            {"path": n, "reason": "failing-at-base", "detail": "; ".join(map(str, ev))}
            for n, ev in sorted(base_red_evidence.items())
        ] + list(leak_advisory)
    reply.update(_fence_reply(fence))
    reply.update(_peer_held_left(peer_held))
    if new_red_gate:
        reply["new_red_gate"] = {k: v for k, v in new_red_gate.items() if k != "targets_run"}
    if co_kept:
        reply["co_kept"] = co_kept
    if reach_dirt_foreign:
        reply["reach_dirt_foreign"] = reach_dirt_foreign
        if reach_dirt_overlay:
            reply["clean_overlay_verify"] = reach_dirt_overlay
    expanded = sorted(
        p for p in paths
        if p in measured_carries and p not in inherited and (p in footprint_breach or p not in owner)
    )
    if expanded:
        reply["scope_expanded"] = expanded
    if withheld_product:
        reply[shared_path_landing.LEDGER_WITHHELD_PRODUCT] = withheld_product
        reply["exit_criterion_not_stamped"] = (
            f"ledger rows not reported met: commit omits changed file(s) {withheld_product}"[:_UNDONE_CAP]
        )
    reply.update(recovery_reply)
    if reply_left_rows:
        reply["rows_unlanded"] = {row: sorted(stranded.get(row, [])) for row in reply_left_rows}
        reply["ok"] = False
        left_error = (
            "subject-named row(s) " + ", ".join(reply_left_rows)
            + " have declared writes still dirty after the commit"
        )
        reply["error"] = f"{left_error}; {reply['error']}" if reply.get("error") else left_error
    landed_now_set = {*paths, *deleted, *untrack_paths}
    foreign_named = {p: why for p, why in withhold_reason.items() if p not in landed_now_set}
    foreign_named.update({
        p: f"withheld by {holder}" for p, (_h, holder, partial) in halted_clear.items()
        if partial and p in settled_stage
    })
    if declared_left or foreign_named or tests_without_source:
        reply["withheld"] = {
            **(reply.get("withheld") or {}), **foreign_named, **tests_without_source, **declared_left,
        }
    reply[contract.REPLY_CREDITED_CHUNKS] = sorted(set(credited_ids) & (set(regraded) | {c.id for c in credited_absent}))
    from coordinator_core.ops.dispatch_emit import hand_edit_record

    unproven_left = _unproven_left(unproven, withhold_reason)
    if unproven_left:
        # invariant: named before the remedy is built, so a failing remedy never reads as a complete landing.
        reply["unlanded_paths"] = unproven_left
    hand_edit_record.add_note(
        reply, None, lambda: _unproven_keys(root, proof_run, unproven, withhold_reason, union=refire_union),
    )
    hand_edit_record.add_note(
        reply, "shell_overlaps", lambda: hand_edit_record.overlap_notes(root, proof_run, paths),
    )
    if any(p in landed_now_set for p in created_in_folder):
        reply["created_in_folder"] = sorted(p for p in created_in_folder if p in landed_now_set)
    if by_claim & landed_now_set:
        reply["landed_by_claim"] = sorted(by_claim & landed_now_set)
    split = [p for p in settled_blobs if p in refire_union.paths]
    if split:
        from coordinator_core.ops.dispatch_emit.refire_own_delta_union import unrecorded_listing

        hand_edit_record.add_note(
            reply, "unlanded_lines",
            lambda: unrecorded_listing(root, refire_union, measured_run, split, limit=20).strip(),
        )
    if catalog_held:
        reply["withheld"] = {**(reply.get("withheld") or {}), **catalog_held}
    if catalog_partial:
        reply["catalog_excluded"] = catalog_partial
    if union_refused:
        reply["withheld"] = {**(reply.get("withheld") or {}), **{p: r for p, r in union_refused.items() if p not in set(paths)}}
    if recorded_changed:
        landed_now = set(paths)
        stale_reviewed = {p: r for p, r in recorded_reason.items() if r == CHANGED_AFTER_REVIEW}
        if stale_reviewed:
            reply["withheld"] = {**(reply.get("withheld") or {}), **stale_reviewed}
        reply["resume_recorded"] = {
            "landed": sorted(p for p in recorded_changed if p in landed_now),
            "withheld": dict(sorted(recorded_reason.items())),
        }
    from coordinator_core.ops.dispatch_emit.emission_receipt import stamp_landed

    stamp_landed(script, sha)
    if index_stale:
        reply["index_stale"] = sorted(index_stale)
    if siblings is not None:
        reply["siblings"] = siblings
    if origin_landed:
        reply["origin_landed"] = origin_landed
    if halted_auto_landed is not None:
        reply["halted_auto_landed"] = {"holders": auto_landed_holders, **halted_auto_landed}
    if isinstance(criterion, dict) and criterion.get("status"):
        reply["criterion_status"] = criterion["status"]
    from coordinator_core.ops.dispatch_emit.completion_gate import engine_run_summary

    if engine_run_summary(engine_run):
        reply["engine_falsifier"] = engine_run_summary(engine_run)
    if criterion_record_error is not None:
        reply["criterion_record_error"] = criterion_record_error
    if ledger_partial:
        reply["ledger_partial"] = ledger_partial
    if ledger_advisory:
        reply["ledger_advisory"] = ledger_advisory
    if declared_write_advisory:
        reply["declared_write_unattributed"] = declared_write_advisory
    if ledger is not None and ledger.sizing_rel and ledger.post_landing and not withheld_product:
        still_owed = {o["id"] for o in requirements_ledger.post_landing_owed(ledger, sha, params.get("ledger_verdict"))}
        # Only the rulings that end a post-landing row; every other row was written, or refused, above.
        ruled = [
            r for r in requirements_ledger.normalize_verdict(params.get("ledger_verdict") or {}).get("items") or []
            if isinstance(r, dict) and r.get("id") in set(ledger.post_landing) - still_owed
        ]
        try:
            requirements_ledger.apply_verdict(root, ledger.sizing_rel, {"items": ruled}, run_id=art_run_id, sha=sha)
        except Exception as exc:  # noqa: BLE001 -- the commit stands; the owed record is reported unwritten
            reply["requirements_writeback_error"] = str(exc)
        proof_served = {reg for p in _post_landing_rows(plan_text) for reg in p["register_rows"]}
        owed_gate_proofs = [
            *owed_gate_proofs,
            *(
                {
                    "id": owed["id"],
                    "recheck": "coordinator-invoke ledger.post_serve_verdict "
                    + json.dumps({"sizing": ledger.sizing_rel, "row_id": owed["id"], "sha": sha}),
                }
                for owed in requirements_ledger.post_landing_owed(ledger, sha, params.get("ledger_verdict"))
                if owed["id"] not in proof_served
            ),
        ]
    owed_landing = record_owed_post_landing(root, art_run_id, request.plan_path, plan_text, sha, owed_gate_proofs)
    if owed_landing:
        reply["owed_post_landing"] = owed_landing
    record_post_commit_observations(
        root, art_run_id, request.plan_path, params.get("ledger_verdict"), sha,
        skip_ids={f"{i['row']}-post-land-proof" for i in owed_landing},
    )
    post_land_tests = _post_land_scoped_tests(root, art_run_id, request.plan_path, sha, paths)
    if post_land_tests:
        reply["post_land_scoped_tests"] = post_land_tests
    if ledger_departures:
        reply["ledger_departures"] = ledger_departures
    if halted_hold_advisory:
        reply["halted_hold_advisory"] = halted_hold_advisory
    if abs_path_advisory:
        reply["abs_path_advisory"] = abs_path_advisory
    if scratch_input_advisory:
        reply["scratch_input_advisory"] = scratch_input_advisory
    if dependent_hunks_landed:
        reply["dependent_hunks_landed"] = dependent_hunks_landed
    if excluded_unmeasured:
        reply["excluded_unmeasured"] = excluded_unmeasured
    if objective_gate is not None:
        reply["objective_gate"] = {k: objective_gate[k] for k in ("outcome", "exit_reason", "unmet_axes", "summary")}
    reasons = _incomplete_reasons(
        incomplete, held_now, _held_reasons(params), withheld_by_gate, blockers, regraded, unlanded,
        artifact_refusals,
    )
    if reasons:
        reply["incomplete_reasons"] = reasons
    if stranded or reasons:
        plan_arg = request.plan_path or params.get("plan_path") or "<plan>"
        run_text = params.get("task_output_path") or "<run-output-file>"
        command = f"emit-dispatch-workflow --plan {plan_arg} --only-incomplete {run_text}"
        reply["next"] = (
            f"stranded files for {', '.join(sorted(stranded))}: keep them in tree, re-emit with {command}"
            if stranded else f"re-emit the incomplete rows with {command}"
        )
    if landable_artifacts is not None:
        landed_now = set(paths) | set(deleted)
        withheld_art = {**(dict(art_landable.withheld) if art_landable else {}), **art_withheld, **art_dropped}
        withheld_art.update(process_withheld)
        reply["run_artifacts"] = {
            "landed": sorted(p for p in landable_artifacts.paths() if p in landed_now),
            "withheld": dict(sorted({**withheld_art, **foreign_named}.items())),
        }
        if reread_artifacts:
            reply["run_artifacts"]["reread"] = reread_artifacts
        artifact_paths = set(landable_artifacts.paths())
        still = [p for p in changed if p in artifact_paths and p not in recovery_paths]
        residue = run_artifacts.residue(landable_artifacts, still, landed_now, withheld_art)
        if residue:
            reply["run_artifact_residue"] = residue
            reply["error"] = (
                "run artifact(s) still dirty after the landing: "
                + ", ".join(f"{p} ({cls})" for p, cls in residue.items())
            )

    from coordinator_core.ops.dispatch_emit.product_residue import declared_product_residue

    product_residue = declared_product_residue(
        {p for p in declared_writes if p not in named_out and not (p in halted_clear and p in settled_stage)},
        gap_dirty, set(paths) | set(deleted),
    )
    if product_residue:
        reply["product_residue"] = product_residue
        reply["ok"] = False
        product_error = "declared product write(s) still dirty after the landing: " + ", ".join(product_residue)
        reply["error"] = f"{product_error}; {reply['error']}" if reply.get("error") else product_error

    from coordinator_core.git import residue_classes

    reply.update(residue_classes.dirty_engine_residue(
        root,
        exclude=set(paths) | set(deleted) | set(recovery_paths)
        | (set(landable_artifacts.paths()) if landable_artifacts is not None else set()),
    ))

    outside_now = sorted(p for p in measured_carries if p not in landed_now_set)
    dirty_now: Optional[set] = None
    if outside_now:
        try:
            changed_now, ignored_now, _h = _dirty_among(root, outside_now)
            dirty_now = changed_now - ignored_now
        except Exception:  # noqa: BLE001 -- an unreadable store keeps every outside path reported
            dirty_now = None
    try:
        partial_now = _partial_hunks(
            root, measured, [p for p in _measured_strs(measured, "paths") if p in paths], sha, run_baseline,
        )
    except Exception:  # noqa: BLE001 -- the commit stands; no hunk split reports path-grain coverage
        partial_now = {}
    coverage = _land_coverage(
        measured_carries, landed_now_set, reply.get("withheld") or {}, request.plan_path, sibling_run_id,
        dirty=dirty_now, partial=partial_now,
    )
    if live_path_held:
        reply["ledger_unmet"] = dict(live_path_held)
    if coverage:
        reply.update(coverage)
        zero_hunk = {p for p, h in (coverage.get("partial_hunks") or {}).items() if not (h.get("landed") or 0)}
        if zero_hunk:
            owned = _subject_owned(contributing, manifest)
            zero_rows: dict = {}
            for row, own in sorted(owned.items()):
                hit = sorted(zero_hunk & own)
                if hit:
                    zero_rows[row] = hit
            if zero_rows:
                reply["rows_unlanded"] = {**(reply.get("rows_unlanded") or {}), **zero_rows}
                reply["ok"] = False
        if manifest is not None and isinstance(params.get("ledger_verdict"), dict):
            from coordinator_core.ops.dispatch_emit import terminal_commit_ledger as _tcl

            unmet_verdict, unmet = _tcl.withheld_evidence_unmet(
                params["ledger_verdict"], coverage["withheld_reasons"],
                {r.id: tuple(r.writes) for r in manifest.rows}, {r.id: tuple(r.register_rows) for r in manifest.rows},
            )
            if unmet:
                reply["ledger_unmet"] = {**live_path_held, **unmet}
                reply["exit_criterion_not_stamped"] = (
                    f"ledger rows not reported met: evidence path withheld ({', '.join(sorted(unmet))})"
                )[:_UNDONE_CAP]
                if ledger_met:
                    met_ids = _ledger_met_ids(unmet_verdict)
                    ledger_met = ("ledger-met: " + ", ".join(met_ids))[:_UNDONE_CAP] if met_ids else None

    own_writes = (declared_writes or measured_carries) | set(refire_union.paths)
    if own_writes:
        dirty_own = gap_dirty if declared_writes else dirty_now
        no_product = _own_product_unlanded(
            own_writes, landed_now_set, None if dirty_own is None else dirty_own | landed_now_set,
        )
        if no_product:
            reply = _not_landed_product(reply, sha, sorted(landed_now_set), no_product)

    # ---- the close job
    if applies:
        presets = kind_presets(kind, plan_governs=plan_governs)
        review_record = bookkeeping_path if (bookkeeping_path and (root / bookkeeping_path).is_file()) else None
        if review_record is None and record_abs is not None:
            try:
                review_record = record_abs.relative_to(root).as_posix()
            except ValueError:
                review_record = None
        halt_sha = (params.get(TERMINAL_RESUME_LEDGER_PARAM) or {}).get("halt_sha")
        inputs: dict = {"credited_rows": credited_ids}
        if isinstance(halt_sha, str) and _SHA40.fullmatch(halt_sha):
            inputs["resume_halt_sha"] = halt_sha
        if review_record:
            inputs["review_record"] = review_record
        if ledger_met:
            inputs["ledger_met"] = ledger_met
        if ledger is not None:
            inputs["ledger_judged"] = [str(i.id) for i in ledger.items]
        unfinished = sorted(incomplete | unlanded_rows | held_ids)
        if unfinished:
            inputs["incomplete"] = unfinished
        if unlanded_rows:
            inputs["unlanded"] = sorted(unlanded_rows)
            inputs["unlanded_paths"] = {
                row: sorted({p for r, p, _reason in unlanded if r == row}) for row in sorted(unlanded_rows)
            }
        if request.review_only and request.review_open_rows and request.review_run_base:
            inputs["review_only"] = {
                "open_rows": list(request.review_open_rows), "run_base": request.review_run_base,
                "rows": [{"id": c.id, "paths": list(c.paths)} for c in request.chunks if c.id in set(request.review_open_rows)],
            }
        inputs["landed_paths"] = sorted({*paths, *deleted})
        from coordinator_core.ops.dispatch_emit.completion_gate import recorded_engine_run

        if "plan-reconciliation" not in presets and recorded_engine_run({"criterion": criterion}) is None:
            job_engine = engine_run
            if job_engine is None:
                from coordinator_core.ops.dispatch_emit.engine_falsifier import apply_engine_verdict

                job_engine = apply_engine_verdict(
                    root, engine_run_id, request.plan_path, {"criterion": {}},
                    _close_kind(plan_text) == ("xs-s-run", False),
                )
            inputs["engine_run"] = job_engine
        blocked_rows: list = []
        if sibling_run_id and request.plan_path:
            try:
                from coordinator_core.ops.dispatch_emit.sibling_blockers import sibling_blockers

                blocked_rows = sibling_blockers(root, sibling_run_id, request.plan_path)
            except Exception:  # noqa: BLE001 -- the commit stands
                blocked_rows = []
        if blocked_rows:
            inputs["sibling_blocked"] = blocked_rows
        from coordinator_core.ops.dispatch_emit.run_close import own_close_key

        ctx = {
            "key": own_close_key(sibling_run_id, PurePosixPath(script_path.replace("\\", "/")).stem),
            "sibling_run_id": sibling_run_id,
            "presets": presets, "plan_rel": request.plan_path, "session_id": session_id, "sha": sha,
            "review_receipt": review_record, "run_base_sha": _close_job_run_base(root, run_base, sibling_run_id),
            "criterion": criterion if isinstance(criterion, dict) else None,
            "falsifier_broken": _falsifier_broken_tells(params.get("falsifier_broken"), request.plan_path),
            "inputs": inputs,
        }
        try:
            legs = _close_job(root, ctx)
        except Exception as exc:  # noqa: BLE001 -- the commit stands; the legs read as failed
            legs = {}
            reply["close"] = None
            reply["error"] = reply.get("error") or f"close job not started: {type(exc).__name__}: {exc}"
        if legs or "close" not in reply:
            legs.setdefault("review", _leg("queued", "queued by the review-stamp leg"))
            from coordinator_core.ops.dispatch_emit.run_close import build_close_block, receipt_inputs, with_validation
            from coordinator_core.session.record_homes import home_dir

            sizing_rel = _cited_sizing(root, request.plan_path)
            sizing_text = _read_rel(root, sizing_rel) if sizing_rel else None
            arm, tshirt = receipt_inputs(sizing_text)
            reply["close"] = build_close_block(
                ctx["key"], True, legs, None, kind=kind, parts=_close_parts_of(sizing_text, ledger_met),
                run_dir=Path(home_dir(str(root), "warp")) / sibling_run_id if sibling_run_id else None,
                arm=arm, tshirt=tshirt,
            )
            if siblings is not None:
                reply["close"]["siblings"] = siblings
            if blocked_rows and isinstance(reply["close"], dict):
                close_siblings = dict(reply["close"].get("siblings") or {})
                close_siblings["blocked_rows"] = blocked_rows
                reply["close"]["siblings"] = close_siblings
            with_validation(reply["close"], sizing_text, root, test_run_id=sibling_run_id)
    if land_ref_flag is not None:
        reply["land_ref"] = land_ref_flag
    return reply


#: Run bookkeeping: a commit of these alone carries none of the run's product.
def _bookkeeping_prefixes() -> tuple:
    from coordinator_core.session.record_homes import home_rel

    return (home_rel("sizings") + "/", home_rel("warp") + "/", "scratch/warp/", "docs/delivery/", "docs/plans/")


#: Reason for a measured, still-dirty path no landing leg named: the gap is reported, never blank.
UNATTRIBUTED_LEFT_REASON = "left out of the commit; no landing leg recorded a reason"


def _land_coverage(
    measured: Iterable[str], landed: set, withheld: Mapping, plan_path: Optional[str], run_id: Optional[str],
    dirty: Optional[set] = None, partial: Optional[Mapping[str, dict]] = None,
) -> Optional[dict]:
    """Reply fields typing a commit that carries less than the run's measured code, else None.

    `landed_no_code`: the commit holds none of the measured non-bookkeeping paths. `partial`: it holds
    some. A measured path outside the commit that is not in `dirty` (when given) is clean and already at
    HEAD: it counts as landed-at-base, listed in `landed_at_base`, never as left out. Every path left out
    carries its cause in `withheld_reasons`. `partial` maps a path the commit carries to its
    `split_landed_hunks` result: one with `left > 0` is left out too, reason naming the left hunks, and
    is listed in `partial_hunks`; it counts as carried only when `landed > 0`, so a split landing zero
    hunks counts as not carried and every such path yields `landed_no_code`. Reads data the land already loaded; spawns nothing."""
    plan = (plan_path or "").replace("\\", "/")
    code = sorted(
        p for p in set(measured)
        if p != plan and not p.startswith(_bookkeeping_prefixes())
    )
    outside = [p for p in code if p not in landed]
    at_base = [p for p in outside if dirty is not None and p not in dirty]
    out_left = [p for p in outside if p not in at_base]
    hunks = {
        p: dict(r) for p, r in (partial or {}).items()
        if p in code and p in landed and isinstance(r, Mapping) and (r.get("left") or 0) > 0
    }
    left = sorted({*out_left, *hunks})
    if not left:
        return None
    named = {}
    for p in left:
        if p in hunks:
            h = hunks[p]
            named[p] = (
                f"partially landed: {h['left']} of {(h.get('landed') or 0) + h['left']} hunk(s) left out "
                f"({', '.join(h.get('left_hunks') or [])})"
            )
        else:
            named[p] = str(withheld.get(p) or UNATTRIBUTED_LEFT_REASON)
    zero_landed = {p for p, h in hunks.items() if not (h.get("landed") or 0)}
    carried_count = len(code) - len(out_left) - len(zero_landed)
    none_landed = carried_count == 0
    outcome = land_leg_record.OUTCOME_LANDED_NO_CODE if none_landed else land_leg_record.OUTCOME_PARTIAL
    out = {
        "land_outcome": outcome, "withheld_code": named, "withheld_reasons": dict(named),
        "error": f"{outcome}: commit carries {carried_count} of {len(code)} measured code path(s); "
                 f"withheld: {', '.join(f'{p} ({r})' for p, r in named.items())}"[:_UNDONE_CAP],
        "next_action": {
            "op": "dispatch.record_halted_run_landed", "params": {"run_id": run_id},
            "after": "hand-land the withheld paths, or refire the run",
        },
    }
    if hunks:
        out["partial_hunks"] = hunks
    if at_base:
        out["landed_at_base"] = at_base
    if none_landed:
        out["ok"] = False
    return out


def _partial_hunks(
    root: Path, measured: Optional[Mapping], carried: Iterable[str], sha: str, baseline: Optional[Mapping],
) -> dict:
    """Path -> `split_landed_hunks` for each of `carried` whose committed blob at `sha` differs from the
    measured blob. Base is the run's write baseline, else the commit's first parent. A path with a side
    that cannot be read is skipped, never guessed. Reads objects in-process; spawns nothing."""
    blobs = measured.get("blobs") if isinstance(measured, Mapping) and not measured.get("unreadable") else None
    if not isinstance(blobs, Mapping) or not sha:
        return {}
    from coordinator_core.git import git_objects
    from coordinator_core.git.commit_walk import commit_meta
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.rollback_check import ABSENT, _blob_at_commit
    from coordinator_core.ops.dispatch_emit.hunk_coverage import split_landed_hunks

    common = resolve_git_common_dir(root)
    meta = commit_meta(common, sha)
    parents = (meta or {}).get("parents") or []

    def read(blob: object) -> Optional[bytes]:
        if not isinstance(blob, str):
            return None
        obj = git_objects.read_object(common, blob)
        return None if obj is None else obj[1]

    out: dict = {}
    for p in sorted(set(carried)):
        measured_blob = blobs.get(p)
        try:
            committed_blob = _blob_at_commit(common, sha, p)
            if not isinstance(measured_blob, str) or not isinstance(committed_blob, str):
                continue
            if committed_blob == measured_blob:
                continue
            base_blob = (baseline or {}).get(p)
            if base_blob:
                base = read(base_blob)
            else:
                parent_blob = _blob_at_commit(common, parents[0], p) if parents else None
                base = b"" if parent_blob is ABSENT else read(parent_blob)
            measured_bytes, committed_bytes = read(measured_blob), read(committed_blob)
            if base is None or measured_bytes is None or committed_bytes is None:
                continue
            out[p] = split_landed_hunks(base, measured_bytes, committed_bytes)
        except Exception:  # noqa: BLE001 -- an unreadable side reports no split for the path
            continue
    return out


def _close_parts_of(sizing_text: Optional[str], ledger_met: Optional[str] = None):
    """The run's `Close` read off the register of the plan's cited sizing text and the ledger's met
    observation; no sizing means no parts."""
    from coordinator_core.ops.dispatch_emit.run_close_parts import close_from_sizing_text

    return close_from_sizing_text(sizing_text, ledger_met)


def _falsifier_broken_tells(marks: object, plan_path: Optional[str]) -> Optional[list]:
    """The fired tells when the run's pre-dispatch review called ``plan_path``'s falsifier BROKEN,
    else None. Plans match as repo-relative POSIX paths."""
    if not plan_path or not isinstance(marks, list):
        return None

    def norm(p: str) -> str:
        p = p.replace("\\", "/")
        return p[2:] if p.startswith("./") else p

    want = norm(plan_path)
    for mark in marks:
        key = mark.get("plan") if isinstance(mark, dict) else None
        tells = mark.get("tells") if isinstance(mark, dict) else None
        if isinstance(key, str) and norm(key) == want:
            return [str(t) for t in tells] if isinstance(tells, list) else []
    return None


def _incomplete_reasons(
    incomplete: set, held: set, held_text: dict, withheld_by_gate: dict, blockers: dict, regraded: dict,
    unlanded: list, artifact_refusals: Optional[dict] = None,
) -> dict:
    """``{row id: why}`` for every row still open after the landing."""
    reasons: dict = {}
    for cid in sorted(set(incomplete) | set(held)):
        if cid in held:
            reasons[cid] = f"held: {held_text.get(cid, '')}"
        elif cid in withheld_by_gate:
            reasons[cid] = withheld_by_gate[cid]
        elif artifact_refusals and cid in artifact_refusals:
            reasons[cid] = artifact_refusals[cid]
        elif cid in blockers:
            reasons[cid] = f"executor_partial: {blockers[cid]}" if blockers[cid] else "executor_partial"
        else:
            reasons[cid] = "incomplete_unreported"
    for row, path, reason in unlanded:
        reasons.setdefault(row, f"unlanded: {path} ({reason})")
    return reasons


def _own_evidence_rows(done: list, evidence_path: str) -> set:
    """Ids of DONE chunks whose whole footprint is the evidence sidecar this call changed (an
    incomplete row is never credited by an append, whatever its paths)."""
    return {c.id for c in done if c.paths and set(c.paths) <= {evidence_path}}


def _firings_not_recorded(sidecar: Path, firings: list) -> list:
    """``firings`` minus the rows the sidecar's ``reviews:`` already holds (multiset on the five
    review fields), so a replayed landing appends nothing it already wrote. An unreadable or
    malformed sidecar dedupes nothing."""
    from coordinator_core.ops.dispatch_emit.terminal_commit_stamp import review_rows_not_in_sidecar

    try:
        raw = sidecar.read_text(encoding="utf-8") if sidecar.is_file() else None
    except (OSError, ValueError):
        return list(firings)
    return review_rows_not_in_sidecar(raw, firings)


def _append_evidence(root: Path, plan_path: str, firings: list) -> Optional[tuple]:
    """Append the review rows to the plan's evidence sidecar; ``(path, bytes before, bytes after)``
    when this call changed it. A failed append is not a refusal: the review record still lands."""
    from coordinator_core.lifecycle import main_worktree_root
    from coordinator_core.ops.criterion_evidence import _criterion_evidence_record
    from coordinator_core.session import touch_record

    try:
        if main_worktree_root(root).resolve() != root.resolve():
            return None
        plan_pp = PurePosixPath(plan_path)
        ev_rel = str(plan_pp.with_name(plan_pp.stem + _EVIDENCE_SUFFIX))
        before = touch_record.compute_content_hash(root / ev_rel)
        firings = _firings_not_recorded(root / ev_rel, firings)
        if not firings:
            return None
        written = _criterion_evidence_record({"plan_path": plan_path, "reviews": firings}, repo_root=root)
        if isinstance(written, dict) and written.get("error"):
            return None
        after = touch_record.compute_content_hash(root / ev_rel)
        return (ev_rel, before, after) if after and after != before else None
    except (OSError, ValueError):
        return None


def _stamp_usage(root: Path, run_id: str) -> None:
    """Stamp ``usage.json`` ``as_of: terminal-commit``: ``sibling_hold`` reads it at HEAD as the
    landed marker. The token figures are the close job's."""
    from coordinator_core.session.claimed_write import replace_text

    target = root / RECORD_DIR_ROOT / run_id / _USAGE_FILE
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            body = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            body = None
        body = dict(body) if isinstance(body, dict) else {"unsettled": []}
        body["as_of"] = "terminal-commit"
        replace_text(target, json.dumps(body, indent=2, sort_keys=True) + "\n")
    except OSError:
        return


def _within_handoffs_home(root: Path, artifacts):
    from coordinator_core.ops.dispatch_emit.land_run_halt import within_handoffs_home

    return within_handoffs_home(root, artifacts)


def _sizing_stamp_floor(sizing_name: str) -> str:
    """The lowest run stamp that can bind ``sizing_name``: a sizing file name opens with its creation
    date and a run cannot bind a sizing before it exists, so the stamp may be a day early (zone slack).
    ``""`` (no bound) for a name without a valid date prefix."""
    from datetime import date, timedelta

    m = re.match(r"(\d{4})-(\d{2})-(\d{2})-", sizing_name)
    if m is None:
        return ""
    try:
        day = date(int(m.group(1)), int(m.group(2)), int(m.group(3))) - timedelta(days=1)
    except (ValueError, OverflowError):
        return ""
    return day.strftime("%Y%m%d") + "T000000-000000"


def _superseded(
    root: Path, run_id: str, sizing_rel: str, artifacts, run_token, cap_secs: Optional[float] = None,
) -> tuple:
    """``(superseded run ids, their changed record files)``: dirty record dirs of earlier runs bound to
    ``sizing_rel``. A record-dir listing and the sizing index find the earlier same-sizing dirs (a run with no
    current row has its run.json read, and the row stored); one scoped in-process status
    runs over those only, for a run id that carries a stamp tail; a gap in that status skips the scan.
    Past ``cap_secs`` wall seconds (checked between run.json reads and before the status) it returns
    ``(), set()``; the one status read, once begun, is not interrupted.
    Trap: test_land_run_off_commit_path spies only on the two corpus scans it names, not on this one."""
    import os

    from coordinator_core.ops.dispatch_emit import halted_withheld_index, run_artifacts

    if not re.search(r"\d{8}T\d{6}-[0-9a-f]{6}$", run_id or ""):
        return (), set()
    from coordinator_core.git.scoped_worktree_status import scoped_worktree_status

    stop_at = None if cap_secs is None else land_deadline._now() + cap_secs
    try:
        listing = [e.name for e in os.scandir(root / RECORD_DIR_ROOT) if e.is_dir()]
    except OSError:
        return (), set()
    mine = run_artifacts._STAMP_TAIL.search(run_id).group(0)
    needle = sizing_rel.replace("\\", "/").rsplit("/", 1)[-1].encode("utf-8")
    floor = _sizing_stamp_floor(needle.decode("utf-8", "replace"))
    candidates: list = []
    matched: set = set()
    base = f"{root}{os.sep}{RECORD_DIR_ROOT}{os.sep}"
    rows = halted_withheld_index.sizing_rows(root)
    wanted = run_artifacts._norm_rel(sizing_rel)
    unrowed: list = []
    for n in listing:
        tail = run_artifacts._STAMP_TAIL.search(n)
        if tail is None or tail.group(0) >= mine or tail.group(0) < floor:
            continue
        if stop_at is not None and land_deadline._now() >= stop_at:
            halted_withheld_index.record_sizings(root, unrowed)
            return (), set()
        run_json = f"{base}{n}{os.sep}run.json"
        sig = halted_withheld_index.sizing_sig(run_json)
        if sig is None:
            continue
        row = rows.get(n)
        if row is not None and row[0] == sig:
            if run_artifacts._norm_rel(row[1]) != wanted:
                continue
        else:
            try:
                with open(run_json, "rb") as fh:
                    raw = fh.read()
            except OSError:
                continue
            try:
                bound_to = json.loads(raw).get("sizing_rel")
                unrowed.append((n, sig, bound_to if isinstance(bound_to, str) else ""))
            except (ValueError, AttributeError):
                pass
            if needle not in raw and needle.isascii():
                continue
        matched.add(n)
        candidates.append(f"{RECORD_DIR_ROOT}/{n}/run.json")
    halted_withheld_index.record_sizings(root, unrowed)
    live = (
        {str(r["run_id"]) for r in run_token.held_records_for(root, run_ids=frozenset(matched))} if matched else set()
    )
    bound = run_artifacts.superseded_runs(root, run_id, sizing_rel, candidates, live_run_ids=live)
    if not bound or (stop_at is not None and land_deadline._now() >= stop_at):
        return (), set()
    snap = scoped_worktree_status(root, [], [f"{RECORD_DIR_ROOT}/{n}" for n in bound], [])
    if snap is None:
        return (), set()
    names = run_artifacts.superseded_runs(root, run_id, sizing_rel, snap[0], live_run_ids=live)
    extra = {p for p in snap[0] if any(p.startswith(f"{RECORD_DIR_ROOT}/{n}/") for n in names)}
    return names, extra


def restore_unlaunched_reports(root: Path, run_id: str, request, staged_rows) -> dict[str, str]:
    """Put back the verified set-aside report of each row this run did not launch (stamped ``kept_from`` or
    recorded ``not_run``) whose live report is absent; call before the landing first reads a report. A launched
    row is never restored. Returns ``{row id: refusal text}`` for the archives not accepted ("" keys an
    unreadable record). Never raises."""
    from coordinator_core.ops.dispatch_emit import set_aside_reports as sar

    refused: dict[str, str] = {}
    if request is None:
        return refused
    kept = {r.id: r.kept_from for r in staged_rows if r.kept_from}
    dirs = sar.lineage_dirs(root, run_id, kept.values())
    if not dirs:
        return refused
    try:
        ids = set(sar.not_run(dirs[0]))
    except sar.SetAsideUnreadable as exc:
        ids, refused[""] = set(), str(exc)
    ids.update(kept)
    for chunk in request.chunks:
        if chunk.id not in ids or not chunk.report or (root / chunk.report).is_file():
            continue
        got = sar.restore(root, dirs, chunk.id, chunk.report, kept=chunk.id in kept)
        if got.verdict not in (sar.RESTORED, sar.LIVE) and (got.archive or sar.FILE in got.detail):
            refused[chunk.id] = f"{chunk.id}: set-aside report {got.verdict} ({got.archive or got.detail})"
    return refused


def unexecuted_withholds(
    root: Path, request, staged_rows, inband: Optional[Mapping[str, str]] = None,
    refused: Optional[Mapping[str, str]] = None,
) -> dict:
    """``{path: message}`` for every request chunk's product path while a staged row never ran.

    A row ran when its report file exists (any status) or ``inband`` (``row_returns.inband_reports``) holds its
    reply. Empty when every staged row at or after the earliest executed wave ran, or no staged row did.
    The message also names each unexecuted row's entry in ``refused`` (`restore_unlaunched_reports`).
    """
    from coordinator_core.ops.dispatch_emit import unexecuted_plan_rows as upr

    inband = inband or {}
    ran = [c.id for c in request.chunks if c.id in inband or (c.report and (root / c.report).is_file())]
    read = row_returns.report_reader(lambda rel: _read_text_or_none(root / rel), request.chunks, inband)
    freed = upr.satisfied_blocks(request.chunks, read)
    ids = upr.unexecuted_plan_rows(staged_rows, ran, freed)
    if not ids:
        return {}
    text = upr.message(ids)
    text += "".join(f"; {refused[i]}" for i in ("", *ids) if refused and i in refused)
    return {p: text for c in request.chunks for p in c.paths}


#: The withhold reason code of a product path held back by an unexecuted or halted upstream plan chunk.
UPSTREAM_WITHHOLD_REASON = "upstream-chunk-unexecuted"


def upstream_withholds(root: Path, request) -> dict[str, str]:
    """``{path: message}`` for every request chunk's product path while the run's plan holds an upstream chunk.

    A hold is a declared ``depends_on_plan`` edge whose chunk is not coded (state unexecuted, halted
    or dangling). A plan-frontmatter edge withholds every chunk's paths; a row edge only its own
    chunk's (the hold's ``scope`` is the row id). No plan_path, an unreadable plan or an unparsable edge list adds nothing.
    """
    if not request.plan_path:
        return {}
    from coordinator_core.ops.dispatch_emit.spine_read import upstream_chunk_holds

    try:
        holds = upstream_chunk_holds(root, root / request.plan_path)
    except (OSError, ValueError):
        return {}
    if not holds:
        return {}
    named = "; ".join(
        " ".join(filter(None, (
            "upstream chunk", h["plan"], h.get("chunk") or h.get("status"), "is", h["state"],
            f"(run {h['run']})" if h.get("run") else None,
        )))
        for h in holds
    )
    text = f"{named}: dependent product withheld. Instead: land or re-fire the upstream chunk."
    scopes = {h["scope"] for h in holds}
    return {p: text for c in request.chunks if "plan" in scopes or c.id in scopes for p in c.paths}


def _read_text_or_none(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _withhold_reasons(root: Path, artifacts, record_dir_rel: Optional[str]) -> dict:
    """``{path: reason}`` the EM withheld through ``workflow.revise withhold_paths``, over the run's
    lineage (``run_withhold.lineage_dirs``) and the same-sizing runs it supersedes
    (``artifacts.record_dirs``); the run's own entries win. The run id is the last segment
    of ``record_dir_rel``, else ``artifacts.run_id`` (a plan-launched run has no record dir of its own)."""
    from coordinator_core.ops.dispatch_emit import run_withhold

    run_id = Path(record_dir_rel).name if record_dir_rel else getattr(artifacts, "run_id", None)
    superseded = [root / d for d in reversed(getattr(artifacts, "record_dirs", None) or ())]
    lineage = run_withhold.lineage_dirs(root, run_id) if run_id else []
    return run_withhold.read([*(d for d in superseded if d not in lineage), *lineage])


def _land_merge_artifacts(root: Path, artifacts: dict, message: str, merge_sha: str) -> dict:
    """One ordinary single-parent commit for the run artifacts the merge commit left out; the
    merge commit stands whatever this returns. Twin of terminal_commit._land_merge_artifacts;
    test_land_run_finishes_a_merge pins the two messages equal."""
    if not artifacts["paths"] and not artifacts["deleted"]:
        return {"committed": False, "nothing_to_commit": True}
    from coordinator_core.git.commit import commit_paths, hash_worktree_blobs_via_spawn, sync_report

    subject = (message.splitlines() or ["run artifacts"])[0]
    try:
        out = commit_paths(
            root, artifacts["paths"],
            f"{subject} (run artifacts)\n\nFollows merge commit {merge_sha[:12]}.\n",
            deleted_paths=artifacts["deleted"],
            blob_fallback=lambda ps: hash_worktree_blobs_via_spawn(ps, cwd=root),
        )
    except Exception as exc:  # noqa: BLE001 -- the merge already landed; report, never raise
        return {"committed": False, "error": f"{type(exc).__name__}: {exc}"}
    return {"committed": True, "sha": out.sha, **sync_report(out)}


def _split_free_targets(
    root: Path, targets: Collection[str], *, barred: Collection, session_id, rid, script_path, plan_rel, run_base,
    minted_before, own_run_ids: Sequence, halted_advisory: Optional[dict] = None,
    unproven: Optional[Callable[[Sequence[str]], set]] = None,
) -> tuple:
    """``(free, holders)``: ``free`` the sorted targets no run withholds, peer holds or declares (safe to widen
    into the landing); ``holders`` maps every other target to what keeps it out (a run id, session ids, or
    ``barred`` for this run's own withhold, `NO_RECORD_OF_A_WRITE` for a target ``unproven`` names). ``halted_advisory`` (out-param), when given, makes a halted
    run's withhold advisory: such a target is not kept out and is recorded there as ``{path: halted run id}``."""
    from coordinator_core.ops.dispatch_emit import (
        halted_hold_release, halted_withheld_index, peer_hunk_gate, run_hunk_claims,
    )

    own = {str(r) for r in own_run_ids if r}
    halted = {p: r for p, r in halted_withheld_index.withheld_by_path(root).items() if p in targets and str(r) not in own}
    landing_run = next((r for r in reversed(list(own_run_ids)) if r), None)
    if landing_run and halted:
        # A halted holder in the landing run's own lineage (resumed_from chain, same sizing) is its earlier attempt, not a peer.
        own |= run_hunk_claims.own_lineage(root, str(landing_run), {str(r): True for r in halted.values()})
        halted = {p: r for p, r in halted.items() if str(r) not in own}
    halted = halted_hold_release.still_held_by_index(root, halted, landing_run, plan_rel)
    holders: dict = {}
    for t in targets:
        if t in barred:
            holders[t] = "barred"
        elif t in halted:
            if halted_advisory is None:
                holders[t] = str(halted[t])
            else:
                halted_advisory[t] = str(halted[t])
    free = sorted(t for t in targets if t not in holders)
    held = _peer_held(
        root, free, session_id, rid, script_path, plan_rel=plan_rel,
        run_base=run_base if isinstance(run_base, str) else None, minted_before=minted_before,
    ) if free else {}
    # A module any unlanded peer declares (manifest or plan spine, whatever its seniority) is that run's to
    # land: `_peer_held` reads no spine and holds only a senior peer.
    # `own_run_ids` is (rid, sibling_run_id): the last non-empty id is passed so the sibling, when present, is
    # the run excluded from the peer set.
    declared_by_peer = {
        p: sibling for p, sibling in peer_hunk_gate.co_declared_peer_holds(
            root, next((r for r in reversed(list(own_run_ids)) if r), None), free, free, own_plan=plan_rel,
        )
    } if free else {}
    for t in free:
        if held.get(t):
            holders[t] = ", ".join(sorted(held[t]))
        elif t in declared_by_peer and str(declared_by_peer[t]) != (halted_advisory or {}).get(t):
            holders[t] = str(declared_by_peer[t])
    left = [t for t in free if t not in holders]
    if unproven is not None and left:
        holders.update(dict.fromkeys(unproven(left), NO_RECORD_OF_A_WRITE))
    return [t for t in free if t not in holders], holders


NEEDED_PATH_OMITTED = "needed-path-omitted"


def _needed_path_gate(
    root: Path, paths: Sequence[str], deleted: Sequence[str], omitted: Collection[str], *, reasons: Mapping,
    advisories: Optional[list] = None, **free_kw,
) -> tuple:
    """``(carry, refusal)``: each run-edited ``.py`` in ``omitted`` that a landing file imports or reads a
    changed name from (``needed_path.needed_by``). ``carry`` lists the free ones (widen the landing);
    ``refusal`` is the list of ``{path, needed_by, holder}`` for the ones a withhold, peer or duplicate run
    keeps out, empty when none. A halted run's withhold is advisory: the path is carried and
    ``advisories`` (out-param) receives ``{path, halted_run}`` for it."""
    from coordinator_core.ops.dispatch_emit import needed_path

    wanted = sorted(p for p in omitted if p.endswith(".py") and p not in paths and p not in deleted and (root / p).is_file())
    hits = needed_path.needed_by(root, list(paths), wanted) if wanted else {}
    if not hits:
        return [], []
    halted: dict = {}
    carry, holders = _split_free_targets(root, set(hits), halted_advisory=halted, **free_kw)
    if advisories is not None:
        advisories.extend({"path": t, "halted_run": halted[t]} for t in carry if t in halted)
    refusal = [
        {
            "path": t,
            "needed_by": [{"importer": imp, "name": name} for imp, name in hits[t]],
            "holder": (reasons.get(t) or "withheld") if holders[t] == "barred" else holders[t],
            "holders": _refusal_holders(root, t, **free_kw),
        }
        for t in sorted(holders)
    ]
    return carry, refusal


RELEASE_HALTED_PATH_OP = "dispatch.release_halted_path"


def _withholder(reason: object) -> Optional[str]:
    """The run id a ``withheld by <run>`` reason names, else None."""
    text = str(reason or "")
    return text[len("withheld by "):] if text.startswith("withheld by ") else None


def _refusal_holders(
    root: Path, path: str, *, session_id=None, rid=None, script_path=None, plan_rel=None, run_base=None,
    minted_before=None, own_run_ids: Sequence = (), **_unused,
) -> list:
    """Each run or session keeping ``path`` out of the landing: ``{kind: "halted-run", run_id, release}``
    for a run whose withheld hold stands (``release``, the ``dispatch.release_halted_path`` call that frees
    it, only when ``release_call`` names one),
    ``{kind: "live-run", run_id}`` for a live run declaring it, ``{kind: "session", session_id}`` for a
    live touch claim. Empty when none is found. Never raises."""
    out: list = []
    own = {str(r) for r in own_run_ids if r}
    landing_run = next((r for r in reversed(list(own_run_ids)) if r), None)
    try:
        from coordinator_core.ops import warp_run_deliverable
        from coordinator_core.ops.dispatch_emit import halted_hold_release, halted_withheld_index, path_holders
        from coordinator_core.ops.dispatch_emit.release_halted_path import release_call

        truth = set(path_holders.held_by(root, [path], own_run_ids=own_run_ids).get(path, ()))
        halted = sorted(r for r, e in halted_withheld_index.entries(root).items() if path in e.paths and r not in own and r in truth)
        with halted_hold_release.release_scope():
            for run in halted:
                if halted_hold_release.still_held_by_index(root, {path: run}, landing_run, plan_rel):
                    holder = {"kind": "halted-run", "run_id": run}
                    call = release_call(root, run, path)
                    if call:
                        op, _, params = call.partition(" ")
                        holder["release"] = {"op": op, "params": json.loads(params)}
                    out.append(holder)
        scan = warp_run_deliverable._live_claim_scan(
            root, [path], _submitter_session(root, rid), str(root), minted_before, rid if isinstance(rid, str) else None,
        ) or {}
        live_sessions = set()
        for _minted, run, sid in scan.get(path, ()):
            live_sessions.add(sid)
            if run not in own and run in truth:
                out.append({"kind": "live-run", "run_id": run})
        for sid in sorted(
            set(_peer_held(
                root, [path], session_id, rid, script_path, plan_rel=plan_rel,
                run_base=run_base if isinstance(run_base, str) else None, minted_before=minted_before,
            ).get(path, ())) - live_sessions
        ):
            out.append({"kind": "session", "session_id": sid})
    except Exception:  # noqa: BLE001 -- naming the holders is advisory; the refusal stands without it
        pass
    return out


def _holders_text(entry: Mapping) -> str:
    """The refusal's holder sentence for one ``_needed_path_gate`` entry: each holder run id (and, for a halted
    run, the release call) or session; with none named, ``no run holds it`` and the entry's ``holder`` stated as
    the reason, never as a holder id."""
    named = []
    for h in entry.get("holders") or ():
        if h["kind"] == "halted-run" and h.get("release"):
            named.append(f"{h['run_id']} (release: {RELEASE_HALTED_PATH_OP} {json.dumps(h['release']['params'])})")
        elif h["kind"] == "halted-run":
            named.append(f"{h['run_id']} (withholds it; no release call applies)")
        elif h["kind"] == "live-run":
            named.append(f"{h['run_id']} (live run; land after it)")
        else:
            named.append(f"session {h['session_id']} (live touch claim)")
    return "; ".join(named) if named else f"no run holds it ({entry['holder']})"


def _carry_withheld_symbol_targets(
    root: Path, provenance: Sequence, paths: Sequence[str], deleted: Sequence[str], *, barred: Collection,
    session_id, rid, script_path, plan_rel, run_base, minted_before, own_run_ids: Sequence,
    unproven: Optional[Callable[[Sequence[str]], set]] = None,
) -> tuple:
    """``(carry, dropped)``. ``carry``: each uncommitted ``.py`` a landed file reads a name from (the
    withheld-symbol pair), so the commit never leaves HEAD calling a name only the worktree defines.
    A target another run withholds, a peer holds, or the landing already carries or removes stays out
    and its provenance entry remains the record. ``dropped`` maps a landing importer whose target stays
    out (withheld, held or barred) to ``TEST_WITHOUT_SOURCE: <target>`` for a test and
    ``LOST_DEFINITION: <target>`` otherwise; the caller removes it from the landing."""
    from coordinator_core.authoring_leaks import import_closure
    from coordinator_core.ops.dispatch_emit import landing_integrity as li

    pairs = import_closure.withheld_symbol_pairs(
        root, [
            (f.path, _OWNER_SUFFIX.sub("", f.detail))
            for f in provenance if f.reason == li.IMPORT_CLOSURE_UNTRACKED
        ],
    )
    if not pairs:
        return [], {}
    out_of_landing = {
        t for t in set(pairs.values())
        if t not in paths and t not in deleted and (root / t).is_file()
    }
    carry, holders = _split_free_targets(
        root, out_of_landing, barred=barred, session_id=session_id, rid=rid, script_path=script_path,
        plan_rel=plan_rel, run_base=run_base, minted_before=minted_before, own_run_ids=own_run_ids,
        unproven=unproven,
    )
    stays_out = set(holders)
    dropped = {
        imp: f"{TEST_WITHOUT_SOURCE if _is_test_importer(root, imp) else li.LOST_DEFINITION}: {tgt}"
        for imp, tgt in sorted(pairs.items())
        if tgt in stays_out
    }
    return carry, dropped


TEST_WITHOUT_SOURCE = "test-without-source"
TEST_PRODUCT_EVICTED = "test-product-evicted"
_EVICTION_NOT_A_LOSS = frozenset({"reverted", "sibling-repo", "never-commit"})


def _tests_dropped_to_fixpoint(
    root: Path, paths: Sequence[str], deleted: Collection[str], dropped_importers: Mapping, dropped: Collection[str],
) -> dict:
    """``dropped_importers`` plus each landing test importing a ``dropped`` module or an already-dropped
    file, re-scanned until no new test drops."""
    out = dict(dropped_importers)
    while True:
        gone = {*dropped, *(p for p in out if p.endswith(".py") and p not in deleted)}
        new = _tests_importing_dropped_modules(root, [p for p in paths if p not in out], gone)
        if not new:
            return out
        out = {**new, **out}


def _tests_importing_dropped_modules(root: Path, paths: Sequence[str], dropped: Collection[str]) -> dict:
    """``{test: TEST_WITHOUT_SOURCE: <module file>}`` for each landing test that imports a module file in
    ``dropped`` (a declared product ``.py`` the landing leaves out whole, mixed hunks included). The
    symbol-level carry misses a test that reads only names HEAD already defines but runs the dropped
    file's new behaviour."""
    if not dropped:
        return {}
    import ast

    from coordinator_core.authoring_leaks import import_closure as ic
    from coordinator_core.pyimports import collect_imports

    out: dict = {}
    for rel in paths:
        if not _is_test_importer(root, rel):
            continue
        text = ic.read_text(root / rel)
        try:
            tree = ast.parse(text) if text else None
        except SyntaxError:
            tree = None
        if tree is None:
            continue
        for rec in collect_imports(tree)[0]:
            base = ic._absolute_base(rec, rel)
            if not base:
                continue
            pfx = ic.prefixes(rel)
            files = [*ic.module_files(base, pfx)]
            for name in rec.names:
                if name != "*":
                    files += ic.module_files(f"{base}.{name}", pfx)
            hit = next((f for f in files if f in dropped), None)
            if hit:
                out[rel] = f"{TEST_WITHOUT_SOURCE}: {hit}"
                break
    return out

# The detector suffixes a target another live run claims; the pair is the same, and that run's hold
# is a reason the target stays out, never a reason the importer lands without it.
_OWNER_SUFFIX = re.compile(r"; owned by live run \S+$")


def _is_test_importer(root: Path, rel: str) -> bool:
    """True for a file that runs as a test under the repo's collection rules
    (``halt_landed_closure.is_test_module``): a ``test_*.py`` outside ``tests/`` with no collectable test is product."""
    from coordinator_core.ops.dispatch_emit.halt_landed_closure import is_test_module

    return is_test_module(root, rel)


def _is_test_path(rel: str) -> bool:
    """True for ``*_test.py`` and any ``.py`` under a ``tests`` directory; a ``test_*.py`` outside one is a product module."""
    parts = rel.split("/")
    name = parts[-1]
    return name.endswith(".py") and (name.endswith("_test.py") or "tests" in parts[:-1])


def _hunk_header(hunk: tuple) -> str:
    """A short, printable name for one ``_hunk_blocks`` key: its first changed line."""
    old, new = hunk
    changed = new or old or (b"",)
    line = next((ln for ln in changed if ln.strip()), changed[0])
    text = line.decode("utf-8", "replace") if isinstance(line, bytes) else str(line)
    return f"{'+' if new else '-'}{text.strip()[:80]!r}"


def _within(needle: tuple, hay: tuple) -> bool:
    """True when *needle* is a contiguous run of *hay* (an empty needle is within anything)."""
    n = len(needle)
    return any(hay[i:i + n] == needle for i in range(len(hay) - n + 1))


def _hunk_inside(hunk: tuple, block: tuple) -> bool:
    """True when the recorded *hunk* sits inside the landing *block*: its removed and added runs are each a contiguous run of the block's.
    A side the hunk leaves empty must be empty in the block too, so a pure-add hunk never matches a block that also removes lines."""
    if not hunk[0] and block[0] or not hunk[1] and block[1]:
        return False
    return _within(hunk[0], block[0]) and _within(hunk[1], block[1])


def _hunk_is_blank(hunk: tuple) -> bool:
    """True when no line of the hunk holds a non-whitespace byte: a hunk the commit's checkin form cannot be asked to carry."""
    return not any(line.strip() for side in hunk for line in side)


def _judge_hunks(recorded: "collections.Counter", landing: "collections.Counter") -> tuple:
    """``(carried, omitted)`` hunk lists, each sorted. A blank recorded hunk is never owed; a recorded hunk is
    present when a landing block equals it or contains it, and a landing block that contains a recorded hunk is
    that hunk's merged form, never a carried one."""
    owed = [h for h in recorded if not _hunk_is_blank(h)]
    omitted = [h for h in owed if h not in landing and not any(_hunk_inside(h, b) for b in landing)]
    carried = [b for b in landing if b not in recorded and not any(_hunk_inside(h, b) for h in owed)]
    return sorted(carried, key=repr), sorted(omitted, key=repr)


def _unrecorded_hunk_lines(
    root: Path, commit_set: Collection[str], commit_deleted: Collection[str], settled_blobs: Mapping,
    baseline: Mapping, measured: Mapping, skip: Collection[str],
) -> list:
    """One refusal line per path whose commit image is not exactly the run's recorded hunks: a hunk
    over the write baseline the measured record does not hold (``carries``), or a recorded hunk HEAD
    lacks that the commit omits (``omits``, a baseline path absent from the commit set included).
    A path with no baseline blob, no readable measured end state, no recorded hunk (the run changed
    nothing there, so what it lands is pre-existing dirt, not run work), or in *skip* is not judged."""
    import collections

    from coordinator_core.git import git_objects
    from coordinator_core.git.git_dir import resolve_git_common_dir

    blobs = measured.get("blobs") if isinstance(measured.get("blobs"), dict) else {}
    own = measured.get("own_blobs") if isinstance(measured.get("own_blobs"), dict) else {}
    common = resolve_git_common_dir(root)
    lines: list = []
    for p, base in sorted(baseline.items()):
        if not isinstance(base, str) or not base or p in skip or p in commit_deleted or not (root / p).is_file():
            continue
        end = own.get(p) if isinstance(own.get(p), str) and own.get(p) else blobs.get(p)
        obj = git_objects.read_object(common, end) if isinstance(end, str) else None
        if obj is None:
            continue
        try:
            recorded = _own_hunks(root, p, base, obj[1])
            if p in commit_set:
                landed_bytes = _landed_bytes(root, p, settled_blobs)
                landing = None if landed_bytes is None else _own_hunks(root, p, base, landed_bytes)
            else:
                landing = collections.Counter()
        except Exception:  # noqa: BLE001 -- an unreadable side proves nothing; the measured-record gate judges it
            continue
        if recorded is None or landing is None or not recorded:
            continue
        carried, omitted = _judge_hunks(recorded, landing)
        for hunk in carried[:1]:
            lines.append(f"{p}: carries unrecorded hunk {_hunk_header(hunk)}")
        for hunk in omitted[:1]:
            where = "omits recorded hunk" if p in commit_set else "is absent from the landing set; recorded hunk"
            lines.append(f"{p}: {where} {_hunk_header(hunk)}")
    return lines


def _landing_bytes(root: Path, paths: Iterable[str], settled_blobs: Optional[Mapping] = None) -> dict:
    """``{path: bytes the commit lands}`` for the landing paths: the settled own-only blob where
    *settled_blobs* names one, else the worktree bytes; None when unreadable."""
    settled = dict(settled_blobs or {})
    return {p: _landed_bytes(root, p, settled) for p in paths}


def _integrity(
    root: Path, params: dict, paths: list, deleted: list, record_abs: Optional[Path], run_id: str,
    plan: Optional[str], *, residue_py: Sequence[str] = (), own_declared: Sequence[str] = (),
    session_id: Optional[str] = None, minted_before: Optional[tuple] = None,
    deleted_notes: Optional[list] = None, released_holders: frozenset = frozenset(),
    settled: Optional[dict] = None, foreign_evidence: Optional[dict] = None,
    landing_blobs: Optional[Mapping] = None, leak_advisory: Optional[list] = None,
) -> list:
    """Pre-commit findings over the landing set: unparseable ``.py``, a ``.py`` importing what the
    commit leaves out of HEAD, a dirty declared ``.py`` the landing leaves behind that imports what
    it deletes, a blob dropping lines a foreign commit added since the run base, and a carried test
    verdict naming a run-caused failure. ``deleted_notes`` is an out-list: the test gate's
    run-deleted-targets line is appended when present. A co-declared hold by a ``released_holders``
    run is skipped; one ``co_declared_settle.settle`` settles is no finding and its own hunks land in
    the ``settled`` out-dict (``{path: [Hunk]}``). ``foreign_evidence`` is an out-dict: the gate's failing-at-base
    nodes (``{node: [evidence]}``), which the reply reports as ``advisory``. ``leak_advisory`` is an out-list:
    the gate's managed-temp-leak entries, which the reply reports as ``advisory`` too."""
    from coordinator_core.ops.dispatch_emit import landing_integrity as li

    skip = set(deleted)
    if record_abs is not None:
        try:
            skip.add(Path(record_abs).resolve().relative_to(root.resolve()).as_posix())
        except ValueError:
            pass
    live = [p for p in paths if p not in skip]
    from coordinator_core.ops.dispatch_emit import merge_landing

    owned = merge_landing.run_owned_merge(root, run_id)
    findings = li.unparseable_py(root, live)
    land_deadline.check("land_run._integrity.import_closure")
    # The merge commit carries every merge path, so an import of a merge-carried module is landed,
    # not uncommitted.
    # A landing path reads the blob the commit lands (*landing_blobs* names the settled own-only blob,
    # else its worktree bytes); every other path reads HEAD, so a name only a peer's dirt binds does
    # not resolve.
    closure_paths = live if owned is None else sorted({*live, *owned.present})
    closure_deleted = deleted if owned is None else sorted({*deleted, *owned.deleted})
    # Every uncommitted pair target is carried or dropped by `_carry_withheld_symbol_targets` after this call.
    findings += li.committed_image_import_findings(
        root, closure_paths, closure_deleted, _landing_bytes(root, closure_paths, landing_blobs),
        residue_py=residue_py, carries_pairs=True,
    )
    land_deadline.check("land_run._integrity.since_base")
    base = li.run_base_for(root, run_id, params)
    # The merge owner skips the since-base scan for the merge's own paths only: a resolution that
    # takes the other side drops this side's lines by design. A path the merge does not move is
    # still scanned. No readable merge state exempts nothing (fail closed).
    if base is not None:
        scan = live
        if owned is not None:
            moved = {*owned.present, *owned.deleted}
            scan = [p for p in live if p not in moved]
        findings += li.since_base_findings(root, scan, base, run_id=run_id, plan=plan)
    land_deadline.check("land_run._integrity.peer_hunk_gate")
    from coordinator_core.ops.dispatch_emit import merge_ancestry_release, peer_hunk_gate

    from coordinator_core.ops.dispatch_emit import co_declared_settle

    # Non-retired job: hunk-level settlement (`stage` carries only this run's own hunks of a shared
    # path) and the provenance record of what stays co-declared; the caller withholds each still-held
    # live-peer path from the commit. Never a refusal (DR-474).
    stage, still_held = co_declared_settle.settle(root, run_id, merge_ancestry_release.release(
        root, peer_hunk_gate.co_declared_peer_holds(
            root, run_id, live, own_declared, own_plan=plan, minted_before=minted_before,
        ),
    ), own_plan=plan, minted_before=minted_before)
    if settled is not None:
        settled.update(stage)
    for path, sibling in still_held:
        if sibling in released_holders:
            continue
        findings.append(li.Finding(
            path, peer_hunk_gate.PEER_HUNKS_CO_DECLARED,
            f"{sibling}: also declared by that unlanded run, whose hunks a path commit cannot split off",
        ))
    for path, stem, line in peer_hunk_gate.out_of_ask_holds(root, session_id or "", run_id, live):
        findings.append(li.Finding(path, peer_hunk_gate.OUT_OF_ASK_HUNKS, f"{stem}: {line}"))
    land_deadline.check("land_run._integrity.landing_test_gate")
    gate_key = _gate_checkpoint_key(root, run_id, live, deleted)
    carried = _reused_gate(run_id, gate_key)
    if carried is not None:
        tested = li.GateFindings()
        tested.deleted_note = carried.get("deleted_note") or ""
        tested.foreign_evidence = carried.get("foreign_evidence") or None
        tested.leak_advisory = carried.get("leak_advisory") or ()
        _checkpoint_gate(run_id, gate_key, root, tested, str(carried.get("check") or ""), live)
    else:
        with land_deadline.excepted() as yielded:
            began = land_deadline._now()
            tested, gate_check = li.landing_test_gate(root, params, run_id, live, collect_unrun=True)
            tested = li.run_unrun_owed(root, params, run_id, tested)
            tested, gate_check = _gate_clear_ruled(root, params, run_id, tested, gate_check)
            took = land_deadline._now() - began
        land_deadline.set_cap(GATE_LEG, yielded)
        if _checkpoint_gate(run_id, gate_key, root, tested, gate_check, live) and yielded is not None and took > yielded:
            raise land_deadline.LandDeadlineExceeded(
                GATE_LEG, land_deadline.leg_costs(), land_deadline.BOUND_STEP, step=True, left_secs=yielded,
            )
    if deleted_notes is not None and tested.deleted_note:
        deleted_notes.append(tested.deleted_note)
    if foreign_evidence is not None and tested.foreign_evidence:
        foreign_evidence.update(tested.foreign_evidence)
    if leak_advisory is not None and tested.leak_advisory:
        leak_advisory.extend(tested.leak_advisory)
    return findings + tested


# terminal_commit_ledger imports names from this module at its own top: bound last so those names exist first.
from coordinator_core.ops.dispatch_emit import terminal_commit_ledger  # noqa: E402
