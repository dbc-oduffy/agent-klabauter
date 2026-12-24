"""
grind_compose — the queue-grind engine's composer: edge interpreter, runtime
mutex, bounded downstream-first admission, budget, hand-back (§ Design §
Composer, docs/plans/2026-09-21-bug-blitz-emitter-engine-leg.md's C7 row).

``compose_grind_script`` turns a frozen ``queue_select.Manifest``, a
validated ``grind_profile.Profile`` and resolved appetite knobs into ONE
top-level Workflow ``.mjs`` script -- top-level statements only, never a
wrapper function. ``grind_stages.py`` (C5) supplies every ``agent(...)``
call's text; this module owns the manifest/routing consts, the runtime
mutex, the generic edge interpreter driving those calls PER ROW at run
time, the downstream-first bounded admission gate, the actual-spend
accounting, and the hand-back document. Emit-time admission
(``grind_admission``, via ``queue_emit``) owns the ceiling; the runtime
gates here are a backstop.

**Live routing.** ``ROUTING`` is the profile's own graph, rendered once as
data; a small generic interpreter (``routeAfterTriage``/``followEdge`` in
the emitted script, mirrored by ``route_after_triage``/``follow_edge`` in
the pure-Python model below) reads it at RUN time against whatever the
triage/fix/verify/refute-close agent actually returns, per ROW -- two rows
in the same triage batch can diverge to different graph nodes depending
on their own verdict/size/tradeoff.

**Engine-fixed routing** (DR-404 § Run authority, not a profile knob): a
row triage sizes ``>= grind_vocab.PLAN_WEIGHT_FLOOR`` is sized afresh by the
``coordinator:sizing-scout`` (one call per row): a size below the floor sends
it to ``fix``, and at or above it the row is handed back as ``baton`` naming
its sizing, which the scout's own closing command writes (with the baton
and the row's ``route-to-plan`` ledger mark). A row
below plan weight with a non-empty tradeoff
routes to ``needs-judgment`` unless the row carries an engine-read ``pm_ruling``: the ruling accepted
(``tradeoff_disposition``) continues to fix, and a ruling that rejects it is handed back
``repeat-refused`` naming the ruling (checked at triage-exit AND fix-exit, since a
fixer can surface a tradeoff triage missed); ``NEEDS_PLAN`` maps to
``baton``; ``NEEDS_WIDER_SCOPE`` gets exactly one release-and-reacquire
retry over the union of its locked files plus every extra file, then
``widen-exhausted``; ``PEER_DIRTY`` hands back ``peer-dirty`` directly; a
``verify`` failure gets exactly one retry then ``undo`` then
``rejected-after-retry`` -- or ``stage-dead`` (``undo-failed:``) when
``undo`` does not return ``undone``, so a row whose edits may remain in the
tree is never reported as an ordinary rejection; a node's ``on_fail`` back-edge is traversed at
most once per row.

**Every non-landing row is undone.** A row handed back after a fix stage reported writes
(``widen-exhausted``, ``needs-judgment``, ``baton``, ``manifest-stale``,
``entangled``, ``stage-dead``, and a thrown run's unfinished rows) runs the existing verify-op
reject mode over its accumulated in-root touched, created and removed paths, under its lock, and
keeps its type with ``; undone`` appended -- or becomes ``stage-dead`` (``undo-failed:``) when the
undo does not return ``undone``. ``commit-failed`` is exempt: ``grind-row settle-run`` lands
those rows. ``peer-dirty`` is exempt too: undo withholds only paths a live peer *claims*, and
PEER_DIRTY reports unclaimed dirt, so its reason names the paths left in the tree. A row whose
fix reported no writes makes no undo call. A row that wrote out-of-root paths never ends in a bare
``; undone``: its reason names those paths as left dirty.

STAGE_OUTPUT_TOKENS / batch_reserve live here, not a separate module.
Calibration source (measured once at authoring time, 2026-09-21): this
session's LOCAL per-agent transcripts under
``subagents/workflows/wf_d3e60811-d4c/`` supply the MEDIAN per-agent
output-token total per label prefix: ``triage`` 5786 (n=371), ``close``
8 (n=5), ``fix`` 4 (n=3). **PARTIAL**: no sample anywhere for
``verify``/``commit``/``undo`` -- those stage kinds are simply ABSENT
below, never an invented value or an import-time raise.
``batch_reserve(batch_size)`` is the dominant measured per-call cost times
batch size -- no ``verdict_mix`` parameter; the reserve stays sound over a
partial map.

**Runtime-interpolated prompts, not a static approximation.**
``grind_stages.py``'s ``compose_fix_call``/``compose_verify_op_call``/
``compose_ledger_sweep_call`` each take an
optional ``*_js`` parameter naming a JS runtime expression; when supplied,
the composed prompt is built as static, escaped literal pieces
concatenated (via ``+``) with that live expression, never a static
per-row manifest-path stand-in. This module always supplies the live
expression: a fix's lock-key/"files you hold" clause reads the row's
runtime ``declaredFiles``; an undo runs one ``grind-row undo`` verb
call over the union of the live touched and created paths; the drain's
ledger sweep reads the live ``RUN_ID`` in scope. A finished row never
commits on its own: it queues on ``_pendingCommit`` with its runtime
``touchedFiles``/``createdFiles``/``removedFiles``, and ONE terminal
``dispatch.land_run`` call lands every queued row after the grind
(in a ``finally``, so a halted or throwing run still lands what finished).
After review and adjudication an outer ``finally`` runs ``_runClose()``: one
drain call whose verb sweeps, then writes the whole run record whatever the sweep did, so a throw
still writes the whole run record and lands the run's own writes.
The mutex lock keys
`withLock` acquires are computed from these SAME live values, so the
actual lock scope and the prompt's own description of it never diverge.

Negative-spec: this module performs no runtime read of any transcript,
file, or clock at import or call time; ``compose_grind_script`` is a pure
function of its arguments, except that with ``repo_root`` it first runs
``triage_manifest`` (git/pytest spawns) and ``close_triaged_rows`` (row
closes). It owns no CLI and no op registration; ``queue_emit.py`` (C8)
writes the returned text.

Spec backlink: docs/plans/2026-09-21-bug-blitz-emitter-engine-leg.md
§ Design § Composer, Tasks § C7.
"""
from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import io
import json
import posixpath
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Optional, Sequence

from coordinator_core.contract.grind_vocab import MAX_SPLIT_ITEMS
from coordinator_core.contract import grind_vocab as vocab
from coordinator_core.ops.dispatch_emit import grind_commit_contract as contract
from coordinator_core.ops.dispatch_emit import grind_stages as stages
from coordinator_core.ops.dispatch_emit.semantic_search_prevet import PREVET_SEARCH_RULE
from coordinator_core.distill.prompt_tier import estimate_tokens, over_tier, split_to_tier
from coordinator_core.ops.dispatch_emit import agent_sidecar, pm_adjudication, record_paths
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT
from coordinator_core.ops.dispatch_emit.landing_integrity import REVERIFY_INDETERMINATE
from coordinator_core.ops.dispatch_emit.terminal_commit_params_channel import (
    PARAMS_BLOCK_JS,
    PARAMS_FILE_NAME,
    READ_CAP_BYTES,
)
from coordinator_core.ops.dispatch_emit.emit import (
    ACCEPTED_ROSTER_SCHEMA_VERSIONS,
    NoReviewStageError,
    _AGENT_TYPE_HOST_DEGRADED,
    _BRIEF_PRECEDENCE_CLAUSE,
    _meta_block,
)
from coordinator_core.ops.review_mint.execute_review import compose_execute_review
from coordinator_core.ops.review_mint.roster import parse_execute_review
from coordinator_core.ops._workflow_contract import scrub
from coordinator_core.ops.dispatch_emit.fanout_cost import AGENT_CALL_RE, FanoutCost, with_fanout
from coordinator_core.ops.dispatch_emit.grind_admission import ROW_TOTAL_TOKENS, TOTAL_PER_OUTPUT_CENTI
from coordinator_core.ops.dispatch_emit.grind_profile import Profile
from coordinator_core.ops.dispatch_emit.queue_select import Manifest, ManifestEntry
from coordinator_core.session.output_tree_layout import write_rel
from coordinator_core.ops.workflow_scaffold import _js_string_literal

__all__ = [
    "STAGE_OUTPUT_TOKENS",
    "batch_reserve",
    "build_routing_table",
    "pre_fix_verify_nodes",
    "dedupe_flip_route",
    "covered_retire_route",
    "is_covered_retire_node",
    "route_after_triage",
    "triage_fix_verdict",
    "triage_fix_target",
    "triage_fix_entries",
    "size_fail_reason",
    "follow_edge",
    "Row",
    "run_admission",
    "compose_grind_script",
]


_REVIEW_FIX_PHASE = "Review fixes"
#: Suffixes for a drain reply that reports a failure without saying why. Twins: ``_runClose``.
_NO_SWEEP_REASON = "the relay reported swept=false with no sweep_reason"
_NO_RECORD_REASON = "the relay reported no reason"

STAGE_OUTPUT_TOKENS: dict[str, int] = {
    "triage": 5786,
    "close": 8,
    "fix": 4,
}


def total_tokens(output_tokens: int) -> int:
    """Total (input + output) tokens implied by ``output_tokens``; twin of the emitted ``_spentTotal()``."""
    return -(-output_tokens * TOTAL_PER_OUTPUT_CENTI // 100)


def batch_reserve(batch_size: int) -> int:
    """The fixed per-batch output-token reserve at ``batch_size``.

    Monotone non-decreasing in ``batch_size`` by construction: the dominant
    (highest measured) per-call cost among ``STAGE_OUTPUT_TOKENS`` members
    times ``batch_size`` -- a conservative reserve that stays sound even
    though ``STAGE_OUTPUT_TOKENS`` is a partial map."""
    if batch_size <= 0:
        raise ValueError(f"grind_compose.batch_reserve: batch_size must be positive, got {batch_size!r}")
    dominant = max(STAGE_OUTPUT_TOKENS.values())
    return dominant * batch_size


_TSHIRT_ORDER: tuple[str, ...] = ("XS", "S", "M", "L", "XL", "XXL")

def _tshirt_rank(size: Optional[str]) -> int:
    try:
        return _TSHIRT_ORDER.index(size or "XS")
    except ValueError:
        return 0

_PLAN_WEIGHT_FLOOR_RANK = _tshirt_rank(vocab.PLAN_WEIGHT_FLOOR)

def build_routing_table(profile: Profile) -> dict[str, dict[str, Any]]:
    return {
        node_id: {"kind": node.kind, "edges": dict(node.edges), "on_fail": node.on_fail}
        for node_id, node in profile.graph.items()
    }

def _verify_failed_twice(reason: Any) -> str:
    """Hand-back reason for a row whose verify failed on the retry; carries the verifier's own reason.
    Twin: ``_why`` in ``_verifyStage``."""
    return "verify failed twice" + (f": {str(reason)[:400]}" if reason else "")


def dedupe_flip_route(routing: Mapping[str, dict], triage_node_id: str) -> Optional[str]:
    """The node a retire-verdict ``dedupe`` enters from triage, or None when the profile routes it to a
    hand-back. Twin: ``routeAfterTriage('dedupe', ...)`` in ``_verifyStage``."""
    action = route_after_triage(routing, triage_node_id, "dedupe", None, "")
    return action[1] if action[0] == "node" else None


def _reaches_fix(routing: Mapping[str, dict], start: str) -> bool:
    """Whether ``start`` is a fix node or reaches one through ``edges`` or ``on_fail``. Twin: ``_reachesFix``."""
    seen: set[str] = set()
    stack = [start]
    while stack:
        node_id = stack.pop()
        node = routing.get(node_id)
        if node is None or node_id in seen:
            continue
        seen.add(node_id)
        if node["kind"] == "fix":
            return True
        stack.extend((*node["edges"].values(), *([node["on_fail"]] if node.get("on_fail") else [])))
    return False


def covered_retire_route(routing: Mapping[str, dict], triage_node_id: str, current_node: Optional[str]) -> Optional[str]:
    """The node an already-covered row closes at: the ``dedupe`` route, else the ``discard`` route, whichever
    is a node other than ``current_node`` that reaches no fix node; None when neither qualifies.
    Twin: ``routeCoveredRetire`` in the emitted script."""
    for verdict in ("dedupe", "discard"):
        action = route_after_triage(routing, triage_node_id, verdict, None, "")
        if action[0] == "node" and action[1] != current_node and not _reaches_fix(routing, action[1]):
            return action[1]
    return None


def is_covered_retire_node(routing: Mapping[str, dict], triage_node_id: str, node_id: Optional[str]) -> bool:
    """Whether ``node_id`` is where a ``dedupe`` or ``discard`` verdict enters and no fix node is reachable
    from it: a covering artifact there confirms the verdict. Twin: ``_isCoveredRetire``."""
    for verdict in ("dedupe", "discard"):
        action = route_after_triage(routing, triage_node_id, verdict, None, "")
        if action[0] == "node" and action[1] == node_id and not _reaches_fix(routing, node_id):
            return True
    return False


def _covered_path(covered_by: Any) -> str:
    """The file a ``path:line`` covered_by cites. Twin: ``_coveredPath``."""
    return re.sub(r":\d+(?:[-:]\d+)*$", "", _norm_rel(str(covered_by).strip()))


def pre_fix_verify_nodes(routing: Mapping[str, dict]) -> frozenset[str]:
    """Verify nodes no fix node can reach through ``edges`` or ``on_fail``: they run before any fix,
    so they judge routing (pass leads to fix, refute-close, a hand-back), not the fix.
    Twin: ``VERIFY_PRE_FIX`` in the emitted script."""
    reached: set[str] = set()
    stack = [n for n, node in routing.items() if node["kind"] == "fix"]
    while stack:
        node = routing[stack.pop()]
        for target in (*node["edges"].values(), node.get("on_fail")):
            if target in routing and target not in reached:
                reached.add(target)
                stack.append(target)
    return frozenset(n for n, node in routing.items() if node["kind"] == "verify" and n not in reached)


def _triage_node_id(profile: Profile) -> str:
    for node_id, node in profile.graph.items():
        if node.kind == "triage":
            return node_id
    raise ValueError("profile graph has no triage node")

def _fence_paths(
    paths: Optional[Sequence[str]], source: Optional[Path] = None,
) -> tuple[list[str], list[str]]:
    """Split ``paths`` into repository-relative identities and refused originals.

    A relative name, or an absolute one component-contained under the source,
    maps to one relative identity; traversal, sibling prefixes and foreign drives are refused.
    With a root given, the identity must also resolve inside it (links included) through
    ``_path_guard.contained_path``. Twin: ``_outOfRootPaths`` in ``_ROUTING_HELPERS``.
    """
    from coordinator_core.ops._path_guard import contained_path

    accepted: list[str] = []
    refused: list[str] = []
    roots = [source.absolute().as_posix().rstrip("/") + "/"] if source is not None else []
    windows = any(re.match(r"^[A-Za-z]:/|^//", root) for root in roots)
    destination = source
    for p in paths or []:
        s = str(p).replace("\\", "/")
        if s.startswith("/") or re.match(r"^[A-Za-z]:", s):
            comparable = s.lower() if windows else s
            root = next((r for r in roots if comparable.startswith(r.lower() if windows else r)), "")
            if not root:
                refused.append(p)
                continue
            s = s[len(root):]
        parts: list[str] = []
        for seg in s.split("/"):
            if seg in ("", "."):
                continue
            if seg == "..":
                if not parts:
                    break
                parts.pop()
            elif ":" in seg or "\0" in seg or (windows and seg.endswith((".", " "))):
                break
            else:
                parts.append(seg)
        else:
            rel = "/".join(parts)
            try:
                if rel and (destination is None or contained_path(destination / rel, [destination]) is not None):
                    accepted.append(rel)
                    continue
            except (RuntimeError, ValueError):
                pass
        refused.append(p)
    return list(dict.fromkeys(accepted)), refused


_REPEAT_REFUSED_HEAD = "repeat hand-back refused: this row's earlier ruling already answered this tradeoff: "


def tradeoff_disposition(tradeoff: str, pm_ruling: str, ruling_on_tradeoff: str) -> str:
    """How a reported tradeoff is handled: ``none`` (no tradeoff), ``accepted`` (the row's engine-read
    ``pm_ruling`` accepts it), ``needs-judgment`` (unruled, or the ruling is silent on it) or
    ``repeat-refused`` (ruled and not accepted: fails closed, never re-asks). An agent's claim alone never
    accepts: ``pm_ruling`` must be non-empty. Twin: ``_tradeoffDisposition``."""
    if not tradeoff:
        return "none"
    if not pm_ruling:
        return "needs-judgment"
    if ruling_on_tradeoff == "accepts":
        return "accepted"
    if ruling_on_tradeoff == "silent":
        return "needs-judgment"
    return "repeat-refused"


def route_after_triage(
    routing: Mapping[str, dict],
    triage_node_id: str,
    verdict: str,
    tshirt_size: Optional[str],
    tradeoff: str,
    pm_ruling: str = "",
    ruling_on_tradeoff: str = "",
) -> tuple[str, str]:
    if verdict not in vocab.RETIRE_VERDICTS and _tshirt_rank(tshirt_size) >= _PLAN_WEIGHT_FLOOR_RANK:
        return ("handback", "baton")
    disposition = tradeoff_disposition(tradeoff, pm_ruling, ruling_on_tradeoff)
    if disposition in ("needs-judgment", "repeat-refused"):
        return ("handback", disposition)
    node = routing[triage_node_id]
    target = node["edges"].get(verdict)
    if target is None or target not in routing:
        return ("handback", target or "stage-dead")
    return ("node", target)

def triage_fix_entries(routing: Mapping[str, dict], triage_node_id: str) -> dict[str, str]:
    """Each triage verdict whose edge enters a fix node (directly, or through verify nodes' `pass` edges),
    mapped to that edge's node. A below-plan-weight sizing re-enters the graph at its own row's entry."""
    def reaches_fix(node_id: str, seen: frozenset) -> bool:
        node = routing.get(node_id)
        if node is None or node_id in seen:
            return False
        if node["kind"] == "fix":
            return True
        nxt = node["edges"].get("pass") if node["kind"] == "verify" else None
        return nxt is not None and reaches_fix(nxt, seen | {node_id})

    return {v: t for v, t in routing[triage_node_id]["edges"].items() if reaches_fix(t, frozenset())}


def triage_fix_target(routing: Mapping[str, dict], triage_node_id: str) -> Optional[str]:
    """The one node every fix-reaching triage edge enters; None when there are none or several."""
    targets = set(triage_fix_entries(routing, triage_node_id).values())
    return next(iter(targets)) if len(targets) == 1 else None


def sibling_verify_node_of(routing: Mapping[str, dict], fix_target: Optional[str]) -> Optional[str]:
    """The post-fix verify node a held sibling is checked at: the fix target's `done` edge, when it is a verify node."""
    target = routing.get((routing.get(fix_target) or {}).get("edges", {}).get("done", ""))
    return routing[fix_target]["edges"]["done"] if target and target["kind"] == "verify" else None


def size_fail_reason(scouted: Mapping[str, Any]) -> str:
    """The failed size stage's cause: the exit code (or its absence) and the stderr tail. Twin: ``_sizeFailReason``."""
    code = scouted.get("exit_code")
    tail = str(scouted.get("stderr") or "").strip()[-300:] or "(no stderr)"
    if code is None:
        why = str(scouted.get("reason") or "").strip()
        return f"exit missing: the scout ran no size-chain command; {why + '; ' if why else ''}{tail}"
    return f"exit {code}: {tail}"


def triage_fix_verdict(routing: Mapping[str, dict], triage_node_id: str) -> Optional[str]:
    """The one triage verdict whose edge reaches a fix-kind node; None when there are none or several."""
    edges = routing[triage_node_id]["edges"]
    fix_verdicts = [v for v, t in edges.items() if t in routing and routing[t]["kind"] == "fix"]
    return fix_verdicts[0] if len(fix_verdicts) == 1 else None


_SIZE_CHECK_KEYS = (
    "triaged",
    "triage_handback",
    "split",
    "size_confirmed",
    "size_collapsed",
    "fix_needs_plan",
    "fix_not_reproduced",
    "fix_late_tradeoff",
    "ruled_tradeoff",
    "repeat_refused",
)


def _slug(text: Any) -> str:
    """Lowercase ``text`` reduced to ``[a-z0-9-]``. Twin: ``_slug`` in the emitted script."""
    return re.sub(r"[^a-z0-9-]+", "-", str(text).lower()).strip("-")


def _sizing_path(run_id: str, scouted: Mapping[str, Any], row_id: str) -> str:
    """Repo-relative sizing path for one row. Twin: ``_sizingPath`` in the emitted script."""
    d = str(run_id).replace("-", "")[:8]
    return write_rel(
        "state/sizings",
        f"{d[:4]}-{d[4:6]}-{d[6:8]}-{_slug(scouted.get('name')) or 'sizing'}-{_slug(row_id) or 'row'}.yaml",
    )


#: `grind_size_chain.SKIP_MESSAGE`: the chain exits 0 having written no sizing; a test pins the equality.
SIZE_SKIPPED_MESSAGE = "size skipped: a superseded predecessor already carries route-to-plan"
_SIZE_SKIPPED_HAND_BACK = "; no sizing was written, fire the ask: "


def _size_skipped_reason(row_id: str, path: str, intent: str) -> str:
    """The baton reason for a size chain that skipped: no sizing path, the ask to fire instead. Twin: the `_toSize` loop."""
    return f"{SIZE_SKIPPED_MESSAGE}{_SIZE_SKIPPED_HAND_BACK}Resolve backlog row {row_id} ({path}): {intent}"


#: The params block rides the spawn transcript's computed-task record, which `read_spawn_prompt` caps at
#: `READ_CAP_BYTES`. The transcript stores the prompt JSON-escaped, so the budget is measured on the
#: twice-encoded params, less room for the prompt's own text. Over it, the rows are handed back, never
#: truncated.
PARAMS_ESCAPED_BUDGET = READ_CAP_BYTES - 4096

_SETTLE_HINT_TWIN =" -- land the finished rows with `grind-row settle-run`"

_UNDO_FAILED_HEAD = "undo-failed: verify rejected the fix twice and its edits may remain in the tree"
_UNDO_FAILED_TAIL = " -- the row stays open; restore the touched files by hand"
_NOT_UNDONE_PEER = "not undone (a peer's edits sit on these paths)"
_NOT_UNDONE_OUT_OF_ROOT = "not undone (outside repo_root, left dirty)"
_PRE_FIX_FENCE_HEAD = "no fix applied, declared or widened files outside repo_root (route the need via cross-repo-memo to the owning repo): "
_HISTORICAL_UNDO_FAILED_HEAD = "undo-failed: the fix wrote historical records and its edits may remain in the tree"
_COVERED_UNDO_FAILED_HEAD = "undo-failed: the row was found already covered and its fix edits may remain in the tree"


#: Profiles whose row file is a record of the lesson itself, never a fix target; in `lessons-strip`, `bug`,
#: `debt` and `improvement` the row's own file is a legitimate target. Twin: ``SELF_TARGET_REFUSED_PROFILES``.
SELF_TARGET_REFUSED_PROFILES = frozenset({"lessons"})

#: Profiles with no backlog schema for `grind-row split`; a row of one routes by its verdict however many
#: items triage names. Twin: ``NEVER_SPLIT_PROFILES``.
NEVER_SPLIT_PROFILES = frozenset({"lessons"})

#: Repo-relative files every row of a profile may write through its fix or close, whatever triage
#: declared; each is a lock key of every row's fix and verify stages, so those rows serialize
#: instead of entangling. Absent profile: no shared key.
SHARED_WRITE_KEYS_BY_PROFILE: dict[str, tuple[str, ...]] = {"lessons": ("state/lessons.md",)}


def _norm_rel(path: Any) -> str:
    """A reported path as repo-relative POSIX. Twin: ``_normRel`` in the emitted script."""
    return re.sub(r"^(\./)+", "", str(path).replace("\\", "/"))


def _historical_paths(paths: Sequence[str]) -> list[str]:
    """The reported paths a fix stage may not write. Twin: ``_historicalPaths`` in the emitted script."""
    return [p for p in paths if contract.is_historical_record(_norm_rel(p))]


def _union(*lists: Optional[Sequence[str]]) -> list[str]:
    return list(dict.fromkeys(p for lst in lists for p in (lst or [])))


#: Hand-back types that never run an undo. ``commit-failed``: ``grind-row settle-run`` lands those
#: rows. ``peer-dirty``: undo withholds only live-peer *claims*, and PEER_DIRTY reports unclaimed
#: dirt. Emitted into the script as ``_UNDO_EXEMPT``.
_UNDO_EXEMPT = ("commit-failed", "peer-dirty")


def _has_writes(row: Row) -> bool:
    """Did this row write anything that must be put back? Twin: ``_hasWrites``."""
    return bool(row.removed_files or row.created_files or row.fix_reported)


def _undo_paths(row: Row) -> list[str]:
    """The in-root paths a row's undo restores. Twin: ``_undoPaths``."""
    return _fence_paths(_union(row.touched_files, row.created_files, row.removed_files))[0]


def _nonlanding_undo_failed_head(htype: str) -> str:
    """Head of the stage-dead reason when a non-landing row's undo did not report `undone`."""
    return f"undo-failed: the row was handed back {htype} and its edits may remain in the tree"


def _undo_failed_reason(undo_result: Mapping[str, Any], head: str = _UNDO_FAILED_HEAD) -> str:
    detail = undo_result.get("reason")
    shown = detail or ("" if undo_result.get("outcome") else "the verify stage returned no undo reply")
    return head + (f" ({shown})" if shown else "") + _UNDO_FAILED_TAIL


def follow_edge(routing: Mapping[str, dict], node_id: str, outcome: str, row: "Row") -> tuple[str, str]:
    node = routing[node_id]
    target = node["edges"].get(outcome)
    if target is None:
        on_fail = node.get("on_fail")
        if on_fail and on_fail not in routing:
            return ("handback", on_fail)
        if on_fail and not row.on_fail_used:
            row.on_fail_used = True
            return ("node", on_fail)
        return ("handback", "stage-dead")
    if target not in routing:
        return ("handback", target)
    return ("node", target)


@dataclass
class Row:
    row_id: str
    path: str
    batch_id: str
    node: Optional[str] = None
    fix_node: Optional[str] = None
    verify_feedback: str = ""
    touched_files: list = field(default_factory=list)
    removed_files: list = field(default_factory=list)
    created_files: list = field(default_factory=list)
    declared_files: list = field(default_factory=list)
    widened: bool = False
    verify_retried: bool = False
    dedupe_flipped: bool = False
    rerouted: bool = False
    on_fail_used: bool = False
    done: bool = False
    sha: str = ""
    origin: str = ""
    refute_note: str = ""
    fix_reported: bool = False
    sizing_path: str = ""
    evidence: str = ""
    pm_ruling: str = ""
    fix_outcome: str = ""
    held_by: Optional[str] = None
    green: bool = False
    size_pending: bool = False

@dataclass
class _Batch:
    batch_id: str
    row_ids: list[str]
    triaged: bool = False
    #: Rows already proposed to a refute-close call: the guard is once per ROW, because rows reach
    #: a refute-close node at different times and a later arrival needs its own call.
    closed_rows: set[str] = field(default_factory=set)


_STALE_RULED_REASONS = ("fix outcome NOT_REPRODUCED", "triage verdict needs-judgment")

_EXHAUSTED_REASON = (
    "emit-admitted row; runtime ceiling reached (per-row cost above the measured "
    "admission cost, or runtime budget bound)"
)


def run_admission(
    batches: Sequence[tuple[str, Sequence[str]]],
    routing: Mapping[str, dict],
    triage_node_id: str,
    *,
    reserve: int,
    max_agent_calls: Optional[int] = None,
    budget_tokens: Optional[int] = None,
    budget: Any,
    agent: Callable[[str, str], Any],
    run_id: str = "20260101T000000Z",
    profile: str = "profile",
    has_run_token: bool = True,
    commit_params_sink: Optional[list] = None,
    post_stages: Sequence[str] = (),
    run_close_sink: Optional[list] = None,
    undo_paths_sink: Optional[list] = None,
    pm_rulings: Optional[Mapping[str, str]] = None,
    repo_root: Optional[Path] = None,
    clusters: Optional[Mapping[str, int]] = None,
    hold_ranks: Sequence[int] = (),
) -> dict:
    """Drive the admission policy over ``batches`` (``(batch_id,
    [row_id, ...])`` pairs, in queue order).

    ``clusters`` (row_id -> rank) and ``hold_ranks`` mirror the rendered script's ``CLUSTER_RANKS`` and
    ``CLUSTER_HOLD_RANKS``: in a held cluster the batch's first row leads and its siblings wait, unsized and
    unfixed, until it settles. Twin: ``_holdSiblings`` / ``_settleHolds``.

    Emit-time admission (``grind_admission``, via ``queue_emit``) owns the
    ceiling; the gates here are a runtime backstop. A row handed back
    ``budget-exhausted`` was emit-admitted and outran its measured cost.

    ``budget_tokens``, when given, mirrors the rendered `.mjs`'s
    ``BUDGET_TOKENS`` ceiling: admission halts once the next batch's
    ``reserve`` would carry cumulative spend past it -- independent of
    ``budget.total``/``remaining()`` below.

    ``agent(stage_kind, unit_id) -> result`` is the caller's stub. ``unit_id``
    is a batch id for ``triage``/``refute-close``, a row id for
    ``fix``/``verify``/``commit``/``size``. It is expected to call
    ``budget.spend(n)`` itself (mirroring the real runtime, where every
    agent call is what advances ``budget.spent()``).

    For ``triage`` the stub returns a list of
    ``{"row": id, "verdict": v, "tshirt_size": s, "tradeoff": t}``. For
    ``refute-close`` it returns ``{"confirmed": [...], "refuted": [{"row":
    id, "reason": r}, ...]}``. For ``fix``/``verify`` it returns
    a dict carrying at least ``"outcome"`` (and ``"tradeoff"``/
    ``"extra_files"`` where relevant). A triage record may carry
    ``"declared_files"``. No row commits on its own: a finished row queues, and
    one ``agent("commit", "run")`` call at the end lands the queue, replying
    ``{"committed": bool, "sha", "rows": [{"row_id", "outcome", "sha"}],
    "dropped": [{"row_id", "path", "reason"}], "error", "refused"}``. The params
    that call carries are appended to ``commit_params_sink`` when one is given,
    and a stage that raises still lands the rows finished so far before the
    error propagates. After it one ``adjudicate`` call rules the PM-bound hand-backs, and each ruled
    actionable one re-enters at the fix target with the ruling as its ``pm_ruling`` for a second pass
    and terminal commit. ``post_stages`` names the stage kinds (review, review-fix)
    called once, in order, after that when the grind did not throw. An outer ``finally`` then runs the run close: one ``ledger-sweep`` call (retried once
    if it raises) whose reply is ``{"outcome": "recorded"|"record-failed", "swept", "sweep_reason"}``
    -- a record-failed reply whose reason holds ``RELAY_CORRUPT_HEAD`` re-drives the call once --
    the verb sweeps and writes the record whole; the record and declared paths it carries are
    appended to ``run_close_sink`` before the call, with a ``swept: false`` reply's stage-dead
    appended to the sunk record. A non-landing row with reported writes runs ``verify`` and reads
    its ``undo``; each such call first appends ``{"row", "paths"}`` (the paths the undo receives) to
    ``undo_paths_sink``.
    For ``size`` it returns the
    scout's ``{tshirt, intent, name, exit_code, ...}`` (or ``{}`` for a refusal), ``exit_code``
    being its closing sizing chain's. A ``verify`` that fails a row's final verification also
    carries ``"undo": {"outcome", "reason"}``.

    ``repo_root``, when given, makes a size call with exit 0 hand back a size-step failure
    naming the sizing path when that file is absent under it; ``None`` skips the check. No
    production caller passes it and the rendered script cannot run this check, so the emitted
    handback still trusts exit 0.

    Downstream-first, one admitted batch's row work fully drains before the
    next admission decision -- this reference scheduler never holds more
    than one batch open at once, a compliant (if not maximally concurrent)
    instance of "at most WINDOW batches in flight" (no `window` param here:
    a single-batch-at-a-time scheduler is compliant at every window size).
    The rendered `.mjs` (below) implements the SAME admission invariant
    with real bounded concurrency via an async worker pool, since Node
    cannot be executed to verify true interleaving under pytest."""
    start_spent = budget.spent()

    def _worker_paths(paths: Optional[Sequence[str]]) -> tuple[list[str], list[str]]:
        return _fence_paths(paths, repo_root)

    def _undo_scope(row: Row) -> tuple[list[str], list[str]]:
        return _worker_paths(_union(row.touched_files, row.created_files, row.removed_files))

    rows: dict[str, Row] = {}
    order: list[str] = []
    batch_objs: dict[str, _Batch] = {}
    queue: list[str] = []
    for batch_id, row_ids in batches:
        batch_objs[batch_id] = _Batch(batch_id=batch_id, row_ids=list(row_ids))
        queue.append(batch_id)
        for rid in row_ids:
            rows[rid] = Row(
                row_id=rid, path=rid, batch_id=batch_id, declared_files=[rid],
                pm_ruling=(pm_rulings or {}).get(rid, ""),
            )
            order.append(rid)

    call_log: list[tuple[str, str]] = []
    calls_by_kind: dict[str, int] = {}
    handed_back: list[dict] = []
    settled: list[dict] = []
    admitted: dict[str, _Batch] = {}
    exhausted = False
    pending_commit: list[dict] = []
    run_dirty: set[str] = set()
    terminal_commit_dropped: list[dict] = []
    terminal_params: Optional[dict] = None
    by_refute_origin: dict[str, dict[str, int]] = {}
    by_triage_check: dict[str, int] = {k: 0 for k in _SIZE_CHECK_KEYS}
    pre_fix_verify = pre_fix_verify_nodes(routing)
    fix_target = triage_fix_target(routing, triage_node_id)
    fix_entries = triage_fix_entries(routing, triage_node_id)
    sibling_verify_node = sibling_verify_node_of(routing, fix_target)

    def _bump_refute_origin(origin: str, key: str) -> None:
        entry = by_refute_origin.setdefault(origin, {"confirmed": 0, "refuted": 0})
        entry[key] += 1

    def _record_call(kind: str, unit_id: str) -> Any:
        result = agent(kind, unit_id)
        call_log.append((kind, unit_id))
        calls_by_kind[kind] = calls_by_kind.get(kind, 0) + 1
        return result

    def _handback(row: Row, htype: str, reason: str, tradeoff: str = "", ruling: str = "") -> None:
        row.done = True
        if row.refute_note:
            reason = f"{reason} (revived from a refuted close proposal, origin {row.origin!r}: {row.refute_note!r})"
        if any(h["row"] == row.row_id and h["type"] == htype for h in handed_back):
            return
        entry = {"row": row.row_id, "type": htype, "reason": reason}
        if tradeoff:
            entry["tradeoff"] = tradeoff
        if ruling:
            entry["pm_ruling"] = ruling
        handed_back.append(entry)

    def _apply_route(row: Row, action: tuple[str, str], reason: str, tradeoff: str = "", ruling: str = "") -> None:
        kind, value = action
        if kind == "handback":
            _handback(row, value, reason, tradeoff, ruling)
        else:
            row.node = value

    def _settle_adjudication(entry: dict, verdict: Any) -> None:
        """Attach the adjudication record to one hand-back; fails closed to pmOnly. Twin: ``_settleAdjudication``."""
        if not isinstance(verdict, Mapping) or verdict.get("verdict") not in ("ruled", "spin-out", "pm-only"):
            verdict = None
        gated = bool(verdict) and re.search(
            pm_adjudication.IRREVERSIBLE_GATE_SOURCE, str(verdict.get("externalAction") or ""), re.IGNORECASE
        ) is not None
        pm_only = verdict is None or verdict["verdict"] == "pm-only" or gated
        entry["adjudication"] = {
            "adjudicator": pm_adjudication.ADJUDICATOR_AGENT_TYPE,
            "verdict": verdict["verdict"] if verdict else "unavailable",
            "pmOnly": pm_only,
            "ruling": verdict.get("ruling") if verdict else None,
            "actionable": bool(verdict) and verdict["verdict"] == "ruled" and bool(verdict.get("actionable")) and not pm_only,
        }

    def _adjudicate_pm_bound() -> None:
        """One call over every un-adjudicated PM-bound hand-back; none, no call. Twin: ``_adjudicatePmBound``."""
        pending = [
            h for h in handed_back
            if h["type"] in pm_adjudication.PM_BOUND_HANDBACK_TYPES and "adjudication" not in h
        ]
        if not pending:
            return
        try:
            reply = _record_call("adjudicate", "run")
        except Exception:  # noqa: BLE001 -- a throwing adjudicator is a missing verdict
            reply = None
        if isinstance(reply, Mapping):
            reply = reply.get("rulings")
        rulings = [r for r in reply if isinstance(r, Mapping)] if isinstance(reply, list) else []
        for h in pending:
            _settle_adjudication(h, next((r for r in rulings if r.get("row") == h["row"]), None))

    def _handback_row(row: Row, htype: str, reason: str, tradeoff: str = "", ruling: str = "") -> None:
        """Hand back a non-landing row, undoing its writes first unless its type is exempt. Twin: ``_handBackRow``."""
        row.done = True
        undo_set, left = _undo_scope(row)
        left_note = f"; {_NOT_UNDONE_OUT_OF_ROOT}: {', '.join(left)}" if left else ""
        if htype in _UNDO_EXEMPT or not _has_writes(row) or not undo_set:
            if htype == "peer-dirty" and _has_writes(row) and undo_set:
                reason = f"{reason}; {_NOT_UNDONE_PEER}: {', '.join(undo_set)}"
            _handback(row, htype, reason + left_note, tradeoff, ruling)
            return
        shared = _entangle_peers(row, undo_set)
        if shared:
            htype, reason = "entangled", f"{reason}; its undo would revert paths a peer queued for the terminal commit: {shared}"
        if undo_paths_sink is not None:
            undo_paths_sink.append({"row": row.row_id, "paths": list(undo_set)})
        try:
            undo_result = (_record_call("verify", row.row_id) or {}).get("undo") or {}
        except Exception as err:  # noqa: BLE001 -- an undo that throws is an undo that did not land
            undo_result = {"outcome": "undo-failed", "reason": str(err)}
        if undo_result.get("outcome") != "undone":
            _handback(row, "stage-dead", _undo_failed_reason(undo_result, _nonlanding_undo_failed_head(htype)))
            return
        _handback(row, htype, f"{reason}; undone{' in repo_root' if left else ''}{left_note}", tradeoff, ruling)

    def _apply_route_row(row: Row, action: tuple[str, str], reason: str) -> None:
        kind, value = action
        if kind == "handback":
            _handback_row(row, value, reason)
        else:
            row.node = value

    def _queue_commit(row: Row) -> None:
        row.done = True
        row.green = bool(row.fix_node and row.fix_outcome == "done" and not row.dedupe_flipped)
        paths = list(dict.fromkeys([*row.touched_files, *row.created_files]))
        deleted = list(dict.fromkeys(row.removed_files))
        pending_commit.append({"row_id": row.row_id, "outcome": "settled", "paths": paths, "deleted_paths": deleted})
        run_dirty.update(paths, deleted)

    def _entangle_peers(row: Row, undo_paths: Sequence[str]) -> str:
        hit = {p for p in undo_paths if p in run_dirty}
        collided = [
            q for q in pending_commit
            if q["row_id"] != row.row_id and hit & {*q["paths"], *q["deleted_paths"]}
        ]
        if not collided:
            return ""
        shared = ", ".join(sorted(hit))
        for q in collided:
            pending_commit.remove(q)
        run_dirty.clear()
        for q in pending_commit:
            run_dirty.update(q["paths"], q["deleted_paths"])
        for q in collided:
            _handback_row(
                rows[q["row_id"]], "entangled",
                f"a co-file row's undo would revert paths this row queued for the terminal commit: {shared}",
            )
        return shared

    def _halt_reason(grind_err: Optional[BaseException]) -> Optional[str]:
        if exhausted:
            return "budget-exhausted"
        return (str(grind_err) or "error") if grind_err else None

    def _terminal_commit(grind_err: Optional[BaseException]) -> None:
        nonlocal terminal_params, terminal_commit_dropped
        if not pending_commit:
            return
        queued = []
        for q in sorted(pending_commit, key=lambda q: q["row_id"]):
            paths, escaped = _worker_paths(q["paths"])
            deleted, escaped_deleted = _worker_paths(q["deleted_paths"])
            if escaped or escaped_deleted:
                _handback(rows[q["row_id"]], "commit-failed", _PRE_FIX_FENCE_HEAD + ", ".join(escaped + escaped_deleted))
            else:
                queued.append({**q, "paths": paths, "deleted_paths": deleted})
        pending_commit.clear()
        run_dirty.clear()
        if not queued:
            return

        def _fail_all(reason: str) -> None:
            for q in queued:
                _handback(rows[q["row_id"]], "commit-failed", reason)

        if not has_run_token:
            _fail_all("no run token in the fire args: the terminal commit cannot run" + _SETTLE_HINT_TWIN)
            return
        halted = _halt_reason(grind_err)
        terminal_params = {"profile": profile, "rows": queued, "halted": halted}
        full_params = {"run_id": run_id, "grind": terminal_params}
        size = len(json.dumps(json.dumps(full_params, separators=(",", ":"))))
        if size > PARAMS_ESCAPED_BUDGET:
            _fail_all(
                f"terminal commit params are {size} bytes escaped, over the {PARAMS_ESCAPED_BUDGET} "
                "the spawn transcript can carry; the rows stay on disk" + _SETTLE_HINT_TWIN
            )
            return
        if commit_params_sink is not None:
            commit_params_sink.append(full_params)
        reply = _record_call("commit", "run") or {}
        if reply.get("committed") is not True:
            why = reply.get("refused") or reply.get("error")
            _fail_all("terminal commit did not land" + (f": {why}" if why else "") + _SETTLE_HINT_TWIN)
            return
        terminal_commit_dropped = [*terminal_commit_dropped, *(reply.get("dropped") or [])]
        has_rows = isinstance(reply.get("rows"), list)
        landed = {r["row_id"]: r for r in reply["rows"]} if has_rows else {}
        unlanded = {u["row_id"]: u for u in (reply.get(contract.UNLANDED_KEY) or [])}
        for q in queued:
            hit = landed.get(q["row_id"])
            row = rows[q["row_id"]]
            if q["row_id"] in unlanded:
                why_unlanded = unlanded[q["row_id"]].get("reason") or "the already-landed commit did not carry this row"
                _handback(row, "commit-failed", why_unlanded + _SETTLE_HINT_TWIN)
                continue
            if hit is None:
                drops = [f"{d['path']} ({d['reason']})" for d in terminal_commit_dropped if d["row_id"] == q["row_id"]]
                _handback(
                    row, "commit-failed",
                    "every path of this row was dropped from the terminal commit"
                    + (": " + ", ".join(drops) if drops else "") + _SETTLE_HINT_TWIN,
                )
                continue
            sha = hit.get("sha")
            if not isinstance(sha, str) or not sha.strip():
                _handback(row, "commit-failed", "terminal commit returned no row SHA" + _SETTLE_HINT_TWIN)
                continue
            row.sha = sha
            if not any(entry["row"] == row.row_id for entry in settled):
                settled.append({"row": row.row_id, "outcome": "committed", "sha": sha})

    def _pending_row(batch: _Batch) -> Optional[Row]:
        """First live row, rows waiting at a refute-close node last so one close call covers every arrival."""
        waiting: Optional[Row] = None
        for rid in batch.row_ids:
            row = rows[rid]
            if row.done or row.node is None or row.held_by:
                continue
            if routing[row.node]["kind"] != "refute-close":
                return row
            if waiting is None:
                waiting = row
        return waiting

    def _batch_done(batch: _Batch) -> bool:
        return all(rows[rid].done for rid in batch.row_ids)

    def _split_row(row: Row) -> None:
        """Mint one backlog row per triaged item and close the parent; the parent and the children
        queue for the terminal commit. Twin: ``_splitRow``."""
        row.origin = "triage:split"
        try:
            reply = _record_call("split", row.row_id) or {}
        except Exception as err:  # noqa: BLE001 -- a split that throws is a split that did not land
            reply = {"outcome": "split-failed", "reason": str(err)}
        children = reply.get("children") if reply.get("outcome") == "split" else None
        if not isinstance(children, list) or len(children) < 2:
            _handback(row, "stage-dead", f"split failed: {reply.get('reason') or 'no children returned'}")
            return
        by_triage_check["split"] += 1
        parent_dir = posixpath.dirname(row.path)
        row.touched_files = [row.path]
        row.created_files = [posixpath.join(parent_dir, f"{child}.yaml") for child in children]
        _queue_commit(row)

    def _triage_batch(batch: _Batch) -> None:
        batch.triaged = True
        seen: set[str] = set()
        to_size: list[Row] = []

        def _ingest(result: Any, scope: Sequence[str]) -> None:
            for rec in result or []:
                _ingest_record(rec, scope)

        def _ingest_record(rec: dict, scope: Sequence[str]) -> None:
            if rec["row"] not in scope:
                return
            row = rows[rec["row"]]
            seen.add(rec["row"])
            by_triage_check["triaged"] += 1
            if rec.get("declared_files"):
                row.declared_files = list(rec["declared_files"])
            row.origin = f"triage:{rec['verdict']}"
            items = rec.get("items") or []
            if len(items) > MAX_SPLIT_ITEMS:
                by_triage_check["triage_handback"] += 1
                _handback_row(
                    row, "needs-judgment",
                    f"triage named {len(items)} independent items, over the split cap of {MAX_SPLIT_ITEMS}",
                )
                return
            if len(items) >= 2 and profile not in NEVER_SPLIT_PROFILES:
                _split_row(row)
                return
            tradeoff = rec.get("tradeoff", "") if rec.get("has_tradeoff") else ""
            on_tradeoff = rec.get("ruling_on_tradeoff", "")
            action = route_after_triage(
                routing, triage_node_id, rec["verdict"], rec.get("tshirt_size"), tradeoff,
                row.pm_ruling, on_tradeoff,
            )
            if (
                profile in SELF_TARGET_REFUSED_PROFILES and action[0] == "node" and _reaches_fix(routing, action[1])
                and _norm_rel(row.path) in {_norm_rel(p) for p in rec.get("declared_files") or []}
            ):
                by_triage_check["triage_handback"] += 1
                _handback_row(row, "needs-judgment", f"triage targeted the lesson row itself: {row.path}")
                return
            if action == ("handback", "baton"):
                to_size.append(row)
                return
            if action[0] == "handback":
                by_triage_check["triage_handback"] += 1
            if tradeoff and action == ("handback", "repeat-refused"):
                by_triage_check["repeat_refused"] += 1
                _apply_route(row, action, _REPEAT_REFUSED_HEAD + row.pm_ruling, tradeoff, row.pm_ruling)
            elif tradeoff and action == ("handback", "needs-judgment"):
                _handback_row(row, "needs-judgment", f"triage reported a tradeoff: {tradeoff}", tradeoff)
            else:
                if tradeoff:
                    by_triage_check["ruled_tradeoff"] += 1
                if action[0] == "handback" and action[1] in pm_adjudication.PM_BOUND_HANDBACK_TYPES:
                    _handback_row(row, action[1], f"triage verdict {rec['verdict']!r}")
                else:
                    _apply_route(row, action, f"triage verdict {rec['verdict']!r}")

        def _unreturned() -> list[str]:
            return [rid for rid in batch.row_ids if rid not in seen and not rows[rid].done and rows[rid].node is None]

        _hold_siblings(batch)
        _ingest(_record_call("triage", batch.batch_id), batch.row_ids)
        missing = _unreturned()
        if missing:
            _ingest(_record_call("triage", batch.batch_id), missing)
        for rid in _unreturned():
            _handback(rows[rid], "stage-dead", "triage never returned a record for this row")
        for row in to_size:
            if row.held_by:
                row.size_pending = True
            else:
                _size_row(row)

    def _hold_siblings(batch: _Batch) -> None:
        leads: dict[int, str] = {}
        for rid in batch.row_ids:
            rank = (clusters or {}).get(rid)
            if rank is None or rank not in hold_ranks or sibling_verify_node is None:
                continue
            if rank in leads:
                rows[rid].held_by = leads[rank]
            else:
                leads[rank] = rid

    def _settle_holds(batch: _Batch) -> bool:
        """Resolve the first held row whose lead is settled; True when it did. A green lead's sibling is verified
        against its own target and, on a pass, closed as covered by a file the lead touched; otherwise it is
        released to the normal path. Twin: ``_settleHolds``."""
        for rid in batch.row_ids:
            row = rows[rid]
            if row.done or not row.held_by:
                row.held_by = None
                continue
            lead = rows[row.held_by]
            if not (lead.done or lead.node is None):
                continue
            row.held_by = None
            cited = next((p for p in lead.touched_files if p != lead.path), None) if lead.green else None
            passed = False
            if cited is not None:
                prior = row.node
                row.node = sibling_verify_node
                passed = (_record_call("verify", rid) or {}).get("outcome") == "pass"
                row.node = prior
                if passed:
                    row.node = prior or fix_target
                    _close_covered(row, cited, True)
            if not passed and row.size_pending:
                row.size_pending = False
                _size_row(row)
            return True
        return False

    def _size_row(row: Row) -> None:
        scouted = _record_call("size", row.row_id) or {}
        if scouted.get("tshirt") and not isinstance(scouted.get("exit_code"), int) and not scouted.get("reason"):
            scouted = {**scouted, **(_record_call("size", row.row_id) or {})}
        tshirt = scouted.get("tshirt")
        if not tshirt:
            reason = scouted.get("reason")
            _handback(row, "baton", "size scout returned no size" + (f": {reason}" if reason else ""))
            return
        below_floor = _tshirt_rank(tshirt) < _PLAN_WEIGHT_FLOOR_RANK
        own_target = fix_entries.get(row.origin.removeprefix("triage:")) or (
            fix_entries[min(fix_entries)] if fix_entries else None
        )
        if below_floor and own_target in routing:
            by_triage_check["size_collapsed"] += 1
            row.origin = "size:below-plan-weight"
            row.node = own_target
            return
        if not below_floor:
            by_triage_check["size_confirmed"] += 1
        row.done = True
        intent = scouted.get("intent", "")
        if scouted.get("exit_code") == 0 and SIZE_SKIPPED_MESSAGE in str(scouted.get("stdout") or ""):
            _handback(row, "baton", _size_skipped_reason(row.row_id, row.path, intent))
        elif scouted.get("exit_code") == 0:
            sizing = _sizing_path(run_id, scouted, row.row_id)
            if repo_root is not None and not (Path(repo_root) / sizing).is_file():
                _handback(row, "baton", f"{intent} (size step failed: exit 0 but no sizing file at {sizing})")
            else:
                row.sizing_path = sizing
                _handback(row, "baton", f"sized at {sizing}: {intent}")
        else:
            _handback(row, "baton", f"{intent} (size step failed: {size_fail_reason(scouted)})")

    def _close_batch(batch: _Batch) -> None:
        close_node_ids = {nid for nid, node in routing.items() if node["kind"] == "refute-close"}
        proposal_ids = [
            rid for rid in batch.row_ids
            if rows[rid].node in close_node_ids and not rows[rid].done and rid not in batch.closed_rows
        ]
        result = _record_call("refute-close", batch.batch_id) or {}
        batch.closed_rows.update(proposal_ids)
        for item in result.get("confirmed", []):
            row = rows[item["row"]]
            if row.node is None or row.done:
                continue
            _bump_refute_origin(row.origin, "confirmed")
            row.removed_files = list(row.removed_files) + [row.path]
            row.touched_files = list(row.touched_files) + [item.get("new_path", "")]
            action = follow_edge(routing, row.node, "confirmed", row)
            _apply_route(row, action, "refute-close confirmed")
            # Parity with the rendered `.mjs`: a confirmed-close row whose
            # route is a direct handback (no explicit `commit` node) queues its
            # archive-move for the terminal commit.
            if action[0] == "handback":
                _queue_commit(row)
        for entry in result.get("refuted", []):
            row = rows[entry["row"]]
            if row.node is None or row.done:
                continue
            _bump_refute_origin(row.origin, "refuted")
            row.refute_note = entry.get("reason", "")
            _apply_route(row, follow_edge(routing, row.node, "refuted", row), "refute-close refuted")
        for stale_row_id in result.get("stale", []):
            row = rows[stale_row_id]
            if row.node is None or row.done:
                continue
            _handback(row, "manifest-stale", "refute-close close exited 3 (digest mismatch)")
        for rid in proposal_ids:
            row = rows[rid]
            if not row.done and row.node in close_node_ids:
                _handback(row, "stage-dead", "refute-close left this proposal unresolved (absent from confirmed/refuted/stale)")

    def _undo_written(row: Row, head: str = _COVERED_UNDO_FAILED_HEAD) -> bool:
        """Put back this row's writes through the undo-only verify call; False once handed back stage-dead."""
        if undo_paths_sink is not None:
            undo_paths_sink.append({"row": row.row_id, "paths": _undo_scope(row)[0]})
        _entangle_peers(row, _undo_scope(row)[0])
        undo_result = (_record_call("verify", row.row_id) or {}).get("undo") or {}
        if undo_result.get("outcome") != "undone":
            _handback(row, "stage-dead", _undo_failed_reason(undo_result, head))
            return False
        return True

    def _covered_is_own_edit(row: Row, covered: str) -> bool:
        """A covered_by naming a file this row's fix wrote is not prior coverage. Twin: ``_coveredIsOwnEdit``."""
        written = {_norm_rel(p) for p in _union(row.touched_files if row.fix_reported else [], row.created_files)}
        return _covered_path(covered) in written

    def _flip_covered(row: Row, covered: str, route: str, verified: bool = False) -> None:
        """Flip to the retire route. ``verified``: a verifier already found the covering artifact, so a verify
        node there is passed over, never run a second time. Twin: the flip in ``_verifyStage``/``_closeCovered``."""
        row.dedupe_flipped = True
        row.verify_retried = True
        row.origin = "triage:dedupe"
        row.evidence = f"already covered at {covered}"
        row.node = route
        if verified and routing[route]["kind"] == "verify":
            _apply_route_row(row, follow_edge(routing, route, "pass", row), "already-covered flip")

    def _close_covered(row: Row, covered: str, verified: bool = False) -> None:
        """Close an already-covered row after the fix stage at a retire node that never re-enters fix, undoing
        the fix's edits first; no retire route hands it back needs-judgment. Twin: ``_closeCovered``."""
        route = covered_retire_route(routing, triage_node_id, row.node)
        if route is None:
            _handback_row(row, "needs-judgment", f"already covered at {covered}; no retire route in this profile avoids fix")
            return
        if _has_writes(row) and _undo_scope(row)[0]:
            if not _undo_written(row):
                return
        row.touched_files, row.created_files, row.removed_files, row.fix_reported = [], [], [], False
        _flip_covered(row, covered, route, verified)

    def _fix_row(row: Row) -> None:
        declared, fenced = _worker_paths(row.declared_files)
        if fenced:
            _handback_row(row, "needs-judgment", _PRE_FIX_FENCE_HEAD + ", ".join(fenced))
            return
        row.declared_files = declared
        prior_node = row.node
        result = _record_call("fix", row.row_id) or {}
        tradeoff = result.get("tradeoff", "") if result.get("has_tradeoff") else ""
        outcome = result.get("outcome")
        touched, escaped_touched = _worker_paths(result.get("touched_files"))
        created, escaped_created = _worker_paths(result.get("created_files"))
        if result.get("touched_files"):
            row.touched_files = _union(row.touched_files if row.fix_reported else [], touched, escaped_touched)
            row.fix_reported = True
        row.created_files = _union(row.created_files, created, escaped_created)
        close_result = result.get("close_result")
        if outcome == "done" and close_result:
            row.removed_files = list(row.removed_files) + [close_result.get("old", row.path)]
            row.touched_files = list(row.touched_files) + [close_result.get("new", "")]
        disposition = tradeoff_disposition(tradeoff, row.pm_ruling, result.get("ruling_on_tradeoff", ""))
        if disposition == "repeat-refused":
            by_triage_check["repeat_refused"] += 1
            _handback_row(row, "repeat-refused", _REPEAT_REFUSED_HEAD + row.pm_ruling, tradeoff, row.pm_ruling)
            return
        if disposition == "needs-judgment":
            by_triage_check["fix_late_tradeoff"] += 1
            _handback_row(row, "needs-judgment", f"fix reported a tradeoff: {tradeoff}", tradeoff)
            return
        if disposition == "accepted":
            by_triage_check["ruled_tradeoff"] += 1
        if outcome == "NEEDS_PLAN":
            by_triage_check["fix_needs_plan"] += 1
            _handback_row(row, "baton", "fix reported NEEDS_PLAN")
            return
        if outcome == "PEER_DIRTY":
            _handback_row(row, "peer-dirty", "fix reported PEER_DIRTY")
            return
        if outcome == "MANIFEST_STALE":
            _handback_row(row, "manifest-stale", "fix reported MANIFEST_STALE")
            return
        if outcome == "NEEDS_WIDER_SCOPE":
            if not row.widened:
                row.widened = True
                extra, fenced = _worker_paths(result.get("extra_files"))
                if fenced:
                    _handback_row(row, "needs-judgment", _PRE_FIX_FENCE_HEAD + ", ".join(fenced))
                else:
                    row.declared_files = _union(row.declared_files, extra)
                return
            _handback_row(row, "widen-exhausted", "second NEEDS_WIDER_SCOPE")
            return
        escaped = escaped_touched + escaped_created
        if escaped:
            _handback_row(
                row,
                "needs-judgment",
                "fix touched files outside repo_root (ownership is the check; route via cross-repo-memo to the owning repo; left uncommitted): "
                + ", ".join(escaped),
            )
            return
        written = [*touched, *created]
        historical = _historical_paths(written)
        if historical:
            if not _undo_written(row, _HISTORICAL_UNDO_FAILED_HEAD):
                return
            _handback(
                row, "needs-judgment",
                "fix wrote historical records, undone: " + ", ".join(historical),
            )
            return
        covered = result.get("covered_by")
        if (
            outcome == "done" and covered and not row.dedupe_flipped and row.origin != "triage:dedupe"
            and not _covered_is_own_edit(row, covered)
        ):
            _close_covered(row, covered)
            return
        if outcome == "NOT_REPRODUCED":
            by_triage_check["fix_not_reproduced"] += 1
        row.fix_node = prior_node
        row.fix_outcome = outcome
        _apply_route_row(row, follow_edge(routing, row.node, outcome, row), f"fix outcome {outcome!r}")

    def _verify_row(row: Row) -> None:
        result = _record_call("verify", row.row_id) or {}
        outcome = result.get("outcome")
        if outcome == "fail":
            covered = result.get("covered_by")
            if covered and is_covered_retire_node(routing, triage_node_id, row.node):
                _apply_route_row(row, follow_edge(routing, row.node, "pass", row), "covered artifact confirms the retire verdict")
                return
            if covered and not row.dedupe_flipped and row.origin != "triage:dedupe":
                if row.node in pre_fix_verify:
                    flip_to = covered_retire_route(routing, triage_node_id, row.node)
                    if flip_to is not None:
                        _flip_covered(row, covered, flip_to, True)
                        return
                    if dedupe_flip_route(routing, triage_node_id) is not None:
                        _handback(row, "needs-judgment", f"already covered at {covered}; no retire route in this profile avoids fix")
                        return
                elif not row.verify_retried and not _covered_is_own_edit(row, covered):
                    _close_covered(row, covered, True)
                    return
            home = _norm_rel(str(result.get("right_home") or "").strip())
            if (
                home and not covered and not row.rerouted and row.node in pre_fix_verify
                and not (profile in SELF_TARGET_REFUSED_PROFILES and home == _norm_rel(row.path))
            ):
                row.rerouted = True
                row.declared_files = [home]
                row.verify_feedback = result.get("reason", "")
                _apply_route_row(row, follow_edge(routing, row.node, "pass", row), "rerouted to right_home")
                return
            if not row.verify_retried:
                row.verify_retried = True
                row.verify_feedback = result.get("reason", "")
                row.node = row.fix_node or row.node
                return
            if row.node not in pre_fix_verify:
                if undo_paths_sink is not None:
                    undo_paths_sink.append({"row": row.row_id, "paths": _undo_scope(row)[0]})
                undo_result = result.get("undo") or {}
                if undo_result.get("outcome") != "undone":
                    _handback(row, "stage-dead", _undo_failed_reason(undo_result))
                    return
                _entangle_peers(row, _undo_scope(row)[0])
            _handback(row, "rejected-after-retry", _verify_failed_twice(result.get("reason")))
            return
        _apply_route_row(row, follow_edge(routing, row.node, outcome, row), f"verify outcome {outcome!r}")

    def _commit_row(row: Row) -> None:
        _queue_commit(row)

    def _dispatch_row(row: Row, batch: _Batch) -> None:
        kind = routing[row.node]["kind"]
        if kind == "fix":
            _fix_row(row)
        elif kind == "verify":
            _verify_row(row)
        elif kind == "commit":
            _commit_row(row)
        elif kind == "refute-close":
            if row.row_id not in batch.closed_rows:
                _close_batch(batch)
            else:
                _handback(row, "stage-dead", "refute-close already called for this batch")
        else:
            _handback(row, "stage-dead", f"unhandled node kind {kind!r}")

    def _finish_batch(batch: _Batch) -> None:
        del admitted[batch.batch_id]

    def _run_grind() -> None:
        nonlocal exhausted
        while True:
            finished = [bid for bid, b in admitted.items() if _batch_done(b)]
            if finished:
                _finish_batch(admitted[finished[0]])
                continue

            acted = False
            for batch in list(admitted.values()):
                pending = _pending_row(batch)
                if pending is not None:
                    _dispatch_row(pending, batch)
                    acted = True
                    break
                if _settle_holds(batch):
                    acted = True
                    break
            if acted:
                continue

            untriaged = next((b for b in admitted.values() if not b.triaged), None)
            if untriaged is not None:
                _triage_batch(untriaged)
                continue

            if not queue and not admitted:
                break
            if not queue:
                break

            if max_agent_calls is not None and len(call_log) >= max_agent_calls:
                exhausted = True
                break
            # Parity with the rendered `.mjs`'s
            # BUDGET_TOKENS ceiling (a caller-supplied hard cap, distinct from
            # budget.total/remaining() below): halts admission once the next
            # batch's reserve would carry cumulative spend past it.
            if budget_tokens is not None and total_tokens(budget.spent() - start_spent) + total_tokens(reserve) > budget_tokens:
                exhausted = True
                break
            if budget.total is not None and (budget.remaining() or 0) <= reserve:
                exhausted = True
                break

            next_bid = queue.pop(0)
            admitted[next_bid] = batch_objs[next_bid]

        if exhausted:
            for bid in queue:
                for rid in batch_objs[bid].row_ids:
                    if not rows[rid].done:
                        handed_back.append({"row": rid, "type": "budget-exhausted", "reason": _EXHAUSTED_REASON})

    def _continue_ruled() -> bool:
        """Re-enter every hand-back the one adjudication ruled actionable at the fix target, the ruling on
        the row; True when any row re-entered. Skipped once the ceiling halted the grind. Twin: ``_continueRuled``."""
        if exhausted or fix_target is None:
            return False
        ruled = [
            h for h in handed_back
            if h["type"] in pm_adjudication.PM_BOUND_HANDBACK_TYPES and h["row"] in rows
            and (h.get("adjudication") or {}).get("actionable") and (h["adjudication"].get("ruling") or "").strip()
        ]
        for h in ruled:
            handed_back.remove(h)
            row = rows[h["row"]]
            row.pm_ruling = h["adjudication"]["ruling"]
            row.node, row.done, row.fix_node = fix_target, False, None
            row.touched_files, row.created_files, row.removed_files, row.fix_reported = [], [], [], False
            row.widened = row.verify_retried = row.dedupe_flipped = row.rerouted = row.on_fail_used = False
            row.verify_feedback = ""
            by_triage_check["ruled_tradeoff"] += 1
            if row.batch_id not in queue:
                batch_objs[row.batch_id].triaged = True
                queue.append(row.batch_id)
        return bool(ruled)

    def _run_close(grind_err: Optional[BaseException]) -> None:
        def _stage_dead(reason: str) -> None:
            handed_back.append({"row": run_id, "type": "stage-dead", "reason": reason})

        record_path = f"state/queue-grind/{profile}/runs/{run_id}.json"
        sweep_dead = f"{contract.SWEEP_FAILED_HEAD}: {record_path}"
        by_type: dict[str, int] = {}
        for h in handed_back:
            by_type[h["type"]] = by_type.get(h["type"], 0) + 1
        halted = _halt_reason(grind_err)
        record = {
            "profile": profile,
            "run_id": run_id,
            "counts": {"by_type": by_type, "by_outcome": {"committed": len(settled)} if settled else {}},
            "spend": {
                "output_tokens": budget.spent() - start_spent,
                "total_tokens": total_tokens(budget.spent() - start_spent),
                "total_basis": "output*ratio",
                "agent_calls_total": len(call_log),
                "agent_calls_by_stage_kind": dict(calls_by_kind),
            },
            "handed_back": list(handed_back),
            "halted": halted is not None,
            "halted_reason": halted,
            "terminal_commit_dropped": terminal_commit_dropped,
        }
        declared = list(dict.fromkeys(
            [r.path for r in rows.values() if r.origin] + [r.sizing_path for r in rows.values() if r.sizing_path]
        ))
        if run_close_sink is not None:
            run_close_sink.append({"record": record, "declared": declared})
        drained: Optional[Mapping[str, Any]] = None
        threw = ""
        for _ in range(2):
            try:
                drained = _record_call("ledger-sweep", "run") or {}
                break
            except Exception as err:  # noqa: BLE001 -- surfaced on the hand-back, never masks the grind's own error
                threw = str(err)
        if (
            drained is not None
            and drained.get("outcome") == "record-failed"
            and contract.RELAY_CORRUPT_HEAD in str(drained.get("reason") or "")
        ):
            try:
                drained = _record_call("ledger-sweep", "run") or {}
            except Exception as err:  # noqa: BLE001 -- surfaced on the hand-back, never masks the grind's own error
                drained, threw = None, str(err)
        if drained is None:
            _stage_dead(f"{sweep_dead}: {threw}")
            _stage_dead(f"run record may be missing or incomplete: {record_path}: {threw}")
            return
        if drained.get("swept") is False:
            reason = drained.get("sweep_reason") or _NO_SWEEP_REASON
            sweep_entry = {"row": run_id, "type": "stage-dead", "reason": f"{sweep_dead}: {reason}"}
            if run_close_sink is not None:
                sunk = run_close_sink[-1]["record"]
                sunk["handed_back"].append(sweep_entry)
                sunk["counts"]["by_type"]["stage-dead"] = sunk["counts"]["by_type"].get("stage-dead", 0) + 1
            handed_back.append(sweep_entry)
        if drained.get("outcome") != "recorded":
            reason = drained.get("reason") or _NO_RECORD_REASON
            _stage_dead(f"run record may be missing or incomplete: {record_path}: {reason}")

    grind_err: Optional[BaseException] = None

    def _grind_pass() -> None:
        nonlocal grind_err
        try:
            _run_grind()
        except BaseException as err:
            grind_err = err
            raise
        finally:
            _terminal_commit(grind_err)
            if grind_err is not None:
                for row in rows.values():
                    if not row.done and _has_writes(row):
                        _handback_row(row, "stage-dead", f"run threw: {grind_err}")

    try:
        _grind_pass()
        _adjudicate_pm_bound()
        if _continue_ruled():
            _grind_pass()
        for kind in post_stages:
            _record_call(kind, "run")
    except BaseException as err:
        grind_err = err
        raise
    finally:
        _run_close(grind_err)

    end_spent = budget.spent()
    return {
        "halted": _halt_reason(None) is not None,
        "call_log": call_log,
        "handed_back": handed_back,
        "settled": settled,
        "terminal_commit": terminal_params,
        "terminal_commit_dropped": terminal_commit_dropped,
        "by_refute_origin": by_refute_origin,
        "by_triage_check": by_triage_check,
        "spend": {
            "output_tokens": end_spent - start_spent,
            "agent_calls_total": len(call_log),
            "agent_calls_by_stage_kind": calls_by_kind,
        },
    }


PACKED_BATCH_PREFIX = "@packed-b"


def _packing_signature(profile: Profile, knobs: Mapping[str, Any], key: str) -> tuple[Any, ...]:
    """Keys sharing a signature may share a triage batch: same triage depth and same verify spec on every verify node."""
    depth_knob = knobs.get("triage_depth", "standard")
    depth = depth_knob.get(key, depth_knob.get("default", "standard")) if isinstance(depth_knob, Mapping) else str(depth_knob)
    verify = tuple(
        (node_id, *_verify_mode_for_key(profile, node_id, key))
        for node_id, node in sorted(profile.graph.items())
        if node.kind == "verify"
    )
    return (depth, verify)


def _entry_bytes(entry: ManifestEntry, repo_root: Path) -> int:
    """Row file size in bytes; an unreadable row counts 0 (it adds nothing to a prompt)."""
    p = Path(entry.path)
    try:
        return (p if p.is_absolute() else Path(repo_root) / p).stat().st_size
    except OSError:
        return 0


def _split_over_tier(
    batches: list[tuple[str, list[ManifestEntry]]], repo_root: Path
) -> list[tuple[str, list[ManifestEntry]]]:
    """Split any batch whose row files project over LONG_PROMPT_TIER_TOKENS into `<id>-s<n>` sub-batches.

    A batch under the tier is untouched; a single row over the tier stays alone (never dropped).
    """
    out: list[tuple[str, list[ManifestEntry]]] = []
    for batch_id, entries in batches:
        sizes = {e.row_id: _entry_bytes(e, repo_root) for e in entries}
        if not over_tier(sum(estimate_tokens(n) for n in sizes.values())):
            out.append((batch_id, entries))
            continue
        groups = split_to_tier(entries, lambda e: sizes[e.row_id])
        if len(groups) == 1:
            out.append((batch_id, entries))
            continue
        out.extend((f"{batch_id}-s{n}", group) for n, group in enumerate(groups))
    return out


def _chunk_entries(
    entries: list[ManifestEntry], size: int, clusters: Optional[Mapping[str, int]]
) -> list[list[ManifestEntry]]:
    """`size`-row chunks of `entries`; with `clusters` (row_id -> cluster rank) rows of one cluster sit
    together and a cluster of at most `size` rows is never split across chunks. A larger cluster fills
    consecutive chunks of its own: `size` bounds a triage agent's output."""
    if not clusters:
        return [entries[i : i + size] for i in range(0, len(entries), size)]
    ordered = sorted(entries, key=lambda e: clusters.get(e.row_id, len(clusters) + 1))
    groups: list[list[ManifestEntry]] = []
    for entry in ordered:
        rank = clusters.get(entry.row_id)
        if groups and rank is not None and clusters.get(groups[-1][0].row_id) == rank:
            groups[-1].append(entry)
        else:
            groups.append([entry])
    chunks: list[list[ManifestEntry]] = []
    current: list[ManifestEntry] = []
    for group in groups:
        if current and len(current) + len(group) > size:
            chunks.append(current)
            current = []
        if len(group) > size:
            chunks.extend(group[i : i + size] for i in range(0, len(group), size))
        else:
            current.extend(group)
    if current:
        chunks.append(current)
    return chunks


def _group_into_batches(
    manifest: Manifest,
    knobs: Mapping[str, Any],
    profile: Optional[Profile] = None,
    *,
    repo_root: Optional[Path] = None,
    clusters: Optional[Mapping[str, int]] = None,
) -> list[tuple[str, list[ManifestEntry]]]:
    """Chunk rows per batch_key; with a `profile`, pack under-filled remainder chunks of compatible keys into `@packed-b<n>` batches
    (compatible: equal triage depth and equal verify spec on every verify node).

    With `repo_root`, a batch (packed or not) whose row files project over the long-prompt tier is split
    after packing; the count knob alone governs below it. With `clusters` (see `triage_manifest`), rows
    sharing a failure signature stay in one batch, so one agent takes the cluster.
    A packed batch mixes batch_keys, so consumers must read a row's own key from its manifest entry.
    """
    batch_size_knob = knobs.get("batch_size", 4)
    default_size = max(
        1, int(batch_size_knob.get("default", 4) if isinstance(batch_size_knob, Mapping) else batch_size_knob)
    )
    groups: dict[str, list[ManifestEntry]] = {}
    for entry in manifest.entries:
        groups.setdefault(entry.batch_key, []).append(entry)

    batches: list[tuple[str, list[ManifestEntry]]] = []
    remainders: list[tuple[str, str, list[ManifestEntry]]] = []
    for key in sorted(groups):
        entries = groups[key]
        size = (
            batch_size_knob.get(key, batch_size_knob.get("default", 4))
            if isinstance(batch_size_knob, Mapping)
            else batch_size_knob
        )
        size = max(1, int(size))
        for n, chunk in enumerate(_chunk_entries(entries, size, clusters)):
            # `-`, not `:` -- this id is embedded verbatim as a
            # `records/<batch-id>.json` filename in the composed triage and
            # verify-op stage prompts (grind_stages.py::compose_triage_call,
            # compose_verify_op_call). `:` is NTFS-illegal (the write guard's
            # own `block_illegal_filename` denies it, per
            # coordinator_core/bash_guards/_helpers.py::_ILLEGAL_CHARS_ORDER)
            # and is never parsed back out (grind_rows.py::_extract_batch_rows
            # matches the id by exact string equality), so the separator
            # carries no meaning worth an NTFS-illegal char.
            own_id = f"{key}-b{n}"
            if profile is not None and len(chunk) < min(size, default_size):
                remainders.append((own_id, key, chunk))
            else:
                batches.append((own_id, chunk))

    by_signature: dict[tuple[Any, ...], list[tuple[str, str, list[ManifestEntry]]]] = {}
    for own_id, key, chunk in remainders:
        by_signature.setdefault(_packing_signature(profile, knobs, key), []).append((own_id, key, chunk))
    packs: list[list[tuple[str, str, list[ManifestEntry]]]] = []
    for signature in sorted(by_signature, key=lambda sig: by_signature[sig][0][1]):
        current: list[tuple[str, str, list[ManifestEntry]]] = []
        for part in by_signature[signature]:
            if current and sum(len(c) for _, _, c in current) + len(part[2]) > default_size:
                packs.append(current)
                current = []
            current.append(part)
        packs.append(current)
    next_packed = 0
    for pack in sorted(packs, key=lambda parts: parts[0][1]):
        if len(pack) == 1:
            batches.append((pack[0][0], pack[0][2]))
        else:
            batches.append((f"{PACKED_BATCH_PREFIX}{next_packed}", [e for _, _, c in pack for e in c]))
            next_packed += 1
    return _split_over_tier(batches, repo_root) if repo_root is not None else batches


#: `closed_by` per triage verdict: a test row that passed in isolation is a flake, a non-test row whose
#: cited path is gone at HEAD is already green. Two dispositions, never one value for both.
TRIAGE_CLOSED_BY = {"flake": "flake", "not_reproduced": "already-green"}

_RUN_STAMP_RE = re.compile(r"\d{8}T\d{6}Z?")

_ISOLATION_TRIAGE_SKIPPED: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "grind_compose_isolation_triage_skipped", default=False
)


@contextlib.contextmanager
def isolation_triage_skipped() -> Iterator[None]:
    """Within the block `compose_grind_script` runs no `triage_manifest`: its isolation pytest child is
    seconds of process time, which a synchronous submit cannot pay."""
    token = _ISOLATION_TRIAGE_SKIPPED.set(True)
    try:
        yield
    finally:
        _ISOLATION_TRIAGE_SKIPPED.reset(token)


@dataclass(frozen=True)
class TriageOutcome:
    """What `triage_manifest` decided: the survivor manifest, the rows closed before dispatch, the clusters.

    `closed` is `[{row_id, path, verdict, evidence, closed}]` (`closed` False names a row excluded from this
    run but left open, with `error`); `clusters` maps a survivor's row_id to its cluster rank; `error` is
    non-empty when the stage failed open and every row survived."""

    manifest: Manifest
    closed: tuple[dict[str, Any], ...] = ()
    clusters: Mapping[str, int] = field(default_factory=dict)
    error: str = ""
    hold_ranks: frozenset[int] = frozenset()


def _read_row_fields(entry: ManifestEntry, repo_root: Path) -> Optional[dict[str, Any]]:
    """The row's frontmatter (or whole-document YAML) as a dict; None when unreadable."""
    from coordinator_core.frontmatter import primitives as fm_primitives
    from coordinator_core.frontmatter import schema_validate

    path = Path(entry.path)
    try:
        text = (path if path.is_absolute() else Path(repo_root) / path).read_text(encoding="utf-8")
        split = fm_primitives.split_frontmatter(text)
        parsed = schema_validate.parse_yaml(split.fm_text if split is not None else text)
    except (OSError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def triage_manifest(manifest: Manifest, repo_root: Path, profile_name: str) -> TriageOutcome:
    """Run every manifest row through `grind_triage.triage` then `cluster_rows`; no row is closed here.

    A test row that passes in isolation (FLAKE) and a non-test row whose cited path is gone at HEAD
    (NOT_REPRODUCED) leave the manifest; survivors keep it, in order, with a cluster rank per row_id
    (cluster order = first appearance). The manifest digest is kept: it names the admitted manifest the
    emit receipt records. An unreadable row survives. A triage exception fails open: every row survives
    and `error` says why."""
    from coordinator_core.backlog_grind_assemble.readers_blitz import triage_row
    from coordinator_core.grind_triage.cluster import cluster_rows
    from coordinator_core.grind_triage.contract import Verdict
    from coordinator_core.grind_triage.triage import triage

    rows = []
    for entry in manifest.entries:
        fields = _read_row_fields(entry, repo_root)
        if fields is not None:
            rows.append(triage_row(entry.row_id, fields, profile_name))
    if not rows:
        return TriageOutcome(manifest=manifest)
    try:
        results = triage(rows, repo_root)
    except Exception as exc:  # noqa: BLE001 - a triage defect must not refuse an emit
        return TriageOutcome(manifest=manifest, error=f"{type(exc).__name__}: {exc}")
    dropped = {r.key: r for r in results if r.verdict is not Verdict.SURVIVOR}
    kept_rows = [r for r in rows if r.key not in dropped]
    clusters, hold_ranks = _rank_clusters(manifest.entries, kept_rows)
    closed = tuple(
        {"row_id": e.row_id, "path": e.path, "verdict": dropped[e.row_id].verdict.value,
         "evidence": dropped[e.row_id].evidence, "closed": False}
        for e in manifest.entries
        if e.row_id in dropped
    )
    survivors = tuple(e for e in manifest.entries if e.row_id not in dropped)
    return TriageOutcome(
        manifest=dataclasses.replace(manifest, entries=survivors), closed=closed, clusters=clusters,
        hold_ranks=hold_ranks,
    )


def _rank_clusters(entries: Iterable[ManifestEntry], rows: Iterable[Any]) -> tuple[dict[str, int], frozenset[int]]:
    """(row_id -> cluster rank in first-appearance order, ranks that may hold a sibling).

    Only a cluster of two or more rows keyed by a real `test:` failure line holds: the `(no failure text)`
    form and a non-test row's surface cluster prove no shared cause."""
    from coordinator_core.grind_triage.cluster import _NO_SIGNATURE, cluster_rows

    rank_of_row: dict[str, int] = {}
    holdable: set[int] = set()
    for rank, cluster in enumerate(cluster_rows(rows)):
        for key in cluster.row_keys:
            rank_of_row[key] = rank
        if len(cluster.row_keys) > 1 and cluster.signature.startswith("test:") and not cluster.signature.startswith(
            f"test:{_NO_SIGNATURE}"
        ):
            holdable.add(rank)
    first_seen: dict[int, int] = {}
    clusters: dict[str, int] = {}
    for entry in entries:
        if entry.row_id in rank_of_row:
            clusters[entry.row_id] = first_seen.setdefault(rank_of_row[entry.row_id], len(first_seen))
    return clusters, frozenset(first_seen[r] for r in holdable if r in first_seen)


def cluster_manifest(manifest: Manifest, repo_root: Path, profile_name: str) -> tuple[dict[str, int], frozenset[int]]:
    """`_rank_clusters` over the manifest's readable rows; reads row files only and spawns nothing.

    An unreadable row is unranked. Any failure fails open to no clusters."""
    from coordinator_core.backlog_grind_assemble.readers_blitz import triage_row

    try:
        rows = []
        for entry in manifest.entries:
            fields = _read_row_fields(entry, repo_root)
            if fields is not None:
                rows.append(triage_row(entry.row_id, fields, profile_name))
        return _rank_clusters(manifest.entries, rows)
    except Exception:  # noqa: BLE001 - a clustering defect must not refuse an emit
        return {}, frozenset()


def close_triaged_rows(
    outcome: TriageOutcome,
    manifest: Manifest,
    profile: Profile,
    repo_root: Path,
    *,
    run_key: str,
    run_stamp: Optional[str] = None,
) -> tuple[dict[str, Any], ...]:
    """Close each row `outcome` dropped through `grind-row close` with `closed_by` per `TRIAGE_CLOSED_BY`; return `outcome.closed`
    with `closed` set and, for a row that stayed open, `error` naming why.

    The stamp is `run_stamp`, else the `YYYYMMDDTHHMMSS[Z]` run id inside `run_key`; with neither no row is closed
    (each reply says so) and the rows simply miss this run. Evidence is one file per row under the profile's
    evidence tree. A refused close leaves the row open: triage never forces a write."""
    from coordinator_core.backlog_grind_assemble import grind_rows

    match = _RUN_STAMP_RE.search(run_key)
    stamp = run_stamp or (match.group(0) if match else "")
    by_id = {e.row_id: e for e in manifest.entries}
    out: list[dict[str, Any]] = []
    for item in outcome.closed:
        entry = by_id.get(item["row_id"])
        if entry is None or not stamp:
            out.append({**item, "error": "no run stamp to close under" if not stamp else "row not in manifest"})
            continue
        evidence_rel = grind_rows.evidence_rel(profile.name, run_key, entry.row_id, "verify")
        evidence_path = Path(repo_root) / evidence_rel
        try:
            evidence_path.parent.mkdir(parents=True, exist_ok=True)
            evidence_path.write_text(f"triage {item['verdict']}: {item['evidence']}\n", encoding="utf-8", newline="\n")
        except OSError as exc:
            out.append({**item, "error": f"evidence write failed: {exc}"})
            continue
        sink, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(err):
            code = grind_rows.cmd_close([
                "--profile-dir", str(profile.source_path.parent), "--profile", profile.name,
                "--row", entry.path, "--digest", entry.digest, "--verdict", "refute-close",
                "--evidence-file", str(evidence_path), "--closed-by", TRIAGE_CLOSED_BY[item["verdict"]],
                "--run-stamp", stamp, "--repo-root", str(repo_root),
            ])
        out.append({**item, "closed": True} if code == 0 else {**item, "error": err.getvalue().strip()[-300:] or f"exit {code}"})
    return tuple(out)


PREVET_CLASSES = ("keep", "discard-candidate", "dedupe-candidate")

#: The decision contract the pre-vet prompt carries. Every escape is toward `keep`: a candidate is
#: only ever PROPOSED to the refute-close stage, which closes nothing it cannot independently confirm.
PREVET_DECISION_RULES = (
    "The class is keep unless a rule below says otherwise.",
    "discard-candidate needs has_rule=false: the row states no rule, mechanism, instruction or named "
    "artifact to change, and its whole content is historical detail (what happened, when, who) that a "
    "daily log or the plan it cites already carries. Witness: one line quoting what shows it.",
    "dedupe-candidate: the row's rule is already stated in an existing artifact. Witness: that "
    "artifact's repo-relative path. Search at most once per row; no hit means keep. " + PREVET_SEARCH_RULE,
    "keep: a concrete rule, mechanism, command, test, guard or file to change; an applied, resolved or "
    "closed status; a pm_ruling; any doubt. Never judge whether a claim is true: the refute stage does that.",
)

_PREVET_ROW_SCHEMA = {
    "type": "object",
    "required": ["row", "class", "has_rule", "witness"],
    "properties": {
        "row": {"type": "string", "description": "the row_id exactly as given, never the row's path"},
        "class": {"type": "string", "enum": list(PREVET_CLASSES)},
        "has_rule": {"type": "boolean"},
        "witness": {"type": "string"},
    },
}


def compose_prevet_call(
    *,
    model: str,
    models: Optional[Mapping[str, str]] = None,
    agent_type_host: Optional[str] = None,
    run_key: str,
    preamble_expr: Optional[str] = None,
) -> str:
    """One pre-vet call: ``rowsData`` (a JS array of ``{row_id, path}``) is in scope at run time.
    The call rides the triage stage on ``model``, never a run override of the triage model."""
    parts: list[tuple[str, str]] = [
        *stages._preamble_parts(preamble_expr),
        ("lit", "You are the pre-vet stage: classify, never fix or close. Your rows (row_id/path) are: "),
        ("expr", "JSON.stringify(rowsData)"),
        (
            "lit",
            ". Decision rules: "
            + " ".join(f"({i}) {rule}" for i, rule in enumerate(PREVET_DECISION_RULES, 1))
            + f" Return one record per row, `class` exactly one of {list(PREVET_CLASSES)} and `row` as the "
            "row_id. Edit no file and run no ledger command. " + stages._NO_STAGING_CLAUSE,
        ),
    ]
    return stages._agent_call(
        stages._join_prompt_parts(parts),
        stage="triage",
        models={**(models or {}), "triage": model},
        label="prevet",
        phase_title="Grind",
        agent_type=stages.GRIND_WORKER_AGENT_TYPE,
        agent_type_host=agent_type_host,
        run_key=run_key,
        effort="low",
        schema={
            "type": "object",
            "required": ["rows"],
            "properties": {"rows": {"type": "array", "items": _PREVET_ROW_SCHEMA}},
        },
        is_expr=True,
    )


#: `_prevetClass` is the fallback path: anything but a well-formed candidate (an unknown class, a
#: missing witness, a discard whose has_rule is not exactly false) is keep and goes to triage.
_PREVET_JS = (
    "function _prevetClass(rec) {\n"
    "  const w = String((rec && rec.witness) || '').trim();\n"
    "  if (rec && rec.class === 'discard-candidate' && rec.has_rule === false && w) return 'discard-candidate';\n"
    "  if (rec && rec.class === 'dedupe-candidate' && w.includes('/')) return 'dedupe-candidate';\n"
    "  return 'keep';\n"
    "}\n"
    "function _prevetRevive(row) { row.node = null; row.origin = ''; row.evidence = ''; }\n"
    "async function _prevetClose(ids) {\n"
    "  const proposals = ids.map((r) => ({ row_id: r, path: _rows[r].path, digest: _rows[r].digest, evidence: _rows[r].evidence, origin: _rows[r].origin }));\n"
    "  let result = {};\n"
    "  try { result = (await _issue('@prevet', '', () => _closeCall(proposals))) || {}; } catch (err) { result = {}; }\n"
    "  for (const item of (result.confirmed || [])) {\n"
    "    const itemRow = _normalizeRowRef(proposals, item.row);\n"
    "    const row = _rows[itemRow];\n"
    "    if (!row || row.done || row.node !== PREVET_CLOSE_NODE || !ids.includes(itemRow)) continue;\n"
    "    _bumpRefuteOrigin(row.origin, 'confirmed');\n"
    "    row.removedFiles = row.removedFiles.concat([row.path]);\n"
    "    const _archived = _archiveDestination(row.path);\n"
    "    row.touchedFiles = row.touchedFiles.concat([_archived]);\n"
    "    row.closeResult = { old: row.path, new: _archived };\n"
    "    row.lastOutcome = 'confirmed';\n"
    "    const route = followEdge(row.node, 'confirmed', row);\n"
    "    if (route.kind === 'node' && ROUTING[route.value].kind === 'commit') { row.node = route.value; row.done = true; _queueCommit(itemRow); continue; }\n"
    "    applyRoute(row, itemRow, route, 'refute-close confirmed');\n"
    "    if (route.kind === 'handback') { _queueCommit(itemRow); }\n"
    "  }\n"
    "  for (const entry of (result.refuted || [])) {\n"
    "    const entryRow = _normalizeRowRef(proposals, entry.row);\n"
    "    const row = _rows[entryRow];\n"
    "    if (!row || row.done || row.node !== PREVET_CLOSE_NODE || !ids.includes(entryRow)) continue;\n"
    "    _bumpRefuteOrigin(row.origin, 'refuted');\n"
    "    _prevetRevive(row);\n"
    "  }\n"
    "  for (const staleRef of (result.stale || [])) {\n"
    "    const staleId = _normalizeRowRef(proposals, staleRef);\n"
    "    const row = _rows[staleId];\n"
    "    if (!row || row.done || row.node !== PREVET_CLOSE_NODE || !ids.includes(staleId)) continue;\n"
    "    row.done = true; _handBack(staleId, 'manifest-stale', 'refute-close close exited 3 (digest mismatch)');\n"
    "  }\n"
    "  for (const r of ids) { if (!_rows[r].done && _rows[r].node === PREVET_CLOSE_NODE) { _prevetRevive(_rows[r]); } }\n"
    "}\n"
    "async function _prevetBatch(rowIds) {\n"
    "  const rowsMeta = rowIds.map((r) => ({ row_id: r, path: QUEUE_GRIND_MANIFEST.entries.find((e) => e.row_id === r).path }));\n"
    "  let out = {};\n"
    "  try { out = (await _issue('@prevet', '', () => _prevetCall(rowIds))) || {}; } catch (err) { return; }\n"
    "  const cands = [];\n"
    "  for (const rec of (out.rows || [])) {\n"
    "    const rid = _normalizeRowRef(rowsMeta, rec.row);\n"
    "    const row = _rows[rid];\n"
    "    const cls = _prevetClass(rec);\n"
    "    if (!row || row.done || row.node || !rowIds.includes(rid) || cls === 'keep') continue;\n"
    "    row.origin = cls === 'discard-candidate' ? 'prevet:discard' : 'prevet:dedupe';\n"
    "    row.evidence = String(rec.witness).trim();\n"
    "    row.node = PREVET_CLOSE_NODE;\n"
    "    cands.push(rid);\n"
    "  }\n"
    "  if (cands.length > 0) { await _prevetClose(cands); }\n"
    "}\n"
    "async function _prevetAll() {\n"
    "  const ids = [];\n"
    "  for (const b of BATCHES) { for (const r of b.rows) { if (!_rows[r].pmRuling) ids.push(r); } }\n"
    "  for (let i = 0; i < ids.length; i += PREVET_BATCH_SIZE) {\n"
    "    if (MAX_AGENT_CALLS !== null && _callCount + 2 > MAX_AGENT_CALLS) break;\n"
    "    if (BUDGET_TOKENS !== null && _spentTotal() + RESERVE > BUDGET_TOKENS) break;\n"
    "    try { await _prevetBatch(ids.slice(i, i + PREVET_BATCH_SIZE)); } catch (err) { continue; }\n"
    "  }\n"
    "}"
)


def _prevet_js(
    profile: Profile,
    close_node: str,
    *,
    models: Optional[Mapping[str, str]],
    agent_type_host: Optional[str],
    run_key: str,
    preamble_expr: Optional[str],
) -> str:
    """The pre-vet leg: `_prevetAll()` runs once before the grind, one cheap call per ``batch_size`` rows,
    then ONE refute-close call over that batch's candidates. A candidate the refuter does not confirm (or
    leaves unresolved, or a failed call) returns to triage untouched."""
    prevet = profile.prevet
    raw = compose_prevet_call(
        model=prevet.model, models=models, agent_type_host=agent_type_host, run_key=run_key,
        preamble_expr=preamble_expr,
    )
    return (
        f"const PREVET_BATCH_SIZE = {prevet.batch_size};\n"
        f"const PREVET_CLOSE_NODE = {json.dumps(close_node)};\n"
        + _PREVET_JS
        + "\nasync function _prevetCall(rowIds) {\n"
        "  const rowsData = rowIds.map((r) => ({ row_id: r, path: QUEUE_GRIND_MANIFEST.entries.find((e) => e.row_id === r).path }));\n"
        + _indent_block(_capture(raw, "triage", return_expr="{ rows: _result.rows || [] }"), "  ")
        + "\n}"
    )


_NODE_CHECK_COMMENT = (
    "// This script runs inside the Workflow runner, which executes this\n"
    "// file's body directly and permits a top-level `return`. `node --check`\n"
    "// therefore reports `SyntaxError: Illegal return statement` for this\n"
    "// file -- that is not a defect."
)

_MUTEX_HELPERS = (
    "const _locked = new Set();\n"
    "const _waiters = [];\n"
    "function _tryAcquire(keys) {\n"
    "  if (keys.some((k) => _locked.has(k))) return false;\n"
    "  keys.forEach((k) => _locked.add(k));\n"
    "  return true;\n"
    "}\n"
    "function _acquire(keys) {\n"
    "  return new Promise((resolve) => {\n"
    "    if (_tryAcquire(keys)) { resolve(); return; }\n"
    "    _waiters.push({ keys, resolve });\n"
    "  });\n"
    "}\n"
    "function _release(keys) {\n"
    "  keys.forEach((k) => _locked.delete(k));\n"
    "  for (let i = 0; i < _waiters.length; ) {\n"
    "    if (_tryAcquire(_waiters[i].keys)) { const w = _waiters.splice(i, 1)[0]; w.resolve(); }\n"
    "    else i += 1;\n"
    "  }\n"
    "}\n"
    "async function withLock(keys, fn) {\n"
    "  const _keys = Array.from(new Set(keys)).sort();\n"
    "  await _acquire(_keys);\n"
    "  try {\n"
    "    return await fn();\n"
    "  } finally {\n"
    "    _release(_keys);\n"
    "  }\n"
    "}"
)

_ROUTING_HELPERS = (
    "const _TSHIRT_ORDER = ['XS', 'S', 'M', 'L', 'XL', 'XXL'];\n"
    "function _tshirtRank(size) { const i = _TSHIRT_ORDER.indexOf(size || 'XS'); return i < 0 ? 0 : i; }\n"
    "function _outOfRootPaths(paths, accepted = []) {\n"
    "  const out = [];\n"
    "  const roots = [REPO_ROOT]\n"
    "    .filter(Boolean).map((r) => r.replace(/\\\\/g, '/').replace(/\\/+$/, '') + '/');\n"
    "  const windows = roots.some((r) => /^[A-Za-z]:\\/|^\\/\\//.test(r));\n"
    "  for (const p of (paths || [])) {\n"
    "    let s = String(p).replace(/\\\\/g, '/');\n"
    "    if (s.startsWith('/') || /^[A-Za-z]:/.test(s)) {\n"
    "      const root = roots.find((r) => windows ? s.toLowerCase().startsWith(r.toLowerCase()) : s.startsWith(r));\n"
    "      if (!root) { out.push(p); continue; }\n"
    "      s = s.slice(root.length);\n"
    "    }\n"
    "    const parts = [];\n"
    "    let valid = true;\n"
    "    for (const seg of s.split('/')) {\n"
    "      if (seg === '' || seg === '.') continue;\n"
    "      if (seg === '..' && parts.length) parts.pop();\n"
    "      else if (seg === '..' || /[:\\x00]/.test(seg) || (windows && /[. ]$/.test(seg))) { valid = false; break; }\n"
    "      else parts.push(seg);\n"
    "    }\n"
    "    if (valid && parts.length) accepted.push(parts.join('/')); else out.push(p);\n"
    "  }\n"
    "  return out;\n"
    "}\n"
    "function _tradeoffDisposition(tradeoff, pmRuling, onTradeoff) {\n"
    "  if (!tradeoff) return 'none';\n"
    "  if (!pmRuling) return 'needs-judgment';\n"
    "  if (onTradeoff === 'accepts') return 'accepted';\n"
    "  if (onTradeoff === 'silent') return 'needs-judgment';\n"
    "  return 'repeat-refused';\n"
    "}\n"
    "function routeAfterTriage(verdict, size, tradeoff, pmRuling, onTradeoff) {\n"
    "  if (!RETIRE_VERDICTS.includes(verdict) && _tshirtRank(size) >= PLAN_WEIGHT_FLOOR_RANK) return { kind: 'handback', value: 'baton' };\n"
    "  const _disp = _tradeoffDisposition(tradeoff, pmRuling, onTradeoff);\n"
    "  if (_disp === 'needs-judgment' || _disp === 'repeat-refused') return { kind: 'handback', value: _disp };\n"
    "  const target = ROUTING[TRIAGE_NODE_ID].edges[verdict];\n"
    "  if (!target || !ROUTING[target]) return { kind: 'handback', value: target || 'stage-dead' };\n"
    "  return { kind: 'node', value: target };\n"
    "}\n"
    "function _reachesFix(id, seen) {\n"
    "  const n = ROUTING[id];\n"
    "  if (!n || seen.has(id)) return false;\n"
    "  seen.add(id);\n"
    "  return n.kind === 'fix' || Object.values(n.edges).concat(n.on_fail || []).some((t) => _reachesFix(t, seen));\n"
    "}\n"
    "function routeCoveredRetire(cur) {\n"
    "  for (const v of ['dedupe', 'discard']) {\n"
    "    const r = routeAfterTriage(v, null, '');\n"
    "    if (r.kind === 'node' && r.value !== cur && !_reachesFix(r.value, new Set())) return r.value;\n"
    "  }\n"
    "  return null;\n"
    "}\n"
    "function _isCoveredRetire(id) {\n"
    "  return ['dedupe', 'discard'].some((v) => { const r = routeAfterTriage(v, null, ''); return r.kind === 'node' && r.value === id && !_reachesFix(r.value, new Set()); });\n"
    "}\n"
    "function followEdge(nodeId, outcome, row) {\n"
    "  const node = ROUTING[nodeId];\n"
    "  const target = node.edges[outcome];\n"
    "  if (target === undefined) {\n"
    "    if (node.on_fail && !ROUTING[node.on_fail]) return { kind: 'handback', value: node.on_fail };\n"
    "    if (node.on_fail && !row.onFailUsed) { row.onFailUsed = true; return { kind: 'node', value: node.on_fail }; }\n"
    "    return { kind: 'handback', value: 'stage-dead' };\n"
    "  }\n"
    "  if (!ROUTING[target]) return { kind: 'handback', value: target };\n"
    "  return { kind: 'node', value: target };\n"
    "}\n"
    "function applyRoute(row, rowId, route, reason, tradeoff, ruling) {\n"
    "  if (route.kind === 'handback') { row.done = true; _handBack(rowId, route.value, reason, tradeoff, ruling); }\n"
    "  else { row.node = route.value; }\n"
    "}\n"
    "function _lockKeysFor(row, rowId) { return Array.from(new Set(row.declaredFiles.concat(SHARED_WRITE_KEYS, [`ledger:${rowId}`]))); }\n"
    "function _sizeFailReason(s) {\n"
    "  const tail = String(s.stderr || '').trim().slice(-300) || '(no stderr)';\n"
    "  const why = String(s.reason || '').trim();\n"
    "  return s.exit_code === undefined || s.exit_code === null ? 'exit missing: the scout ran no size-chain command; ' + (why ? why + '; ' : '') + tail : 'exit ' + s.exit_code + ': ' + tail;\n"
    "}\n"
    "function _commitReason(result) { return result && result.reason ? `: ${result.reason}` : ''; }"
)

#: The runner chains each `agent()` call's replay key on the call issued before it, so a resume
#: serves its cached prefix only while the script issues calls in the same order. `_issue` makes
#: that order a function of results alone: a call waits at the gate until every live worker is
#: at the gate (or finished), new batches are admitted only at that quiescent point, and the
#: waiting calls are then issued in (batch rank, row id) order. The gate sits outside `withLock`
#: so a lock holder is never parked at it. Twin: `run_admission` runs one batch at a time.
_ISSUE_GATE_JS = (
    "const _gateWaiting = [];\n"
    "let _gateHold = 0;\n"
    "let _gateResolve = null;\n"
    "let _grindOpen = false;\n"
    "let _workerFailure = null;\n"
    "const _continuedBatches = new Set();\n"
    "function _gateKey(batchId, rowId) {\n"
    "  const i = BATCHES.findIndex((b) => b.id === batchId);\n"
    "  return String(i < 0 ? 999999 : i).padStart(6, '0') + ':' + (rowId || '');\n"
    "}\n"
    "function _issue(batchId, rowId, fn) {\n"
    "  return new Promise((resolve, reject) => {\n"
    "    _gateWaiting.push({ key: _gateKey(batchId, rowId), fn, resolve, reject });\n"
    "    _gateTick();\n"
    "  });\n"
    "}\n"
    "function _admit() {\n"
    "  while (_grindOpen && _queue.length && Object.keys(_admitted).length < WINDOW && !_anyAdmittedHasPendingDownstream()) {\n"
    "    if (MAX_AGENT_CALLS !== null && _callCount >= MAX_AGENT_CALLS) { _exhausted = true; }\n"
    "    else {\n"
    "      if (BUDGET_TOKENS !== null && _spentTotal() + RESERVE > BUDGET_TOKENS) { _exhausted = true; }\n"
    "      else if (budget.total !== undefined && budget.total !== null && (budget.remaining() ?? 0) <= RESERVE_OUT) { _exhausted = true; }\n"
    "    }\n"
    "    if (_exhausted) break;\n"
    "    const bid = _queue.shift();\n"
    "    const batchState = { id: bid, batchKey: BATCHES.find((b) => b.id === bid).batch_key, triaged: _continuedBatches.has(bid), closedRows: new Set() };\n"
    "    _admitted[bid] = batchState;\n"
    "    _runBatchWorker(batchState).catch((err) => {\n"
    "      if (!_workerFailure) { _workerFailure = { err }; }\n"
    "      delete _admitted[bid];\n"
    "      _gateTick();\n"
    "    });\n"
    "  }\n"
    "}\n"
    "function _gateTick() {\n"
    "  if (_gateHold > 0) return;\n"
    "  if (_gateWaiting.length < Object.keys(_admitted).length) return;\n"
    "  _gateHold += 1;\n"
    "  try { _admit(); } finally { _gateHold -= 1; }\n"
    "  if (_gateWaiting.length < Object.keys(_admitted).length) return;\n"
    "  if (_gateWaiting.length === 0) {\n"
    "    if (_gateResolve) { const done = _gateResolve; _gateResolve = null; done(); }\n"
    "    return;\n"
    "  }\n"
    "  const round = _gateWaiting.splice(0, _gateWaiting.length).sort((a, b) => (a.key < b.key ? -1 : a.key > b.key ? 1 : 0));\n"
    "  for (const e of round) {\n"
    "    try { Promise.resolve(e.fn()).then(e.resolve, e.reject); } catch (err) { e.reject(err); }\n"
    "  }\n"
    "}\n"
)

#: The queue-and-land half of the run: finished rows queue on `_pendingCommit`, one
#: `_terminalCommit` lands them after the grind. `_runDirty` is the union of queued
#: rows' paths; co-file rows queue side by side and land as one union. A row
#: whose undo would revert a queued peer's paths hands that peer back entangled
#: first, so the undo never reverts a row still queued.
#: Twin: `run_admission`'s `_queue_commit` / `_entangle_peers` / `_terminal_commit`.
_TERMINAL_COMMIT_JS = (
    "function _queueCommit(rowId) {\n"
    "  const row = _rows[rowId];\n"
    "  const paths = [], deleted = [];\n"
    "  const escaped = _outOfRootPaths(row.touchedFiles.concat(row.createdFiles || [])"
    ".concat(row.closeResult ? [row.closeResult.new] : []), paths).concat(_outOfRootPaths(row.removedFiles, deleted));\n"
    "  if (escaped.length) { _bookkeepIds.delete(rowId); _handBack(rowId, 'commit-failed', 'landing paths outside repo_root: ' + escaped.join(', ')); return; }\n"
    "  if (_bookkeepIds.has(rowId)) _bookkeepReady.set(rowId, _union(paths));\n"
    "  const fix = row.fixNode && row.fixOutcome === 'done' && !row.dedupeFlipped;\n"
    "  row.green = !!(row.fixNode && row.fixOutcome === 'done' && !row.dedupeFlipped);\n"
    "  const fixPaths = fix ? _union(paths, deleted).filter((p) => p !== row.path && p !== _archiveDestination(row.path)) : [];\n"
    "  _pendingCommit.push({ row_id: rowId, outcome: row.lastOutcome || 'settled', paths: _union(paths), deleted_paths: _union(deleted), ...(fix ? { fix_paths: fixPaths } : {}) });\n"
    "  paths.concat(deleted).forEach((p) => _runDirty.add(p));\n"
    "  _checkpoint();\n"
    "}\n"
    "async function _entanglePeers(rowId, undoPaths) {\n"
    "  const hit = new Set(undoPaths.filter((p) => _runDirty.has(p)));\n"
    "  const collided = _pendingCommit.filter((q) => q.row_id !== rowId && q.paths.concat(q.deleted_paths).some((p) => hit.has(p)));\n"
    "  if (collided.length === 0) return '';\n"
    "  const shared = Array.from(hit).sort().join(', ');\n"
    "  for (const q of collided) {\n"
    "    _pendingCommit.splice(_pendingCommit.indexOf(q), 1);\n"
    "    _bookkeepIds.delete(q.row_id);\n"
    "    _bookkeepReady.delete(q.row_id);\n"
    "  }\n"
    "  _runDirty.clear();\n"
    "  for (const q of _pendingCommit) { q.paths.concat(q.deleted_paths).forEach((p) => _runDirty.add(p)); }\n"
    "  for (const q of collided) {\n"
    "    await _handBackRow(q.row_id, 'entangled', 'a co-file row\\'s undo would revert paths this row queued for the terminal commit: ' + shared);\n"
    "  }\n"
    "  return shared;\n"
    "}\n"
    "function _terminalReason(reply) {\n"
    "  const why = reply && (reply.refused || reply.error);\n"
    "  return why ? `: ${why}` : '';\n"
    "}\n"
    "async function _terminalCommit() {\n"
    "  if (_pendingCommit.length === 0) return;\n"
    "  const queued = _pendingCommit.splice(0, _pendingCommit.length).filter((q) => !_bookkeepIds.has(q.row_id)).sort((x, y) => (x.row_id < y.row_id ? -1 : x.row_id > y.row_id ? 1 : 0));\n"
    "  _runDirty.clear();\n"
    "  if (queued.length === 0) return;\n"
    "  const _failAll = (reason) => {\n"
    "    for (const q of queued) { _handBack(q.row_id, 'commit-failed', reason); }\n"
    "  };\n"
    "  if (!RUN_TOKEN) { _failAll('no run token in the fire args: the terminal commit cannot run' + SETTLE_HINT); return; }\n"
    "  const _halted = _haltReason();\n"
    "  const _params = { script_path: SCRIPT_PATH, run_id: RUN_ID, run_token: RUN_TOKEN, "
    "grind: { profile: PROFILE_NAME, rows: queued, halted: _halted, per_row: true } };\n"
    "  const _size = JSON.stringify(JSON.stringify(_params)).length;\n"
    "  if (_size > PARAMS_BUDGET) { _failAll(`terminal commit params are ${_size} bytes escaped, over the ${PARAMS_BUDGET} the spawn transcript can carry; the rows stay on disk` + SETTLE_HINT); return; }\n"
    "  let reply;\n"
    "  try {\n"
    "    reply = await _terminalCommitCall(_params);\n"
    "  } catch (err) {\n"
    "    _failAll('terminal commit call threw: ' + (err && err.message ? err.message : String(err)) + SETTLE_HINT);\n"
    "    return;\n"
    "  }\n"
    "  if (!reply || reply.committed !== true) { _failAll('terminal commit did not land' + _terminalReason(reply) + SETTLE_HINT); return; }\n"
    "  _terminalCommitDropped = _terminalCommitDropped.concat(reply.dropped || []);\n"
    "  const _landed = Object.create(null);\n"
    "  for (const r of (Array.isArray(reply.rows) ? reply.rows : [])) { _landed[r.row_id] = r; }\n"
    "  const _unlanded = Object.create(null);\n"
    "  for (const u of (Array.isArray(reply." + contract.UNLANDED_KEY + ") ? reply." + contract.UNLANDED_KEY + " : [])) { _unlanded[u.row_id] = u; }\n"
    "  for (const q of queued) {\n"
    "    const hit = _landed[q.row_id];\n"
    "    if (_unlanded[q.row_id]) {\n"
    "      _handBack(q.row_id, 'commit-failed', (_unlanded[q.row_id].reason || 'the already-landed commit did not carry this row') + SETTLE_HINT);\n"
    "      continue;\n"
    "    }\n"
    "    if (!hit) {\n"
    "      const drops = _terminalCommitDropped.filter((d) => d.row_id === q.row_id).map((d) => d.path + ' (' + d.reason + ')');\n"
    "      _handBack(q.row_id, 'commit-failed', 'every path of this row was dropped from the terminal commit' + (drops.length ? ': ' + drops.join(', ') : '') + SETTLE_HINT);\n"
    "      continue;\n"
    "    }\n"
    "    const sha = hit.sha;\n"
    "    if (typeof sha !== 'string' || !sha.trim()) { _handBack(q.row_id, 'commit-failed', 'terminal commit returned no row SHA' + SETTLE_HINT); continue; }\n"
    "    _rows[q.row_id].sha = sha;\n"
    "    if (!_settled.some((x) => x.row === q.row_id)) _settled.push({ row: q.row_id, outcome: 'committed', sha });\n"
    "  }\n"
    "}"
)


#: Run-time subset of `grind_bookkeep`'s product-path refusal: a path under a record prefix, and under `docs/`
#: only a `.md` file (any other `docs/` file is review-owed, which `record_paths.is_record_path` refuses). A row
#: whose proposed close, archive path and touched files pass it and whose confirmed edge routes to a commit is
#: closed and landed by `dispatch.grind_bookkeep` after the run, not by the close and commit agents;
#: `_bookkeepIds` holds it.
_BOOKKEEP_JS = (
    "const _bookkeepIds = new Set();\n"
    "const _bookkeepReady = new Map();\n"
    "const _bookkeepRecordRe = new RegExp(" + _js_string_literal(record_paths.record_prefix_js_regex()) + ");\n"
    "function _isRecordPath(p) {\n"
    "  const q = String(p).replace(/\\\\/g, '/').replace(/^\\.\\//, '');\n"
    "  return _bookkeepRecordRe.test(q) && (!q.startsWith('docs/') || q.endsWith('.md'));\n"
    "}\n"
    "function _bookkeepRows() {\n"
    "  return Array.from(_bookkeepReady.keys()).sort().map((id) => {\n"
    "    const r = _rows[id];\n"
    "    const touched = _bookkeepReady.get(id);\n"
    "    return { row_id: id, path: r.path, digest: r.digest, verdict: r.origin, evidence: r.evidence, outcome: 'deferred', closed: false, touchedFiles: touched };\n"
    "  });\n"
    "}\n"
    "function _bookkeepDefersRun() {\n"
    "  return !_grindErr && _bookkeepReady.size > 0 && _settled.length === 0;\n"
    "}\n"
    "function _bookkeepNextAction() {\n"
    "  const rows = _bookkeepRows();\n"
    "  if (rows.length === 0) return null;\n"
    "  const deferRun = _bookkeepDefersRun();\n"
    "  return { op: 'dispatch.grind_bookkeep', params: { repo_root: REPO_ROOT, run_id: RUN_ID, profile: PROFILE_NAME, "
    "profile_dir: PROFILE_DIR, run_stamp: RUN_ID, rows, run_close_deferred: deferRun, "
    "record: deferRun ? _runCostRecord() : null, declared: deferRun ? _declaredWrites() : null } };\n"
    "}\n"
)

_CLOSE_DEFER_JS = (
    "function _closeDefers(p) {\n"
    "  const row = _rows[p.row_id];\n"
    "  if (!row || !row.node || !ROUTING[row.node]) return false;\n"
    "  if (row.fixNode || row.fixReported) return false;\n"
    "  const target = ROUTING[row.node].edges.confirmed;\n"
    "  if (target === undefined || (ROUTING[target] && ROUTING[target].kind !== 'commit')) return false;\n"
    "  return _isRecordPath(p.path) && _isRecordPath(_archiveDestination(p.path))\n"
    "    && (row.touchedFiles || []).every(_isRecordPath);\n"
    "}\n"
    "async function _closeCall(proposals) {\n"
    "  const _deferred = proposals.filter((p) => _closeDefers(p));\n"
    "  const _rest = proposals.filter((p) => !_closeDefers(p));\n"
    "  const _agentOut = _rest.length > 0 ? ((await _closeAgentCall(_rest)) || {}) : {};\n"
    "  for (const p of _deferred) { _bookkeepIds.add(p.row_id); }\n"
    "  return {\n"
    "    confirmed: _deferred.map((p) => ({ row: p.row_id, new_path: _archiveDestination(p.path) })).concat(_agentOut.confirmed || []),\n"
    "    refuted: _agentOut.refuted || [],\n"
    "    stale: _agentOut.stale || [],\n"
    "  };\n"
    "}\n"
)


def _data_js(value: Any, *, sort_keys: bool = False) -> str:
    """`value` as JSON with no padding: a row costs script bytes per separator, and `grind-row check` parses it back."""
    return json.dumps(value, sort_keys=sort_keys, separators=(",", ":"))


def _share_sidecar_head(script: str) -> str:
    """`script` with the sidecar clause's fixed text, which ends every agent prompt, declared once as `_SCH` ahead of the manifest."""
    head = _js_string_literal(agent_sidecar._clause_head() + agent_sidecar.SIDECAR_DIR_MARKER_PREFIX)[1:-1]
    if script.count(head) < 2:
        return script
    body = script.replace(f"+ '{head}", "+ _SCH + '").replace(head, "' + _SCH + '")
    at = body.index("const QUEUE_GRIND_MANIFEST = ")
    return f"{body[:at]}const _SCH = '{head}';\n{body[at:]}"


def _manifest_const(
    manifest: Manifest,
    not_admitted: Sequence[Mapping[str, str]] = (),
    triaged: Sequence[Mapping[str, Any]] = (),
    triage_error: str = "",
) -> str:
    entries = [
        {"row_id": e.row_id, "path": e.path, "digest": e.digest, "batch_key": e.batch_key,
         **({"pm_ruling": e.pm_ruling} if e.pm_ruling else {})}
        for e in manifest.entries
    ]
    declined = [
        {"row_id": d.row_id, "path": d.path, "reason": d.reason} for d in manifest.declined
    ]
    return (
        "const QUEUE_GRIND_MANIFEST = "
        + _data_js(
            {
                "entries": entries,
                "digest": manifest.digest,
                "declined": declined,
                "not_admitted": [dict(n) for n in not_admitted],
                **({"triaged": [dict(t) for t in triaged]} if triaged else {}),
                **({"triage_error": triage_error} if triage_error else {}),
            },
            sort_keys=True,
        )
        + ";"
    )

def _with_sizing_exists_check(size_raw: str) -> str:
    """Append the sizing-file existence check to the size scout's prompt expression.

    The scout, not the script, can see the disk: after a zero-exit chain it runs ``test -f`` on the
    absolute sizing path and returns a failing exit_code, so the baton never names an absent file.
    Twin: ``run_admission``'s ``repo_root`` check. Needs ``row`` in scope at the call site."""
    marker = ", { label:"
    at = size_raw.rfind(marker)
    if at < 0:
        raise ValueError(f"grind_compose._with_sizing_exists_check: unexpected composer output shape: {size_raw[:40]!r}")
    clause = (
        " + " + json.dumps(
            "\n\nWhen that command exits 0 and its stdout is not " + json.dumps(SIZE_SKIPPED_MESSAGE)
            + ", run this as a second Bash call, replacing <name> as above: `test -f "
        )
        + r" + _shq(REPO_ROOT.replace(/\/+$/, '') + '/' + _sizingPathFor('<name>', row.rowId)) + "
        + json.dumps(
            "`. If it fails, return exit_code 1 and stderr 'exit 0 but no sizing file at ' followed by that path; "
            "otherwise return the chain's exit code as stated."
        )
    )
    return size_raw[:at] + clause + size_raw[at:]


def _capture(call_text: str, stage_kind: str, *, return_expr: str = "_result", tail: Optional[str] = None) -> str:
    prefix = "  await agent("
    suffix = ");"
    if not call_text.startswith(prefix) or not call_text.endswith(suffix):
        raise ValueError(f"grind_compose._capture: unexpected composer output shape: {call_text[:40]!r}")
    body = "  const _result = (await agent(" + call_text[len(prefix) : -len(suffix)] + ")) || {};"
    body += f"\n  _recordCall({_js_string_literal(stage_kind)});"
    if tail is not None:
        return body + f"\n{tail}"
    return body + f"\n  return {return_expr};"

def _indent_block(text: str, indent: str) -> str:
    return indent + f"\n{indent}".join(text.splitlines())


_SPLIT_PIECE_CHARS = 3000


def _compose_split_call(
    *,
    models: Optional[Mapping[str, str]],
    agent_type_host: Optional[str],
    run_key: str,
    preamble_expr: Optional[str],
) -> str:
    """The `split` op-runner call: the row's items arrive as a JS array `items` and a JS string `_file`
    in the enclosing function; the agent writes them to `_file` in sub-``BASH_COMMAND_CAP`` pieces, then
    runs ONE `grind-row split` over that file. Returns `split` plus `children`, or `split-failed`."""
    pieces = (
        f"_json.replace(/.{{1,{_SPLIT_PIECE_CHARS}}}/g, "
        "c => '```\\nprintf %s ' + _shq(c) + ' >> ' + _shq(_file) + '\\n```\\n')"
    )
    parts: list[tuple[str, str]] = [
        *stages._preamble_parts(preamble_expr),
        (
            "lit",
            f"The Bash tool drops any command longer than {stages.BASH_COMMAND_CAP} characters, so the items "
            "travel in pieces. Run each command below, in order, exactly as written, as its OWN Bash call, "
            "and run every one:\n```\nmkdir -p scratch && : > ",
        ),
        ("expr", "_shq(_file)"),
        ("lit", "\n```\n"),
        ("expr", pieces),
        ("lit", f"```\n{stages.ASSEMBLE_CMD} grind-row split --profile "),
        ("expr", "PROFILE_NAME"),
        ("lit", " --row-id "),
        ("expr", "_shq(row.rowId)"),
        ("lit", " --items-file "),
        ("expr", "_shq(_file)"),
        ("lit", " --repo-root "),
        stages._shq_part("REPO_ROOT"),
        (
            "lit",
            "\n```\nReturn `split` as outcome and the `children` array of the last command's JSON output "
            "when it exits 0, else `split-failed` with the verbatim stderr in `reason`. " + stages._NO_STAGING_CLAUSE,
        ),
    ]
    schema = {
        "type": "object",
        "required": ["outcome"],
        "properties": {
            "outcome": {"type": "string", "enum": ["split", "split-failed"]},
            "children": {"type": "array", "items": {"type": "string"}},
            "reason": {"type": "string"},
        },
    }
    return stages._agent_call(
        stages._join_prompt_parts(parts),
        stage="ledger-sweep",
        models=models,
        label="split",
        phase_title="Grind",
        agent_type=stages.GRIND_WORKER_AGENT_TYPE,
        agent_type_host=agent_type_host,
        run_key=run_key,
        effort="low",
        schema=schema,
        is_expr=True,
    )


def _split_js(split_raw: str) -> str:
    """`_splitCall`/`_splitRow`. Twin: ``run_admission``'s ``_split_row``."""
    return (
        "async function _splitCall(row, items) {\n"
        "  const _json = JSON.stringify(items.map((it) => ({ title: String(it.title || ''), "
        "evidence: String(it.evidence || '').slice(0, 800), declared_files: Array.isArray(it.declared_files) ? it.declared_files : [] })))"
        ".replace(/[\\u007f-\\uffff]/g, (c) => '\\\\u' + c.charCodeAt(0).toString(16).padStart(4, '0'));\n"
        "  const _file = 'scratch/split-' + RUN_ID + '-' + row.rowId + '.json';\n"
        + _indent_block(_capture(split_raw, "split"), "  ")
        + "\n}\n"
        "async function _splitRow(rowId, row, items) {\n"
        "  row.origin = 'triage:split';\n"
        "  let _sp;\n"
        "  try { _sp = await _issue(row.batchId, rowId, () => _splitCall(row, items)); }\n"
        "  catch (err) { _sp = { outcome: 'split-failed', reason: err && err.message ? err.message : String(err) }; }\n"
        "  _sp = _sp || {};\n"
        "  if (_sp.outcome !== 'split' || !Array.isArray(_sp.children) || _sp.children.length < 2) {\n"
        "    row.done = true;\n"
        "    _handBack(rowId, 'stage-dead', 'split failed: ' + (_sp.reason || 'no children returned'));\n"
        "    return;\n"
        "  }\n"
        "  _byTriageCheck.split += 1;\n"
        "  const _dir = row.path.replace(/[^/]*$/, '');\n"
        "  row.touchedFiles = [row.path];\n"
        "  row.createdFiles = _sp.children.map((c) => _dir + c + '.yaml');\n"
        "  row.done = true;\n"
        "  _queueCommit(rowId);\n"
        "}"
    )


def _run_close_block(
    *,
    profile_name: str,
    queue_dirs: Sequence[str],
    agent_type_host: Optional[str],
    run_key: str,
    models: Optional[Mapping[str, str]] = None,
    preamble_expr: Optional[str] = None,
) -> str:
    """`_runClose()`: one drain call (`grind-row run-record --sweep --sweep-only`) that sweeps the ledgers
    and writes no run record, retried once if it throws; the record rides the HANDBACK's `run_record`.
    Twin: ``run_admission``'s ``_run_close``."""
    drain_raw = stages.compose_ledger_sweep_call(
        models=models,
        label="ledger-sweep:drain",
        phase_title="Grind",
        profile=profile_name,
        queue_dirs=queue_dirs,
        run_id_js="RUN_ID",
        declared_js="_declaredWrites()",
        decisions_js="args.decisions_file || ''",
        agent_type_host=agent_type_host, run_key=run_key,
    )
    record_path = f"state/queue-grind/{profile_name}/runs/${{RUN_ID}}.json"
    sweep_dead = f"{contract.SWEEP_FAILED_HEAD}: {record_path}"
    return (
        "function _runRecordFields() {\n"
        "  return { run_record: _runCostRecord(), run_close: { repo_root: REPO_ROOT, run_id: RUN_ID, "
        "profile: PROFILE_NAME, profile_dir: PROFILE_DIR, run_stamp: RUN_ID, "
        f"queue: {json.dumps(list(queue_dirs))}, declared: _declaredWrites(), "
        "decisions_file: args.decisions_file || '' } };\n"
        "}\n"
        "async function _drainCall() {\n" + _indent_block(_capture(drain_raw, "ledger-sweep"), "  ") + "\n}\n"
        "async function _runClose() {\n"
        "  const _bk = _bookkeepNextAction();\n"
        "  if (_bk) { log('grind bookkeep ' + JSON.stringify(_bk)); }\n"
        "  if (_bookkeepDefersRun()) { return; }\n"
        "  let _drained;\n"
        "  let _threw;\n"
        "  try { _drained = await _drainCall(); } catch (err) {\n"
        "    try { _drained = await _drainCall(); } catch (err2) { _threw = err2 && err2.message ? err2.message : String(err2); }\n"
        "  }\n"
        f"  if (_threw === undefined && _drained.outcome === 'record-failed' && String(_drained.reason || '').includes({_js_string_literal(contract.RELAY_CORRUPT_HEAD)})) {{\n"
        "    try { _drained = await _drainCall(); } catch (err3) { _threw = err3 && err3.message ? err3.message : String(err3); }\n"
        "  }\n"
        "  if (_threw !== undefined) {\n"
        f"    _handBack(RUN_ID, 'stage-dead', `{sweep_dead}: ${{_threw}}`);\n"
        f"    _handBack(RUN_ID, 'stage-dead', `run record may be missing or incomplete: {record_path}: ${{_threw}}`);\n"
        "    return;\n"
        "  }\n"
        "  if (_drained.swept === false) {\n"
        f"    _handBack(RUN_ID, 'stage-dead', `{sweep_dead}: ` + (_drained.sweep_reason || {_js_string_literal(_NO_SWEEP_REASON)}));\n"
        "  }\n"
        "  if (_drained.outcome !== 'recorded') {\n"
        f"    _handBack(RUN_ID, 'stage-dead', `run record may be missing or incomplete: {record_path}: ` + (_drained.reason || {_js_string_literal(_NO_RECORD_REASON)}));\n"
        "  }\n"
        "}"
    )


def _archive_dir_is_record(archive_path: Any) -> bool:
    """True when files under the archive directory are record paths (a directory has no file name,
    so a placeholder child is probed)."""
    return record_paths.is_record_path(str(archive_path).rstrip("/\\") + "/x")


def _record_only_close_run(
    profile: Profile, manifest: Any, has_close_node: bool, close_node_id: Optional[str]
) -> bool:
    """True when the expected case is a record-only run: every row and the archive are record
    paths and the close's confirmed edge lands on a commit, so `_closeDefers` scripts close,
    commit, sweep and review. Emit-time twin of `_BOOKKEEP_JS`; a row a fix routes to product
    files runs off this path and is not counted (like size scouts and retries)."""
    if not has_close_node or close_node_id is None or not manifest.entries:
        return False
    confirmed = profile.graph[close_node_id].edges.get("confirmed")
    if confirmed is not None and (confirmed not in profile.graph or profile.graph[confirmed].kind != "commit"):
        return False
    return _archive_dir_is_record(profile.archive_path) and all(record_paths.is_record_path(e.path) for e in manifest.entries)


def _verify_mode_for_key(profile: Profile, node_id: str, batch_key: str) -> tuple[str, Optional[str]]:
    node = profile.graph[node_id]
    verify_map = node.verify or {}
    mode = verify_map.get(batch_key, verify_map.get("default"))
    if isinstance(mode, Mapping):
        return "op", mode.get("op")
    return (mode or "agent"), None

#: Fail-fast check on the fire-time ``args`` before any agent spends a token. A
#: missing arg, or a ``run_stamp`` without the leading ``YYYYMMDD`` that
#: ``grind-row close`` dates rows from, otherwise surfaces rows later as one
#: ``carries no YYYYMMDD date`` refusal per close. The emitter prints the
#: well-formed call.
_FIRE_ARGS_CHECK = (
    "if (!args || !args.run_stamp || !args.script_path || !args.profile_dir || !args.repo_root"
    " || !/^\\d{8}/.test(String(args.run_stamp).replace(/-/g, ''))) {"
    " throw new Error('queue-grind fire args: need {run_stamp, script_path, profile_dir, repo_root},"
    " run_stamp starting YYYYMMDD (e.g. 20260922T221000Z); got '"
    " + JSON.stringify(args ?? null)"
    " + '. Re-fire with the Workflow call emit-dispatch-workflow printed.'); }"
)


#: JS port of `grind_rows.archive_destination`; the commit stage's archive
#: path is computed here, never relayed from the close stage's agent text.
ARCHIVE_DESTINATION_JS = (
    "function _archiveDestination(rowPath) {\n"
    "  const d = String(RUN_ID).replace(/-/g, '').slice(0, 8);\n"
    "  return ARCHIVE_PATH.replace(/\\/+$/, '') + '/' + d.slice(0, 4) + '-' + d.slice(4, 6) + '/' + String(rowPath).split(/[\\\\/]/).pop();\n"
    "}"
)


#: JS twin of ``_slug`` / ``_sizing_path``; the path is built in-script from RUN_ID.
_SIZE_PATH_JS = (
    "function _slug(text) { return String(text == null ? '' : text).toLowerCase()"
    ".replace(/[^a-z0-9-]+/g, '-').replace(/^-+|-+$/g, ''); }\n"
    "function _sizingPathFor(nameSlug, rowId) {\n"
    "  const d = String(RUN_ID).replace(/-/g, '').slice(0, 8);\n"
    "  return 'state/sizings/' + d.slice(0, 4) + '-' + d.slice(4, 6) + '/' + d.slice(0, 4) + '-' + d.slice(4, 6) + '-' + d.slice(6, 8)"
    " + '-' + nameSlug + '-' + (_slug(rowId) || 'row') + '.yaml';\n"
    "}\n"
    "function _sizingPath(scouted, rowId) { return _sizingPathFor(_slug(scouted.name) || 'sizing', rowId); }"
)


_TICK_SENTINEL = "@@TICK@@"
_SHARED_TAIL_OPEN = "  const _reviewHeadTail = `"


def _restore_ticks(blocks: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Put backticks back into review blocks composed with ``_TICK_SENTINEL`` in the head.

    trap: the shared-tail const is a template literal, so its backticks need a ``\\`` escape;
    ``_share_prompt_head`` leaves a head containing a raw backtick unshared.
    """
    out: list[tuple[str, str]] = []
    for title, block in blocks:
        lines = [
            line.replace(_TICK_SENTINEL, "\\`" if line.startswith(_SHARED_TAIL_OPEN) else "`")
            for line in block.split("\n")
        ]
        out.append((title, "\n".join(lines)))
    return out


def _run_key_of(run_dir: Any, repo_root: Any) -> str:
    """The sidecar/evidence key for a run: the run dir's name, or the repo's name when the run
    dir is the repo root itself (`--out` directly in `--repo`). Refuses, naming `run_dir`, when
    no name exists."""
    run_path = Path(run_dir)
    key = run_path.name
    if not key and repo_root is not None:
        key = Path(posixpath.normpath((Path(repo_root) / run_path).as_posix())).name
    if not key or key in (".", ".."):
        raise ValueError(
            f"run_dir {str(run_dir)!r} has no name to key the run's sidecar paths by: "
            "pass a named run dir or a repo_root whose directory has a name"
        )
    return key


def compose_grind_script(
    manifest: Manifest,
    profile: Profile,
    knobs: Mapping[str, Any],
    *,
    run_dir: Any,
    appetite: str = "standard",
    agent_type_host: Optional[str] = None,
    preamble: Optional[str] = None,
    queue_dirs: Sequence[str] = (),
    commit_trailers: Sequence[str] = (),
    review_roster_fragment: Optional[dict] = None,
    review_stage_schemas: Optional[dict] = None,
    review_run_base_sha: str = "",
    stage_models: Optional[Mapping[str, str]] = None,
    targeted_runner: bool = False,
    not_admitted: Sequence[Mapping[str, str]] = (),
    repo_root: Optional[Path] = None,
    run_stamp: Optional[str] = None,
) -> str:
    """Compose one top-level `.mjs` Workflow script implementing § Design §
    Composer over ``manifest``/``profile``/``knobs``. Pure function of its
    arguments: no clock, no random, no disk read. Assumes the Workflow
    runtime provides ``agent``, ``phase``, ``budget`` (``spent()``/``total``/
    ``remaining()``) and ``args`` globals; the runtime mutex is defined
    in-script (no ``lock`` global is assumed).

    Fire-time ``args`` contract (the launcher supplies these; the script
    bakes none of them, so its bytes never vary with the emitting host
    except through ``commit_trailers``, an explicit emit-time input):
    ``run_stamp`` (run id and the only timestamp), ``script_path`` (this
    script's path, which ``grind-row check --manifest`` reads) and
    ``profile_dir`` (the profile directory, which may live in another repo
    per DR-404's DoE-owned profiles) and ``repo_root`` (the absolute repo
    the manifest was emitted against, binding every stage's cwd and commit).

    ``queue_dirs`` are the repo-relative queue dirs the manifest was
    selected from -- the full set, since the drain's ledger sweep reads a
    queue left out as closed and settles its live rows' ledgers.

    ``commit_trailers`` are host-required trailer lines passed verbatim to
    the review-fix commit's prompt; empty leaves the prompt unchanged. The
    terminal commit takes none: ``dispatch.land_run`` writes each
    row's own ``Grind-Row`` trailer.

    ``review_roster_fragment`` / ``review_stage_schemas`` carry the execute_review
    wave inputs; either being None, or a fragment not at an accepted schema_version (5 or 6),
    raises ``NoReviewStageError`` before anything is composed. The wave runs
    after ``runGrind()`` over the union of committed rows' touched files, and
    is skipped at run time when no row committed. ``review_run_base_sha`` is
    the reviewed range's base, resolved by the caller (this function reads no
    disk); empty leaves the prompt's ``run_base_sha`` placeholder.

    ``targeted_runner`` makes triage, fix and verify-agent run tests only through the
    targeted test runner and makes agent-mode verify honour the runner's outcome:
    `failed|refused|no-runner` force `fail`, with the failing ids as feedback.
    Off, every prompt and the verify tail are unchanged.

    With ``repo_root`` the manifest first passes ``triage_manifest``: rows that pass in isolation or no
    longer reproduce at HEAD are closed ``closed_by: flake`` / ``already-green`` (``run_stamp``, else the stamp in the run dir's
    name) and leave the manifest, and survivors batch by failure-signature cluster. The one disk write
    this function makes is that close. The ``triaged`` rows ride the manifest const and the hand-back.

    ``preamble`` (optional) is a run-wide posture block declared
    ONCE as a ``const PREAMBLE`` and prepended, at RUN time via a bare
    ``PREAMBLE +`` expression, to every general-purpose (executor-tier)
    stage prompt -- triage, refute-close, size, fix, verify-agent, verify-op.
    Never inlined per call site (mirrors the ``_shared`` write-set array's
    own discipline, ``emit.py``'s ``SharedBlocks``), and never spliced into
    ``verify-op`` or ``commit``, which are not executor prompts. A no-op
    when omitted."""
    if review_roster_fragment is None or review_stage_schemas is None:
        raise NoReviewStageError("no review roster fragment or stage schemas were supplied")
    if review_roster_fragment.get("schema_version") not in ACCEPTED_ROSTER_SCHEMA_VERSIONS:
        raise NoReviewStageError(
            "review roster fragment is schema_version "
            f"{review_roster_fragment.get('schema_version')!r}, not one of "
            f"{sorted(ACCEPTED_ROSTER_SCHEMA_VERSIONS)}"
        )
    run_key = _run_key_of(run_dir, repo_root)
    review = parse_execute_review(review_roster_fragment)
    review_blocks = compose_execute_review(
        review,
        stage_schemas=review_stage_schemas,
        plan_path="",
        run_base_sha=review_run_base_sha,
        declared_paths_js="_reviewPaths",
        executor_rows_js="_settled.filter((s) => s.outcome === 'committed').length",
        prompt_head=_BRIEF_PRECEDENCE_CLAUSE.replace("`", _TICK_SENTINEL),
        run_key=run_key,
        host_degraded=agent_type_host == _AGENT_TYPE_HOST_DEGRADED,
        reverify=True,
    )
    review_blocks = [
        (title, block.replace("return { halted:", "return { ..._runRecordFields(), halted:"))
        for title, block in _restore_ticks(review_blocks)
    ]
    if not any("_runRecordFields()" in block for _, block in review_blocks):
        raise NoReviewStageError("no review block carries a `return { halted:` hand-back to attach run_record to")
    review_phase_titles = [title for title, _ in review_blocks]
    run_dir_s = Path(run_dir).as_posix()
    triaged: tuple[dict[str, Any], ...] = ()
    triage_error = ""
    clusters: Mapping[str, int] = {}
    hold_ranks: frozenset[int] = frozenset()
    if repo_root is not None and not _ISOLATION_TRIAGE_SKIPPED.get():
        outcome = triage_manifest(manifest, repo_root, profile.name)
        triaged = close_triaged_rows(
            outcome, manifest, profile, repo_root, run_key=run_key, run_stamp=run_stamp
        )
        manifest, clusters, triage_error = outcome.manifest, outcome.clusters, outcome.error
        hold_ranks = outcome.hold_ranks
    elif repo_root is not None:
        clusters, hold_ranks = cluster_manifest(manifest, repo_root, profile.name)
    grouped = _group_into_batches(manifest, knobs, profile, repo_root=repo_root, clusters=clusters)
    window = int(knobs.get("window", 6))
    batch_size_knob = knobs.get("batch_size", 4)
    knob_ceiling = max(batch_size_knob.values()) if isinstance(batch_size_knob, Mapping) else batch_size_knob
    reserve_batch_size = max(1, min(int(knob_ceiling), max((len(entries) for _, entries in grouped), default=1)))
    max_agent_calls = knobs.get("max_agent_calls")
    budget_tokens = knobs.get("budget_tokens")
    triage_depth_knob = knobs.get("triage_depth", "standard")
    triage_node_id = _triage_node_id(profile)
    node_kind = {node_id: node.kind for node_id, node in profile.graph.items()}
    routing_table = build_routing_table(profile)
    size_fix_target = triage_fix_target(routing_table, triage_node_id)

    batches_const: list[dict[str, Any]] = [
        {"id": batch_id, "batch_key": entries[0].batch_key, "rows": [e.row_id for e in entries]}
        for batch_id, entries in grouped
    ]
    distinct_keys = sorted({e.batch_key for e in manifest.entries})
    triage_depth_by_key = {
        bk: (
            triage_depth_knob.get(bk, triage_depth_knob.get("default", "standard"))
            if isinstance(triage_depth_knob, Mapping)
            else str(triage_depth_knob)
        )
        for bk in distinct_keys
    }
    pre_fix_nodes = sorted(pre_fix_verify_nodes(routing_table))
    hand_back_nodes = [n for n in pre_fix_nodes if n in stages.ROUTING_VERIFY_HAND_BACK_NODES]
    retire_nodes = [n for n in pre_fix_nodes if is_covered_retire_node(routing_table, triage_node_id, n)]
    verify_node_ids = [node_id for node_id, kind in node_kind.items() if kind == "verify"]
    verify_spec_by_node: dict[str, dict[str, dict[str, Any]]] = {
        node_id: {
            bk: dict(zip(("mode", "op"), _verify_mode_for_key(profile, node_id, bk))) for bk in distinct_keys
        }
        for node_id in verify_node_ids
    }
    has_close_node = any(kind == "refute-close" for kind in node_kind.values())
    prevet_close_node = next((n for n, kind in node_kind.items() if kind == "refute-close"), None)
    if profile.prevet is not None and prevet_close_node is None:
        raise ValueError("profile.prevet needs a refute-close node; the graph has none")
    triage_rows = "batch.rows"
    triage_rows_decl = ""
    prevet_call = ""
    if profile.prevet is not None:
        triage_rows = "_tRows"
        triage_rows_decl = (
            "  const _tRows = batch.rows.filter((r) => !_rows[r].done && !_rows[r].node);\n"
            "  if (_tRows.length === 0) { batchState.triaged = true; return; }\n"
        )
        prevet_call = "await _prevetAll();\n"

    lines: list[str] = []
    lines.append(_NODE_CHECK_COMMENT)
    meta_text = _meta_block("queue-grind:" + profile.name, f"Queue grind over profile {profile.name!r}.", ["Grind", *review_phase_titles, _REVIEW_FIX_PHASE, pm_adjudication.ADJUDICATE_PHASE_TITLE])
    meta_index = len(lines)
    lines.append(meta_text)
    once_per_run_legs: list[str] = []
    lines.append(_manifest_const(manifest, not_admitted, triaged, triage_error))
    lines.append(
        "const BATCHES = " + _data_js(batches_const, sort_keys=True) + ";"
    )
    batch_rows = {r for b in batches_const for r in b["rows"]}
    sibling_verify_node = sibling_verify_node_of(routing_table, size_fix_target)
    lines.append(
        "const CLUSTER_RANKS = " + _data_js({r: k for r, k in sorted(clusters.items()) if r in batch_rows}) + ";\n"
        "const CLUSTER_HOLD_RANKS = " + _data_js(sorted(hold_ranks) if sibling_verify_node else []) + ";\n"
        "const SIBLING_VERIFY_NODE = " + json.dumps(sibling_verify_node) + ";"
    )
    lines.append(
        "const ROUTING = " + _data_js(routing_table, sort_keys=True) + ";"
    )
    lines.append(f"const TRIAGE_NODE_ID = {_js_string_literal(triage_node_id)};")
    lines.append(f"const PLAN_WEIGHT_FLOOR_RANK = {_PLAN_WEIGHT_FLOOR_RANK};")
    lines.append(f"const MAX_SPLIT_ITEMS = {MAX_SPLIT_ITEMS};")
    lines.append(f"const RETIRE_VERDICTS = {json.dumps(sorted(vocab.RETIRE_VERDICTS))};")
    lines.append(f"const SIZE_FIX_TARGET = {json.dumps(size_fix_target)};")
    lines.append(f"const SIZE_FIX_ENTRIES = {_data_js(triage_fix_entries(routing_table, triage_node_id), sort_keys=True)};")
    lines.append(_MUTEX_HELPERS)
    lines.append(_ROUTING_HELPERS)

    lines.append(f"const WINDOW = {window};")
    lines.append(f"const RESERVE = {total_tokens(batch_reserve(reserve_batch_size))};")
    lines.append(f"const RESERVE_OUT = {batch_reserve(reserve_batch_size)};")
    lines.append(f"const MAX_AGENT_CALLS = {json.dumps(max_agent_calls)};")
    lines.append(f"const BUDGET_TOKENS = {json.dumps(budget_tokens)};")
    # the guard MUST run before any `const ... = args.*` read below --
    # `args` is a fire-time global the Workflow runner supplies, absent
    # entirely on a bare `Workflow({scriptPath})` fire with no `args`. A
    # read ahead of this check throws a raw `TypeError: Cannot read
    # properties of undefined` instead of `_FIRE_ARGS_CHECK`'s named,
    # actionable refusal -- exactly the defect this ordering fixes.
    lines.append(_FIRE_ARGS_CHECK)
    lines.append(f"const RUN_ID = args.run_stamp;")
    lines.append(f"const SCRIPT_PATH = args.script_path;")
    lines.append(f"const PROFILE_NAME = {_js_string_literal(profile.name)};")
    lines.append(f"const ARCHIVE_PATH = {_js_string_literal(profile.archive_path)};")
    lines.append(ARCHIVE_DESTINATION_JS)
    lines.append(stages.SHQ_JS)
    lines.append(contract.RELAY_SHA256_JS)
    lines.append("const PROFILE_DIR = args.profile_dir;")
    # Every stage's cwd, `--repo-root` and commit `--repo` bind here, never to the
    # firing session's ambient cwd.
    lines.append("const REPO_ROOT = args.repo_root;")
    lines.append(stages.SIZE_ASSEMBLE_JS)
    lines.append(_SIZE_PATH_JS)
    # The commit-failed hand-back names the runnable settle-run spelling, not the
    # bare verb: the verb is not a binary and takes required flags.
    _settle_flags = "".join(f" --queue {q}" for q in queue_dirs)
    lines.append(PARAMS_BLOCK_JS)
    lines.append("const RUN_TOKEN = args.run_token || null;")
    lines.append(f"const PARAMS_BUDGET = {PARAMS_ESCAPED_BUDGET};")
    lines.append(
        f"const SETTLE_HINT = ' -- land the finished rows from the run evidence with `' + {_js_string_literal(stages.ASSEMBLE_CMD + ' grind-row settle-run --profile-dir ')}"
        f" + _shq(PROFILE_DIR) + {_js_string_literal(f' --profile {profile.name} --run-id ')} + _shq(RUN_ID)"
        f" + {_js_string_literal(f'{_settle_flags} --repo-root ')}"
        " + _shq(REPO_ROOT) + '`';"
    )
    preamble_expr: Optional[str] = None
    if preamble:
        lines.append(f"const PREAMBLE = {_js_string_literal(preamble)};")
        preamble_expr = "PREAMBLE"
    lines.append(f"const APPETITE_NAME = {_js_string_literal(str(appetite))};")
    lines.append(
        f"const RESOLVED_KNOBS = {_data_js({k: v for k, v in knobs.items() if k != 'appetite'}, sort_keys=True)};"
    )
    stage_models_field = ""
    if stage_models:
        lines.append(f"const STAGE_MODELS_USED = {_data_js(dict(stage_models), sort_keys=True)};")
        stage_models_field = "stage_models: STAGE_MODELS_USED, "
    lines.append(f"const MANIFEST_DIGEST = {_js_string_literal(manifest.digest)};")
    lines.append("const TRIAGE_DEPTH_BY_KEY = " + _data_js(triage_depth_by_key, sort_keys=True) + ";")
    lines.append("const VERIFY_SPEC = " + _data_js(verify_spec_by_node, sort_keys=True) + ";")
    lines.append("const VERIFY_PRE_FIX = " + json.dumps(pre_fix_nodes) + ";")
    lines.append("const SELF_TARGET_REFUSED_PROFILES = " + json.dumps(sorted(SELF_TARGET_REFUSED_PROFILES)) + ";")
    lines.append("const NEVER_SPLIT_PROFILES = " + json.dumps(sorted(NEVER_SPLIT_PROFILES)) + ";")
    lines.append("const SHARED_WRITE_KEYS = " + json.dumps(list(SHARED_WRITE_KEYS_BY_PROFILE.get(profile.name, ()))) + ";")
    lines.append("const VERIFY_HAND_BACK = " + json.dumps(hand_back_nodes) + ";")
    lines.append("const VERIFY_RETIRE = " + json.dumps(retire_nodes) + ";")

    lines.append("let _callCount = 0;")
    lines.append("const _agentCallsByStageKind = {};")
    lines.append(
        "function _recordCall(kind) { _callCount += 1; "
        "_agentCallsByStageKind[kind] = (_agentCallsByStageKind[kind] || 0) + 1; }"
    )
    lines.append("const _startSpent = budget.spent();")
    lines.append(stages.compose_spent_total_js())
    lines.append("let _exhausted = false;")
    lines.append("const _handedBack = [];")
    lines.append("const _settled = [];")
    lines.append(stages.compose_checkpoint_js())
    lines.append(
        "const _pendingCommit = [];\n"
        "const _runDirty = new Set();\n"
        "let _grindErr = null;\n"
        "let _terminalCommitDropped = [];\n"
        "let _waveNotRun = [];\n"
        "function _haltReason() {\n"
        "  if (_exhausted) return 'budget-exhausted';\n"
        "  return _grindErr ? (String(_grindErr && _grindErr.message ? _grindErr.message : _grindErr) || 'error') : null;\n"
        "}"
    )
    lines.append(f"const HISTORICAL_PREFIXES = {json.dumps(list(contract.HISTORICAL_RECORD_PREFIXES))};")
    lines.append(
        "function _normRel(p) { return String(p).replace(/\\\\/g, '/').replace(/^(\\.\\/)+/, ''); }\n"
        "function _historicalPaths(paths) { return (paths || []).filter((p) => HISTORICAL_PREFIXES.some((h) => _normRel(p).startsWith(h))); }\n"
        "function _union(a, b) { return Array.from(new Set((a || []).concat(b || []))); }"
    )
    lines.append("const _byRefuteOrigin = {};")
    lines.append(
        "const _byTriageCheck = { "
        + ", ".join(f"{k}: 0" for k in _SIZE_CHECK_KEYS)
        + " };"
    )
    lines.append(
        "function _bumpRefuteOrigin(origin, key) {\n"
        "  if (!_byRefuteOrigin[origin]) { _byRefuteOrigin[origin] = { confirmed: 0, refuted: 0 }; }\n"
        "  _byRefuteOrigin[origin][key] += 1;\n"
        "}"
    )
    lines.append(
        f"const REPEAT_REFUSED_HEAD = {json.dumps(_REPEAT_REFUSED_HEAD)};\n"
        "function _handBack(rowId, type, reason, tradeoff, ruling) {\n"
        "  const _row = _rows[rowId];\n"
        "  if (_row && _row.refuteNote) {\n"
        "    reason = `${reason} (revived from a refuted close proposal, origin ${_row.origin}: ${_row.refuteNote})`;\n"
        "  }\n"
        "  if (_handedBack.some((h) => h.row === rowId && h.type === type)) return;\n"
        "  const _entry = tradeoff ? { row: rowId, type, reason, tradeoff } : { row: rowId, type, reason };\n"
        "  if (ruling) { _entry.pm_ruling = ruling; }\n"
        "  _handedBack.push(_entry);\n"
        "  _checkpoint();\n"
        "}\n"
        "function _normalizeRowRef(items, ref) {\n"
        "  const hit = items.find((it) => it.path === ref);\n"
        "  return hit ? hit.row_id : ref;\n"
        "}"
    )

    # ONE composed call site per stage kind (verify: one per mode) --
    # row/batch-count-independent. Each function takes the live row/batch
    # object and interpolates its runtime fields via grind_stages' `*_js`
    # params; per-batch-key variation reads TRIAGE_DEPTH_BY_KEY/VERIFY_SPEC.
    triage_raw = stages.compose_triage_call(
        models=stage_models,
        label="triage", phase_title="Grind", run_dir=run_dir_s, profile=profile.name,
        verdicts=profile.verdicts,
        batch_id_js="batchId", triage_depth_js="TRIAGE_DEPTH_BY_KEY[batchKey]",
        rows_js="JSON.stringify(rowsData)", script_path_js="SCRIPT_PATH", run_id_js="RUN_ID",
        agent_type_host=agent_type_host, run_key=run_key, preamble_expr=preamble_expr,
        targeted_runner=targeted_runner,
    )
    lines.append(
        "async function _triageCall(batchId, batchKey, rowIds) {\n"
        "  const rowsData = rowIds.map((r) => {\n"
        "    const e = QUEUE_GRIND_MANIFEST.entries.find((x) => x.row_id === r);\n"
        "    return { row_id: r, path: e.path, digest: e.digest };\n"
        "  });\n"
        + _indent_block(
            _capture(triage_raw, "triage", return_expr="{ rows: _result.rows || [], stale: _result.stale || [] }"),
            "  ",
        )
        + "\n}"
    )
    lines.append(_split_js(_compose_split_call(
        models=stage_models, agent_type_host=agent_type_host, run_key=run_key, preamble_expr=preamble_expr,
    )))

    size_raw = stages.compose_size_call(
        models=stage_models,
        label="size", phase_title="Grind",
        row_js="{ row_id: row.rowId, path: row.path, digest: row.digest }",
        evidence_js="row.evidence", fix_plan_js="row.fixPlan",
        agent_type_host=agent_type_host, run_key=run_key, preamble_expr=preamble_expr,
        retry_js="retry",
    )
    size_raw = _with_sizing_exists_check(size_raw)
    lines.append("async function _sizeCall(row, retry) {\n" + _indent_block(_capture(size_raw, "size"), "  ") + "\n}")

    if has_close_node:
        close_raw = stages.compose_refute_close_call(
            models=stage_models,
            label="close", phase_title="Grind", profile=profile.name,
            profile_dir_js="PROFILE_DIR",
            proposals_js="JSON.stringify(proposals)", run_id_js="RUN_ID", agent_type_host=agent_type_host, run_key=run_key,
            preamble_expr=preamble_expr,
        )
        lines.append(
            _CLOSE_DEFER_JS
            + "async function _closeAgentCall(proposals) {\n"
            + _indent_block(_capture(close_raw, "refute-close"), "  ")
            + "\n}"
        )

    fix_raw = stages.compose_fix_call(
        models=stage_models,
        label="fix", phase_title="Grind", row_id_js="row.rowId", locked_files_js="row.declaredFiles",
        feedback_js="(row.verifyFeedback ? (' Verifier feedback from your last attempt: ' + row.verifyFeedback) : '')",
        close_note_js=(
            "(row.closeResult ? (' This row is already closed at ' + row.closeResult.new + "
            "'; amend the fix only, do not run `backlog-grind-assemble grind-row close` again.') : '')"
        ),
        refute_note_js=(
            "(row.refuteNote ? (' The refuter judged this defect live at HEAD; reason: ' + "
            "row.refuteNote) : '')"
        ),
        ruling_note_js="(row.rulingNote || '')",
        profile=profile.name, profile_dir_js="PROFILE_DIR", row_path_js="row.path", digest_js="row.digest",
        run_id_js="RUN_ID", agent_type_host=agent_type_host, run_key=run_key, preamble_expr=preamble_expr,
        targeted_runner=targeted_runner,
    )
    lines.append("async function _fixCall(row) {\n" + _indent_block(_capture(fix_raw, "fix"), "  ") + "\n}")

    lines.append(
        f"const _UNDO_EXEMPT = {json.dumps(list(_UNDO_EXEMPT))};\n"
        "function _undoPaths(row) {\n"
        "  const paths = [];\n"
        "  _outOfRootPaths(row.touchedFiles.concat(row.createdFiles || []).concat(row.removedFiles || []), paths);\n"
        "  return Array.from(new Set(paths));\n"
        "}\n"
        "function _outOfRootWritten(row) {\n"
        "  return _outOfRootPaths(Array.from(new Set(row.touchedFiles.concat(row.createdFiles || [])"
        ".concat(row.removedFiles || []))));\n"
        "}\n"
        "function _hasWrites(row) { return row.fixReported || (row.createdFiles || []).length > 0 || (row.removedFiles || []).length > 0; }"
    )
    reject_raw = stages.compose_verify_op_call(
        models=stage_models,
        label="verify-op", phase_title="Grind", run_dir=run_dir_s,
        agent_type_host=agent_type_host, run_key=run_key,
        reject_paths_js="_undoPaths(row)",
        reject_reason_js="row.undoReason",
    )
    lines.append(
        "async function _rejectUndoCall(row) {\n" + _indent_block(_capture(reject_raw, "verify"), "  ") + "\n}"
    )
    lines.append(
        "async function _handBackRow(rowId, type, reason, tradeoff, ruling) {\n"
        "  const row = _rows[rowId];\n"
        "  row.done = true;\n"
        "  const _leftOut = _outOfRootWritten(row);\n"
        f"  const _leftNote = _leftOut.length > 0 ? '; ' + {json.dumps(_NOT_UNDONE_OUT_OF_ROOT)} + ': ' + _leftOut.join(', ') : '';\n"
        "  if (_UNDO_EXEMPT.includes(type) || !_hasWrites(row) || _undoPaths(row).length === 0) {\n"
        "    const _left = _undoPaths(row);\n"
        f"    if (type === 'peer-dirty' && _hasWrites(row) && _left.length > 0) {{ reason = reason + '; ' + {json.dumps(_NOT_UNDONE_PEER)} + ': ' + _left.join(', '); }}\n"
        "    _handBack(rowId, type, reason + _leftNote, tradeoff, ruling); return;\n"
        "  }\n"
        "  const _shared = await _entanglePeers(rowId, _undoPaths(row));\n"
        "  if (_shared) { type = 'entangled'; reason = reason + '; its undo would revert paths a peer queued for the terminal commit: ' + _shared; }\n"
        "  row.undoReason = `the row was handed back ${type}: ${reason}`;\n"
        "  let _undone;\n"
        "  try { _undone = ((await _issue(row.batchId, rowId, () => withLock(_lockKeysFor(row, rowId), async () => _rejectUndoCall(row)))) || {}).undo || {}; }\n"
        "  catch (err) { _undone = { outcome: 'undo-failed', reason: err && err.message ? err.message : String(err) }; }\n"
        "  if (_undone.outcome !== 'undone') {\n"
        "    _handBack(rowId, 'stage-dead', 'undo-failed: the row was handed back ' + type + ' and its edits may remain in the tree'"
        " + (_undone.reason ? ` (${_undone.reason})` : (_undone.outcome ? '' : ' (the verify stage returned no undo reply)')) + '" + _UNDO_FAILED_TAIL + "');\n"
        "    return;\n"
        "  }\n"
        "  _handBack(rowId, type, reason + '; undone' + (_leftOut.length > 0 ? ' in repo_root' : '') + _leftNote, tradeoff, ruling);\n"
        "}\n"
        "async function _applyRouteRow(row, rowId, route, reason) {\n"
        "  if (route.kind === 'handback') { await _handBackRow(rowId, route.value, reason); }\n"
        "  else { row.node = route.value; }\n"
        "}\n"
        "function _coveredIsOwnEdit(row, cb) {\n"
        "  const _p = _normRel(String(cb).trim()).replace(/:\\d+(?:[-:]\\d+)*$/, '');\n"
        "  return (row.fixReported ? row.touchedFiles : []).concat(row.createdFiles || []).some((w) => _normRel(w) === _p);\n"
        "}\n"
        "async function _closeCovered(row, rowId, cb, verified) {\n"
        "  const _route = routeCoveredRetire(row.node);\n"
        "  if (_route === null) { await _handBackRow(rowId, 'needs-judgment', 'already covered at ' + cb + '; no retire route in this profile avoids fix'); return; }\n"
        "  if (_hasWrites(row) && _undoPaths(row).length > 0) {\n"
        "    await _entanglePeers(rowId, _undoPaths(row));\n"
        "    row.undoReason = 'the row is already covered at ' + cb;\n"
        "    const _undone = ((await _issue(row.batchId, rowId, () => withLock(_lockKeysFor(row, rowId), async () => _rejectUndoCall(row)))) || {}).undo || {};\n"
        "    if (_undone.outcome !== 'undone') { row.done = true; _handBack(rowId, 'stage-dead', '" + _COVERED_UNDO_FAILED_HEAD + "' + (_undone.reason ? ` (${_undone.reason})` : (_undone.outcome ? '' : ' (the verify stage returned no undo reply)')) + '" + _UNDO_FAILED_TAIL + "'); return; }\n"
        "  }\n"
        "  row.touchedFiles = []; row.createdFiles = []; row.removedFiles = []; row.fixReported = false;\n"
        "  row.dedupeFlipped = true; row.verifyRetried = true; row.origin = 'triage:dedupe'; row.evidence = 'already covered at ' + cb; row.node = _route;\n"
        "  if (verified && ROUTING[_route].kind === 'verify') { await _applyRouteRow(row, rowId, followEdge(_route, 'pass', row), 'already-covered flip'); }\n"
        "}\n"
        "async function _undoUnfinished() {\n"
        "  if (!_grindErr) return;\n"
        "  const _msg = _grindErr && _grindErr.message ? _grindErr.message : String(_grindErr);\n"
        "  for (const r of Object.keys(_rows)) {\n"
        "    if (!_rows[r].done && _hasWrites(_rows[r])) { await _handBackRow(r, 'stage-dead', `run threw: ${_msg}`); }\n"
        "  }\n"
        "}"
    )
    verify_agent_raw = stages.compose_verify_agent_call(
        models=stage_models,
        label="verify-agent", phase_title="Grind",
        row_id_js="row.rowId", row_path_js="row.path", touched_files_js="row.touchedFiles",
        evidence_js="row.evidence", fix_plan_js="row.fixPlan",
        agent_type_host=agent_type_host, run_key=run_key, preamble_expr=preamble_expr,
        targeted_runner=targeted_runner, profile=profile.name, run_id_js="RUN_ID",
        final_js="row.verifyRetried", undo_paths_js="_undoPaths(row)",
        digest_js="row.digest",
    )
    batch_kw: dict[str, Any] = dict(
        models=stage_models, phase_title="Grind", rows_js="rows",
        agent_type_host=agent_type_host, run_key=run_key, preamble_expr=preamble_expr,
        targeted_runner=targeted_runner, profile=profile.name, run_id_js="RUN_ID",
    )
    verify_routing_raw = stages.compose_verify_routing_batch_call(label="verify-routing", **batch_kw)
    verify_routing_hand_back_raw = stages.compose_verify_routing_batch_call(
        label="verify-routing-hand-back", hand_back=True, **batch_kw,
    )
    verify_routing_retire_raw = stages.compose_verify_routing_batch_call(
        label="verify-routing-retire", retire=True, **batch_kw,
    )
    batch_verdicts = "{ verdicts: _result.verdicts || [] }"
    _runner_fail = json.dumps([
        o for o in stages.RUNNER_FAIL_OUTCOMES if profile.name == "bug" or o != "no-runner"
    ])
    verify_retire_batch_tail = (
        "  const _verdicts = (_result.verdicts || []).map((v) => {\n"
        "    const _forced = " + _runner_fail + ".includes(v.tests_outcome);\n"
        "    const _ids = (v.tests_failing_ids || []).join(', ');\n"
        "    return _forced ? { row_id: v.row_id, outcome: 'fail', reason: 'targeted tests ' + v.tests_outcome"
        " + (_ids ? ': ' + _ids : '') } : v;\n"
        "  });\n"
        "  return { verdicts: _verdicts };"
    )
    verify_agent_tail = (
        "  const _forced = " + _runner_fail + ".includes(_result.tests_outcome);\n"
        "  if (_forced) {\n"
        "    const _ids = (_result.tests_failing_ids || []).join(', ');\n"
        "    return { outcome: 'fail', reason: 'targeted tests ' + _result.tests_outcome"
        " + (_ids ? ': ' + _ids : ''), undo: _result.undo };\n"
        "  }\n"
        "  return _result;"
    )
    verify_op_raw = stages.compose_verify_op_call(
        models=stage_models,
        label="verify-op", phase_title="Grind", run_dir=run_dir_s, op_js="spec.op", batch_id_js="row.batchId",
        agent_type_host=agent_type_host, run_key=run_key,
        row_id_js="row.rowId", row_path_js="row.path",
        final_js="row.verifyRetried", undo_paths_js="_undoPaths(row)",
        digest_js="row.digest", profile=profile.name, run_id_js="RUN_ID",
    )
    lines.append(
        "async function _verifyCall(row, rows) {\n"
        "  const spec = ((VERIFY_SPEC[row.node] || {})[row.batchKey]) || { mode: 'agent', op: null };\n"
        "  if (spec.mode === 'op') {\n"
        + _indent_block(
            _capture(
                verify_op_raw, "verify",
                tail=(
                    "  const _failing = (_result.output && _result.output.failing_ids) || [];\n"
                    "  const _pass = _result.exit_code === 0 || "
                    "(Array.isArray(_failing) && _failing.length > 0 && "
                    "!_failing.includes(row.rowId) && !_failing.includes(row.path));\n"
                    "  return { outcome: _pass ? 'pass' : 'fail', reason: JSON.stringify(_result.output), undo: _result.undo };"
                ),
            ),
            "    ",
        )
        + "\n  }\n"
        + (
            "  if (VERIFY_PRE_FIX.includes(row.node)) {\n"
            + (
                "    if (VERIFY_RETIRE.includes(row.node)) {\n"
                + _indent_block(
                    _capture(
                        verify_routing_retire_raw, "verify", return_expr=batch_verdicts,
                        tail=verify_retire_batch_tail if targeted_runner else None,
                    ),
                    "    ",
                )
                + "\n    }\n"
                if retire_nodes
                else ""
            )
            + (
                "    if (VERIFY_HAND_BACK.includes(row.node)) {\n"
                + _indent_block(
                    _capture(verify_routing_hand_back_raw, "verify", return_expr=batch_verdicts),
                    "    ",
                )
                + "\n    }\n"
                if hand_back_nodes
                else ""
            )
            + _indent_block(
                _capture(verify_routing_raw, "verify", return_expr=batch_verdicts),
                "    ",
            )
            + "\n  }\n"
            if pre_fix_nodes
            else ""
        )
        + _indent_block(
            _capture(verify_agent_raw, "verify", tail=verify_agent_tail if targeted_runner else None),
            "  ",
        )
        + "\n}"
    )

    commit_raw = stages.compose_grind_terminal_commit_call(
        models=stage_models,
        label="commit", phase_title="Grind",
        params_file_js="_paramsFile", params_js="params",
        agent_type_host=agent_type_host, run_key=run_key,
    )
    terminal_commit_text = (
        "async function _terminalCommitCall(params) {\n"
        f"  const _paramsFile = REPO_ROOT.replace(/\\/+$/, '') + {_js_string_literal('/' + RUN_DIR_ROOT + '/')}"
        f" + RUN_ID + {_js_string_literal('/' + PARAMS_FILE_NAME)};\n"
        + _indent_block(_capture(commit_raw, "commit"), "  ")
        + "\n}"
    )
    once_per_run_legs.append(terminal_commit_text)
    lines.append(terminal_commit_text)

    lines.append(
        "function _counts() {\n  const by_type = {};\n  for (const h of _handedBack) { by_type[h.type] = (by_type[h.type] || 0) + 1; }\n  const by_outcome = {};\n  for (const s of _settled) { by_outcome[s.outcome] = (by_outcome[s.outcome] || 0) + 1; }\n  return { by_type, by_outcome, by_refute_origin: _byRefuteOrigin, by_triage_check: _byTriageCheck };\n}\nfunction _spend() {\n  return { output_tokens: budget.spent() - _startSpent, total_tokens: _spentTotal(), total_basis: 'output*ratio', agent_calls_total: _callCount, agent_calls_by_stage_kind: _agentCallsByStageKind };\n}\nlet _reviewState = 'not-run';\nlet _reviewVerdictsRecord = null;\nfunction _runCostRecord() {\n  return { review_state: _reviewState, review_verdicts: _reviewVerdictsRecord, profile: PROFILE_NAME, appetite: APPETITE_NAME, run_id: RUN_ID, resolved_knobs: RESOLVED_KNOBS, " + stage_models_field + "manifest_digest: MANIFEST_DIGEST, counts: _counts(), spend: _spend(), handed_back: _handedBack, halted: _haltReason() !== null, halted_reason: _haltReason(), terminal_commit_dropped: _terminalCommitDropped };\n}\nfunction _declaredWrites() {\n  const out = [];\n  for (const r of Object.keys(_rows)) { if (_rows[r].origin) out.push(_rows[r].path); if (_rows[r].sizingPath) out.push(_rows[r].sizingPath); }\n  return Array.from(new Set(out));\n}"
    )
    lines.append(
        "const _rows = {};\n"
        "for (const b of BATCHES) {\n"
        "  for (const r of b.rows) {\n"
        "    const _entry = QUEUE_GRIND_MANIFEST.entries.find((e) => e.row_id === r);\n"
        "    const _path = _entry.path;\n"
        "    _rows[r] = { rowId: r, batchId: b.id, batchKey: _entry.batch_key, path: _path, digest: _entry.digest, pmRuling: _entry.pm_ruling || '', node: null, "
        "declaredFiles: [_path], touchedFiles: [_path], removedFiles: [], createdFiles: [], "
        "evidence: '', verifyFeedback: '', fixPlan: '', fixNode: null, closeResult: null, lastOutcome: '', "
        "origin: '', refuteNote: '', rulingNote: '', fixReported: false, sizingPath: '', undoReason: '', "
        "widened: false, verifyRetried: false, dedupeFlipped: false, rerouted: false, onFailUsed: false, done: false, sha: '', "
        "heldBy: null, green: false, sizePending: false };\n"
        "  }\n"
        "}"
    )

    lines.append(_TERMINAL_COMMIT_JS)
    lines.append(_BOOKKEEP_JS)

    lines.append(
        "function _pendingRow(batch) {\n"
        "  let waiting = null;\n"
        "  for (const r of batch.rows) {\n"
        "    const row = _rows[r];\n"
        "    if (row.done || !row.node || row.heldBy) continue;\n"
        "    if (ROUTING[row.node].kind !== 'refute-close') return r;\n"
        "    if (waiting === null) waiting = r;\n"
        "  }\n"
        "  return waiting;\n"
        "}\n"
        "function _batchDone(batch) { return batch.rows.every((r) => _rows[r].done); }"
    )

    lines.append(
        "async function _triageBatch(batchState) {\n"
        "  const batch = BATCHES.find((b) => b.id === batchState.id);\n"
        "  const rowsMeta = batch.rows.map((r) => "
        "({ row_id: r, path: (QUEUE_GRIND_MANIFEST.entries.find((e) => e.row_id === r) || {}).path }));\n"
        + triage_rows_decl
        + "  batchState.triaged = true;\n"
        "  const _seen = new Set();\n"
        "  const _toSize = [];\n"
        "  const _ingest = async (_out, _scope) => {\n"
        "    for (const rec of (_out.rows || [])) {\n"
        "      const recRow = _normalizeRowRef(rowsMeta, rec.row);\n"
        "      if (!_scope.includes(recRow)) continue;\n"
        "      const row = _rows[recRow];\n"
        "      if (!row) continue;\n"
        "      _seen.add(recRow);\n"
        "      row.evidence = rec.evidence || '';\n"
        "      row.fixPlan = rec.fix_plan || '';\n"
        "      if (rec.declared_files && rec.declared_files.length) { row.declaredFiles = rec.declared_files; }\n"
        "      _byTriageCheck.triaged += 1;\n"
        "      row.origin = `triage:${rec.verdict}`;\n"
        "      const _items = Array.isArray(rec.items) ? rec.items : [];\n"
        "      if (_items.length > MAX_SPLIT_ITEMS) { _byTriageCheck.triage_handback += 1; await _handBackRow(recRow, 'needs-judgment', `triage named ${_items.length} independent items, over the split cap of ${MAX_SPLIT_ITEMS}`); continue; }\n"
        "      if (_items.length >= 2 && !NEVER_SPLIT_PROFILES.includes(PROFILE_NAME)) { await _splitRow(recRow, row, _items); continue; }\n"
        "      const tradeoff = rec.has_tradeoff ? (rec.tradeoff || '') : '';\n"
        "      const route = routeAfterTriage(rec.verdict, rec.tshirt_size, tradeoff, row.pmRuling, rec.ruling_on_tradeoff);\n"
        "      if (SELF_TARGET_REFUSED_PROFILES.includes(PROFILE_NAME) && route.kind === 'node' && _reachesFix(route.value, new Set())"
        " && (rec.declared_files || []).some((p) => _normRel(p) === _normRel(row.path))) { _byTriageCheck.triage_handback += 1; await _handBackRow(recRow, 'needs-judgment', `triage targeted the lesson row itself: ${row.path}`); continue; }\n"
        "      if (route.kind === 'handback' && route.value === 'baton') { _toSize.push(recRow); continue; }\n"
        "      if (route.kind === 'handback') { _byTriageCheck.triage_handback += 1; }\n"
        "      if (tradeoff && route.kind === 'handback' && route.value === 'repeat-refused') { _byTriageCheck.repeat_refused += 1; applyRoute(row, recRow, route, REPEAT_REFUSED_HEAD + row.pmRuling, tradeoff, row.pmRuling); }\n"
        "      else if (tradeoff && route.kind === 'handback' && route.value === 'needs-judgment') { await _handBackRow(recRow, 'needs-judgment', `triage reported a tradeoff: ${tradeoff}`, tradeoff); }\n"
        "      else {\n"
        "        if (tradeoff) { _byTriageCheck.ruled_tradeoff += 1; }\n"
        "        if (route.kind === 'handback' && PM_BOUND_TYPES.includes(route.value)) { await _handBackRow(recRow, route.value, `triage verdict ${rec.verdict}`); }\n"
        "        else { applyRoute(row, recRow, route, `triage verdict ${rec.verdict}`); }\n"
        "      }\n"
        "    }\n"
        "    for (const staleRef of (_out.stale || [])) {\n"
        "      const staleId = _normalizeRowRef(rowsMeta, staleRef);\n"
        "      if (!_scope.includes(staleId)) continue;\n"
        "      const row = _rows[staleId];\n"
        "      if (!row || row.done || _seen.has(staleId)) continue;\n"
        "      _seen.add(staleId);\n"
        "      row.done = true;\n"
        "      _handBack(staleId, 'manifest-stale', 'grind-row check reported this row stale/vanished');\n"
        "    }\n"
        "  };\n"
        "  const _unreturned = () => batch.rows.filter((r) => !_seen.has(r) && !_rows[r].done && !_rows[r].node);\n"
        "  await _ingest(await _issue(batchState.id, '', () => _triageCall(batchState.id, batchState.batchKey, "
        + triage_rows + ")), " + triage_rows + ");\n"
        "  const _missing = _unreturned();\n"
        "  if (_missing.length) { await _ingest(await _issue(batchState.id, '', () => _triageCall(batchState.id, batchState.batchKey, _missing)), _missing); }\n"
        "  for (const r of _unreturned()) {\n"
        "    _rows[r].done = true;\n"
        "    _handBack(r, 'stage-dead', 'triage never returned a record for this row');\n"
        "  }\n"
        "  for (const rid of _toSize) { if (_rows[rid].heldBy) { _rows[rid].sizePending = true; } }\n"
        "  await _sizeRows(batchState, _toSize.filter((rid) => !_rows[rid].heldBy));\n"
        "}\n"
        "async function _sizeRows(batchState, ids) {\n"
        "  for (const rid of ids) {\n"
        "    const row = _rows[rid];\n"
        "    let scouted = await _issue(batchState.id, rid, () => _sizeCall(row));\n"
        "    if (scouted.tshirt && !Number.isInteger(scouted.exit_code) && !scouted.reason) { const _again = await _issue(batchState.id, rid, () => _sizeCall(row, true)); scouted = { ...scouted, ..._again }; }\n"
        "    if (!scouted.tshirt) {\n"
        "      row.done = true;\n"
        "      _handBack(rid, 'baton', 'size scout returned no size' + (scouted.reason ? ': ' + scouted.reason : ''));\n"
        "      continue;\n"
        "    }\n"
        "    const _belowFloor = _tshirtRank(scouted.tshirt) < PLAN_WEIGHT_FLOOR_RANK;\n"
        "    const _ownTarget = SIZE_FIX_ENTRIES[String(row.origin).replace(/^triage:/, '')] || SIZE_FIX_ENTRIES[Object.keys(SIZE_FIX_ENTRIES).sort()[0]];\n"
        "    if (_belowFloor && _ownTarget && ROUTING[_ownTarget]) {\n"
        "      _byTriageCheck.size_collapsed += 1;\n"
        "      row.origin = 'size:below-plan-weight';\n"
        "      row.node = _ownTarget;\n"
        "      continue;\n"
        "    }\n"
        "    if (!_belowFloor) { _byTriageCheck.size_confirmed += 1; }\n"
        "    row.done = true;\n"
        "    const _intent = scouted.intent || '';\n"
        "    if (scouted.exit_code === 0 && String(scouted.stdout || '').includes(" + json.dumps(SIZE_SKIPPED_MESSAGE) + ")) { _handBack(rid, 'baton', " + json.dumps(SIZE_SKIPPED_MESSAGE + _SIZE_SKIPPED_HAND_BACK) + " + 'Resolve backlog row ' + rid + ' (' + row.path + '): ' + _intent); }\n"
        "    else if (scouted.exit_code === 0) { row.sizingPath = _sizingPath(scouted, rid); _handBack(rid, 'baton', 'sized at ' + row.sizingPath + ': ' + _intent); }\n"
        "    else { _handBack(rid, 'baton', _intent + ' (size step failed: ' + _sizeFailReason(scouted) + ')'); }\n"
        "  }\n"
        "}"
    )

    lines.append(
        "async function _closeBatch(batchState) {\n"
        "  const closeNodeIds = Object.keys(ROUTING).filter((n) => ROUTING[n].kind === 'refute-close');\n"
        "  const batch = BATCHES.find((b) => b.id === batchState.id);\n"
        "  const proposalIds = batch.rows.filter((r) => closeNodeIds.includes(_rows[r].node) && !_rows[r].done && !batchState.closedRows.has(r));\n"
        "  const proposals = proposalIds.map((r) => {\n"
        "    const row = _rows[r];\n"
        "    return { row_id: r, path: row.path, digest: (QUEUE_GRIND_MANIFEST.entries.find((e) => e.row_id === r) || {}).digest, evidence: row.evidence, origin: row.origin };\n"
        "  });\n"
        "  const result = await _issue(batchState.id, '', () => _closeCall(proposals));\n"
        "  for (const r of proposalIds) { batchState.closedRows.add(r); }\n"
        "  for (const item of (result.confirmed || [])) {\n"
        "    const itemRow = _normalizeRowRef(proposals, item.row);\n"
        "    const row = _rows[itemRow];\n"
        "    if (!row || row.done || !row.node) continue;\n"
        "    _bumpRefuteOrigin(row.origin, 'confirmed');\n"
        "    row.removedFiles = row.removedFiles.concat([row.path]);\n"
        "    const _archived = _archiveDestination(row.path);\n"
        "    row.touchedFiles = row.touchedFiles.concat([_archived]);\n"
        "    row.closeResult = { old: row.path, new: _archived };\n"
        "    row.lastOutcome = 'confirmed';\n"
        "    const route = followEdge(row.node, 'confirmed', row);\n"
        "    applyRoute(row, itemRow, route, 'refute-close confirmed');\n"
        "    if (route.kind === 'handback') { _queueCommit(itemRow); }\n"
        "  }\n"
        "  for (const entry of (result.refuted || [])) {\n"
        "    const entryRow = _normalizeRowRef(proposals, entry.row);\n"
        "    const row = _rows[entryRow];\n"
        "    if (!row || row.done || !row.node) continue;\n"
        "    _bumpRefuteOrigin(row.origin, 'refuted');\n"
        "    row.refuteNote = entry.reason || '';\n"
        "    row.lastOutcome = 'refuted';\n"
        "    applyRoute(row, entryRow, followEdge(row.node, 'refuted', row), 'refute-close refuted');\n"
        "  }\n"
        "  for (const staleRef of (result.stale || [])) {\n"
        "    const staleId = _normalizeRowRef(proposals, staleRef);\n"
        "    const row = _rows[staleId];\n"
        "    if (!row || row.done || !row.node) continue;\n"
        "    row.done = true; _handBack(staleId, 'manifest-stale', 'refute-close close exited 3 (digest mismatch)');\n"
        "  }\n"
        "  for (const r of proposalIds) {\n"
        "    const row = _rows[r];\n"
        "    if (!row.done && closeNodeIds.includes(row.node)) {\n"
        "      row.done = true;\n"
        "      _handBack(r, 'stage-dead', 'refute-close left this proposal unresolved (absent from confirmed/refuted/stale)');\n"
        "    }\n"
        "  }\n"
        "}"
    )

    lines.append(
        "async function _fixStage(rowId) {\n"
        "  const row = _rows[rowId];\n"
        "  const _declared = [];\n"
        "  const _fenced = _outOfRootPaths(row.declaredFiles, _declared);\n"
        "  if (_fenced.length) { await _handBackRow(rowId, 'needs-judgment', '" + _PRE_FIX_FENCE_HEAD + "' + _fenced.join(', ')); return; }\n"
        "  row.declaredFiles = _union(_declared);\n"
        "  const lockKeys = _lockKeysFor(row, rowId);\n"
        "  const _priorNode = row.node;\n"
        "  const result = await _issue(row.batchId, rowId, () => withLock(lockKeys, async () => _fixCall(row)));\n"
        "  const tradeoff = result.has_tradeoff ? (result.tradeoff || '') : '';\n"
        "  const outcome = result.outcome;\n"
        "  row.lastOutcome = outcome;\n"
        "  const _touched = [], _created = [];\n"
        "  const _escapedTouched = _outOfRootPaths(result.touched_files, _touched);\n"
        "  const _escapedCreated = _outOfRootPaths(result.created_files, _created);\n"
        "  if (result.touched_files && result.touched_files.length) { row.touchedFiles = _union(row.fixReported ? row.touchedFiles : [], _touched.concat(_escapedTouched)); row.fixReported = true; }\n"
        "  else if (outcome === 'done' && !row.fixReported) { row.touchedFiles = row.declaredFiles; }\n"
        "  row.createdFiles = _union(row.createdFiles, _created.concat(_escapedCreated));\n"
        "  if (outcome === 'done' && result.close_result) {\n"
        "    const _archived = _archiveDestination(row.path);\n"
        "    row.removedFiles = row.removedFiles.concat([row.path]);\n"
        "    row.touchedFiles = row.touchedFiles.concat([_archived]);\n"
        "    row.closeResult = { old: row.path, new: _archived };\n"
        "  }\n"
        "  const _disp = _tradeoffDisposition(tradeoff, row.pmRuling, result.ruling_on_tradeoff);\n"
        "  if (_disp === 'repeat-refused') { _byTriageCheck.repeat_refused += 1; await _handBackRow(rowId, 'repeat-refused', REPEAT_REFUSED_HEAD + row.pmRuling, tradeoff, row.pmRuling); return; }\n"
        "  if (_disp === 'needs-judgment') { _byTriageCheck.fix_late_tradeoff += 1; await _handBackRow(rowId, 'needs-judgment', 'fix reported a tradeoff: ' + tradeoff, tradeoff); return; }\n"
        "  if (_disp === 'accepted') { _byTriageCheck.ruled_tradeoff += 1; }\n"
        "  if (outcome === 'NEEDS_PLAN') { _byTriageCheck.fix_needs_plan += 1; await _handBackRow(rowId, 'baton', 'fix reported NEEDS_PLAN'); return; }\n"
        "  if (outcome === 'PEER_DIRTY') { await _handBackRow(rowId, 'peer-dirty', 'fix reported PEER_DIRTY'); return; }\n"
        "  if (outcome === 'MANIFEST_STALE') { await _handBackRow(rowId, 'manifest-stale', 'fix reported MANIFEST_STALE'); return; }\n"
        "  if (outcome === 'NEEDS_WIDER_SCOPE') {\n"
        "    if (!row.widened) {\n"
        "      row.widened = true;\n"
        "      const _extra = [];\n"
        "      const _fencedExtra = _outOfRootPaths(result.extra_files, _extra);\n"
        "      if (_fencedExtra.length) { await _handBackRow(rowId, 'needs-judgment', '" + _PRE_FIX_FENCE_HEAD + "' + _fencedExtra.join(', ')); return; }\n"
        "      row.declaredFiles = _union(row.declaredFiles, _extra); return;\n"
        "    }\n"
        "    await _handBackRow(rowId, 'widen-exhausted', 'second NEEDS_WIDER_SCOPE'); return;\n"
        "  }\n"
        "  const _escaped = _escapedTouched.concat(_escapedCreated);\n"
        "  if (_escaped.length) { await _handBackRow(rowId, 'needs-judgment', 'fix touched files outside repo_root (ownership is the check; route via cross-repo-memo to the owning repo; left uncommitted): ' + _escaped.join(', ')); return; }\n"
        "  const _written = _touched.concat(_created);\n"
        "  const _historical = _historicalPaths(_written);\n"
        "  if (_historical.length) {\n"
        "    row.done = true;\n"
        "    await _entanglePeers(rowId, _undoPaths(row));\n"
        "    row.undoReason = 'the fix wrote historical records';\n"
        "    const _undone = ((await _issue(row.batchId, rowId, () => withLock(lockKeys, async () => _rejectUndoCall(row)))) || {}).undo || {};\n"
        "    if (_undone.outcome !== 'undone') { _handBack(rowId, 'stage-dead', '" + _HISTORICAL_UNDO_FAILED_HEAD + "' + (_undone.reason ? ` (${_undone.reason})` : (_undone.outcome ? '' : ' (the verify stage returned no undo reply)')) + '" + _UNDO_FAILED_TAIL + "'); return; }\n"
        "    _handBack(rowId, 'needs-judgment', 'fix wrote historical records, undone: ' + _historical.join(', ')); return;\n"
        "  }\n"
        "  if (outcome === 'done' && result.covered_by && !row.dedupeFlipped && row.origin !== 'triage:dedupe' && !_coveredIsOwnEdit(row, result.covered_by)) { await _closeCovered(row, rowId, result.covered_by); return; }\n"
        "  if (outcome === 'NOT_REPRODUCED') { _byTriageCheck.fix_not_reproduced += 1; }\n"
        "  row.fixNode = _priorNode;\n"
        "  row.fixOutcome = outcome;\n"
        "  await _applyRouteRow(row, rowId, followEdge(row.node, outcome, row), `fix outcome ${outcome}`);\n"
        "}"
    )

    lines.append(
        "async function _verifyStage(rowId) {\n"
        "  const row = _rows[rowId];\n"
        "  const lockKeys = _lockKeysFor(row, rowId);\n"
        "  const result = await _issue(row.batchId, rowId, () => withLock(lockKeys, async () => _verifyCall(row)));\n"
        "  await _applyVerifyResult(row, rowId, result);\n"
        "}\n"
        "async function _applyVerifyResult(row, rowId, result) {\n"
        "  if (result.outcome === 'fail') {\n"
        "    if (result.covered_by && _isCoveredRetire(row.node)) { await _applyRouteRow(row, rowId, followEdge(row.node, 'pass', row), 'covered artifact confirms the retire verdict'); return; }\n"
        "    if (result.covered_by && VERIFY_PRE_FIX.includes(row.node) && !row.dedupeFlipped && row.origin !== 'triage:dedupe') {\n"
        "      const _flip = routeCoveredRetire(row.node);\n"
        "      if (_flip !== null) {\n"
        "        row.dedupeFlipped = true;\n"
        "        row.verifyRetried = true;\n"
        "        row.origin = 'triage:dedupe';\n"
        "        row.evidence = 'already covered at ' + result.covered_by;\n"
        "        row.node = _flip;\n"
        "        if (ROUTING[_flip].kind === 'verify') { await _applyRouteRow(row, rowId, followEdge(_flip, 'pass', row), 'already-covered flip'); }\n"
        "        return;\n"
        "      }\n"
        "      if (routeAfterTriage('dedupe', null, '').kind === 'node') { row.done = true; _handBack(rowId, 'needs-judgment', 'already covered at ' + result.covered_by + '; no retire route in this profile avoids fix'); return; }\n"
        "    } else if (result.covered_by && !VERIFY_PRE_FIX.includes(row.node) && !row.dedupeFlipped && row.origin !== 'triage:dedupe' && !row.verifyRetried && !_coveredIsOwnEdit(row, result.covered_by)) {\n"
        "      await _closeCovered(row, rowId, result.covered_by, true); return;\n"
        "    }\n"
        "    const _home = _normRel(String(result.right_home || '').trim());\n"
        "    if (_home !== '' && !result.covered_by && !row.rerouted && VERIFY_PRE_FIX.includes(row.node)"
        " && !(SELF_TARGET_REFUSED_PROFILES.includes(PROFILE_NAME) && _home === _normRel(row.path))) {\n"
        "      row.rerouted = true;\n"
        "      row.declaredFiles = [_home];\n"
        "      row.verifyFeedback = result.reason || '';\n"
        "      await _applyRouteRow(row, rowId, followEdge(row.node, 'pass', row), 'rerouted to right_home');\n"
        "      return;\n"
        "    }\n"
        "    if (!row.verifyRetried) {\n"
        "      row.verifyRetried = true;\n"
        "      row.verifyFeedback = result.reason || '';\n"
        "      row.node = row.fixNode || row.node;\n"
        "      return;\n"
        "    }\n"
        "    row.done = true;\n"
        "    const _why = 'verify failed twice' + (result.reason ? ': ' + String(result.reason).slice(0, 400) : '');\n"
        "    if (VERIFY_PRE_FIX.includes(row.node)) { _handBack(rowId, 'rejected-after-retry', _why); return; }\n"
        "    const _undone = result.undo || {};\n"
        "    if (_undone.outcome !== 'undone') { _handBack(rowId, 'stage-dead', '" + _UNDO_FAILED_HEAD + "' + (_undone.reason ? ` (${_undone.reason})` : (_undone.outcome ? '' : ' (the verify stage returned no undo reply)')) + '" + _UNDO_FAILED_TAIL + "'); return; }\n"
        "    await _entanglePeers(rowId, _undoPaths(row));\n"
        "    _handBack(rowId, 'rejected-after-retry', _why); return;\n"
        "  }\n"
        "  await _applyRouteRow(row, rowId, followEdge(row.node, result.outcome, row), `verify outcome ${result.outcome}`);\n"
        "}"
    )

    verify_dispatch = "  else if (kind === 'verify') { await _verifyStage(rowId); }\n"
    if pre_fix_nodes:
        round_kind = "'routing'"
        if hand_back_nodes:
            round_kind = f"(VERIFY_HAND_BACK.includes(_node) ? 'hand-back' : {round_kind})"
        if retire_nodes:
            round_kind = f"(VERIFY_RETIRE.includes(_node) ? 'retire' : {round_kind})"
        lines.append(
            "function _preFixAgentRow(rowId) {\n"
            "  const w = _rows[rowId];\n"
            "  if (w.done || !w.node || !VERIFY_PRE_FIX.includes(w.node)) return false;\n"
            "  return (((VERIFY_SPEC[w.node] || {})[w.batchKey]) || { mode: 'agent' }).mode !== 'op';\n"
            "}\n"
            "async function _verifyRoutingRound(batchState) {\n"
            "  const batch = BATCHES.find((b) => b.id === batchState.id);\n"
            "  const _groups = {};\n"
            "  for (const r of batch.rows.filter(_preFixAgentRow)) {\n"
            "    const _node = _rows[r].node;\n"
            f"    const _kind = {round_kind};\n"
            "    (_groups[_kind] = _groups[_kind] || []).push(r);\n"
            "  }\n"
            "  for (const _kind of Object.keys(_groups)) {\n"
            "    const _group = _groups[_kind];\n"
            "    const _got = new Map();\n"
            "    let _todo = _group;\n"
            "    for (let _pass = 0; _pass < 2 && _todo.length > 0; _pass += 1) {\n"
            "      const _scope = _todo;\n"
            "      const _meta = _scope.map((r) => ({ row_id: r, path: _rows[r].path }));\n"
            "      const _keys = Array.from(new Set(_scope.flatMap((r) => _lockKeysFor(_rows[r], r))));\n"
            "      const _out = await _issue(batchState.id, '', () => withLock(_keys, async () => "
            "_verifyCall(_rows[_scope[0]], _scope.map((r) => _rows[r]))));\n"
            "      for (const v of (_out.verdicts || [])) {\n"
            "        const _id = _normalizeRowRef(_meta, v.row_id);\n"
            "        if (_scope.includes(_id) && !_got.has(_id)) { _got.set(_id, v); }\n"
            "      }\n"
            "      _todo = _group.filter((r) => !_got.has(r));\n"
            "    }\n"
            "    for (const r of _group) {\n"
            "      const row = _rows[r];\n"
            "      if (row.done) continue;\n"
            "      const v = _got.get(r);\n"
            "      if (!v) { row.done = true; _handBack(r, 'stage-dead', 'verify-routing returned no verdict for this row'); continue; }\n"
            "      await _applyVerifyResult(row, r, v);\n"
            "    }\n"
            "  }\n"
            "}"
        )
        verify_dispatch = (
            "  else if (kind === 'verify') {\n"
            "    if (_preFixAgentRow(rowId)) { await _verifyRoutingRound(batchState); }\n"
            "    else { await _verifyStage(rowId); }\n"
            "  }\n"
        )

    lines.append(
        "async function _commitStage(rowId) {\n"
        "  _rows[rowId].done = true;\n"
        "  _queueCommit(rowId);\n"
        "}"
    )

    lines.append(
        "async function _dispatchRow(rowId, batchState) {\n"
        "  const row = _rows[rowId];\n"
        "  const kind = ROUTING[row.node].kind;\n"
        "  if (kind === 'fix') { await _fixStage(rowId); }\n"
        + verify_dispatch
        + "  else if (kind === 'commit') { await _commitStage(rowId); }\n"
        "  else if (kind === 'refute-close') {\n"
        "    if (!batchState.closedRows.has(rowId)) { await _closeBatch(batchState); }\n"
        "    else { row.done = true; _handBack(rowId, 'stage-dead', 'refute-close already called for this batch'); }\n"
        "  }\n"
        "  else { row.done = true; _handBack(rowId, 'stage-dead', `unhandled node kind ${kind}`); }\n"
        "}"
    )

    adjudicate_text = pm_adjudication.compose_adjudicate_block(agent_type_host=agent_type_host, run_key=run_key)
    once_per_run_legs.append(adjudicate_text)
    lines.append(adjudicate_text)

    run_close_text = _run_close_block(profile_name=profile.name, queue_dirs=queue_dirs, agent_type_host=agent_type_host, run_key=run_key, models=stage_models)
    once_per_run_legs.append(run_close_text)
    lines.append(run_close_text)
    if profile.prevet is not None:
        lines.append(
            _prevet_js(
                profile, prevet_close_node, models=stage_models, agent_type_host=agent_type_host,
                run_key=run_key, preamble_expr=preamble_expr,
            )
        )
    lines.append(
        "const _admitted = {};\n"
        "const _queue = BATCHES.map((b) => b.id);\n"
        "function _anyAdmittedHasPendingDownstream() {\n"
        "  return Object.values(_admitted).some((bs) => !_batchDone(BATCHES.find((b) => b.id === bs.id)) && "
        "_pendingRow(BATCHES.find((b) => b.id === bs.id)) !== null);\n"
        "}\n"
        + _ISSUE_GATE_JS
        + "\n"
        "async function _runBatchWorker(batchState) {\n"
        "  const batch = BATCHES.find((b) => b.id === batchState.id);\n"
        "  try {\n"
        "    if (!batchState.triaged) { _holdSiblings(batch); await _triageBatch(batchState); }\n"
        "    while (!_batchDone(batch)) {\n"
        "      const pending = _pendingRow(batch);\n"
        "      if (pending === null) { if (await _settleHolds(batch, batchState)) continue; break; }\n"
        "      await _dispatchRow(pending, batchState);\n"
        "    }\n"
        "  } catch (err) {\n"
        "    const _msg = err && err.message ? err.message : String(err);\n"
        "    for (const r of batch.rows) {\n"
        "      _rows[r].heldBy = null;\n"
        "      if (!_rows[r].done) { await _handBackRow(r, 'stage-dead', `batch worker threw: ${_msg}`); }\n"
        "    }\n"
        "  }\n"
        "  for (const r of batch.rows) { _rows[r].heldBy = null; }\n"
        "  delete _admitted[batchState.id];\n"
        "  _gateTick();\n"
        "}\n"
        "function _holdSiblings(batch) {\n"
        "  const leads = {};\n"
        "  for (const r of batch.rows) {\n"
        "    const rank = CLUSTER_RANKS[r];\n"
        "    if (rank === undefined || !CLUSTER_HOLD_RANKS.includes(rank) || !SIBLING_VERIFY_NODE) continue;\n"
        "    if (leads[rank] === undefined) { leads[rank] = r; } else { _rows[r].heldBy = leads[rank]; }\n"
        "  }\n"
        "}\n"
        "async function _settleHolds(batch, batchState) {\n"
        "  for (const r of batch.rows) {\n"
        "    const row = _rows[r];\n"
        "    if (row.done || !row.heldBy) { row.heldBy = null; continue; }\n"
        "    const lead = _rows[row.heldBy];\n"
        "    if (!(lead.done || !lead.node)) continue;\n"
        "    row.heldBy = null;\n"
        "    const cited = lead.green ? (lead.touchedFiles.find((p) => p !== lead.path) || null) : null;\n"
        "    let passed = false;\n"
        "    if (cited !== null) {\n"
        "      const _prior = row.node;\n"
        "      row.node = SIBLING_VERIFY_NODE;\n"
        "      const _res = await _issue(batchState.id, r, () => withLock(_lockKeysFor(row, r), async () => _verifyCall(row)));\n"
        "      row.node = _prior;\n"
        "      passed = !!_res && _res.outcome === 'pass';\n"
        "      if (passed) { row.node = _prior || SIZE_FIX_TARGET; await _closeCovered(row, r, cited, true); }\n"
        "    }\n"
        "    if (!passed && row.sizePending) { row.sizePending = false; await _sizeRows(batchState, [r]); }\n"
        "    return true;\n"
        "  }\n"
        "  return false;\n"
        "}\n"
        "async function runGrind() {\n"
        "  _grindOpen = true;\n"
        "  try { await new Promise((resolve) => { _gateResolve = resolve; _gateTick(); }); }\n"
        "  finally { _grindOpen = false; }\n"
        "  if (_workerFailure) { throw _workerFailure.err; }\n"
        "  if (_exhausted) {\n"
        "    for (const bid of _queue) { for (const r of BATCHES.find((b) => b.id === bid).rows) "
        "{ if (!_rows[r].done) { _handBack(r, 'budget-exhausted', " + repr(_EXHAUSTED_REASON) + "); } } }\n"
        "  }\n"
        "}\n"
        "async function _continueRuled() {\n"
        "  if (_exhausted || !SIZE_FIX_TARGET || !ROUTING[SIZE_FIX_TARGET]) return;\n"
        "  const _ruled = _handedBack.filter((h) => PM_BOUND_TYPES.includes(h.type) && _rows[h.row] && h.adjudication"
        " && h.adjudication.actionable && String(h.adjudication.ruling || '').trim());\n"
        "  if (_ruled.length === 0) return;\n"
        "  for (const h of _ruled) {\n"
        "    _handedBack.splice(_handedBack.indexOf(h), 1);\n"
        "    const row = _rows[h.row];\n"
        "    row.pmRuling = h.adjudication.ruling;\n"
        "    row.rulingNote = ' Binding ruling for this row (its pm_ruling, adjudicated this run): ' + h.adjudication.ruling;\n"
        "    row.node = SIZE_FIX_TARGET; row.done = false; row.fixNode = null; row.closeResult = null; row.lastOutcome = '';\n"
        "    row.touchedFiles = [row.path]; row.createdFiles = []; row.removedFiles = []; row.fixReported = false;\n"
        "    row.widened = false; row.verifyRetried = false; row.dedupeFlipped = false; row.rerouted = false; row.onFailUsed = false;\n"
        "    row.verifyFeedback = ''; row.undoReason = '';\n"
        "    _byTriageCheck.ruled_tradeoff += 1;\n"
        "    if (!_queue.includes(row.batchId)) { _continuedBatches.add(row.batchId); _queue.push(row.batchId); }\n"
        "  }\n"
        "  try { await runGrind(); } catch (e) { _grindErr = e; throw e; } finally { await _terminalCommit(); await _undoUnfinished(); }\n"
        "}\n"
        "const STALE_RULED_REASONS = [" + ", ".join(_js_string_literal(r) for r in _STALE_RULED_REASONS) + "];\n"
        "function _routeStaleRuled() {\n"
        "  const _stale = _handedBack.filter((h) => PM_BOUND_TYPES.includes(h.type) && _rows[h.row] && h.adjudication"
        " && h.adjudication.verdict === 'ruled' && h.adjudication.actionable === false && h.adjudication.pmOnly === false"
        " && STALE_RULED_REASONS.includes(h.reason) && String(h.adjudication.ruling || '').trim());\n"
        "  for (const h of _stale) {\n"
        "    _handedBack.splice(_handedBack.indexOf(h), 1);\n"
        "    const row = _rows[h.row];\n"
        "    row.origin = 'adjudication:not-reproduced';\n"
        "    row.evidence = String(h.adjudication.ruling).trim();\n"
        "    _bookkeepIds.add(h.row);\n"
        "    _bookkeepReady.set(h.row, []);\n"
        "  }\n"
        "}\n"
        "try {\n"
        + prevet_call
        + "try { await runGrind(); } catch (e) { _grindErr = e; throw e; } finally { await _terminalCommit(); await _undoUnfinished(); }\n"
        "await _adjudicatePmBound();\n"
        "await _continueRuled();\n"
        "_routeStaleRuled();"
    )

    review_fix_raw = stages.compose_review_fix_commit_call(
        models=stage_models,
        touched_files_js="_reviewPaths", label="review-fix-commit", phase_title=_REVIEW_FIX_PHASE,
        profile=profile.name, agent_type_host=agent_type_host, run_key=run_key, trailers=commit_trailers,
    )
    review_fix_call = _capture(review_fix_raw, "review-fix-commit")
    once_per_run_legs.extend(block for _, block in review_blocks)
    once_per_run_legs.append(review_fix_call)
    lines.append(
        "const _reviewPaths = Array.from(new Set(_settled.filter((s) => s.outcome === 'committed')"
        ".flatMap((s) => (_rows[s.row] || {}).touchedFiles || []))).sort();\n"
        "const _reviewRecordRe = new RegExp(" + _js_string_literal(record_paths.record_prefix_js_regex()) + ");\n"
        "const _reviewProductPaths = _reviewPaths.filter((p) => !_reviewRecordRe.test(String(p).replace(/\\\\/g, '/').replace(/^\\.\\//, '')));\n"
        "if (_reviewPaths.length === 0) {\n"
        "  log('execute_review skipped: no row committed, nothing landed to review');\n"
        "} else if (_reviewProductPaths.length === 0) {\n"
        "  log('execute_review skipped: no product file changed, nothing to review');\n"
        "} else {\n"
        + "\n".join(block for _, block in review_blocks)
        # Trap: a wave that ran but returned no verdict-bearing entry leaves review_state 'not-run'.
        + "\n  const _waveVerdicts = (Array.isArray(_reviewWave) ? _reviewWave : [])"
        ".filter((r) => r && typeof r.verdict === 'string' && r.verdict.trim())"
        ".map((r) => ({ applied: r.applied ?? null, verdict: r.verdict, sidecar_path: r.sidecar_path ?? null }));\n"
        "  if (_waveVerdicts.length > 0) {\n"
        "    _reviewState = 'ran';\n"
        "    _reviewVerdictsRecord = _waveVerdicts;\n"
        "  }"
        # Trap: the terminal commit already landed the rows in runGrind's finally before review
        # started, so "Review fixes" is the only commit review edits reach; a red re-verify
        # verdict stops them here.
        # Trap: 'not_run' (no runnable test in the diff) is no evidence either way, so it never withholds.
        + "\n  // status 'not_run' is no evidence of red: review fixes still land\n"
        + "  const _reviewFixWithheld = _reviewReverify ? "
        + f"(_reviewReverify.status_after ?? _reviewReverify.status_before) === '{REVERIFY_INDETERMINATE}'"
        + " || ((_reviewReverify.status_after ?? _reviewReverify.status_before) === 'fail'"
        + " && !(Array.isArray(_reviewReverify.failing) && _reviewReverify.failing.length > 0"
        + " && _reviewReverify.failing.every((id) => (_reviewReverify.pre_existing ?? []).includes(id))))"
        + " : !_verifyOnly;\n"
        + "  if (_reviewFixWithheld && _reviewState === 'ran') { _reviewState = 'withheld'; }\n"
        + "  if (!_reviewFixWithheld) {\n"
        + f"  phase({_js_string_literal(_REVIEW_FIX_PHASE)});\n"
        + "  await (async () => {\n"
        + _indent_block(review_fix_call, "  ")
        + "\n  })();\n"
        + "  } else {\n"
        + "    log('review fixes withheld: targeted-tests-failed');\n"
        + "  }\n}"
    )

    lines.append(
        "} catch (e) { _grindErr = e; throw e; } finally { await _runClose(); }"
    )

    lines.append(
        "const HANDBACK = {\n"
        "  schema: 'queue-grind-handback/1',\n"
        "  profile: PROFILE_NAME,\n"
        "  appetite: APPETITE_NAME,\n"
        "  handed_back: _handedBack,\n"
        "  declined: QUEUE_GRIND_MANIFEST.declined,\n"
        "  not_admitted: QUEUE_GRIND_MANIFEST.not_admitted,\n"
        "  triaged: QUEUE_GRIND_MANIFEST.triaged || [],\n"
        "  checkpoints: _checkpointsReported,\n"
        "  settled: _settled,\n"
        "  counts: _counts(),\n"
        "  spend: _spend(),\n"
        "  next_action: _bookkeepNextAction(),\n"
        "  ..._runRecordFields(),\n"
        "};"
    )
    lines.append("return HANDBACK;")

    # Expected case: the happy path of every row (fix, each agent-mode verify) plus a triage leg and,
    # where the profile has a refute-close node, a close leg per batch. Size scouts, reject-undo legs
    # and retries fire only off the happy path and are not counted. The adjudicate leg is one
    # post-loop call, counted once via once_per_run_legs.
    fix_legs_per_row = 1 if any(kind == "fix" for kind in node_kind.values()) else 0
    record_only = _record_only_close_run(profile, manifest, has_close_node, prevet_close_node)

    if record_only:
        # Record-only close run: the close, commit, sweep and review are scripted
        # (`dispatch.grind_bookkeep`), and a row ends at the scripted close after its routing verify.
        # The adjudicate leg calls an agent only over pending PM-bound hand-backs, so the expected
        # case counts none.
        per_batch_legs = 1
        per_row_agent_legs = sum(
            min(1, sum(1 for n in verify_node_ids
                       if n in pre_fix_nodes and verify_spec_by_node[n][entry.batch_key]["mode"] == "agent"))
            for _, entries in grouped
            for entry in entries
        )
        once_run_agents = 0
    else:
        per_batch_legs = 1 + (1 if has_close_node else 0)
        per_row_agent_legs = sum(
            fix_legs_per_row
            + sum(1 for node_id in verify_node_ids if verify_spec_by_node[node_id][entry.batch_key]["mode"] == "agent")
            for _, entries in grouped
            for entry in entries
        )
        once_run_agents = sum(len(AGENT_CALL_RE.findall(scrub(leg))) for leg in once_per_run_legs)
    prevet_legs = (
        -(-len(manifest.entries) // profile.prevet.batch_size) * 2 if profile.prevet is not None else 0
    )
    lines[meta_index] = with_fanout(
        meta_text,
        FanoutCost(
            units=len(manifest.entries),
            agents=prevet_legs
            + len(grouped) * per_batch_legs
            + per_row_agent_legs
            + once_run_agents,
            basis="expected",
            groups=tuple(tuple(e.row_id for e in entries) for _, entries in grouped),
            row_total_tokens=ROW_TOTAL_TOKENS * len(manifest.entries),
        ),
    )
    return _share_sidecar_head("\n\n".join(lines) + "\n")
