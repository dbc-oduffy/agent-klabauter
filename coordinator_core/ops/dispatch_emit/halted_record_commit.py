"""The halted-run commit: ``dispatch.terminal_commit`` given ``halted_by``.

A halted engine-ask run leaves its ``state/warp/<run_id>/`` record directory behind; this lands it
as one ``ceremony.commit_v2`` call carrying that directory's top-level files, the run's
``run_artifacts`` candidate set (sizing, baton, plan, evidence sidecar, slice sizings, superseded
record dirs, claimed docs-stage paths), the baton the run recorded (left open, ``status_reason``
stamped with the halt), and
the halt reason in the message. Candidates are named paths, never the dirty tree. A finished chunk's tracked
deletion is declared, a deletion git cannot see is dropped, and a path a live peer's claim holds
is withheld and named. A ``ledger-check`` halt whose targeted-test check is ``pass``/``pass-on-retest``
(``halt_review_passed.review_passed_chunks``) lands its review-passed chunks' product and test files path
by path, after every peer, product and hunk-provenance gate; a ledger-check halt with any other check
also lands a chunk whose every product path equals the print the run recorded (``print_matched_chunks``).
Any other chunk product is withheld as ``halt-record-only``, its cause named per path under ``withheld_causes``. A ``review_blocked``/``failing_test`` halt whose every
failing id is red at run_base lands its finished rows earlier, through ``dispatch.terminal_commit``
(``terminal_commit_refusals._review_halt_commit_params``); any other halt waits for the resumed
run's terminal commit. The reply's ``targeted_tests.check`` still reports a carried verdict.
The commit carries no ``Lands-Chunks`` trailer and stamps no row coded. No receipt, sizing ship
or close job runs. The run
token is only checked (``run_token.halt_admits``, which accepts a retired record), never claimed: no branch, raise or killed op can strand
it, so a halt never spends the token the resumed run's product commit needs.

The request/manifest reads, ledger and kept records, and tree eviction live in
``halted_record_request``, ``halted_record_ledger`` and ``halted_record_eviction``; this module
re-exports them. Trap: a patch on a re-exported name here reaches only this module's own callers;
a function that moved calls its siblings through its new module, so patch it there.
"""

from __future__ import annotations

import dataclasses
import json

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, Optional

from coordinator_core import dispatch_abandon
from coordinator_core.ops._path_guard import contained_path, safe_id
from coordinator_core.session import landing_hold, record_homes
from coordinator_core.ops.dispatch_emit import halt_product_gates, process_artifact_policy, review_edits, run_artifacts
from coordinator_core.ops.dispatch_emit.halt_record_pathspec import RecordPathspecError, RunRecordPathspec, clamp, run_record_pathspec
from coordinator_core.ops.dispatch_emit.ask_footprint import is_admitted_write, partition_footprint
from coordinator_core.ops.warp_run_deliverable import record_sizing_rel
from coordinator_core.ops.dispatch_emit import halted_run, land_deadline, row_returns, stage_dirt_snapshot
from coordinator_core.ops.dispatch_emit.halt_report_reason import resolve_halt_reasons
from coordinator_core.ops.dispatch_emit.halt_review_passed import review_passed_chunks
from coordinator_core.ops.dispatch_emit.worktree_snapshot import record_dir_changes
from coordinator_core.ops.dispatch_emit.halted_run import write_halt_marker
from coordinator_core.ops.state_commit_policy import is_cross_box_record
from coordinator_core.ops.dispatch_emit.row_returns import CONSUMED_RETURNS_PARAM
from coordinator_core.ops.dispatch_emit.ask_contract import (
    HALT_NO_CAUSE_REFUSAL,
    HALT_PLAN_FIELD,
    HALTED_RECORD_PARAM,
    LEDGER_HALT_KIND,
    RECORD_DIR_ROOT,
    delivery_note_rel,
    halt_names_no_cause,
    halted_naming_existing_plan,
    halt_reason_line,
    halted_record_message,
)
from coordinator_core.ops.dispatch_emit.land_run_halt import (
    CODE_WRITES_KEY,
    _peer_only_after_checkpoint,
    _settle_ledger_pointer,
    held_rows_split,
    marker_kind,
    not_landed_reply,
    restore_halted_reports,
    unexecuted_withholds,
)
from coordinator_core.ops.dispatch_emit.halted_record_request import (  # noqa: F401 -- re-exported
    _coded_rows,
    _held_reason,
    _manifest_baseline,
    _manifest_doc,
    _manifest_kept_from,
    _run_request,
    done_chunks,
    is_halted_record_call,
    within_handoffs_home,
)
from coordinator_core.ops.dispatch_emit.halted_record_ledger import (  # noqa: F401 -- re-exported
    _EVIDENCE_CAP_BYTES,
    _OUTCOME_HALT_KINDS,
    _blocking_items,
    _capped,
    _carried_returns,
    _ledger_halt_plan_and_blocking,
    _persist_blobs,
    _persist_run_outcome,
    _post_checkpoint_candidates,
    _record_kept,
    _record_withheld_prints,
    _xs_spine_halt,
    family_done_chunks,
)
from coordinator_core.ops.dispatch_emit.halted_record_eviction import (  # noqa: F401 -- re-exported
    RUN_DIRT_UNCOMMITTED,
    TreeEviction,
    _NOT_RUN_OWNED,
    _live_run_ids,
    _own_measured,
    _review_written,
    _run_written,
    _withhold_run_dirt,
    plan_tree_eviction,
    record_touched_blobs,
)


def print_matched_chunks(
    halted: Mapping[str, Any], finished: Iterable[str], owner: Mapping[str, str],
    candidates: Iterable[str], matched: Iterable[str],
) -> frozenset[str]:
    """Return the finished, unstopped chunk ids of a ledger-check halt whose every candidate product
    path (`owner` maps path to chunk id) is in `matched`, the paths whose bytes equal the print the
    run recorded: the print stands in for the test verdict as proof the bytes are the run's own.
    A chunk with no candidate path, or one unmatched, is left out. Pure: no I/O."""
    if halted.get("halted") != LEDGER_HALT_KIND:
        return frozenset()
    stopped = frozenset(halted.get("stopped_rows") or ())
    matched = frozenset(matched)
    paths: dict[str, list[str]] = {}
    for path in candidates:
        if path in owner:
            paths.setdefault(owner[path], []).append(path)
    return frozenset(
        c for c in frozenset(finished) - stopped if paths.get(c) and all(p in matched for p in paths[c])
    )


def withheld_cause(
    halted: Mapping[str, Any], path: str, chunk: str, *, split: Iterable[str], unexecuted: Mapping[str, str],
    matched: Iterable[str], mismatched: Iterable[str],
) -> str:
    """Name why a chunk's product `path` stays withheld at the ledger-check gate: the first of
    `unexecuted` (its own reason), "stopped-row", "split-chunk" (a sibling path of its chunk is held,
    or matches its print while the chunk does not), "print-mismatch", then "no-recorded-print"
    (ledger-check halt) or "not-ledger-check-halt". Pure: no I/O."""
    if path in unexecuted:
        return unexecuted[path]
    if chunk in (halted.get("stopped_rows") or ()):
        return "stopped-row"
    if chunk in split or path in matched:
        return "split-chunk"
    if path in mismatched:
        return "print-mismatch"
    return "no-recorded-print" if halted.get("halted") == LEDGER_HALT_KIND else "not-ledger-check-halt"


def _admit_chunk_footprint(chunk: Any, refused: list) -> Any:
    """``chunk`` with every footprint entry (paths, declared, optional) passed through ``partition_footprint``; entries refused by it are appended to ``refused``. A chunk with nothing to refuse is returned as is."""
    fields = {}
    for name in ("paths", "declared", "optional"):
        entries = getattr(chunk, name, None)
        if not entries:
            continue
        admitted, bad = partition_footprint(entries)
        if bad or admitted != list(entries):
            fields[name] = tuple(admitted)
        refused.extend(bad)
    return dataclasses.replace(chunk, **fields) if fields else chunk


def _split_run_state(paths: list, record_dir_rel: str, record_ignored: bool) -> tuple[list, list]:
    """``run_artifacts.split_run_state``, except a record dir git does not ignore is tracked-class:
    its paths stay landable."""
    if record_ignored:
        return run_artifacts.split_run_state(paths)
    own = record_dir_rel + "/"
    state = {p for p in run_artifacts.split_run_state(paths)[1] if not p.startswith(own)}
    return [p for p in paths if p not in state], sorted(state)


def _reap_staged_twins(worktree_root: Path, run_id: str, *, own: bool) -> None:
    """Sweep expired staged twins always; drop the halted run's own twins only when ``own`` (its run
    token verified). Zero spawns; never fails the commit. Trap: an unverified caller must never pass
    ``own=True``, since a valid-shaped run_id alone would delete a live run's twin."""
    from coordinator_core.ops.dispatch_emit import launcher_staged_twin

    try:
        if own:
            launcher_staged_twin.remove_twins(worktree_root, run_id)
        launcher_staged_twin.sweep_expired_twins(worktree_root)
    except Exception:  # noqa: BLE001 -- cleanup must not fail the commit
        pass


#: Appended to every non-landing halt-commit error: the commit agent that reads a bare refusal
#: improvises a hand stage, so the reply names the one allowed move.
HALT_REFUSAL_ALTERNATIVE = (
    "Instead: return this reply unchanged and stage nothing by hand; the engine lands only the run's "
    "named paths, on the next `dispatch.land_halted_run` call."
)


def _with_named_path_alternative(reply: object) -> object:
    """``reply`` with ``HALT_REFUSAL_ALTERNATIVE`` on an uncommitted error or refusal; a landed,
    deferred or clean reply passes through. Appends to ``error`` when present, else sets ``remedy``."""
    if not isinstance(reply, dict) or reply.get("committed") is True:
        return reply
    error = reply.get("error")
    if isinstance(error, str) and error:
        if HALT_REFUSAL_ALTERNATIVE not in error:
            reply["error"] = f"{error}\n{HALT_REFUSAL_ALTERNATIVE}"
    elif reply.get("refused"):
        reply.setdefault("remedy", HALT_REFUSAL_ALTERNATIVE)
    return reply


def commit_halted_record(worktree_root: Path, repo_root: Path, params: dict) -> dict:
    """Land a halted run's record and finished rows by named paths; an error or refusal reply carries
    ``HALT_REFUSAL_ALTERNATIVE``, never an instruction to stage the tree."""
    from coordinator_core.ops.dispatch_emit.own_hunk_candidate import shared_imports

    with shared_imports():
        return _with_named_path_alternative(_commit_halted_record(worktree_root, repo_root, params))


def _commit_halted_record(worktree_root: Path, repo_root: Path, params: dict) -> dict:
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.dispatch_emit.terminal_commit_refusals import _error

    halted_raw = params[HALTED_RECORD_PARAM]
    if isinstance(halted_raw, str):
        try:
            halted_raw = json.loads(halted_raw)
        except ValueError as exc:
            return _error(
                f"params.{HALTED_RECORD_PARAM} is malformed JSON: {exc}. Instead: pass the halted.json object as written.",
                refused="halted-by-malformed-json",
            )
    if not isinstance(halted_raw, dict):
        return _error(
            f"params.{HALTED_RECORD_PARAM} must be the halted.json object, got {type(halted_raw).__name__}",
            refused="halted-by-malformed-json",
        )
    if halt_names_no_cause(halted_raw):
        return _error(
            "a review_blocked halt names no failing tests, items, unapplied findings or reason; "
            "the halt record is not written. Instead: re-halt with `failing`, `items`, `unapplied_findings` or `reason` set.",
            refused=HALT_NO_CAUSE_REFUSAL,
        )
    land_deadline.mark("halted_record_commit.plan_naming")
    halted = halted_naming_existing_plan(worktree_root, halted_raw)
    halted = resolve_halt_reasons(halted, (worktree_root, repo_root))
    run_id = params.get("run_id")
    if not isinstance(run_id, str) or not safe_id(run_id):
        return _error(f"params.run_id {run_id!r} is not a single safe path segment", refused="run-id-unsafe")
    if contained_path(worktree_root / RECORD_DIR_ROOT / run_id, [worktree_root / RECORD_DIR_ROOT]) is None:
        return _error(f"record dir for {run_id!r} escapes {RECORD_DIR_ROOT}", refused="record-dir-escapes")
    record_dir_rel = f"{RECORD_DIR_ROOT}/{run_id}"
    from coordinator_core.ops.dispatch_emit import halt_live_legs

    live_legs = halt_live_legs.unreturned_legs(worktree_root, run_id, params.get("session_id"))
    if live_legs:
        refusal = _error(
            f"the run's workflow still has started legs that have not returned ({', '.join(live_legs)}); "
            "halted.json is not written. Instead: wait for them to return, then halt.",
            refused="halt-while-legs-live",
        )
        refusal["live_legs"] = list(live_legs)
        return refusal

    from coordinator_core.ops.dispatch_emit.run_close import sibling_release

    land_deadline.mark("halted_record_commit.sibling_release")
    siblings = sibling_release(worktree_root, run_id, None)
    token = params.get("run_token")
    script_path = params.get("script_path")
    land_deadline.mark("halted_record_commit.token")
    verified = token is not None and (
        run_token.halt_admits(worktree_root, run_id, token, script_path)
        or _dead_owner_terminal_admits(worktree_root, run_id, token, script_path)
    )
    own = verified or (token is not None and run_token.halt_own_token(worktree_root, run_id, token, script_path))
    land_deadline.mark("halted_record_commit.reap_twins")
    _reap_staged_twins(worktree_root, run_id, own=own)
    if token is not None and not verified:
        spent = _spent_landing(worktree_root, run_id, token, script_path)
        if spent is not None:
            from coordinator_core.ops.dispatch_emit.grind_commit_contract import ALREADY_LANDED_KEY

            reply = {
                "committed": True, "sha": spent["sha"], ALREADY_LANDED_KEY: True,
                "paths": list(spent.get("paths") or []), "record_dir": record_dir_rel,
                "halted": halted.get("halted"),
            }
            if siblings is not None:
                reply["siblings"] = siblings
            return reply
    if token is not None and not own:
        refusal = _error(
            "params.run_token does not match a live, claimed, retired, spent, halted-landing or escrowed "
            "token (of any age) minted for params.run_id and this script",
            refused="run-token",
        )
        if siblings is not None:
            refusal["siblings"] = siblings
        return refusal
    if halted.get("widened"):
        from coordinator_core.ops.dispatch_emit import in_run_widen

        in_run_widen.record_widens(worktree_root / record_dir_rel, halted["widened"], replay=True)
    from coordinator_core.ops.dispatch_emit.ledger_recovery import RECOVERY_RECORD_PARAM, persist_engine_record

    land_deadline.mark("halted_record_commit.engine_record")
    persist_engine_record(worktree_root / record_dir_rel, [], params.get(RECOVERY_RECORD_PARAM))
    hold_sid = params.get("session_id")
    if landing_hold.is_held(str(worktree_root), hold_sid):
        landing_hold.defer(str(worktree_root), hold_sid, "halted_record", params)
        deferred = {
            "committed": False, "deferred": "session-landing-hold", "record_dir": record_dir_rel,
            "halted": halted.get("halted"),
        }
        if siblings is not None:
            deferred["siblings"] = siblings
        return deferred
    from coordinator_core.ops.dispatch_emit import land_intent

    land_deadline.mark("halted_record_commit.intent")
    land_intent.record(worktree_root, {}, kind=land_intent.KIND_HALTED_RECORD_COMMIT)
    land_deadline.mark("halted_record_commit.land")
    reply = _land(worktree_root, repo_root, params, run_id, record_dir_rel, halted, live_legs is None)
    writes = reply.pop(CODE_WRITES_KEY, None)
    if reply.get("committed") and isinstance(reply.get("sha"), str):
        land_intent.mark(land_intent.PHASE_COMMITTED, reply["sha"])
    if token is not None:
        reply = _reconcile_landing(worktree_root, run_id, token, script_path, halted, reply)
    if siblings is not None:
        reply["siblings"] = siblings
    if not reply.get("error"):
        from coordinator_core.ops.dispatch_emit import run_push

        reply["push"] = run_push.nudge_push(worktree_root, repo_root, command_when_queued=True)
    return not_landed_reply(worktree_root, reply, writes)


def _dead_owner_terminal_admits(worktree_root: Path, run_id: str, token: object, script_path: object) -> bool:
    """True when `token` is this run's own token (any age) and every fire record naming the run is terminal
    with a dead owner pid: an expired token of a finished run never blocks its halt-commit.
    Read-only (registry rows and pid liveness only, no spawn); False when no fire record names the run
    or any one is still live. Never raises."""
    try:
        from coordinator_core.ops.dispatch_emit import run_token
        from coordinator_core.ops.dispatch_emit.staged_stall import fire_records_for_run
        from coordinator_core.ops.workflow_fire.fire import _pid_alive

        if not run_token.halt_own_token(worktree_root, run_id, token, script_path):
            return False
        records = fire_records_for_run(worktree_root, run_id)
        if not records:
            return False
        for _, record in records:
            terminal = record.get("state") == "exited" or (
                type(record.get("exit_code")) is int and record.get("state") != "running"
            )
            if not terminal or _pid_alive(record.get("pid")):
                return False
        return True
    except Exception:
        return False


def _spent_landing(worktree_root: Path, run_id: str, token: object, script_path: object) -> Optional[dict]:
    """The landed receipt (spent or halt) a token that no longer admits still matches, when its sha
    is on HEAD: the run has nothing left to land. None otherwise (a wrong token never matches).
    Trap: the answer stages nothing, so the run's halted record stays uncommitted."""
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.dispatch_emit.terminal_commit_reconcile import landed_on_head

    for landed in (
        run_token.spent_receipt(worktree_root, run_id, token, script_path),
        run_token.halt_landing(worktree_root, run_id, token, script_path),
    ):
        sha = landed.get("sha") if landed else None
        if isinstance(sha, str) and landed_on_head(worktree_root, sha):
            return landed
    return None


def _reconcile_landing(
    worktree_root: Path, run_id: str, token: object, script_path: object, halted: dict, reply: dict
) -> dict:
    """Record a landed record commit beside the live token; answer a re-run that finds nothing left
    to commit as ``already_landed`` with the recorded sha when it is on HEAD and the halt kind is the
    same. The token is never consumed or released here, and a re-run lands no second commit."""
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.dispatch_emit.grind_commit_contract import ALREADY_LANDED_KEY
    from coordinator_core.ops.dispatch_emit.terminal_commit_reconcile import landed_on_head

    kind = halted.get("halted")
    if reply.get("committed") and isinstance(reply.get("sha"), str):
        run_token.note_halt_landing(
            worktree_root, run_id, token, script_path,
            {"sha": reply["sha"], "paths": list(reply.get("paths") or []), "halted": kind},
        )
        return reply
    if reply.get("committed") is False and reply.get("nothing_to_commit") and not reply.get("error"):
        landed = run_token.halt_landing(worktree_root, run_id, token, script_path)
        sha = landed.get("sha") if landed else None
        same_halt = bool(landed) and landed.get("halted") == kind
        if same_halt and isinstance(sha, str) and landed_on_head(worktree_root, sha):
            answer = {k: v for k, v in reply.items() if k != "nothing_to_commit"}
            recorded = list(landed.get("paths") or [])
            from coordinator_core.ops.dispatch_emit import halt_commit_contents as hcc

            return {**answer, "committed": True, "sha": sha, ALREADY_LANDED_KEY: True, "paths": recorded,
                    "holds": hcc.HOLDS_CODE if any(not is_halt_record_path(p) for p in recorded) else hcc.HOLDS_RECORDS}
    return reply


HALT_RUN_REASON = "halted-run"
HALT_PRODUCT_CODE = "halt-record-commit-refuses-product-path"
#: A product path withheld from the halt record: `<code>: <what was refused and why>`.
HALT_PRODUCT_REASON = (
    f"{HALT_PRODUCT_CODE}: the halt-record commit stages run records only, so this product path "
    "stays in the working tree until a landing commit takes it"
)
#: Private ``commit_params`` key carrying the run's ``RunRecordPathspec``; ``_commit_v2_retrying_ref_cas``
#: strips it before dispatch and, when present, fails closed on any commit path outside it.
ALLOW_SET_PARAM = "_halt_record_allow_set"
HALT_RECORD_PREFIXES = (
    *(record_homes.home_rel(kind) + "/" for kind in ("warp", "run-evidence", "sizings", "handoffs")),
    "docs/plans/", "docs/delivery/", ".coordinator-local/",
)


PRE_EXISTING_DIRT = "pre-existing-dirt: dirty before the run started and unchanged by it"


def _unowned_staged(
    worktree_root: Path, record_dir_rel: str, em_withheld: Mapping[str, str], staged: list, withheld: Mapping[str, str],
) -> dict:
    """`{path: reason}` of the `staged` paths no halt commit may carry: one the EM ruled out through
    ``workflow.revise withhold_paths`` (`em_withheld`; an existing `withheld` reason is kept), or one dirty
    before the run staged (``stage-dirt.json``) whose bytes the run left unchanged, unless its own chain recorded
    them. Run-record paths are exempt."""
    from coordinator_core.ops.dispatch_emit import kept_work, write_baseline

    pre = stage_dirt_snapshot.pre_stage_blobs(worktree_root / record_dir_rel)
    nested = record_dir_rel + "/"
    chain = write_baseline.chain_recorded(
        worktree_root, worktree_root / record_dir_rel, {p: pre[p] for p in staged if p in pre},
    )
    out: dict = {}
    for p in staged:
        if p.startswith(nested):
            continue
        if p in em_withheld:
            out[p] = withheld.get(p) or f"withhold_paths: {em_withheld[p]}"
        elif p in pre and p not in chain and kept_work.fingerprint(worktree_root, p) == pre[p]:
            out[p] = PRE_EXISTING_DIRT
    return out


def _halt_contents(
    withheld: dict, eviction: Any, landed: Iterable[str], code_writes: Iterable[str], request_chunks: Iterable[Any],
    finished: Iterable[Any],
) -> dict:
    """`{holds, left_out, rows_left}` of a halt commit landing `landed`. Declared code is `code_writes` plus the
    code paths of every request chunk; reasons are read through `eviction.kept_view` (eviction overwrites a parked
    path's reason with `evicted-parked`). `rows_left` is each request chunk with a withheld code path (that path's
    reason) or that did not finish (`did not finish`)."""
    from coordinator_core.ops.dispatch_emit import halt_commit_contents as hcc
    from coordinator_core.ops.dispatch_emit.credit_gate import KEPT_REVIEW_CHUNK_ID

    view = eviction.kept_view(withheld) if eviction else withheld
    chunks = [c for c in request_chunks if c.id != KEPT_REVIEW_CHUNK_ID]
    done = {c.id for c in finished}
    declared = {*code_writes, *(p for c in chunks for p in c.paths if not is_halt_record_path(p))}
    rows_left: dict = {}
    for c in chunks:
        why = next((view[p] for p in sorted(c.paths) if p in view and not is_halt_record_path(p)), None)
        if why is not None or c.id not in done:
            rows_left[c.id] = why or "did not finish"
    return hcc.contents(landed, view, declared, rows_left)


def _swap_reason_line(message: str, before: str, after: str) -> str:
    """`message` with its `Halt-Reason:` line `before` replaced by `after`; a `before` that is not a
    substring of `message` is never left stale: the line is appended (any other `Halt-Reason:` line replaced)."""
    if before and before in message:
        return message.replace(before, after, 1)
    kept = [ln for ln in message.split("\n") if not ln.startswith("Halt-Reason:")]
    return "\n".join([*kept, after])


def _name_unrecorded(withheld: dict, site: str) -> None:
    """A withheld path whose reason is missing or blank reads `unrecorded: <site>` (loud, names the emitter)."""
    for p, why in list(withheld.items()):
        if not (isinstance(why, str) and why.strip()):
            withheld[p] = f"unrecorded: {site}"


def _withheld_reply(withheld: dict, run_id: object = None) -> dict:
    """`reason` (what was withheld and why) and `next_action` (what clears it) for a halt that withholds paths.

    `next_action` is the registry remedy of `HALT_PRODUCT_CODE` for a product path, else the generic landing step.
    `{}` when nothing is withheld."""
    if not withheld:
        return {}
    from coordinator_core.ops.dispatch_emit import halt_remedy_class
    from coordinator_core.ops.dispatch_emit.ask_contract import withheld_cause_text
    from coordinator_core.ops.dispatch_emit.halted_run_route import LAND_OP

    product = [p for p, why in withheld.items() if isinstance(why, str) and why.startswith(HALT_PRODUCT_CODE)]
    remedy = halt_remedy_class.HALT_REMEDY.get(HALT_PRODUCT_CODE, (None, None))[1] if product else None
    paths = ", ".join(sorted(product or withheld))
    return {
        "reason": withheld_cause_text(withheld),
        "next_action": (
            f"{remedy}: land the withheld paths with coordinator-invoke {LAND_OP} "
            f"'{json.dumps({'run_id': run_id or '<run_id>'})}' or hand-land "
            f"them from the recorded own delta: {paths}"
            if remedy else
            f"land or release the withheld paths, then refire the halted run: {paths}"
        ),
    }


def is_halt_record_path(path: str) -> bool:
    """True when `path` is a run-record path the halt-records commit may stage: run state, sizing, plan,
    delivery or handoff. Any other path is product and lands only through the landing commit. A path under
    the warp home is admitted only as a top-level `CROSS_BOX_RECORD_FILES` name of a run dir."""
    norm = path.replace("\\", "/")
    if not norm.startswith(HALT_RECORD_PREFIXES):
        return False
    if not norm.startswith(record_homes.home_rel("warp") + "/"):
        return True
    return is_cross_box_record(norm)


#: Halt kinds whose reason names the next step, so it rides the baton's ``status_reason``.
_BATON_REASON_KINDS = ("dependents_unstarted", "stage_pending_unresolved", "run_failed")


def _stamp_run_baton(
    worktree_root: Path, run_id: str, kind: str, reason: Optional[str]
) -> tuple[Optional[str], Optional[dict]]:
    """Stamp the baton the run recorded with ``status_reason`` naming the halt; ``status`` and
    ``deployment_state`` stay as they are, so a refire still picks it up. Returns
    ``(baton_rel, error)``: ``baton_rel`` is the stamped path (None when the run recorded no
    readable baton inside the handoffs home), ``error`` is ``{path, error}`` for a refused write."""
    from coordinator_core.frontmatter.primitives import rebuild, split_frontmatter
    from coordinator_core.frontmatter.primitives import insert_fm_field, read_fm_field, replace_fm_field
    from coordinator_core.locked_write import LockTimeout, locked_rmw
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_baton
    from coordinator_core.session.record_homes import home_dir

    rel = read_run_baton(worktree_root, run_id)
    if rel is None:
        return None, None
    abs_path = contained_path(worktree_root / rel, [Path(home_dir(str(worktree_root), "handoffs"))])
    if abs_path is None or not abs_path.is_file():
        return None, None
    # One line: a wrapped scalar makes the baton unreadable to the line-based lineage scan.
    value = " ".join((f"run {run_id} halted: {kind}" + (f": {reason}" if reason else "")).split())

    def compose(old: str) -> str:
        split = split_frontmatter(old)
        if split is None:
            raise ValueError("baton has no frontmatter")
        fm = split.fm_text
        if read_fm_field(fm, "status_reason") is None:
            fm = insert_fm_field(fm, "status_reason", value)
        else:
            fm = replace_fm_field(fm, "status_reason", value)
        return old if fm == split.fm_text else rebuild(split, fm)

    try:
        locked_rmw(abs_path, compose, repo_root=worktree_root)
    except (LockTimeout, OSError, ValueError) as exc:
        return rel, {"path": rel, "error": str(exc)}
    return rel, None


def _baton_cascade(worktree_root: Path, repo_root: Path, run_id: str) -> dict:
    """``{"run_baton_cascade": ...}`` for the run's recorded baton, ``{}`` when it recorded none.
    The op fires only for a baton already terminal; no headroom before the dispatch deadline
    records ``op-unavailable`` and calls nothing."""
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_baton

    rel = read_run_baton(worktree_root, run_id)
    if rel is None:
        return {}
    left = dispatch_abandon.remaining()
    if left is not None and left - dispatch_abandon.REPLY_MARGIN_SECS <= 0:
        return {"run_baton_cascade": {"fired": [], "skipped": [{"baton": rel, "reason": "op-unavailable"}]}}
    from coordinator_core.ops.dispatch_emit.run_baton_cascade import fire_for_batons

    return {"run_baton_cascade": fire_for_batons(worktree_root, repo_root, [rel], None)}


def _stamp_ignored_excluded(record_dir: Path, names: list) -> None:
    """Merge ``names`` into the halted marker's ``run_artifacts.ignored_excluded``; no write when
    ``names`` is empty or the marker is absent. Advisory: never fails the landing."""
    if not names:
        return
    try:
        marker = halted_run._read(record_dir)
        if marker is None:
            return
        block = marker.get(halted_run.HALT_RUN_ARTIFACTS_FIELD)
        block = dict(block) if isinstance(block, dict) else {}
        block["ignored_excluded"] = sorted({*(block.get("ignored_excluded") or ()), *names})
        halted_run._write(record_dir, {**marker, halted_run.HALT_RUN_ARTIFACTS_FIELD: block})
    except Exception:  # noqa: BLE001 -- an advisory stamp must not fail the landing
        pass


#: halted.json key a halt carrying the script's review `prep` reply records its summary under.
HALT_PREP_REPLY_FIELD = "prep_reply"


def _prep_reply_summary(prep: object) -> Optional[dict]:
    """The diagnosable shape of a review prep reply: None for an absent reply, else its verdict,
    error, basis, product count, slice count, excluded paths and claim/peer counts."""
    if not isinstance(prep, dict):
        return None
    slices = prep.get("slices")
    return {
        "verdict": prep.get("verdict"),
        "error": prep.get("error"),
        "basis": prep.get("basis"),
        "product_files": prep.get("product_files"),
        "slices": len(slices) if isinstance(slices, list) else slices,
        "excluded": prep.get("excluded") if isinstance(prep.get("excluded"), list) else [],
        "foreign_claims": len(prep.get("foreign_claims") or []),
        "whole_diff_path": prep.get("whole_diff_path"),
    }


def _unstaged_carry(record_dir: Path, kind: str) -> dict:
    """`write_halt_marker` kwargs (`fire_id`, `extra`) that keep a `driver_exited_unstaged` or `driver_exited_staged_not_landed` marker's own fields through the commit rewrite; `{}` for any other kind."""
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    fields = {
        failed_fire_halt.HALT_DRIVER_EXITED_UNSTAGED: failed_fire_halt.UNSTAGED_EXTRA_FIELDS,
        failed_fire_halt.HALT_DRIVER_EXITED_STAGED_NOT_LANDED: failed_fire_halt.STAGED_EXTRA_FIELDS,
    }.get(kind)
    if fields is None:
        return {}
    prior = halted_run._read(record_dir) or {}
    if prior.get("halted") != kind:
        return {}
    extra = {k: prior[k] for k in fields if k in prior}
    fire_id = prior.get(halted_run.HALT_FIRE_FIELD)
    return {"extra": extra, **({"fire_id": fire_id} if isinstance(fire_id, str) and fire_id else {})}


def executor_error_marker_fields(
    worktree_root: Path, halted: dict, reason: Optional[str], run_id: str, sizing_rel: Optional[str], parsed_request: object
) -> dict:
    """`{halted, reason, next_action, extra}` for an executor-error halt, `{}` for any other halt.

    An executor_error halt, or a stop_rule halt carrying `row` and `agent_index`, lands `row`, `agent_index`,
    `other_row_paths` and a refire `next_action`. A `turn.failed`/`error` provider-refusal line in the named agent's
    stdout switches the kind to provider_refusal (a PM-review exit, `refusal_event` recorded). An unreadable stdout
    keeps executor_error. The row is the halt object's own `row`; the agent number is only the spawn index.
    """
    from coordinator_core.ops.dispatch_emit import executor_error_halt as eeh

    kind = halted.get("halted")
    row = halted.get("row")
    if kind == "stop_rule" and "agent_index" not in halted:
        kind = eeh.true_stop_kind(kind, reason)
        row = row or (eeh.failed_row_of(reason) if kind == eeh.HALT_EXECUTOR_ERROR else None)
    if not isinstance(row, str) or not row:
        return {}
    if not (kind == eeh.HALT_EXECUTOR_ERROR or (kind == "stop_rule" and "agent_index" in halted)):
        return {}
    text = reason or ""
    agent_index = halted.get("agent_index")
    if not isinstance(agent_index, int) or isinstance(agent_index, bool):
        agent_index = eeh.agent_index_of(halted.get("error")) or eeh.agent_index_of(text)
    paths = None
    for source in (halted.get("error"), text):
        paths = eeh.agent_output_paths(source, worktree_root)
        if paths is not None:
            break
    stderr_path, stdout_path = paths if paths is not None else (None, None)
    event = eeh.provider_refusal_event(stdout_path) if stdout_path is not None else None
    other: list = []
    try:
        request = parsed_request[0] if isinstance(parsed_request, tuple) else parsed_request
        row_writes = {c.id: list(c.paths) for c in (getattr(request, "chunks", None) or ())}
        other = eeh.touched_row_paths(stderr_path, stdout_path, row_writes, row)
    except Exception:  # noqa: BLE001 -- other-row paths are advisory; the halt record never fails on them
        other = []
    out_kind = eeh.HALT_PROVIDER_REFUSAL if event is not None else eeh.HALT_EXECUTOR_ERROR
    out_reason = eeh.provider_refusal_reason(row, event) if event is not None else text
    extra: dict = {"row": row, "agent_index": agent_index, "other_row_paths": other}
    if event is not None:
        extra["refusal_event"] = event
    return {
        "halted": out_kind,
        "reason": out_reason or None,
        "next_action": eeh.next_action_for(out_kind, run_id, sizing_rel or "", out_reason, row=row),
        "extra": extra,
    }


def _stamp_prep_reply(record_dir: Path, halted: dict) -> None:
    """Record the halt's review `prep` reply into the halted marker (a null reply as null) so a
    no-slices halt is diagnosable. No write for a halt that carries no `prep` key. Advisory: never
    fails the landing."""
    if "prep" not in halted:
        return
    try:
        marker = halted_run._read(record_dir)
        if marker is None:
            return
        halted_run._write(record_dir, {**marker, HALT_PREP_REPLY_FIELD: _prep_reply_summary(halted.get("prep"))})
    except Exception:  # noqa: BLE001 -- an advisory stamp must not fail the landing
        pass


def _reland_late_writes(
    worktree_root: Path, repo_root: Path, params: dict, run_id: str, record_dir_rel: str, halted: dict,
    sizing_rel: Optional[str], session_id: Optional[str], withheld: dict, process_withheld: dict,
    ignored_out: Optional[list] = None, allowed: Optional[RunRecordPathspec] = None,
) -> Optional[tuple]:
    """After the halt commit, land run-artifact candidates written during the op (file pathspecs only).

    Returns (artifacts, still_changed, relanded) from a fresh snapshot, or None when it cannot be
    taken. Peer-held and not-claimed paths stay withheld (``run_artifacts.landable``); a failed
    second commit leaves the paths changed, so ``residue`` reports them.
    """
    from coordinator_core.ops.dispatch_emit.terminal_commit import _worktree_snapshot
    from coordinator_core.warm.entry_seam import OpUnavailableError

    raw_docs = params.get(run_artifacts.DOC_PATHS_PARAM)
    fresh = within_handoffs_home(worktree_root, run_artifacts.candidate_paths(
        worktree_root, run_id,
        sizing_rel=sizing_rel,
        plan_rel=halted.get(HALT_PLAN_FIELD) if isinstance(halted.get(HALT_PLAN_FIELD), str) else None,
        doc_paths=[d for d in raw_docs if isinstance(d, str)] if isinstance(raw_docs, list) else (),
    ))
    snap = _worktree_snapshot(worktree_root, list(fresh.paths()), [record_dir_rel, RECORD_DIR_ROOT], [])
    if snap is None:
        return None
    fresh = fresh.with_superseded(
        run_artifacts.superseded_runs(
            worktree_root, run_id, sizing_rel, snap.changed, live_run_ids=_live_run_ids(repo_root)
        ),
        RECORD_DIR_ROOT,
    )
    fresh, more = process_artifact_policy.withhold_process_artifacts(worktree_root, fresh)
    from coordinator_core.ops.dispatch_emit.terminal_commit_review import _withhold_reasons

    blocked = {**_withhold_reasons(worktree_root, fresh, record_dir_rel), **withheld, **process_withheld, **more}
    land = run_artifacts.exclude_run_state(run_artifacts.landable(
        worktree_root, fresh, snap.changed,
        snap.ignored_among(run_artifacts.ignored_probe(worktree_root, fresh)), session_id=session_id,
    ))
    if ignored_out is not None:
        ignored_out.extend(land.ignored_excluded)
    withheld.update({p: r for p, r in land.withheld.items() if p not in withheld})
    present = [p for p in land.present if p not in blocked and not halt_product_gates.is_scratch(p)]
    gone = [p for p in land.deleted if p not in blocked and not halt_product_gates.is_scratch(p)]
    if allowed is not None:
        late_product = [p for p in (*present, *gone) if not allowed.allows(p)]
    else:
        late_product = [p for p in (*present, *gone) if not is_halt_record_path(p)]
    withheld.update({p: HALT_PRODUCT_REASON for p in late_product if p not in withheld})
    present = [p for p in present if p not in late_product]
    gone = [p for p in gone if p not in late_product]
    relanded: list = []
    if present or gone:
        left = dispatch_abandon.remaining()
        if left is None or left - dispatch_abandon.REPLY_MARGIN_SECS > 0:
            commit_params: dict = {
                "paths": present + gone,
                "message": f"halted: re-land late run-artifact writes of {run_id}",
                "carry_stopped_runs": False,
                "drop_ignored": True,
                "ignored_untracked": snap.ignored_among(present + gone),
            }
            if allowed is not None:
                commit_params[ALLOW_SET_PARAM] = allowed
            if gone:
                commit_params["deleted_paths"] = gone
                commit_params["declared_reverts"] = gone
            if session_id is not None:
                commit_params["session_id"] = session_id
            try:
                second = _commit_v2_retrying_ref_cas(worktree_root, repo_root, commit_params)
            except OpUnavailableError:
                second = None
            if isinstance(second, dict) and not second.get("error") and not second.get("refused"):
                relanded = present + gone
    again = _worktree_snapshot(worktree_root, list(fresh.paths()), [record_dir_rel, RECORD_DIR_ROOT], [])
    still = set(again.changed) if again is not None else set(snap.changed) - set(relanded)
    return fresh, still, relanded


#: Seconds waited before each re-attempt of a halt commit that failed transiently; its length bounds the retries.
TRANSIENT_COMMIT_BACKOFF_SECS = (0.5, 1.5, 4.0)
#: Error text of a commit that did not land for a reason a later attempt can clear: a dispatch the door could
#: not settle (-32004), a deadline, or a lock a peer holds.
_TRANSIENT_COMMIT_MARKERS = ("-32004", "indeterminate", "timed out", "index.lock", "lock held", "resource busy")
#: Reply key counting the transient re-attempts a halt commit took.
COMMIT_RETRIES_KEY = "commit_retries"


def _pause(seconds: float) -> None:
    import time

    time.sleep(seconds)


def _transient_commit_text(text: object) -> bool:
    lowered = str(text).lower()
    return any(marker in lowered for marker in _TRANSIENT_COMMIT_MARKERS)


def _transient_commit_failure(reply: object) -> bool:
    """True for an uncommitted reply whose error is transient and carries no named refusal: a refusal
    (`blob-drift`, `ref-moved-overlap`, ...) is a verdict on the paths, never retried."""
    return (
        isinstance(reply, dict)
        and not reply.get("committed")
        and not reply.get("refused")
        and (reply.get("code") == -32004 or _transient_commit_text(reply.get("error")))
    )


def _commit_v2_retrying_transient(attempt: Any) -> object:
    """`attempt()` re-called (bounded by `TRANSIENT_COMMIT_BACKOFF_SECS`) while it fails transiently, whether by
    reply or by raising; the last reply carries `COMMIT_RETRIES_KEY` once any retry ran, and an exhausted
    raise propagates. `OpUnavailableError` is never retried."""
    from coordinator_core.warm.entry_seam import OpUnavailableError

    retries = 0
    for wait in (*TRANSIENT_COMMIT_BACKOFF_SECS, None):
        try:
            reply = attempt()
        except OpUnavailableError:
            raise
        except Exception as exc:  # noqa: BLE001 -- re-raised unless transient and a retry remains
            if wait is None or not _transient_commit_text(f"{type(exc).__name__} {exc}"):
                raise
            reply = None
        if reply is not None and (wait is None or not _transient_commit_failure(reply)):
            if retries and isinstance(reply, dict):
                reply[COMMIT_RETRIES_KEY] = retries
            return reply
        _pause(wait)
        retries += 1
    raise AssertionError("unreachable")  # pragma: no cover


LEAKED_PRODUCT_REFUSAL = "halt-record-product-leak"


def _run_git(worktree_root: Path, *args: str) -> Optional[str]:
    from coordinator_core.git.run import run_git

    proc = run_git(["-C", str(worktree_root), *args], timeout=30)
    return proc.stdout if proc.returncode == 0 else None


def _commit_v2_retrying_ref_cas(worktree_root: Path, repo_root: Path, commit_params: dict) -> object:
    """``_commit_v2_unchecked``, then the writer-side invariant: the commit's own tree diff (not the requested
    pathspec) carries record paths only. A commit that carries any other path is undone by a ref CAS back
    to its parent (index entries stay as they were) and replies ``refused: halt-record-product-leak``
    naming the paths, with ``rolled_back`` false when a peer commit already moved the ref. When
    ``commit_params`` carries ``ALLOW_SET_PARAM`` the carried paths are tested against that run-id allow-set
    and an unreadable diff counts as a leak (fail-closed); without it the prefix test applies and an
    unreadable diff passes the reply through."""
    allowed = commit_params.get(ALLOW_SET_PARAM)
    if allowed is not None:
        commit_params = {k: v for k, v in commit_params.items() if k != ALLOW_SET_PARAM}
    reply = _commit_v2_unchecked(worktree_root, repo_root, commit_params)
    sha = reply.get("sha") if isinstance(reply, dict) and reply.get("committed") else None
    if not isinstance(sha, str) or not sha:
        return reply
    changed = _run_git(worktree_root, "diff-tree", "--no-commit-id", "--name-only", "-r", "-z", "--root", sha)
    if changed is None:
        if allowed is None:
            return reply
        leaked = ["<tree diff unreadable>"]
    elif allowed is not None:
        leaked = sorted(p for p in changed.split("\0") if p and not allowed.allows(p))
    else:
        leaked = sorted(p for p in changed.split("\0") if p and not is_halt_record_path(p))
    if not leaked:
        return reply
    parents = (_run_git(worktree_root, "rev-list", "--parents", "-n", "1", sha) or "").split()[1:]
    head = (_run_git(worktree_root, "rev-parse", "HEAD") or "").strip()
    rolled_back = False
    if len(parents) == 1 and head == sha:
        rolled_back = _run_git(worktree_root, "update-ref", "-m", "halt-record commit carried product paths", "HEAD", parents[0], sha) is not None
    return {
        **reply,
        "committed": False,
        "refused": LEAKED_PRODUCT_REFUSAL,
        "error": f"the halt-record commit {sha[:10]} carried non-record path(s): {', '.join(leaked[:8])}"
        + (" (undone)" if rolled_back else " (a later commit moved HEAD; not undone)"),
        "leaked_paths": leaked,
        "rolled_back": rolled_back,
    }


def _commit_v2_unchecked(worktree_root: Path, repo_root: Path, commit_params: dict) -> object:
    """``ceremony.commit_v2`` over ``commit_params``, re-called on the new HEAD when a peer commit wins
    the ref CAS (``git.ref_cas_retry.retry_ref_moved``, bounded) and, bounded, when the commit fails
    transiently (`_commit_v2_retrying_transient`). A peer commit that touched one of the
    named paths ends the loop with ``refused: ref-moved-overlap``. Raises ``OpUnavailableError``.
    Trap: every call rebuilds from the then-current HEAD and the named paths; never reuse a prior tree."""
    from coordinator_core.git import ref_cas_retry
    from coordinator_core.warm.entry_seam import reentrant_dispatch

    def _once() -> object:
        return reentrant_dispatch("ceremony.commit_v2", commit_params, repo_root=repo_root)

    def _attempt() -> object:
        return _commit_v2_retrying_transient(_once)

    def _cas_lost(reply: object) -> bool:
        return (
            isinstance(reply, dict) and not reply.get("committed") and ref_cas_retry.is_ref_moved_text(reply.get("error"))
        )

    reply, overlap = ref_cas_retry.retry_ref_moved(
        worktree_root, [*commit_params.get("paths", ()), *commit_params.get("deleted_paths", ())], _attempt, _cas_lost,
    )
    if overlap and isinstance(reply, dict) and isinstance(reply.get("error"), str):
        reply["refused"] = overlap
    return reply


def _mark_committing(worktree_root: Path, commit_params: dict) -> None:
    """Advance the land record to "committing" with HEAD as base and the value each named path must
    hold: the supplied blob, else the recorded fingerprint, else the checked-in form of the worktree
    bytes read now (the commit is not made yet), None for a deletion. A no-op outside a keyed dispatch."""
    from coordinator_core.ops.dispatch_emit import land_intent

    if land_intent.current() is None:
        return
    from coordinator_core.git.git_state import head_sha
    from coordinator_core.ops.dispatch_emit import kept_work

    supplied = commit_params.get("supplied_blobs") or {}
    digests = commit_params.get("expected_content_sha256") or {}
    gone = set(commit_params.get("deleted_paths") or ())
    wanted: dict = {}
    for path in commit_params.get("paths") or ():
        if path in gone:
            wanted[path] = None
        elif isinstance(supplied.get(path), str) and supplied[path]:
            wanted[path] = {"blob": supplied[path]}
        elif isinstance(digests.get(path), str) and digests[path]:
            wanted[path] = {"sha256": digests[path]}
        else:
            try:
                form = kept_work.checkin_form(worktree_root, path, (worktree_root / path).read_bytes())
            except OSError:
                form = None
            if form is not None:
                wanted[path] = {"blob": kept_work.blob_sha(form)}
    land_intent.mark(
        land_intent.PHASE_COMMITTING, base=head_sha(worktree_root, fresh=True), expected_blobs=wanted,
    )


def _sizing_on_disk(worktree_root: Path, sizing_rel: str) -> bool:
    """True when the run's sizing is a file at ``sizing_rel`` (the only case it is declared); an
    archive-only sizing is false here and true in ``_sizing_recoverable``."""
    return (worktree_root / sizing_rel).is_file()


def _import_from_main_checkout(worktree_root: Path, repo_root: Path, rel: str) -> bool:
    """Copy ``rel`` from the main checkout into ``worktree_root`` when only the main checkout holds it
    (a linked-worktree halt), so it lands like the marker. False, copying nothing, when the main
    checkout is the worktree itself, holds no such file, escapes its root, or the repo's ignore rules
    match ``rel``."""
    candidates = [Path(repo_root)]
    if Path(repo_root).name == ".git":
        candidates.insert(0, Path(repo_root).parent)
    target = worktree_root / rel
    for root in candidates:
        try:
            if root.resolve() == worktree_root.resolve():
                continue
        except OSError:
            continue
        src = contained_path(root / rel, [root])
        if src is None or not src.is_file():
            continue
        if _drop_ignored_records(worktree_root, [rel], []) != [rel]:
            return False
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(src.read_bytes())
        except OSError:
            return False
        return True
    return False


def _sizing_recoverable(worktree_root: Path, sizing_rel: str) -> bool:
    """False when neither the worktree nor the sizings archive holds the sizing (a duplicate archive
    copy counts as missing, the resolver raising ``LedgerRefused``)."""
    from coordinator_core.ops.dispatch_emit.requirements_ledger import LedgerRefused, _sizing_path

    try:
        _sizing_path(worktree_root, sizing_rel)
    except LedgerRefused:
        return False
    return True


def own_print_credited(worktree_root: Path, record_dir_rel: str, paths) -> set:
    """The `paths` whose worktree blob equals the print this run's own `withheld-prints.json` recorded:
    the content is the run's write, so an unanswerable peer claim cannot withhold it. One record read,
    one file read per path, no git spawn; an absent print, absent file or differing blob is not credited."""
    return print_verdicts(worktree_root, record_dir_rel, paths)[0]


def print_verdicts(worktree_root: Path, record_dir_rel: str, paths) -> tuple[set, set]:
    """`(matched, mismatched)` over the `paths` this run's `withheld-prints.json` prints: `matched` holds
    the worktree blob equal to its print, `mismatched` a present print whose blob differs or whose file is
    gone. A path with no print is in neither. One record read, one file read per path, no git spawn."""
    from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx
    from coordinator_core.ops.dispatch_emit.kept_work import fingerprint

    prints = {idx._norm(k): v for k, v in idx._read_prints(worktree_root / record_dir_rel).items() if isinstance(v, str) and v}
    matched: set = set()
    mismatched: set = set()
    if not prints:
        return matched, mismatched
    for p in paths:
        want = prints.get(idx._norm(p))
        if want is not None:
            (matched if fingerprint(worktree_root, p) == want else mismatched).add(p)
    return matched, mismatched


def retry_indeterminate(worktree_root: Path, paths: list, warnings: list, holds: list, own_sid: Optional[str]) -> list:
    """`warnings` after one re-read when any says "claim state indeterminate": the batched lookup runs
    again and its holds join `holds`, so a live hold seen on either read still withholds. A determinate
    first read is returned as is."""
    if not any(w.startswith("claim state indeterminate") for w in warnings):
        return warnings
    from coordinator_core.ops.ceremony import commit_v2

    again: list = []
    second = commit_v2._peer_claim_warnings(worktree_root, paths, again, own_sid=own_sid)
    holds.extend(h for h in again if h not in holds)
    return second


def indeterminate_credited(worktree_root: Path, record_dir_rel: str, paths) -> set:
    """The `paths` an unanswerable peer claim cannot withhold: those whose blob equals this run's own
    print, plus those in the run's manifest `review_declared_paths` unless a present print differs from
    the blob. One record read, one manifest read, one file read per printed path, no git spawn."""
    from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx

    matched, mismatched = print_verdicts(worktree_root, record_dir_rel, paths)
    declared = {
        idx._norm(p) for p in _manifest_doc(worktree_root / record_dir_rel).get("review_declared_paths") or ()
        if isinstance(p, str)
    }
    return matched | {p for p in paths if idx._norm(p) in declared and p not in mismatched}


#: A run minted longer ago than this holds no token; a manifest of such a run is never read as a claim.
TERMINAL_CLAIM_WINDOW_SECONDS = 7 * 24 * 3600


def claimant_runs(worktree_root: Path, own_run_id: str, paths) -> dict:
    """`{path: {run_id: stage}}` for each of `paths` that another run's manifest declares (exact path or
    directory prefix), over the record dirs minted inside `TERMINAL_CLAIM_WINDOW_SECONDS`. `stage` is the
    run's `run-stage.json` stage, `""` when absent, or `"halted"` when its `halted.json` marker reads
    halted, resumed (a successor owns the work), landed, superseded or closed. In-process reads only; never raises."""
    import time

    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit import halted_hold_release
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage
    from coordinator_core.ops.warp_run_deliverable import _manifest_declared

    wanted = {p.replace("\\", "/"): p for p in paths}
    found: dict = {}
    if not wanted:
        return found
    now = time.time()
    try:
        runs = halted_hold_release.record_stamps(worktree_root)
    except Exception:  # noqa: BLE001 -- an unreadable listing names no claimant
        return found
    for run_id, stamp in runs:
        if run_id == own_run_id or stamp is None or now - stamp > TERMINAL_CLAIM_WINDOW_SECONDS:
            continue
        try:
            declared, prefixes, _unreadable = _manifest_declared(run_id, worktree_root)
        except Exception:  # noqa: BLE001
            continue
        hit = [
            orig for norm, orig in wanted.items()
            if norm in declared or any(norm == pre or norm.startswith(pre + "/") for pre in prefixes)
        ]
        if not hit:
            continue
        try:
            over = warp_live.run_is_over(worktree_root, run_id)
        except Exception:  # noqa: BLE001 -- an unreadable marker leaves the run's stage to decide
            over = False
        stage = "halted" if over else (read_run_stage(worktree_root, run_id) or {}).get("stage")
        for orig in hit:
            found.setdefault(orig, {})[run_id] = stage if isinstance(stage, str) else ""
    return found


def terminal_only_claimed(claimants: Mapping[str, Mapping[str, str]], paths) -> set:
    """The `paths` with at least one claimant manifest whose every claimant run is `landed` or `halted`:
    a terminal run holds nothing, so its manifest is no peer claim. A path with no claimant manifest, or
    one live (any other stage) claimant, is not in the result. Pure."""
    return {
        p for p in paths
        if claimants.get(p) and all(stage in ("landed", "halted") for stage in claimants[p].values())
    }


def overlay_partners(worktree_root: Path, withheld, seeded) -> set:
    """The `withheld` python paths that a `seeded` path of the same run tests or imports: a clean-overlay
    verify seeded with the importer but not the module judges a partial change. A stem match on
    `test_<stem>.py` or an import line naming the stem counts; an unreadable file counts for nothing."""
    from coordinator_core.ops.dispatch_emit.own_hunk_candidate import import_pattern

    partners: set = set()
    texts: dict = {}
    for path in withheld:
        if not path.endswith(".py"):
            continue
        stem = Path(path).stem
        pattern = import_pattern(stem)
        for other in seeded:
            if other == path or not other.endswith(".py"):
                continue
            if Path(other).name == f"test_{stem}.py":
                partners.add(path)
                break
            if other not in texts:
                try:
                    texts[other] = (worktree_root / other).read_text(encoding="utf-8", errors="replace")
                except OSError:
                    texts[other] = ""
            if pattern.search(texts[other]):
                partners.add(path)
                break
    return partners


def _own_recorded_cleared(worktree_root: Path, run_id: str, unproduced: list) -> tuple:
    """`(findings, {"foreign_hunks": {path: [{lines, owner}]}}, supplied)`: a finding whose path's every hunk the run
    recorded (`own_hunk_candidate`) is dropped, so an own hunk a peer also recorded lands instead of
    reading as `unknown`; the others stay and name their lines and owner. A path with a peer hunk and an
    own recorded hunk is dropped too, its own-hunks-only blob in `supplied` (`{path: sha}`) so the peer
    hunk stays in the worktree uncommitted and is named under `foreign_hunks`."""
    kept: list = []
    named: dict = {}
    supplied: dict = {}
    for finding in unproduced:
        res = _candidate_for(worktree_root, run_id, finding.path, declared=False)
        if "excluded" in res and not res["excluded"]:
            continue
        hunks = res.get("foreign") or res.get("excluded")
        if "bytes" in res and hunks and _supply(worktree_root, finding.path, res, supplied):
            named[finding.path] = hunks
            continue
        kept.append(finding)
        if hunks:
            named[finding.path] = hunks
    return kept, ({"foreign_hunks": named} if named else {}), supplied


def seed_head_entries(worktree_root: Path, entries: dict) -> None:
    """Hand `_candidate_for` the `{path: (mode, sha)}` HEAD entries its caller already read, for this
    `call_io_scope` and this HEAD, so no path walks the tree spine again; a no-op outside a scope."""
    from coordinator_core.git import call_io_scope
    from coordinator_core.git.git_state import head_sha

    if not entries or not call_io_scope.scope_open():
        return
    head = head_sha(worktree_root)
    for path, entry in entries.items():
        call_io_scope.memo("halt-head-entry", f"{worktree_root}\0{head}\0{path}", lambda: entry)


def _head_entry(worktree_root: Path, path: str) -> Optional[tuple]:
    """`path`'s HEAD `(mode, sha)`, None when HEAD does not hold it; once per scope and HEAD."""
    from coordinator_core.git import call_io_scope
    from coordinator_core.git.git_state import head_blobs, head_sha

    if not call_io_scope.scope_open():
        return head_blobs(worktree_root, [path]).get(path)
    return call_io_scope.memo(
        "halt-head-entry", f"{worktree_root}\0{head_sha(worktree_root)}\0{path}",
        lambda: head_blobs(worktree_root, [path]).get(path),
    )


def _candidate_for(worktree_root: Path, run_id: str, path: str, *, declared: Optional[bool]) -> dict:
    """`own_hunk_candidate.candidate` of `path`'s worktree bytes against its HEAD blob; `{}` when unreadable."""
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.ops.dispatch_emit import kept_work, own_hunk_candidate

    try:
        entry = _head_entry(worktree_root, path)
        stored = read_object(resolve_git_common_dir(worktree_root), entry[1]) if entry else None
        tree = kept_work.checkin_form(worktree_root, path, (worktree_root / path).read_bytes())
        if tree is None or (entry and stored is None):
            return {}
        return own_hunk_candidate.candidate(
            worktree_root, run_id, path, stored[1] if stored else b"", tree, declared=declared,
        )
    except OSError:
        return {}


def _supply(worktree_root: Path, path: str, res: dict, supplied: dict) -> bool:
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import write_object

    try:
        supplied[path] = write_object(resolve_git_common_dir(worktree_root), b"blob", res["bytes"])
    except OSError:
        return False
    return True


def _measured_own_split(
    worktree_root: Path, run_id: str, path: str, read_failures: Optional[dict] = None
) -> Optional[dict]:
    """`own_hunk_candidate`-shaped `{"bytes", "excluded"}` (or a `refused` row) for `path` when the run's
    measured write (its `touched-blobs.json` run blob) lacks a hunk another run recorded: that hunk stays
    out of the blob even though the run's whole-image `kept.json` blob or print carries it (a peer's hunk
    in the tree at the halt rides into both). None when the run recorded no measured blob, no peer hunk
    is in the tree, or the evidence cannot be read: the caller keeps its own verdict, and an unreadable
    evidence failure is written to `read_failures[path]` so the whole-file fallback is visible."""
    try:
        from coordinator_core.git.git_dir import resolve_git_common_dir
        from coordinator_core.git.git_objects import read_object
        from coordinator_core.git.git_state import head_blobs
        from coordinator_core.ops.dispatch_emit import kept_work, own_hunk_candidate as ohc, stranded_sibling
        from coordinator_core.ops.dispatch_emit import run_hunk_claims as rhc
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        measured = (stranded_sibling.read(record_dir(worktree_root, run_id)).get(path) or {}).get("run")
        if not measured:
            return None
        common = resolve_git_common_dir(worktree_root)
        entry = head_blobs(worktree_root, [path]).get(path)
        stored = read_object(common, entry[1]) if entry else None
        tree = kept_work.checkin_form(worktree_root, path, (worktree_root / path).read_bytes())
        if entry and stored is None:
            if read_failures is not None:
                read_failures[path] = "HEAD blob unreadable"
            return None
        if tree is None:
            return None
        head = stored[1] if stored else b""
        head_keys, tree_keys = ohc._key(head), ohc._key(tree)
        hunks = rhc.changed_opcodes(head_keys, tree_keys)
        if not hunks or rhc.exceeds_match_bound(head_keys, tree_keys):
            return None
        own = ohc._blocks(worktree_root, common, path, head_keys, [measured])
        peers = ohc._peer_owners(worktree_root, common, run_id, path, head_keys)
        h_lines, t_lines = head.splitlines(True), tree.splitlines(True)
        out: list = []
        excluded: list = []
        pos = 0
        taken = 0
        for _tag, i1, i2, j1, j2 in hunks:
            block = (tuple(head_keys[i1:i2]), tuple(tree_keys[j1:j2]))
            out += h_lines[pos:i1]
            if block in peers and block not in own:
                out += h_lines[i1:i2]
                excluded.append({"lines": ohc._lines(j1 + 1, j2, j2 == j1), "owner": peers[block]})
            else:
                out += t_lines[j1:j2]
                taken += 1
            pos = i2
        out += h_lines[pos:]
        if not excluded:
            return None
        if not taken:
            first = excluded[0]
            return {"refused": ohc.NO_EVIDENCE, "lines": first["lines"], "owner": first["owner"], "foreign": excluded}
        return {"bytes": b"".join(out), "excluded": excluded}
    except Exception as exc:  # noqa: BLE001 -- unreadable evidence keeps the caller's verdict, recorded
        if read_failures is not None:
            read_failures[path] = f"{type(exc).__name__}: {exc}"
        return None


def _peer_hunks_excluded(worktree_root: Path, run_id: str, paths: list, supplied: dict) -> tuple:
    """`(refused, {"foreign_hunks": {...}})` over `paths` the run declares: a hunk another run recorded
    is left out of the path's own-hunks-only blob (added to `supplied`, the peer hunk stays dirty in the
    worktree); a path whose candidate is refused is returned in `refused`. A path no peer recorded
    changes nothing."""
    from coordinator_core.ops.dispatch_emit import own_hunk_candidate

    refused: list = []
    named: dict = {}
    read_failures: dict = {}
    for path in paths:
        if path in supplied:
            continue
        res = _candidate_for(worktree_root, run_id, path, declared=True)
        # A catalog is cut per op entry: the line-diff fallbacks below never apply to it.
        if own_hunk_candidate.is_catalog(path):
            if "bytes" not in res:
                if res.get("error"):
                    read_failures[path] = f"candidate evidence error: {res['error']}"
                refused.append(path)
            elif res.get("excluded"):
                named[path] = res["excluded"]
                if not _supply(worktree_root, path, res, supplied):
                    refused.append(path)
            continue
        if res and "bytes" in res and res.get("excluded") == []:
            # The whole tree read as the run's own: a credited path (print, kept blob) whose peer hunk rode in.
            res = _measured_own_split(worktree_root, run_id, path, read_failures) or res
        if res.get("error"):
            # Unreadable evidence is not a peer hunk: re-read it to record the typed failure, keep the whole-file credit.
            _measured_own_split(worktree_root, run_id, path, read_failures)
            read_failures.setdefault(path, f"candidate evidence error: {res['error']}")
            continue
        # A file past the match bound is judged by `hunk_provenance.unproduced_hunks` (anchored diff) before
        # this pass; `candidate` can only refuse it as coarse, which would strip a run's own large edit.
        if not res or ("excluded" in res and not res["excluded"]) or res.get("refused") == "coarse":
            continue
        hunks = res.get("foreign") or res.get("excluded")
        named[path] = hunks
        if "bytes" not in res or not _supply(worktree_root, path, res, supplied):
            refused.append(path)
    reply: dict = {}
    if named:
        reply["foreign_hunks"] = named
    if read_failures:
        reply["own_split_read_failed"] = read_failures
    return refused, reply


#: invariant: the prefix ``checkpoint_hunks._withheld_reason`` gives a path whose hunks no baseline attributes.
_NO_BASELINE_REASON = "hunk no run baseline attributes to this run"


def _record_set_owed(
    worktree_root: Path, run_id: str, plan: object, taken: Iterable[str], withheld: Mapping[str, str],
) -> tuple[list, dict, dict]:
    """`(paths, blobs, reply)`: the run's untracked record files (``run_record_set.untracked``, landed
    whole) and dirty tracked record writes (landed as the run's own hunks through
    ``checkpoint_own_blobs``; `blobs` carries a split path's blob), minus `taken` and `withheld` paths.
    A tracked path holding a peer hunk it cannot split off is named in ``reply["record_withheld"]``
    and not landed. Product never enters. Never raises: a failure is ``reply["record_set_error"]``."""
    from coordinator_core.git.checkpoint_hunks import checkpoint_own_blobs
    from coordinator_core.ops.dispatch_emit.run_record_set import run_record_set, split_oversize

    try:
        owed = run_record_set(worktree_root, run_id)
        skip = set(taken) | set(withheld)
        fresh = [p for p in owed.untracked if p not in skip and not halt_product_gates.is_scratch(p)]
        dirty = [p for p in owed.dirty_tracked if p not in skip and not halt_product_gates.is_scratch(p)]
        reasons: dict = {}
        message = f"Checkpoint-Plan: {plan}" if isinstance(plan, str) and plan else ""
        blobs, held = checkpoint_own_blobs(worktree_root, run_id, dirty, message, reasons) if dirty else ({}, [])
        unbaselined = [p for p in held if reasons.get(p, "").startswith(_NO_BASELINE_REASON)]
        if unbaselined:
            refused, split_reply = _peer_hunks_excluded(worktree_root, run_id, unbaselined, blobs)
            held = [p for p in held if p not in unbaselined or p in refused]
            failed = split_reply.get("own_split_read_failed", {})
            reasons.update({p: failed.get(p, "hunk a peer run recorded") for p in refused})
        landable, oversize = split_oversize(worktree_root, [*fresh, *(p for p in dirty if p not in set(held))])
    except Exception as exc:  # noqa: BLE001 -- the record set never fails the halt commit
        return [], {}, {"record_set_error": f"{type(exc).__name__}: {exc}"}
    reply: dict = {}
    if held:
        reply["record_withheld"] = {p: reasons.get(p, "peer hunk") for p in held}
    if owed.incomplete:
        reply["record_set_incomplete"] = True
    if oversize:
        reply["oversize"] = oversize
    return landable, blobs, reply


def _drop_ignored_records(worktree_root: Path, record_paths: list, ignored_excluded: list) -> list:
    """`record_paths` minus every path the repo's ignore rules match, tracked paths included
    (``check-ignore --no-index``); each dropped path is named in `ignored_excluded`. A failed probe drops nothing."""
    from coordinator_core.git.run import run_git

    if not record_paths:
        return list(record_paths)
    proc = run_git(
        ["-C", str(worktree_root), "--no-optional-locks", "check-ignore", "--no-index", "-z", "--stdin"],
        binary=True, input=b"\0".join(p.encode("utf-8", "surrogateescape") for p in record_paths) + b"\0",
    )
    if proc.returncode not in (0, 1):
        return list(record_paths)
    hit = {raw.decode("utf-8", "surrogateescape") for raw in proc.stdout_bytes.split(b"\0") if raw}
    ignored_excluded.extend(sorted(p for p in hit if p not in ignored_excluded))
    return [p for p in record_paths if p not in hit]


def _land(
    worktree_root: Path, repo_root: Path, params: dict, run_id: str, record_dir_rel: str, halted: dict,
    live_leg_unlocated: bool = False,
) -> dict:
    from coordinator_core.git.commit_trailers import _UUID_RE
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.ops.dispatch_emit import kept_work
    from coordinator_core.ops.dispatch_emit.credit_gate import KEPT_REVIEW_CHUNK_ID
    from coordinator_core.ops.dispatch_emit.terminal_commit import _worktree_snapshot
    from coordinator_core.ops.dispatch_emit.terminal_commit_refusals import _error
    from coordinator_core.warm.entry_seam import OpUnavailableError

    from coordinator_core.ops.dispatch_emit.cross_repo_write_refusal import split_sibling_paths
    from coordinator_core.ops.ceremony import commit_v2
    from coordinator_core.ops.dispatch_emit.terminal_commit import _tracked_at_head
    from coordinator_core.ops.dispatch_emit.terminal_commit_ledger import _own_prefix_files
    from coordinator_core.ops.dispatch_emit import landing_integrity
    from coordinator_core.ops.dispatch_emit import landing_targeted_tests

    land_deadline.mark("halted_record_commit.declared")
    base = {"record_dir": record_dir_rel, "halted": halted["halted"]}
    halt_reason = _held_reason(halted)
    run_base = landing_integrity.run_base_for(worktree_root, run_id, params)
    session_id: Optional[str] = params.get("session_id")
    if not (isinstance(session_id, str) and _UUID_RE.fullmatch(session_id)):
        session_id = None

    set_aside_refused = restore_halted_reports(worktree_root, run_id, params.get("script_path"), record_dir_rel)
    parsed_request = _run_request(worktree_root, params.get("script_path"))
    finished = done_chunks(worktree_root, params, parsed_request)
    finished += family_done_chunks(
        worktree_root, record_dir_rel, params, finished, params.get(CONSUMED_RETURNS_PARAM), parsed_request
    )
    declared: dict = {}  # path -> owning chunk id, first declarer wins
    report_cache: dict = {}
    inband = row_returns.inband_reports(params)
    row_returns.seed_report_cache(worktree_root, finished, inband, report_cache)
    refused_footprint: list = []
    finished = [_admit_chunk_footprint(c, refused_footprint) for c in finished]
    if refused_footprint:
        base["refused_footprint"] = list(dict.fromkeys(refused_footprint))
    for chunk in finished:
        if chunk.id == KEPT_REVIEW_CHUNK_ID:
            continue
        for path in list(chunk.paths) + (_own_prefix_files(worktree_root, chunk, report_cache) or []):
            declared.setdefault(path, chunk.id)
    owner = declared
    home, _siblings = split_sibling_paths(list(owner), worktree_root)
    declared = [p for p in home if not p.startswith(record_dir_rel + "/")]
    chunk_writes = tuple(declared)
    land_only: set = set()
    marker_shared: set = set()
    if not params.get("script_path"):
        # Land-only ask: no script names the product, so the marker's withheld paths are it. Not put
        # in ``owner``: no chunk owns them, so the record-only/closure legs never re-withhold them.
        # Every recorded reason is declared; peer-held, sibling and foreign-halted paths are re-withheld
        # by the gates below. Paths come from the marker uncontained: ``snapshot.changed`` bounds them.
        try:
            recorded_reasons = halted_run.halted_withheld_strict(worktree_root / record_dir_rel)
            withheld_recorded = sorted(recorded_reasons)
        except halted_run.UnreadableHaltRecord as exc:
            return _error(f"halt marker unreadable, its paths are held: {exc.reason}", refused=exc.reason, **base)
        recorded, _ = split_sibling_paths(withheld_recorded, worktree_root)
        from coordinator_core.ops.dispatch_emit.sibling_claims import SIBLING_WITHHELD_REASON
        # Only the run's own product held for the halt; a peer-held marker path stays unowned.
        land_only = {p for p in recorded if recorded_reasons.get(p) == kept_work.HALT_RECORD_ONLY}
        declared += [p for p in recorded if p not in declared and not p.startswith(record_dir_rel + "/")]
        # Trap: a re-landed marker lists the shared worktree's dirt (a sibling's paths included) under the
        # shared-dirt reasons; only a chunk-declared or measured own write attributes such a path to this run.
        marker_shared = {
            p for p in recorded
            if recorded_reasons.get(p) in (RUN_DIRT_UNCOMMITTED, SIBLING_WITHHELD_REASON, "peer-held")
        }
        # Trap: a rewritten marker keeps no reasons, so the earlier own-delta record's ``excluded`` names
        # the paths this run already could not attribute to itself.
        marker_shared |= set(_prior_excluded(worktree_root, record_dir_rel)) & set(recorded)
        marker_shared -= set(chunk_writes)
    code_writes = {
        CODE_WRITES_KEY: sorted(p for p in {*chunk_writes, *land_only} if not halt_product_gates.is_scratch(p))
    }
    sizing_rel = record_sizing_rel(worktree_root, run_id) or halted_run.bound_sizing_rel(worktree_root, run_id)
    sizing_missing: Optional[str] = None
    if (
        sizing_rel
        and not Path(sizing_rel).is_absolute()
        and contained_path(worktree_root / sizing_rel, [worktree_root]) is not None
        and sizing_rel not in owner
        and not sizing_rel.startswith(record_dir_rel + "/")
    ):
        if _sizing_on_disk(worktree_root, sizing_rel) or _import_from_main_checkout(
            worktree_root, repo_root, sizing_rel
        ):
            declared.append(sizing_rel)
        elif not _sizing_recoverable(worktree_root, sizing_rel):
            sizing_missing = sizing_rel
    halt_plan_rel = halted.get(HALT_PLAN_FIELD)
    if (
        isinstance(halt_plan_rel, str)
        and halt_plan_rel
        and halt_plan_rel not in declared
        and halt_plan_rel not in owner
        and is_halt_record_path(halt_plan_rel)
        and not (worktree_root / halt_plan_rel).is_file()
        and _import_from_main_checkout(worktree_root, repo_root, halt_plan_rel)
    ):
        declared.append(halt_plan_rel)
    scratch_declared = [p for p in declared if halt_product_gates.is_scratch(p)]
    declared = [p for p in declared if not halt_product_gates.is_scratch(p)]

    land_deadline.mark("halted_record_commit.marker")
    outcome_rel = _persist_run_outcome(worktree_root, run_id, halted, params)
    plan_rel = None
    if (worktree_root / record_dir_rel).is_dir():
        plan_rel, blocking, blocking_items = (
            _ledger_halt_plan_and_blocking(repo_root, halted)
            if marker_kind(halted) == "ledger-check" else (None, (), [])
        )
        if halted["halted"] == "ledger-check" and plan_rel is None:
            plan_rel, blocking, blocking_items = _xs_spine_halt(
                worktree_root, record_dir_rel, halted
            )
        carried = _unstaged_carry(worktree_root / record_dir_rel, marker_kind(halted))
        marker_halted = marker_kind(halted)
        marker_next_action = halted.get("next_action") if isinstance(halted.get("next_action"), dict) else None
        try:
            structured = executor_error_marker_fields(worktree_root, halted, halt_reason, run_id, sizing_rel, parsed_request)
        except Exception:  # noqa: BLE001 -- the structured fields never fail the halt record; the plain marker lands
            structured = {}
        if structured:
            marker_halted, halt_reason = structured["halted"], structured["reason"] or halt_reason
            marker_next_action = structured["next_action"]
            carried = {**carried, "extra": {**carried.get("extra", {}), **structured["extra"]}}
        held_rows, held_resolved = held_rows_split(worktree_root, run_id, plan_rel)
        marker_extra = {
            **carried.get("extra", {}),
            **({"live_leg_probe": "unlocated"} if live_leg_unlocated else {}),
            **({"held_rows_resolved": held_resolved} if held_resolved else {}),
        }
        if marker_extra:
            carried = {**carried, "extra": marker_extra}
        write_halt_marker(
            worktree_root / record_dir_rel,
            halted=marker_halted,
            **carried,
            sizing_rel=sizing_rel,
            plan_rel=plan_rel,
            blocking=blocking if plan_rel else None,
            blocking_items=blocking_items if plan_rel else None,
            run_base_sha=run_base,
            reason=halt_reason,
            next_action=marker_next_action,
            held_rows=held_rows,
            refused_paths=halted.get("refused_paths") if isinstance(halted.get("refused_paths"), list) else None,
        )
        _stamp_prep_reply(worktree_root / record_dir_rel, halted)
    land_deadline.mark("halted_record_commit.artifacts")
    raw_docs = params.get(run_artifacts.DOC_PATHS_PARAM)
    artifacts = within_handoffs_home(worktree_root, run_artifacts.candidate_paths(
        worktree_root, run_id,
        sizing_rel=sizing_rel,
        plan_rel=halted.get(HALT_PLAN_FIELD) if isinstance(halted.get(HALT_PLAN_FIELD), str) else None,
        doc_paths=[d for d in raw_docs if isinstance(d, str)] if isinstance(raw_docs, list) else (),
    ))
    artifacts, process_withheld = process_artifact_policy.withhold_process_artifacts(worktree_root, artifacts)
    if process_withheld:
        declared = [p for p in declared if p != sizing_rel]
        if sizing_rel:
            process_withheld[sizing_rel] = process_artifact_policy.WITHHELD_REASON
    baton_reason = halt_reason if halted["halted"] in _BATON_REASON_KINDS else None
    baton_rel, baton_error = _stamp_run_baton(worktree_root, run_id, halted["halted"], baton_reason)
    if process_withheld:
        if baton_rel is not None:
            process_withheld[baton_rel] = process_artifact_policy.WITHHELD_REASON
    elif baton_rel is not None and baton_rel not in artifacts.by_class.get("baton", ()) and baton_rel not in declared:
        declared.append(baton_rel)
    baton_reply: dict = {"run_baton": baton_error} if baton_error is not None else {}
    land_deadline.mark("halted_record_commit.run_written")
    review_written = _review_written(worktree_root, session_id, run_id)
    review_literals = [] if review_written is None else [
        p for p in review_written if not review_edits.out_of_worktree(review_edits.norm(p))
    ]
    live_ids = _live_run_ids(repo_root)
    run_written = _run_written(worktree_root, session_id, run_id, live_ids)
    touch_written = set(run_written)
    measured_only = _own_measured(worktree_root, run_id, [
        p for p in stage_dirt_snapshot.run_edits(worktree_root, worktree_root / record_dir_rel, [])
        if p not in run_written and not p.startswith(record_dir_rel + "/") and not halt_product_gates.is_scratch(p)
    ], live_ids)
    run_written = run_written + measured_only
    request, _ = _run_request(worktree_root, params.get("script_path"))
    request_chunks = [_admit_chunk_footprint(c, refused_footprint) for c in (request.chunks if request is not None else ())]
    if refused_footprint:
        base["refused_footprint"] = list(dict.fromkeys(refused_footprint))
    request_owned = {p: c.id for c in request_chunks for p in c.paths}
    coded, coded_error = _coded_rows(worktree_root, halted)
    coded_reply: dict = {"coded_rows_unreadable": coded_error} if coded_error else {}
    uncoded_dirt = [
        review_edits.norm(p) for p, cid in request_owned.items() if p not in owner and cid not in coded
    ]
    coded_uncredited_dirt = [
        review_edits.norm(p) for p, cid in request_owned.items()
        if p not in owner and cid in coded and review_edits.norm(p) not in uncoded_dirt
    ]
    manifest_doc = _manifest_doc(worktree_root / record_dir_rel)
    post_candidates = _post_checkpoint_candidates(
        worktree_root, record_dir_rel, manifest_doc,
        {**{p: c for p, c in request_owned.items() if c not in coded}, **owner},
        review_literals, run_written,
    )
    land_deadline.mark("halted_record_commit.snapshot")
    listed = declared + list(artifacts.paths()) + review_literals + run_written
    needs_import_check = any(p.endswith(".py") for p in run_written)
    snapshot = _worktree_snapshot(
        worktree_root, listed + [p for p in [*post_candidates, *uncoded_dirt, *coded_uncredited_dirt] if p not in listed],
        [record_dir_rel, RECORD_DIR_ROOT], ["*.py"] if needs_import_check else [],
    )
    if snapshot is None:
        return _error(f"git status over {record_dir_rel} failed", **base)
    if needs_import_check:
        # Only eviction consumes the extra peer paths from the combined status.
        snapshot.changed = {p for p in snapshot.changed if snapshot.covers(p)}
    land_deadline.mark("halted_record_commit.superseded")
    artifacts = artifacts.with_superseded(
        run_artifacts.superseded_runs(
            worktree_root, run_id, sizing_rel, snapshot.changed, live_run_ids=_live_run_ids(repo_root)
        ),
        RECORD_DIR_ROOT,
    )
    artifacts, more_withheld = process_artifact_policy.withhold_process_artifacts(worktree_root, artifacts)
    process_withheld.update(more_withheld)
    paths, deleted = record_dir_changes(worktree_root, record_dir_rel, snapshot.changed)
    nested_prefix = record_dir_rel + "/"
    for rel in sorted(snapshot.changed):
        if rel.startswith(nested_prefix) and "/" in rel[len(nested_prefix):]:
            (paths if (worktree_root / rel).is_file() else deleted).append(rel)
    record_not_landed = [p for p in (*paths, *deleted) if p.startswith(nested_prefix) and not is_cross_box_record(p)]
    paths = [p for p in paths if not p.startswith(nested_prefix) or is_cross_box_record(p)]
    deleted = [p for p in deleted if not p.startswith(nested_prefix) or is_cross_box_record(p)]
    if process_withheld:
        process_withheld.update({p: process_artifact_policy.WITHHELD_REASON for p in (*paths, *deleted)})
        paths, deleted = [], []

    product: list = []
    gone: list = []
    for path in declared:
        if path not in snapshot.changed:
            continue
        (product if (worktree_root / path).is_file() else gone).append(path)
    land_deadline.mark("halted_record_commit.tracked_at_head")
    tracked_gone = set(_tracked_at_head(worktree_root, gone))
    dropped = [{"path": p, "reason": "deletion-git-cannot-see"} for p in gone if p not in tracked_gone]
    gone = [p for p in gone if p in tracked_gone]
    peer_only = _peer_only_after_checkpoint(
        worktree_root, run_id, halted.get(HALT_PLAN_FIELD), run_base, product + gone
    )
    if peer_only:
        product = [p for p in product if p not in peer_only]
        gone = [p for p in gone if p not in peer_only]
        run_written = [p for p in run_written if p not in peer_only]
        post_candidates = [p for p in post_candidates if p not in peer_only]
        uncoded_dirt = [p for p in uncoded_dirt if p not in peer_only]
        coded_uncredited_dirt = [p for p in coded_uncredited_dirt if p not in peer_only]
    withheld: dict = dict(process_withheld)
    withheld.update({p: halt_product_gates.SCRATCH_EXPORT for p in scratch_declared})

    handled = set(paths) | set(deleted) | set(declared)
    own_record = {p for p in artifacts.paths() if artifacts.class_of(p) == "record-dir"}
    extra_set = run_artifacts.RunArtifacts(
        run_id=run_id,
        by_class={
            cls: tuple(p for p in ps if p not in handled and p not in own_record)
            for cls, ps in artifacts.by_class.items()
        },
        record_dirs=artifacts.record_dirs,
        root=artifacts.root,
    )
    land_deadline.mark("halted_record_commit.ignored_probe")
    record_probe = f"{record_dir_rel}/.record-ignore-probe"
    probed_ignored = snapshot.ignored_among(
        [*run_artifacts.ignored_probe(worktree_root, extra_set), *sorted(own_record), record_probe]
    )
    record_ignored = record_probe in probed_ignored
    extra_artifacts = run_artifacts.landable(
        worktree_root, extra_set, snapshot.changed, probed_ignored, session_id=session_id,
    )
    ignored_excluded = [*extra_artifacts.ignored_excluded, *(p for p in sorted(own_record) if p in probed_ignored)]
    if record_ignored:
        ignored_excluded.extend(p for p in record_not_landed if p not in ignored_excluded)
    withheld.update(extra_artifacts.withheld)
    art_paths = [p for p in extra_artifacts.present if not halt_product_gates.is_scratch(p)]
    art_deleted = [p for p in extra_artifacts.deleted if not halt_product_gates.is_scratch(p)]
    withheld.update({
        p: halt_product_gates.SCRATCH_EXPORT
        for p in (*extra_artifacts.present, *extra_artifacts.deleted) if halt_product_gates.is_scratch(p)
    })

    from coordinator_core.ops.dispatch_emit import sibling_claims
    from coordinator_core.ops.dispatch_emit.terminal_commit_review import _withhold_reasons

    em_withheld = _withhold_reasons(worktree_root, artifacts, record_dir_rel)
    withheld.update({
        p: em_withheld[p]
        for p in (*product, *gone, *art_paths, *art_deleted, *(n for n in map(review_edits.norm, review_literals) if n in snapshot.changed))
        if p in em_withheld
    })

    land_deadline.mark("halted_record_commit.sibling_claims")
    sibling = sibling_claims.sibling_run_claims(
        worktree_root, run_id, product + gone + art_paths + art_deleted + review_literals
    )
    if sibling:
        own_declared = set(owner) | set(paths) | set(deleted) | own_record
        if sizing_rel and sizing_rel != sizing_missing:
            own_declared.add(sizing_rel)
        product, w1 = sibling_claims.filter_own(product, sibling, own_declared)
        gone, w2 = sibling_claims.filter_own(gone, sibling, own_declared)
        art_paths, w3 = sibling_claims.filter_own(art_paths, sibling, own_declared)
        art_deleted, w4 = sibling_claims.filter_own(art_deleted, sibling, own_declared)
        withheld.update({p: sibling_claims.SIBLING_WITHHELD_REASON for p in (*w1, *w2, *w3, *w4)})

    from coordinator_core.ops.dispatch_emit.land_run import foreign_halted_withheld

    land_deadline.mark("halted_record_commit.foreign_halted")
    halt_plan = halted.get(HALT_PLAN_FIELD)
    foreign = foreign_halted_withheld(
        worktree_root, run_id, halt_plan if isinstance(halt_plan, str) else None,
        product + gone + art_paths + art_deleted + review_literals,
    )
    if foreign:
        withheld.update({p: "foreign-halted-withheld" for p in foreign})
        product = [p for p in product if p not in withheld]
        gone = [p for p in gone if p not in withheld]
        art_paths = [p for p in art_paths if p not in withheld]
        art_deleted = [p for p in art_deleted if p not in withheld]

    land_deadline.mark("halted_record_commit.peer_claims")
    holds: list = []
    warnings = commit_v2._peer_claim_warnings(
        worktree_root, product + gone + art_paths + art_deleted, holds, own_sid=session_id
    )
    warnings = retry_indeterminate(
        worktree_root, product + gone + art_paths + art_deleted, warnings, holds, session_id
    )
    held = {p for p, _sid in holds}
    withheld.update({p: "peer-held" for p in sorted(held)})
    peer_held_by: dict = {}
    if holds:
        from coordinator_core.ops.dispatch_emit import peer_claim_contract

        peer_held_by = {"peer_held_by": peer_claim_contract.group(holds)}
    # Warning text is commit_v2._peer_claim_warnings' contract: "claim state indeterminate (<exc>)" or "... for '<path>'".
    indeterminate = [w for w in warnings if w.startswith("claim state indeterminate")]
    if indeterminate:
        # Only declared product paths are withheld on an indeterminate claim; run artifacts (record, sizing) still land.
        everywhere = any(w.startswith("claim state indeterminate (") for w in indeterminate)
        unanswered = [
            p for p in product + gone
            if p not in held and (everywhere or f"claim state indeterminate for {p!r}" in indeterminate)
        ]
        own = indeterminate_credited(worktree_root, record_dir_rel, unanswered)
        rest = [p for p in unanswered if p not in own]
        claimants = claimant_runs(worktree_root, run_id, rest) if rest else {}
        own = own | terminal_only_claimed(claimants, rest)
        rest = [p for p in rest if p not in own]
        seeded = [p for p in product + gone if p in owner and p not in rest]
        partners = overlay_partners(worktree_root, [p for p in rest if p in owner], seeded)
        rest = [p for p in rest if p not in partners]
        withheld.update({p: "peer-claim-indeterminate" for p in rest})
    land_deadline.mark("halted_record_commit.product_gates")
    gated = halt_product_gates.gate_halt_product(
        worktree_root, run_id,
        [p for p in product if p not in withheld and p not in (sizing_rel, baton_rel)],
        [p for p in gone if p not in withheld and p not in (sizing_rel, baton_rel)],
        owner, list(owner),
        plan=halt_plan if isinstance(halt_plan, str) else None,
    )
    withheld.update({
        p: r for p, r in gated.items()
        # A land-only ask's marker paths are the run's product by declaration, never unowned.
        if r != halt_product_gates.UNOWNED_PRODUCT or (halted["halted"] == "ledger-check" and p not in land_only)
    })
    product = [p for p in product if p not in withheld]
    gone = [p for p in gone if p not in withheld]
    art_paths = [p for p in art_paths if p not in withheld]
    art_deleted = [p for p in art_deleted if p not in withheld]
    targeted: Optional[dict] = None
    tfind: list = []
    tcheck = ""
    if halted["halted"] == "ledger-check":
        candidates = [p for p in product + gone if p in owner]
        tfind, tcheck = landing_integrity.landing_test_gate(worktree_root, params, run_id, candidates)
        targeted = {
            "check": tcheck,
            "findings": [{"path": f.path, "reason": f.reason, "detail": f.detail} for f in tfind],
            **({"note": tfind.deleted_note} if tfind.deleted_note else {}),
        }
    foreign_hunks_reply: dict = {}
    own_blobs: dict = {}
    finding_details: dict = {}
    finished_ids = [c.id for c in finished]
    passed = review_passed_chunks(halted, tcheck, finished_ids)
    unexecuted = unexecuted_withholds(
        worktree_root, params.get("script_path"), halted, record_dir_rel, inband, set_aside_refused
    )
    # A chunk lands whole: one of its declared paths already withheld keeps the rest record-only.
    split = {owner[p] for p in owner if p in withheld}
    matched: set = set()
    mismatched: set = set()
    if halted["halted"] == "ledger-check":
        # A failing or absent test verdict does not strand a chunk whose bytes still equal the print the run recorded.
        unpassed = [p for p in product + gone if p in owner and owner[p] not in passed]
        matched, mismatched = print_verdicts(worktree_root, record_dir_rel, unpassed)
        passed = passed | print_matched_chunks(halted, finished_ids, owner, unpassed, matched)
    held_back = [
        p for p in product + gone
        if p in owner and (owner[p] not in passed or owner[p] in split or p in unexecuted)
    ]
    withheld.update({p: unexecuted.get(p, "halt-record-only") for p in held_back})
    # `withheld` keeps the reason other readers key on; the cause is why this gate held the path.
    withheld_causes = {
        p: withheld_cause(halted, p, owner[p], split=split, unexecuted=unexecuted, matched=matched, mismatched=mismatched)
        for p in held_back
    }
    product = [p for p in product if p not in withheld]
    gone = [p for p in gone if p not in withheld]
    # Run artifacts already tracked at HEAD (plan, handoff, sidecars) are staged whole-file too, so
    # they take the same check; the run's own sizing, baton, note and record files carry no foreign hunk.
    # With no write_baseline a tracked artifact other than the halt `plan` is withheld (commit_v2's
    # checkpoint path leaves such a run unchanged).
    land_deadline.mark("halted_record_commit.art_tracked")
    art_tracked = set(_tracked_at_head(worktree_root, [
        p for p in art_paths if p not in (sizing_rel, baton_rel) and artifacts.class_of(p) != "record-dir"
    ]))
    if product or art_tracked:
        # Trap: commit_v2 stages the shared tree's whole file, so a path holding a hunk this
        # run never produced (or no baseline to tell) is withheld, never landed with the peer's hunk.
        from coordinator_core.ops.dispatch_emit import hunk_provenance

        # A land-only declaration owns its marker paths; one the run never baselined has no provenance
        # to check, so it is not re-withheld (a baselined one is still checked).
        from coordinator_core.ops.dispatch_emit import halted_hunk_attribution

        land_deadline.mark("halted_record_commit.hunk_provenance")
        baseline = halted_hunk_attribution._baseline(worktree_root, run_id) or {}
        unproduced = hunk_provenance.unproduced_hunks(
            worktree_root, run_id,
            [p for p in product if p not in land_only or p in baseline] + sorted(art_tracked),
            own_plan=halt_plan if isinstance(halt_plan, str) else None,
        )
        unproduced, foreign_hunks_reply, own_blobs = _own_recorded_cleared(worktree_root, run_id, unproduced)
        withheld.update({f.path: hunk_provenance.FOREIGN_HUNK_UNPRODUCED for f in unproduced})
        finding_details = {f.path: f.detail for f in unproduced if f.detail}
        product = [p for p in product if p not in withheld]
        art_paths = [p for p in art_paths if p not in withheld]
        # A landing product path a peer run also records lands as HEAD plus the run's own hunks.
        land_deadline.mark("halted_record_commit.peer_hunks")
        peer_refused, peer_reply = _peer_hunks_excluded(
            worktree_root, run_id, [p for p in product if p in owner or p in land_only], own_blobs,
        )
        withheld.update({p: hunk_provenance.FOREIGN_HUNK_UNPRODUCED for p in peer_refused})
        for p in peer_refused:
            own_blobs.pop(p, None)
        foreign_hunks_reply = {
            "foreign_hunks": {**foreign_hunks_reply.get("foreign_hunks", {}), **peer_reply.get("foreign_hunks", {})},
            **({"foreign_hunk_findings": finding_details} if finding_details else {}),
            **({"own_split_read_failed": peer_reply["own_split_read_failed"]} if "own_split_read_failed" in peer_reply else {}),
        } if (foreign_hunks_reply or peer_reply or finding_details) else {}
        product = [p for p in product if p not in withheld]
    from coordinator_core.ops.dispatch_emit import own_hunk_candidate

    closed = own_hunk_candidate.close_over(
        worktree_root, paths + product + art_paths, sorted(withheld), own_sources=[*owner, *declared],
    )
    if closed:
        withheld.update(closed)
        paths = [p for p in paths if p not in closed]
        product = [p for p in product if p not in closed]
        art_paths = [p for p in art_paths if p not in closed]
        for p in closed:
            own_blobs.pop(p, None)
    paths = paths + product + art_paths
    deleted = deleted + gone + art_deleted
    product_refused = [p for p in (*paths, *deleted) if not is_halt_record_path(p)]
    if product_refused:
        for p in product_refused:
            withheld[p] = HALT_PRODUCT_REASON
            own_blobs.pop(p, None)
        paths = [p for p in paths if p not in product_refused]
        deleted = [p for p in deleted if p not in product_refused]
    unowned = _unowned_staged(worktree_root, record_dir_rel, em_withheld, [*paths, *deleted], withheld)
    if unowned:
        withheld.update(unowned)
        paths = [p for p in paths if p not in unowned]
        deleted = [p for p in deleted if p not in unowned]
        product = [p for p in product if p not in unowned]
        art_paths = [p for p in art_paths if p not in unowned]
        art_deleted = [p for p in art_deleted if p not in unowned]
        for p in unowned:
            own_blobs.pop(p, None)
    paths, state_paths = _split_run_state(paths, record_dir_rel, record_ignored)
    deleted, state_gone = _split_run_state(deleted, record_dir_rel, record_ignored)
    ignored_excluded.extend(state_paths + state_gone)
    record_paths, record_blobs, record_reply = _record_set_owed(
        worktree_root, run_id, halt_plan, [*paths, *deleted], withheld,
    )
    own_blobs.update(record_blobs)
    landed_classes: dict = {}
    for p in art_paths + art_deleted:
        cls = artifacts.class_of(p)
        if cls:
            landed_classes[cls] = landed_classes.get(cls, 0) + 1
    review_reply: dict = {}
    unlanded: dict = {}
    if review_written is None:
        review_reply["review_edits"] = None
    else:
        verdict = review_edits.partition(
            review_written, changed=snapshot.changed, ignored=snapshot.ignored,
            committed=set(paths) | set(deleted), sibling_declared=sibling, contested=set(),
            present=lambda p: is_admitted_write(p) and (worktree_root / p).is_file(),
        )
        # A halted run lands its halt record and declared writes only; review edits stay in the tree.
        unlanded = {p: HALT_RUN_REASON for p in sorted({*verdict.halt, *verdict.land})}
        probe = [p for p in verdict.land if p != "scratch" and not p.startswith("scratch/")]
        review_holds: list = []
        if probe:
            commit_v2._peer_claim_warnings(worktree_root, probe, review_holds, own_sid=session_id)
        for p, _sid in review_holds:
            unlanded[p] = "peer-held"
            withheld[p] = "peer-held"
    review_reply["review_edits_unlanded"] = unlanded

    # Trap: taken before _record_kept appends kept.json/returns.json to ``paths``; the record files are
    # never post-checkpoint candidates, so they must not count as landed here.
    landed_now = set(paths) | set(deleted) | set(record_paths)
    # Measured run edits carry no touch record, so they take the peer and sibling pass touch-record paths skip.
    measured_gate = [p for p in measured_only if p in run_written and p not in landed_now and p not in withheld]
    if measured_gate:
        from coordinator_core.ops.dispatch_emit import sibling_claims as _sibling_claims

        measured_holds: list = []
        commit_v2._peer_claim_warnings(worktree_root, measured_gate, measured_holds, own_sid=session_id)
        withheld.update({p: "peer-held" for p, _sid in measured_holds})
        measured_claims = _sibling_claims.sibling_run_claims(worktree_root, run_id, measured_gate)
        if measured_claims:
            _, measured_sibling = _sibling_claims.filter_own(measured_gate, measured_claims, set(owner) | set(declared))
            withheld.update({p: _sibling_claims.SIBLING_WITHHELD_REASON for p in measured_sibling if p not in withheld})
    _withhold_run_dirt(
        withheld, [*run_written, *post_candidates, *uncoded_dirt, *coded_uncredited_dirt], snapshot.changed, landed_now,
    )
    eviction = plan_tree_eviction(
        worktree_root, record_dir_rel, run_written, snapshot.changed,
        [*run_written, *owner, *declared], withheld, paths,
        halt_kind=halted.get("halted") if isinstance(halted, dict) else None,
        credited={*touch_written, *owner, *declared, *request_owned, *review_literals},
    )
    own_attributed = {
        *touch_written, *owner, *(p for p in declared if p not in marker_shared), *request_owned, *review_literals,
    }  # not measured_only: stage-dirt is shared
    # Withholds made since the first closure (peer-held, sibling claims, run dirt, eviction) close again.
    run_dirt = {p for p, why in withheld.items() if why == RUN_DIRT_UNCOMMITTED}
    late_closed = own_hunk_candidate.close_over(
        worktree_root, paths, sorted(withheld), own_sources=sorted(own_attributed | run_dirt),
    )
    if late_closed:
        withheld.update(late_closed)
        paths[:] = [p for p in paths if p not in late_closed]
        deleted = [p for p in deleted if p not in late_closed]
        product = [p for p in product if p not in late_closed]
        art_paths = [p for p in art_paths if p not in late_closed]
        for p in late_closed:
            own_blobs.pop(p, None)
    from coordinator_core.ops.dispatch_emit.halt_landed_closure import close_landing

    closed_landing, _pulled, closed_withheld = close_landing(
        worktree_root, list(paths), deleted, sorted(own_attributed & set(paths)), withheld,
    )  # own limited to paths already landing: a pulled partner would never reach ``paths``
    kept_paths = set(closed_landing)
    dropped = {p for p in paths if p not in kept_paths}
    withheld.update({p: closed_withheld[p] for p in dropped if p in closed_withheld})
    if dropped:
        paths[:] = [p for p in paths if p not in dropped]
        deleted = [p for p in deleted if p not in dropped]
        product = [p for p in product if p not in dropped]
        art_paths = [p for p in art_paths if p not in dropped]
        for p in dropped:
            own_blobs.pop(p, None)
    declared_writes = [p for p in declared if p not in marker_shared]  # a marker's shared-dirt paths are not declared
    # Kept off ``paths`` until a commit is due: the record file alone must not turn a no-op halt into a commit.
    touched_paths: list = []
    ownerless = record_touched_blobs(
        worktree_root, record_dir_rel, run_written, touched_paths, dirty=sorted(snapshot.changed),
    )
    ownerless_reply = {"ownerless": ownerless} if ownerless else {}

    if process_withheld:
        # The halt-withheld and halted-run-lookup indexes land under .coordinator-local/ and a foreign
        # repo carries no ignore rule for it, so they would surface as untracked dirt.
        process_artifact_policy.exclude_locally(
            worktree_root, process_withheld, [*artifacts.record_dirs, ".coordinator-local"],
        )

    # The tracked outcome is the halt's landable record when every record-dir file is run state.
    record_present = (worktree_root / record_dir_rel).is_dir()
    outcome_path = run_artifacts.write_tracked_outcome(
        worktree_root, run_id, "halted", halt_kind=halted.get("halted") if isinstance(halted, dict) else None,
    ) if (record_present or paths or deleted) and process_artifact_policy.hosts_coordinator_state(worktree_root) else None
    outcome_changed = False
    if outcome_path:
        if paths or deleted:
            outcome_changed = True
        else:
            outcome_snap = _worktree_snapshot(worktree_root, [outcome_path], [], [])
            outcome_changed = outcome_snap is not None and outcome_path in outcome_snap.changed

    def nothing_to_commit() -> dict:
        _stamp_ignored_excluded(worktree_root / record_dir_rel, ignored_excluded)
        _name_unrecorded(withheld, "halted_record_commit.nothing_to_commit")
        if (worktree_root / record_dir_rel).is_dir():
            halted_run.record_withheld(worktree_root / record_dir_rel, withheld)
        if (worktree_root / record_dir_rel / kept_work.KEPT_FILE).is_file():
            _record_kept(
                worktree_root, record_dir_rel, owner, eviction.kept_view(withheld) if eviction else withheld,
                halted, [], params.get(CONSUMED_RETURNS_PARAM),
                post_candidates=[p for p in post_candidates if p in snapshot.changed], landed=landed_now,
                common_dir=resolve_git_common_dir(worktree_root), manifest_doc=manifest_doc,
            )
        # Trap: a no-op halt still withholds paths; the own delta is what lets the EM hand-land them.
        own_delta_written: list = []
        noop_write_error = None
        if (worktree_root / record_dir_rel).is_dir():
            noop_write_error = _record_withheld_own_delta(
                worktree_root, record_dir_rel, withheld, own_delta_written, run_id,
                kept=_kept_paths(worktree_root, record_dir_rel), own=own_attributed, declared=declared_writes,
            )
        _settle_ledger_pointer(repo_root, run_id, halted, sizing_rel, outcome_rel)
        return {
            "committed": False, "sha": None, "nothing_to_commit": True,
            **own_delta_receipt_reply(
                own_delta_written[0] if own_delta_written else "", written=bool(own_delta_written),
                write_error=noop_write_error, committed=False,
            ),
            **({"withheld": withheld} if withheld else {}),
            **_withheld_reply(withheld, run_id),
            **({"withheld_causes": {p: c for p, c in withheld_causes.items() if p in withheld}}
               if any(p in withheld for p in withheld_causes) else {}),
            **peer_held_by, **code_writes,
            **_halt_contents(withheld, eviction, [], code_writes[CODE_WRITES_KEY], request_chunks, finished),
            **({"run_artifacts": {"landed": [], "withheld": withheld, "ignored_excluded": sorted(set(ignored_excluded))}}
               if ignored_excluded else {}),
            **({"targeted_tests": targeted} if targeted is not None else {}), **review_reply,
            **baton_reply, **coded_reply, **ownerless_reply, **foreign_hunks_reply, **record_reply,
            **_baton_cascade(worktree_root, repo_root, run_id), **base,
        }

    if not paths and not deleted and not outcome_changed and not record_paths:
        return nothing_to_commit()

    paths.extend(p for p in touched_paths if p not in paths)
    _name_unrecorded(withheld, "halted_record_commit.land")
    if (worktree_root / record_dir_rel).is_dir():
        halted_run.record_withheld(worktree_root / record_dir_rel, withheld)
        _stamp_ignored_excluded(worktree_root / record_dir_rel, ignored_excluded)
    kept_reply = _record_kept(
        worktree_root, record_dir_rel, owner, eviction.kept_view(withheld) if eviction else withheld,
        halted, paths, params.get(CONSUMED_RETURNS_PARAM),
        post_candidates=[p for p in post_candidates if p in snapshot.changed], landed=landed_now,
        common_dir=resolve_git_common_dir(worktree_root), manifest_doc=manifest_doc,
    )
    from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE

    own_delta_rel = f"{record_dir_rel}/{WITHHELD_OWN_DELTA_FILE}"
    own_delta_write_error: Optional[str] = None
    own_delta_written = False
    if (worktree_root / record_dir_rel).is_dir():
        _record_withheld_prints(worktree_root, record_dir_rel, withheld, paths)
        own_delta_write_error = _record_withheld_own_delta(
            worktree_root, record_dir_rel, withheld, paths, run_id,
            kept=_kept_paths(worktree_root, record_dir_rel), own=own_attributed, declared=declared_writes,
        )
        own_delta_written = own_delta_rel in paths
    paths[:], kept_state = _split_run_state(paths, record_dir_rel, record_ignored)
    ignored_excluded.extend(kept_state)
    paths.extend(p for p in _drop_ignored_records(worktree_root, record_paths, ignored_excluded) if p not in paths)
    paths[:] = [p for p in paths if not p.startswith(nested_prefix) or is_cross_box_record(p)]
    if outcome_path and outcome_path not in paths:
        paths.append(outcome_path)
    tail = ""
    if sizing_missing:
        tail += f"\nWarning: run sizing {sizing_missing} is absent on disk and not landed; re-size the ask"
    from coordinator_core.ops.dispatch_emit.checkpoint_stamp import run_halted_trailer_lines

    for line in run_halted_trailer_lines(landing_integrity.closing_bases(worktree_root, run_id, params)):
        tail += "\n" + line
    for path in unlanded:
        tail += "\nReview-Edit-Unlanded: " + path
    for path in (kept_reply.get("kept") or {}).get(kept_work.POST_CHECKPOINT_KEY, ()):
        tail += "\nKept-Post-Checkpoint: " + path

    note_claims: dict = {}

    def contents_now(landed: Iterable[str]) -> dict:
        out = _halt_contents(withheld, eviction, landed, code_writes[CODE_WRITES_KEY], request_chunks, finished)
        return {**out, "left_out": {**note_claims, **out["left_out"]}}

    def compose_message(removed: list) -> str:
        named = {**halted, HALT_PLAN_FIELD: plan_rel} if plan_rel and not halted.get(HALT_PLAN_FIELD) else halted
        out = halted_record_message(run_id, named, withheld, contents_now([*paths, *removed])) + tail
        if landed_classes:
            out += "\nLands-Artifacts: " + ", ".join(f"{c}={n}" for c, n in sorted(landed_classes.items()))
        if removed:
            out += "\nRemoves: " + ", ".join(removed)
        return out

    message = compose_message(deleted)
    if eviction is not None:
        try:
            eviction.apply()
        except OSError as exc:
            return _error(f"evicting unimportable run bytes failed: {exc}", **base)
        extra_evicted = {"evicted": eviction.evicted, **({"unimportable": eviction.unimportable} if eviction.unimportable else {})}
    else:
        extra_evicted = {}
    from coordinator_core.ops.dispatch_emit.run_record_set import run_artifact_paths

    try:
        allowed = run_record_pathspec(
            run_id, record_dir_rel,
            [
                *(p for p in (sizing_rel, baton_rel, outcome_rel, outcome_path, halt_plan, delivery_note_rel(run_id)) if isinstance(p, str) and p),
                *run_artifact_paths(worktree_root, run_id),
                # The plan's handoff and evidence are reachable only through this landing's own plan and doc paths.
                *(
                    p for cls in run_artifacts.HALT_LANDABLE_CLASSES for p in artifacts.by_class.get(cls, ())
                    if (worktree_root / p).is_file()
                ),
            ],
        )
    except RecordPathspecError as exc:
        return _error(f"halt-record allow-set refused: {exc}", refused="halt-record-allow-set", **base)
    _, late_product = clamp([*paths, *deleted], allowed)
    if late_product:
        withheld.update({p: HALT_PRODUCT_REASON for p in late_product if p not in withheld})
        paths[:] = [p for p in paths if p not in late_product]
        deleted = [p for p in deleted if p not in late_product]
        product = [p for p in product if p not in late_product]
        art_paths = [p for p in art_paths if p not in late_product]
        for p in late_product:
            own_blobs.pop(p, None)
        message = compose_message(deleted)
    from coordinator_core.ops.dispatch_emit import halt_note_claims

    note_rel = delivery_note_rel(run_id)
    named, note_rewritten = halt_note_claims.settle(
        worktree_root, note_rel, landing=paths, deleted=deleted, withheld=withheld,
    )
    note_claims.update(named)
    if note_rewritten:
        own_blobs.pop(note_rel, None)
        if note_rel not in paths:
            paths.append(note_rel)
    if note_claims:
        message = compose_message(deleted)
    commit_params: dict = {
        "paths": paths, "message": message, "carry_stopped_runs": False, "drop_ignored": True,
        ALLOW_SET_PARAM: allowed,
    }
    if deleted:
        commit_params["deleted_paths"] = deleted
        commit_params["declared_reverts"] = deleted
    if product or art_paths:
        commit_params["ignored_untracked"] = snapshot.ignored_among(paths)
    if session_id is not None:
        commit_params["session_id"] = session_id
        if product:
            from coordinator_core.ops.dispatch_emit.terminal_commit_review import _recorded_fingerprints

            expected = _recorded_fingerprints(worktree_root, session_id, product, paths, deleted, excluded=set())
            if note_rewritten:
                expected.pop(note_rel, None)
            if expected:
                commit_params["expected_content_sha256"] = expected
    supplied = {p: sha for p, sha in own_blobs.items() if p in paths}
    if supplied:
        # The blob lands as supplied; the worktree bytes (peer hunks included) are never re-hashed against it.
        commit_params["supplied_blobs"] = supplied
        if "expected_content_sha256" in commit_params:
            commit_params["expected_content_sha256"] = {
                p: h for p, h in commit_params["expected_content_sha256"].items() if p not in supplied
            }
            if not commit_params["expected_content_sha256"]:
                commit_params.pop("expected_content_sha256")
    left = dispatch_abandon.remaining()
    if left is not None and left - dispatch_abandon.REPLY_MARGIN_SECS <= 0:
        return _error(
            f"ceremony.commit_v2 step not started: {left:.1f}s left before the dispatch deadline; "
            "nothing committed",
            **base,
        )
    _mark_committing(worktree_root, commit_params)
    try:
        reply = _commit_v2_retrying_ref_cas(worktree_root, repo_root, commit_params)
    except OpUnavailableError:
        return _error("ceremony.commit_v2 is not registered", **base)
    if not isinstance(reply, dict):
        return _error(f"unexpected commit_v2 reply: {reply!r}", **base)
    if reply.get("refused") == "blob-drift":
        from coordinator_core.ops.dispatch_emit.terminal_commit import _drift_paths

        drifted = {p for p in _drift_paths(reply.get("blob_drift")) if p in product or p in gone}
        if drifted:
            withheld.update({p: "blob-drift" for p in sorted(drifted)})
            paths = [p for p in paths if p not in drifted]
            deleted = [p for p in deleted if p not in drifted]
            drifted |= set(reclose_pairs(worktree_root, paths, deleted, withheld, own_attributed))
            product = [p for p in product if p not in drifted]
            gone = [p for p in gone if p not in drifted]
            art_paths = [p for p in art_paths if p not in drifted]
            for p in drifted:
                own_blobs.pop(p, None)
            if (worktree_root / record_dir_rel).is_dir():
                halted_run.record_withheld(worktree_root / record_dir_rel, withheld)
                _stamp_ignored_excluded(worktree_root / record_dir_rel, ignored_excluded)
                own_delta_write_error = _record_withheld_own_delta(
                    worktree_root, record_dir_rel, withheld, paths, run_id,
                    kept=_kept_paths(worktree_root, record_dir_rel), own=own_attributed,
                    declared=declared_writes,
                )
                own_delta_written = own_delta_written or own_delta_rel in paths
            commit_params["paths"] = paths
            commit_params["message"] = compose_message(deleted)
            for key in ("deleted_paths", "declared_reverts"):
                if deleted:
                    commit_params[key] = deleted
                else:
                    commit_params.pop(key, None)
            commit_params["ignored_untracked"] = snapshot.ignored_among(paths)
            if "supplied_blobs" in commit_params:
                kept_blobs = {p: s for p, s in commit_params["supplied_blobs"].items() if p in paths}
                if kept_blobs:
                    commit_params["supplied_blobs"] = kept_blobs
                else:
                    commit_params.pop("supplied_blobs")
            if "expected_content_sha256" in commit_params:
                kept_hashes = {p: h for p, h in commit_params["expected_content_sha256"].items() if p in paths}
                if kept_hashes:
                    commit_params["expected_content_sha256"] = kept_hashes
                else:
                    commit_params.pop("expected_content_sha256")
            _mark_committing(worktree_root, commit_params)
            try:
                reply = _commit_v2_retrying_ref_cas(worktree_root, repo_root, commit_params)
            except OpUnavailableError:
                return _error("ceremony.commit_v2 is not registered", **base)
            if not isinstance(reply, dict):
                return _error(f"unexpected commit_v2 reply: {reply!r}", **base)
    restamped: list = []
    if eviction is not None and eviction.evicted and reply.get("committed"):
        restamped = _restamp_evicted_heads(worktree_root, reply.get("sha"), eviction.evicted, record_dir_rel)
    extra: dict = {
        **review_reply, **peer_held_by, **baton_reply, **coded_reply, **kept_reply, **extra_evicted,
        **ownerless_reply, **foreign_hunks_reply, **record_reply,
    }
    if restamped:
        extra["evicted_head_restamped"] = restamped
    publish_error = reply.get("error") or reply.get("refused")
    extra.update(own_delta_receipt_reply(
        own_delta_rel, written=own_delta_written, write_error=own_delta_write_error,
        committed=own_delta_rel in paths,
        publish_error=str(publish_error) if publish_error else None,
    ))
    if not reply.get("error"):
        _settle_ledger_pointer(repo_root, run_id, halted, sizing_rel, outcome_rel)
        extra.update(_baton_cascade(worktree_root, repo_root, run_id))
        late = _reland_late_writes(
            worktree_root, repo_root, params, run_id, record_dir_rel, halted, sizing_rel,
            session_id, withheld, process_withheld, ignored_out=ignored_excluded, allowed=allowed,
        )
        if late is not None:
            artifacts, still_changed, relanded = late
            reply["relanded"] = relanded
            paths = paths + relanded
        else:
            still_changed = set(snapshot.changed) - set(paths) - set(deleted)
        left = run_artifacts.residue(artifacts, still_changed, paths + deleted, withheld)
        if left:
            extra["run_artifact_residue"] = left
    # A halt record stamps no chunk coded; the key stays so callers reading it never KeyError.
    extra["lands_chunks_stamp"] = None
    extra["run_artifacts"] = {"landed": sorted(paths + deleted), "withheld": withheld}
    if ignored_excluded:
        extra["run_artifacts"]["ignored_excluded"] = sorted(set(ignored_excluded))
    if sizing_missing:
        extra["sizing_missing"] = sizing_missing
    if withheld:
        _name_unrecorded(withheld, "halted_record_commit.reply")
        extra["withheld"] = withheld
        extra.update({k: v for k, v in _withheld_reply(withheld, run_id).items() if not reply.get(k)})
    live_causes = {p: c for p, c in withheld_causes.items() if p in withheld}
    if live_causes:
        extra["withheld_causes"] = live_causes
    if dropped:
        extra["dropped"] = dropped
    if targeted is not None:
        extra["targeted_tests"] = targeted
    if tfind:
        extra["advisory"] = landing_targeted_tests.advisory_entries(tfind)
    extra.update(contents_now(paths + deleted))
    return {**reply, "paths": paths + deleted, **extra, **code_writes, **base}  # paths: everything the commit names


def _committed_heads(worktree_root: Path, sha: str, paths: list) -> Optional[dict]:
    """``{path: blob sha in commit sha's tree, None when absent}``; None when git cannot answer."""
    out = _run_git(worktree_root, "ls-tree", "-z", sha, "--", *paths)
    if out is None:
        return None
    heads: dict = {p: None for p in paths}
    for entry in out.split("\0"):
        meta, _, rel = entry.partition("\t")
        fields = meta.split()
        if rel in heads and len(fields) == 3:
            heads[rel] = fields[2]
    return heads


def _restamp_evicted_heads(worktree_root: Path, sha: object, evicted: list, record_dir_rel: str) -> list:
    """After the halt commit ``sha``, stamp each evicted path's ``head`` with the blob that commit's tree
    carries (a ref-CAS retry rebuilds on a moved HEAD, so the HEAD blob read at eviction can differ).
    ``evicted.json`` is a local record, never a halt-record commit path (the record-only leak guard
    refuses it), so the file is rewritten in the tree and not committed. Returns the paths restamped."""
    from coordinator_core.ops.dispatch_emit import halt_tree_evict

    if not isinstance(sha, str) or not sha:
        return []
    heads = _committed_heads(worktree_root, sha, list(evicted))
    if heads is None:
        return []
    return halt_tree_evict.restamp_heads(worktree_root / record_dir_rel, heads)


def reclose_pairs(root: Path, paths: list, deleted: list, withheld: dict, own: Iterable[str]) -> list:
    """Re-run the test/product pair closure over the landing set ``paths`` (in place) after a late withhold,
    to a fixed point; each path that leaves joins ``withheld`` with its reason. Returns the paths removed."""
    from coordinator_core.ops.dispatch_emit.halt_landed_closure import close_landing
    from coordinator_core.ops.dispatch_emit.halted_record_eviction import withhold_tests_of_withheld_product

    removed: list = []
    own_set = set(own)
    while True:  # each round only removes paths, so the loop ends at the fixed point however deep the chain
        before = list(paths)
        withhold_tests_of_withheld_product(root, paths, withheld)
        closed, _pulled, closed_withheld = close_landing(
            root, list(paths), deleted, sorted(own_set), withheld,
        )  # whole own set: a withheld own partner must be seen to split; a pulled path is never added back
        kept = set(closed) & set(paths)
        dropped = [p for p in paths if p not in kept]
        for p in dropped:
            withheld[p] = closed_withheld.get(p, HALT_PRODUCT_REASON)
        paths[:] = [p for p in paths if p in kept]
        removed.extend(p for p in before if p not in paths and p not in removed)
        if len(paths) == len(before):
            break
    return removed


def _own_delta_image(
    root: Path, run_id: str, path: str, *, plain_new_file: bool = False, declared: bool = False,
    derived: Optional[Mapping[str, Any]] = None,
) -> Optional[bytes]:
    """HEAD's LF bytes of `path` plus only the run's own change (a new file's whole LF image); None when no own
    delta can be named. Derived by ``own_delta_live.derive_own_delta`` from the run's base, journal, write
    baseline and the live tree. ``plain_new_file`` (absent from HEAD, no baseline, no journal) names a path the
    run's own records attribute, so its whole LF worktree image stands when the run's base does not resolve.
    ``declared`` (a declared write of the run) keeps the worktree's unjournaled hunks no peer claims.
    ``derived`` is one batched ``derive_own_delta`` answer over every path the caller judges, so the run's
    base, journal and HEAD reads happen once per leg, not once per path."""
    from coordinator_core.ops.dispatch_emit import own_delta_live
    from coordinator_core.ops.dispatch_emit.grind_landing_select import _image_form

    if derived is None:
        derived = own_delta_live.derive_own_delta(root, run_id, [path], declared=[path] if declared else ())
    delta = derived.get(own_delta_live._norm(path))
    if delta is not None and delta.image is not None:
        return delta.image
    if plain_new_file:
        return _image_form(root, path, (root / path).read_bytes(), b"")
    return None


def _kept_paths(root: Path, record_dir_rel: str) -> list:
    """Every path ``kept.json`` records, chunk paths and post-checkpoint paths; [] when it is absent."""
    from coordinator_core.ops.dispatch_emit import kept_work

    return sorted(kept_work.kept_fingerprints(root / record_dir_rel))


def _prior_excluded(root: Path, record_dir_rel: str) -> list:
    """The paths an earlier ``WITHHELD_OWN_DELTA_FILE`` named under ``excluded``; [] when absent or unreadable."""
    from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE

    try:
        doc = json.loads((root / record_dir_rel / WITHHELD_OWN_DELTA_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    excluded = doc.get("excluded") if isinstance(doc, dict) else None
    return [p for p in excluded if isinstance(p, str)] if isinstance(excluded, dict) else []


def _record_withheld_own_delta(
    root: Path, record_dir_rel: str, withheld: dict, paths: list, run_id: str, kept: Iterable[str] = (),
    own: Iterable[str] = (), declared: Iterable[str] = (),
) -> Optional[str]:
    """Write ``WITHHELD_OWN_DELTA_FILE`` beside the marker: per withheld or ``kept`` path attributable to
    this run (its ``own`` or ``declared`` paths, write baseline or own-edit journal; every declared or
    journaled path that differs from HEAD and does not land in this commit is recorded unless a sibling
    claims it), the persisted blob of HEAD's LF
    bytes plus only this run's pre->post change (``own_delta_merge``), so a hand land commits the run's
    hunks and never the whole-image blob a peer's hunks or CRLF ride in (``kept.json`` blobs are the
    staged worktree image, peer dirt included). A path with no landable delta is named under
    ``unlandable``, a path whose own image equals HEAD under ``unchanged`` (diagnostic only; no op reads it); a path the run cannot attribute to itself, a sibling's included, is named with its
    reason under ``excluded`` and never lands. The file joins ``paths`` (in place)."""
    import json
    from pathlib import PurePosixPath

    from coordinator_core.atomic_replace import atomic_write_bytes
    from coordinator_core.authoring_leaks import HeadView
    from coordinator_core.git import kept_pin
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import write_object
    from coordinator_core.ops.dispatch_emit import halted_hunk_attribution, own_edit_journal
    from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE

    baseline = halted_hunk_attribution._baseline(root, run_id) or {}
    journal = own_edit_journal.entries(root / record_dir_rel)
    own = list(own)
    kept = list(kept)
    landing = {halted_hunk_attribution._norm(p) for p in paths if isinstance(p, str)}
    declared = [p for p in declared if isinstance(p, str)]
    own_probe = HeadView(root, [*(p for p in own if isinstance(p, str)), *declared, *journal])
    own_dirty = {
        p for p in own_probe.candidate_paths
        if halted_hunk_attribution._norm(p) not in landing and own_probe.worktree_differs(p)
    }
    candidates = run_artifacts.split_run_state(
        [p for p in sorted({*withheld, *kept, *own_dirty}) if isinstance(p, str)]
    )[0]
    from coordinator_core.ops.dispatch_emit.sibling_claims import SIBLING_WITHHELD_REASON

    claimed = {halted_hunk_attribution._norm(p) for p, why in withheld.items() if why == SIBLING_WITHHELD_REASON}
    declared_norm = {halted_hunk_attribution._norm(p) for p in declared}
    # A kept path staged against a baseline is the run's own work: its unjournaled hunks stand minus peer claims.
    kept_floor = {halted_hunk_attribution._norm(p) for p in kept if isinstance(p, str)} & set(baseline)
    attributed = ({halted_hunk_attribution._norm(p) for p in own} | set(baseline) | declared_norm) - claimed | {
        halted_hunk_attribution._norm(p) for p in journal
    }
    unattributed = [
        p for p in candidates
        if halted_hunk_attribution._norm(p) not in attributed and halted_hunk_attribution._norm(p) not in claimed
    ]
    if unattributed:
        # A path absent from the run's base and present in the worktree is the run's own, whichever leg wrote it.
        from coordinator_core.ops.dispatch_emit import own_delta_live

        attributed |= {
            p for p, d in own_delta_live.derive_own_delta(root, run_id, unattributed).items()
            if d.source == own_delta_live.SOURCE_NEW_FILE and d.image is not None
        }
    wanted = [p for p in candidates if halted_hunk_attribution._norm(p) in attributed]
    excluded = {
        p: (withheld.get(p) if isinstance(withheld.get(p), str) else "unattributed-to-run")
        for p in candidates if p not in wanted
    }
    if not wanted and not excluded:
        return
    common = resolve_git_common_dir(root)
    head = HeadView(root, wanted)
    deltas: dict = {}
    unlandable: list = []
    unchanged: list = []
    declared_all = declared_norm | kept_floor
    declared_wanted = [p for p in wanted if halted_hunk_attribution._norm(p) in declared_all]
    from coordinator_core.ops.dispatch_emit import own_delta_live as _own_delta_live

    try:
        derived = _own_delta_live.derive_own_delta(root, run_id, wanted, declared=declared_wanted) if wanted else {}
    except OSError:
        derived = None  # each path re-derives inside the per-path OSError guard below
    for p in wanted:
        try:
            image = _own_delta_image(
                root, run_id, p, plain_new_file=p not in baseline and head.entry(p) is None and not journal.get(p),
                declared=halted_hunk_attribution._norm(p) in declared_norm | kept_floor, derived=derived,
            )
            if image is None:
                unlandable.append(p)
            elif head.entry(p) is None or image != head.head_bytes(p):
                entry = head.entry(p)
                deltas[p] = {"blob": write_object(common, b"blob", image), "base": entry[1] if entry else None}
            else:
                unchanged.append(p)
        except OSError:
            unlandable.append(p)
    if not deltas and not unlandable and not unchanged and not excluded:
        return
    rel = f"{record_dir_rel}/{WITHHELD_OWN_DELTA_FILE}"
    doc = {
        "paths": deltas,
        **({"unlandable": unlandable} if unlandable else {}),
        **({"unchanged": unchanged} if unchanged else {}),
        **({"excluded": excluded} if excluded else {}),
    }
    try:
        kept_pin.pin_kept(common, PurePosixPath(record_dir_rel).name, [d["blob"] for d in deltas.values()])
        atomic_write_bytes(root / rel, (json.dumps(doc, indent=2) + "\n").encode("utf-8"))
    except OSError as exc:
        return f"write error: {exc}"
    if rel not in paths:
        paths.append(rel)
    return None


def own_delta_receipt_reply(rel: str, *, written: bool, write_error: Optional[str], committed: bool,
                            publish_error: Optional[str] = None) -> dict:
    """The reply field naming ``WITHHELD_OWN_DELTA_FILE``: ``{"withheld_own_delta": rel}`` only when the write
    returned and the commit staged and landed it; otherwise ``{"withheld_own_delta_receipt": {"receipt":
    "unavailable", "reason": ...}}`` with the true reason (write error, not staged, or publish failure).
    ``{}`` when nothing was attempted (no withheld or kept path to record)."""
    if write_error is not None:
        return {"withheld_own_delta_receipt": {"receipt": "unavailable", "reason": write_error}}
    if not written:
        return {}
    if publish_error is not None:
        return {"withheld_own_delta_receipt": {"receipt": "unavailable", "reason": f"publish failure: {publish_error}"}}
    if not committed:
        return {"withheld_own_delta_receipt": {
            "receipt": "unavailable", "reason": "not staged in the halt commit",
        }}
    return {"withheld_own_delta": rel}
