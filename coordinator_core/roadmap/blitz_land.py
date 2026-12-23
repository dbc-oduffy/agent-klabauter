"""
coordinator_core.roadmap.blitz_land — land a plan-blitz wave result without an EM.

Purpose: a plan-blitz wave runs unattended from fire to verdict — but until this
module existed, everything on either side of it was hand-work: stamp each `ready`
plan `approved`, repair the plan→baton link when the planner did not write one,
mint a baton for each `replan`, then re-read the gate and build the next wave's
arguments. Every one of those is derivable from the wave result and the gate; none
needs judgment. Leaving them to the operator made the WAVE autonomous and the LOOP
manual, which is the half that matters: the loop is what turns a batch tool into a
pipeline.

The one step that must not be left to a human is the link repair. A plan stamped
`approved` that no FK ties to its baton is a silent no-op — the baton reads
`needs_plan: true` forever, every later sweep re-plans it, and its approval opens
the planning gate of nothing. Measured twice on coordinator-content-repo: once on a plan this
pipeline authored, and once on a 457-line plan authored months earlier by hand
(`pcli-06`), which the gate reported as unplanned for exactly this reason. Both
symptoms read as "not planned yet", which is indistinguishable from the honest
state of untouched work. `approve_ready` therefore verifies the link and repairs it
BEFORE the stamp, and REFUSES the stamp when it cannot — an unlinked approval is
worse than a missing one, because it looks done.

Domain vocabulary: wave result, landing, ready/pulled/replan verdict, link repair,
replan baton.

Consumed by ``coordinator_core.ops.roadmap_blitz_land`` (the ``roadmap.blitz_land``
op). Pure-ish: scans batons through ``plan_gate.scan_batons``, writes only the records the
wave result names, each under ``locked_rmw``.

Spec backlink: coordinator-content-repo coordinator/skills/plan-blitz/SKILL.md § The flow, step 4.

Negative-spec:
  - Does NOT decide anything. `ready`/`pulled`/`replan` are the EM's verdicts,
    already made at the readiness gate; this module executes them. A verdict it
    does not recognise is refused, never guessed at.
  - Does NOT stamp a plan it cannot link. See above — refusal is the whole point.
  - Does NOT touch a `pulled` plan's STATUS. `pulled` means the EM left it there
    deliberately; advancing or reverting it would overwrite that judgment. It DOES
    repair a missing baton→plan link for a `pulled` verdict, same as `ready` —
    linking is not approving, so the plan's status is untouched either way, and an
    unlinked `pulled` plan is refused from adoption identically to an unlinked
    `ready` one when the baton already names a different plan.
  - Does NOT re-queue `surfacedToPm`. Those need a PM answer first, and a loop
    that silently retried them would be answering on the PM's behalf.
  - Does NOT commit the records it stamps (batons, plans, sizing-objects): that is
    the caller's act, so a caller can inspect the diff before it becomes history.
    The ONE commit it makes is the wave's trail, `state/plan-blitz/<ts>/`, which has
    no other committer: `land_trail` lands exactly the files under it, as explicit
    paths in a single `ceremony.commit_v2` call, skipping any path a live peer
    session holds and never naming a directory.
  - Does NOT fire the next wave. It reports what the next wave WOULD be
    (`next_wave`); firing is the driver's move, which keeps a runaway loop one
    explicit call away rather than implicit in a landing.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import yaml

from coordinator_core.locked_write import LockTimeout, MutateAbort, locked_rmw
from coordinator_core.artifact_id_slug import id_slug
from coordinator_core.frontmatter.schema_validate import HANDOFF_PHASE_KINDS
from coordinator_core.session.claimed_write import create_exclusive
from coordinator_core.session import record_homes
from coordinator_core.session.output_tree_layout import is_month_dir, locate
from coordinator_core.shipped_in_tokens import _NO_COMMIT_TOKEN_RE, _SHA_HEX_RE
from coordinator_core.frontmatter.primitives import (
    insert_fm_field_raw,
    read_fm_field_unquoted,
    remove_fm_field,
)
from coordinator_core.roadmap.plan_gate import (
    BATON_CODED_STATES,
    PLAN_APPROVED_STATUSES,
)

from coordinator_core.roadmap import gate_v2

GENERATES = []  # writes an authored roadmap/plan document to a per-run derived path — session output, not a regenerable artifact with a stamp

#: Kinds `handoff_phase` is legal on (H-CROSS-EXEC-2). Read from the validator
#: that enforces it rather than re-derived here: this was a hand-maintained twin
#: of `HANDOFF_PHASE_KINDS`, and when schema 10.5.0 admitted `kind: spinoff`
#: the twin was the half that would have stayed wrong. A gate that disagrees
#: with the rule it guards refuses writes the schema accepts, which is how the
#: S lane spent two landings refusing its own batons.
#:
#: The set is still checked before the write, not left to the schema: a stamp
#: this module writes onto a kind `pickup-assemble apply` will bounce succeeds
#: here and kills the baton at claim instead.
_EXECUTION_PHASE_KINDS = HANDOFF_PHASE_KINDS

#: The status a `ready` verdict advances a plan to. Deliberately a constant rather
#: than a parameter: this is the single seam the whole two-gate design keys on
#: (`PLAN_APPROVED_STATUSES`'s lower bound), and a caller-chosen status would let a
#: landing quietly write `implemented` — which asserts the work landed and would
#: open dependents' EXECUTION gates on a plan nobody has executed.
APPROVED_STATUS = "approved"

#: Review verdicts that mean "this direction cannot proceed" rather than "this plan
#: is wrong until you fix it". A `ready` verdict carrying one of these is refused: the
#: plan-blitz workflow already reconciles a pivoted plan to `replan` before it gets
#: here, and this is the SECOND, independent check — the first lives in a `.mjs` an
#: agent edits, which is the one that goes missing.
#:
#: `REJECTED` is in the set for a fail-closed reason, not because it is a synonym. It
#: is the fleet-wide reviewer enum's strongest severity and plan-blitz resolves it by
#: evidence upstream, so an unresolved one arriving here is a workflow that did not
#: resolve it. Refusing costs one EM look; stamping `approved` on a plan a reviewer
#: pivoted opens every dependent baton's PLANNING gate on a premise someone rejected.
PIVOT_VERDICTS = frozenset({"PIVOT", "REJECTED"})

_FM_BOUNDS = re.compile(r"\A(?:\s*<!--.*?-->\s*)*---\s*\n(?P<fm>.*?)\n---\s*(?:\n|\Z)", re.DOTALL)


class LandingRefused(Exception):
    """A landing step refused, loudly, rather than writing something misleading."""


# ---------------------------------------------------------------------------
# Frontmatter editing — narrow, and only on records the wave result names
# ---------------------------------------------------------------------------


def _frontmatter_span(text: str):
    """`(start, end)` of the frontmatter BODY, or None when there is no block.

    Spans are returned rather than a parsed mapping because every edit below is a
    surgical line replacement or insertion: re-emitting a parsed record would
    reformat fields this module never looked at, and a landing has no business
    rewriting bytes it was not asked to change.
    """
    match = _FM_BOUNDS.match(text)
    if not match:
        return None
    return match.start("fm"), match.end("fm")


def _set_field(text: str, field: str, value: str) -> str:
    """Set `field` in the frontmatter, replacing it in place or appending it.

    Raises LandingRefused when there is no frontmatter block — a record without
    one is not a record this module should be inventing structure for.
    """
    span = _frontmatter_span(text)
    if span is None:
        raise LandingRefused("record has no frontmatter block")
    start, end = span
    head, body, tail = text[:start], text[start:end], text[end:]

    line_re = re.compile(rf"^{re.escape(field)}:.*$", re.MULTILINE)
    if line_re.search(body):
        body = line_re.sub(lambda _m: f"{field}: {value}", body, count=1)
    else:
        body = body.rstrip("\n") + f"\n{field}: {value}"
    return head + body + tail


def _read_field(text: str, field: str) -> Optional[str]:
    span = _frontmatter_span(text)
    if span is None:
        return None
    body = text[span[0] : span[1]]
    # `[ \t]*`, never `\s*`: `\s` matches a newline, so on a present-but-empty
    # key the pad crosses the line break and this reads the FOLLOWING line's
    # text as this field's value.
    match = re.search(rf"^{re.escape(field)}:[ \t]*(.*)$", body, re.MULTILINE)
    if not match:
        return None
    value = match.group(1).strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
    return value or None


def _read_supersedes(text: str) -> List[str]:
    """The `supersedes:` targets a plan's frontmatter authors, scalar or list.

    Mirrors the emit-side edge (`ops/emit/sections/plans.py::_apply_superseded_by`):
    `supersedes:` names another plan's path, scalar or a `[a, b]` list, and this
    module needs the forward edge itself — landing is what actually stamps the
    target, where emit only ever derives a read-only reverse pointer.
    """
    span = _frontmatter_span(text)
    if span is None:
        return []
    body = text[span[0] : span[1]]
    match = re.search(r"^supersedes:[ \t]*(.*)$", body, re.MULTILINE)
    if not match:
        return []
    raw = match.group(1).strip()
    if not raw or raw in ("null", "~"):
        return []
    if raw.startswith("[") and raw.endswith("]"):
        items = [item.strip().strip("\"'") for item in raw[1:-1].split(",")]
        return [item for item in items if item]
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        raw = raw[1:-1]
    return [raw] if raw else []


def _supersede_named_plans(
    worktree_root: Path, plan_path: str, plan_abs: Path
) -> List[Dict[str, Any]]:
    """Stamp `status: superseded` on every plan this plan's own `supersedes:` names.

    Read from the plan as authored, not gated on whether THIS landing's own
    approval stamp succeeded — an idempotent re-land of an already-`approved`
    plan must still repair a supersession its authors added since. Self-targets
    are dropped (mirrors the emit-side self-supersession guard) so a plan naming
    its own path can never stamp itself terminal via this path.
    """
    text = plan_abs.read_text(encoding="utf-8")
    results: List[Dict[str, Any]] = []
    for rel in _read_supersedes(text):
        if rel == plan_path:
            continue
        target_abs = worktree_root / rel
        if not target_abs.is_file():
            results.append(
                {"path": rel, "superseded": False, "note": "plan does not exist on disk"}
            )
            continue

        def _stamp(old: str) -> str:
            current = (_read_field(old, "status") or "").lower()
            if current == "superseded":
                raise MutateAbort("already status: superseded")
            return _set_field(old, "status", "superseded")

        try:
            locked_rmw(target_abs, _stamp, repo_root=worktree_root)
            results.append({"path": rel, "superseded": True, "note": None})
        except MutateAbort as exc:
            results.append({"path": rel, "superseded": False, "note": str(exc)})
    return results


def pivoting_reviewers(entry: Dict[str, Any]) -> List[str]:
    """Name the reviewers whose verdict pivots this entry, or an empty list.

    Reads `reviewVerdicts` — the per-reviewer verdict list the wave result carries
    alongside each EM verdict. A wave result predating that field carries none, and
    this returns empty: the guard admits what it cannot see rather than refusing every
    older payload, because a check that fails closed on ABSENCE would refuse the whole
    corpus of existing wave results without any pivot being present in them.
    """
    out: List[str] = []
    for review in entry.get("reviewVerdicts") or []:
        if not isinstance(review, dict):
            continue
        if str(review.get("verdict") or "").strip().upper() in PIVOT_VERDICTS:
            out.append(str(review.get("reviewer") or "(unnamed reviewer)"))
    return out


# ---------------------------------------------------------------------------
# The three verdict handlers
# ---------------------------------------------------------------------------


#: The reason a plan-blitz fire stamps on a baton it holds while the fire is in flight.
FIRE_IN_FLIGHT_HOLD_REASON = "plan-blitz fire in flight"

_FIRE_HOLD_KEYS = ("plan_blitz_hold_reason", "plan_blitz_hold_cite", "plan_blitz_hold_until")


def _without_fire_hold(text: str) -> str:
    """`text` with the `plan_blitz_hold_*` keys removed iff the reason is the fire's own.

    Any other reason is a human's hold and comes back byte-identical.
    """
    span = _frontmatter_span(text)
    if span is None:
        return text
    fm = text[span[0] : span[1]]
    if read_fm_field_unquoted(fm, "plan_blitz_hold_reason") != FIRE_IN_FLIGHT_HOLD_REASON:
        return text
    try:
        for key in _FIRE_HOLD_KEYS:
            fm = remove_fm_field(fm, key)
    except ValueError as exc:
        raise LandingRefused(str(exc)) from exc
    return text[: span[0]] + fm + text[span[1] :]


def _clear_fire_hold(worktree_root: Path, baton_path: str) -> bool:
    """Clear a fire hold from the baton under one `locked_rmw`. True iff it wrote."""

    def _clear(old: str) -> str:
        new = _without_fire_hold(old)
        if new == old:
            raise MutateAbort("no fire hold")
        return new

    try:
        locked_rmw(worktree_root / baton_path, _clear, repo_root=worktree_root)
    except MutateAbort:
        return False
    return True


def repoint_fire_hold(worktree_root: Path, baton_path: str, cite: str) -> bool:
    """Re-cite an existing fire hold at `cite`, the emission that is now canonical. True iff it wrote.

    A later emission over the same baton supersedes the one the hold cites; without this
    the hold names a script nothing will fire. A human's hold, no hold, or a baton that
    is gone (archived) is left alone.
    """

    def _repoint(old: str) -> str:
        span = _frontmatter_span(old)
        if span is None:
            raise MutateAbort("no frontmatter")
        fm = old[span[0] : span[1]]
        if read_fm_field_unquoted(fm, "plan_blitz_hold_reason") != FIRE_IN_FLIGHT_HOLD_REASON:
            raise MutateAbort("no fire hold")
        cited = json.dumps(cite)
        if read_fm_field_unquoted(fm, "plan_blitz_hold_cite") == cite:
            raise MutateAbort("already canonical")
        fm = remove_fm_field(fm, "plan_blitz_hold_cite")
        fm = insert_fm_field_raw(fm, "plan_blitz_hold_cite", cited, "plan_blitz_hold_reason")
        return old[: span[0]] + fm + old[span[1] :]

    try:
        locked_rmw(worktree_root / baton_path, _repoint, repo_root=worktree_root)
    except (MutateAbort, FileNotFoundError):
        return False
    return True


def _residue_parent(worktree_root: Path, baton_path: str, plan_path: str) -> Optional[str]:
    """The baton's governing plan when `plan_path` is that plan's residue, else None.

    A residue plan is a different plan whose OWN `governing_plan:` names the plan the
    baton already governs. The edge is authored on the plan (plan -> parent) and the
    schemas carry no baton-side residue field, so recording it writes nothing: the
    baton stays on its parent. A plan that does not name the baton's governing plan
    is not residue, however it relates, and keeps the repoint refusal.
    """
    try:
        baton_gov = _read_field((worktree_root / baton_path).read_text(encoding="utf-8"), "governing_plan")
        plan_gov = _read_field((worktree_root / plan_path).read_text(encoding="utf-8"), "governing_plan")
    except OSError:
        return None
    if _field_unset(baton_gov) or _field_unset(plan_gov):
        return None
    baton_gov, plan_gov = baton_gov.replace("\\", "/"), plan_gov.replace("\\", "/")
    return baton_gov if baton_gov == plan_gov and baton_gov != plan_path else None


def _link_baton_to_plan(
    worktree_root: Path,
    baton_path: str,
    plan_path: str,
    report: Dict[str, Any],
) -> bool:
    """Verify/repair the baton→plan link. Returns True iff a repair was written.

    Shared by every landing path that must guarantee a link without ever touching
    a plan's `status` — `approve_ready` (link, then stamp `approved`) and the
    `pulled` handler in `land_wave` (link only, status untouched) both call this
    rather than each carrying its own linker, so the refusal when a baton already
    names a different plan is one rule, not two that could drift apart.

    Writes `governing_plan` onto the BATON rather than a `deliverable_id` onto the
    plan. Both would link, but `governing_plan` is the stronger basis
    (`plan_gate._PLAN_LINK_ORDER` tries it first): it is stamped against this
    specific baton and cannot be a coincidence of two records citing a third, and it
    leaves the plan's own frontmatter untouched, which matters when the plan is one
    a human authored months earlier and this landing is only adopting it.
    """
    baton_abs = worktree_root / baton_path
    plan_abs = worktree_root / plan_path
    baton = next((b for b in report["batons"] if b["path"] == baton_path), None)
    linked = bool(baton and baton.get("plan") and baton["plan"]["path"] == plan_path)
    if linked:
        _clear_fire_hold(worktree_root, baton_path)
        return False

    rel = plan_abs.relative_to(worktree_root).as_posix()

    if _residue_parent(worktree_root, baton_path, rel) is not None:
        _clear_fire_hold(worktree_root, baton_path)
        return False

    def _link(old: str) -> str:
        existing = _read_field(old, "governing_plan")
        if existing and existing not in ("null", "~", rel):
            raise MutateAbort(
                f"baton already names a different governing_plan ({existing}); "
                f"refusing to repoint it at {rel} — a landing adopts an unlinked "
                f"plan, it never re-owns a linked one"
            )
        return _without_fire_hold(_set_field(old, "governing_plan", rel))

    locked_rmw(baton_abs, _link, repo_root=worktree_root)
    return True


_SIZING_SCHEMA_PATH = (
    Path(__file__).resolve().parents[1] / "frontmatter" / "schemas" / "sizing-object.schema.json"
)


def _planning_report_size(wave_result: Dict[str, Any], entry: Dict[str, Any]) -> Optional[str]:
    """The size the wave's OWN planning pass declared for this baton, off its
    planning-report's `size:` frontmatter field.

    The wave result's verdict row carries `route` but never `size` — a
    blitz-em that re-sizes a baton at plan time writes the revised estimate
    onto the planning report alone, so this is the one place the landing can
    still read it. Mirrors `_plan_path_from_trail`'s own slot-file lookup.
    """
    slot = wave_result.get("trailSlotDir") or wave_result.get("trailDir")
    baton_id = entry.get("batonId")
    if not slot or not baton_id:
        return None
    report = Path(str(slot).replace("\\", "/")) / f"{baton_id}.planning-report.md"
    try:
        text = report.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return _read_field(text, "size")


def _reconcile_sizing_object(
    worktree_root: Path,
    plan_abs: Path,
    tshirt: Optional[str],
    route: Optional[str],
) -> Optional[Dict[str, Any]]:
    """Bring a plan's cited sizing-object's `estimate.tshirt`/`route` into
    agreement with what the wave actually decided.

    A sizing-object is minted at scout time carrying a coarse first guess
    (routinely the generator defaults, `XS`/`dispatch`), and a blitz-em that
    later re-sizes the baton at plan time writes the revised estimate onto
    the PLAN alone — the sizing-object nobody touches again, and every later
    reader of it (a sizing-lobby query, a dangling-citation check) sees a
    stale size forever. This is the one write that closes that gap.

    Fires only for a `ready` verdict routed to a plan-carrying lane (`plan`,
    `spec-dispatch`) — those are the only lanes with both a plan on disk and
    a `sizing_object:` citation to follow. Writes only when the sizing-object
    disagrees with the plan's own declared `tshirt`/`route`; an agreeing
    sizing-object is a byte-identical no-op, never rewritten.

    Never touches a sizing-object outside `state/sizings/` — an ARCHIVED one
    has already shipped its size decision and its own convention says it is
    frozen (mirrors `block_sizing_object_schema_violation`'s own path scope,
    which guards `state/sizings/*.yaml` only).

    Returns None when there is nothing to reconcile (no `size`/`route` read,
    no `sizing_object:` citation, or the citation resolves outside
    `state/sizings/`) — a landing with nothing to say about sizing, not a
    failure. Otherwise a per-baton report dict, never raised: a reconcile
    failure (lock contention, a schema violation the mutation would
    introduce) is reported on the row, exactly like every other best-effort
    side-write `land_wave` already makes (see `_continue_replanned_source`).
    """
    if not tshirt or not route:
        return None
    try:
        plan_text = plan_abs.read_text(encoding="utf-8")
    except OSError:
        return None
    cited = _read_field(plan_text, "sizing_object")
    if not cited:
        return None

    from coordinator_core.ops._sizing_citation import resolve_sizing_citation

    resolved = resolve_sizing_citation(worktree_root, cited)
    if resolved is None:
        return None
    try:
        resolved.relative_to(worktree_root / "state" / "sizings")
    except ValueError:
        return None  # archived (or otherwise not live) — frozen, not this landing's to touch

    from coordinator_core.frontmatter.primitives import (
        read_fm_field_unquoted,
        read_fm_nested_field,
        replace_fm_field,
        write_fm_nested_field,
    )
    from coordinator_core.frontmatter.schema_validate import (
        format_validation_errors,
        validate_frontmatter,
    )

    _state: Dict[str, Any] = {"applied": False}

    def mutate(old_text: str) -> str:
        current_route = read_fm_field_unquoted(old_text, "route")
        estimate_block = read_fm_nested_field(old_text, "estimate") or ""
        # A bare-token capture, deliberately not a `.+?` run-to-end-of-line one:
        # a real sizing-object's `tshirt:` line routinely carries a trailing
        # `# XS | S | M | ...` doc-comment, and the tshirt/route enum values
        # are themselves always single tokens — so the first non-whitespace
        # run after the colon IS the value, comment and all else left alone.
        tshirt_match = re.search(r"^\s*tshirt:\s*(\S+)", estimate_block, re.MULTILINE)
        current_tshirt = tshirt_match.group(1).strip("\"'") if tshirt_match else None
        if current_tshirt == tshirt and current_route == route:
            return old_text  # already agrees — idempotent no-op

        text = old_text
        if tshirt_match and current_tshirt != tshirt:
            new_block = (
                estimate_block[: tshirt_match.start(1)]
                + tshirt
                + estimate_block[tshirt_match.end(1) :]
            )
            text = write_fm_nested_field(text, "estimate", new_block)
        if current_route != route:
            text = replace_fm_field(text, "route", route)

        try:
            parsed = yaml.safe_load(text) or {}
        except Exception as exc:  # noqa: BLE001
            raise MutateAbort(f"reconcile: sizing-object no longer parses as YAML: {exc}")
        errors = validate_frontmatter(parsed, _SIZING_SCHEMA_PATH)
        if errors:
            raise MutateAbort(
                "reconcile: post-mutation schema validation failed: "
                + format_validation_errors(errors)
            )
        _state["applied"] = True
        return text

    try:
        locked_rmw(resolved, mutate, repo_root=worktree_root)
    except (LockTimeout, MutateAbort, OSError) as exc:
        return {"sizing_path": cited, "reconciled": False, "note": str(exc)}

    return {"sizing_path": cited, "reconciled": _state["applied"]}


def prep_gate_refusal(worktree_root: Path, plan_path: str) -> Tuple[Optional[str], str]:
    """Run `plan.prep_gate`'s library bar on `plan_path`; return `(refusal, verdict)`.

    A `ready` verdict is only landable if the gate RAN and found nothing the EM's own
    rule calls `pulled`: a SPINE `body-absent` class (rows with nothing to execute) or
    an engine error (the gate did not complete). The wave's EM is asked to run the gate
    by hand, and an EM whose call was denied returned `ready` anyway — so the landing
    runs it in-process (`gate_plan`, ~1ms, no spawn) rather than trusting the report.

    A failing CAPABILITIES class also refuses, but only a first approval: a plan already
    at an approved status re-lands untouched. Other NOT-PREPPED classes stay advisory:
    planning gates precede mise-prep, and rows withheld behind an `external_gate` are a
    schedule fact, not a pull reason.
    """
    from coordinator_core.roadmap.prep_gate import ENGINE_ERROR, gate_plan

    plan_abs = worktree_root / plan_path
    try:
        report = gate_plan(worktree_root, plan_abs)
    except OSError as exc:
        return f"plan.prep_gate could not read {plan_path}: {exc}", "UNREAD"
    verdict = report["verdict"]
    if verdict == ENGINE_ERROR:
        return (
            f"plan.prep_gate did not complete on {plan_path} (engine error); "
            "refusing to stamp a plan the gate never evaluated",
            verdict,
        )
    spine = report["classes"].get("SPINE") or {}
    if spine.get("kind") == "body-absent" and spine.get("withheld"):
        return (
            f"plan.prep_gate SPINE body-absent: rows with nothing to execute: "
            f"{', '.join(spine['withheld'])}; refusing to stamp {APPROVED_STATUS}",
            verdict,
        )
    if (report["classes"].get("CAPABILITIES") or {}).get("status") != "PASS":
        try:
            current = (_read_field(plan_abs.read_text(encoding="utf-8"), "status") or "").lower()
        except OSError as exc:
            return f"plan.prep_gate could not read {plan_path}: {exc}", "UNREAD"
        if current not in PLAN_APPROVED_STATUSES:
            return (
                f"plan.prep_gate CAPABILITIES capabilities-undeclared: {plan_path} declares "
                f"no capabilities key; refusing to stamp {APPROVED_STATUS} — declare "
                "`capabilities: []` or entries",
                verdict,
            )
    return None, verdict


def approve_ready(
    worktree_root: Path,
    baton_path: str,
    plan_path: str,
    report: Dict[str, Any],
    review_sidecar: Optional[str] = None,
) -> Dict[str, Any]:
    """Stamp one `ready` plan `approved`, repairing the baton link first if needed.

    Order is load-bearing and is the whole reason this function exists: LINK, then
    verify, then stamp. Stamping first and repairing after leaves a window in which
    an interrupted landing has written an approval that resolves to nothing — the
    exact silent state this module was built to make impossible.
    """
    baton_abs = worktree_root / baton_path
    plan_abs = worktree_root / plan_path
    if not plan_abs.is_file():
        raise LandingRefused(f"plan does not exist on disk: {plan_path}")
    if not baton_abs.is_file():
        raise LandingRefused(f"baton does not exist on disk: {baton_path}")

    repaired = _link_baton_to_plan(worktree_root, baton_path, plan_path, report)
    residue_of = _residue_parent(worktree_root, baton_path, plan_path)

    already_at_status = False

    def _stamp(old: str) -> str:
        nonlocal already_at_status
        current = (_read_field(old, "status") or "").lower()
        if current in PLAN_APPROVED_STATUSES:
            # Idempotent: a re-landed wave must not walk a plan backwards from
            # `implemented` to `approved`, which would re-open a gate that closed.
            from coordinator_core.ops.plan_status_transition import repair_absent_approved_stamp

            with_stamp = repair_absent_approved_stamp(old)
            if with_stamp != old:
                return with_stamp
            already_at_status = True
            raise MutateAbort(f"already at status: {current}")
        from coordinator_core.frontmatter.primitives import stamp_approved_body_sha

        return stamp_approved_body_sha(_set_field(old, "status", APPROVED_STATUS))

    stamped = True
    note = None
    try:
        locked_rmw(plan_abs, _stamp, repo_root=worktree_root)
    except MutateAbort as exc:
        stamped = False
        note = str(exc)

    rebind = None
    if not stamped and already_at_status:
        rebind = _rebind_reviewed_body(worktree_root, plan_path, plan_abs, review_sidecar)
        if rebind is not None and rebind.get("outcome") == "rebound":
            stamped = True
            note = rebind.get("message")

    superseded = _supersede_named_plans(worktree_root, plan_path, plan_abs)

    row = {
        "baton": baton_path,
        "plan": plan_path,
        "link_repaired": repaired,
        "stamped": stamped,
        "note": note,
        # A plan already at an approved status is the landing's end state, not a refusal.
        "already_in_state": (not stamped) and already_at_status,
        "superseded": superseded,
        "residue_of": residue_of,
    }
    if rebind is not None:
        row["reviewed_body_rebind"] = rebind
    return row


def _rebind_reviewed_body(
    worktree_root: Path, plan_path: str, plan_abs: Path, review_sidecar: Optional[str]
) -> Optional[Dict[str, Any]]:
    """`plan.reapprove_reviewed_body`'s reply for an `approved` plan whose body changed since
    its stamp; `None` when the plan is not in that state. Runs outside the plan lock."""
    from coordinator_core.frontmatter.primitives import APPROVED_BODY_CHANGED, check_approved_body
    from coordinator_core.ops.plan_reapprove_reviewed_body import reapprove_reviewed_body

    try:
        text = plan_abs.read_text(encoding="utf-8")
    except OSError:
        return None
    if (_read_field(text, "status") or "").lower() != APPROVED_STATUS:
        return None
    if check_approved_body(text)[0] != APPROVED_BODY_CHANGED:
        return None
    return reapprove_reviewed_body(worktree_root, plan_path, review_sidecar or None)


def _landing_ref_name(worktree_root: Path) -> str:
    """Branch name HEAD points at, read in process (no spawn); `HEAD` when detached."""
    from coordinator_core.git.git_dir import resolve_git_dir

    try:
        head = (resolve_git_dir(worktree_root) / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return "HEAD"
    prefix = "ref: refs/heads/"
    return head[len(prefix):] if head.startswith(prefix) else "HEAD"


def shipped_in_refusals(worktree_root: Path, shas: List[str]) -> Dict[str, str]:
    """`{sha: refusal}` for every SHA in `shas` that is not a commit reachable from HEAD.

    One `git rev-list <shas> --not HEAD` for the whole set: it prints exactly the
    commits reachable from a cited SHA but not from HEAD, so a cited SHA is
    unreachable iff some output line starts with it. A SHA git cannot resolve
    fails the whole call; only then does it fall back to one
    `git_ancestry.is_ancestor` probe per SHA to name which one.
    """
    wanted = sorted({s.lower() for s in shas})
    if not wanted:
        return {}
    from coordinator_core.git.run import run_git

    ref = _landing_ref_name(worktree_root)
    root = str(worktree_root)
    unreachable: Set[str] = set()
    unresolved: Set[str] = set()
    result = run_git(["-C", root, "rev-list", *wanted, "--not", "HEAD"])
    if result.returncode == 0:
        out = result.stdout.split()
        unreachable = {s for s in wanted if any(line.startswith(s) for line in out)}
    else:
        from coordinator_core.git_ancestry import is_ancestor

        for sha in wanted:
            read_ok, observed = is_ancestor(sha, "HEAD", cwd=root)
            if not read_ok:
                unresolved.add(sha)
            elif not observed:
                unreachable.add(sha)
    reason = (
        "shipped_in {sha} is not a commit reachable from {ref} — a squashed "
        "pre-landing commit is not a ship commit; pass the landed commit, or "
        "substantively-shipped-no-commit:<YYYY-MM-DD>"
    )
    return {s: reason.format(sha=s, ref=ref) for s in sorted(unreachable | unresolved)}


def close_dispatched(
    worktree_root: Path,
    baton_path: str,
    shipped_in: str,
    refusals: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Close an XS baton whose work the wave's Dispatch phase already did.

    The third lane's landing. XS routes to `dispatch` and has no plan, so there is
    nothing to approve — what closes it is the baton itself reaching a terminal
    `deployment_state` with a resolvable `shipped_in`. Until that stamp lands the
    work is done and every surface that counts open batons still reads it as
    unstarted, which is the same silent-success shape as an unlinked approval,
    reached from the other direction.

    `shipped_in` is REQUIRED and is the caller's to supply, because this module
    does not commit: the executor's changes have to be in history before a SHA can
    name them, and a stamp citing a commit that does not exist yet is a citation to
    nothing. A caller that has not committed gets a refusal telling it to.

    One terminal state is still closable: `shipped` with no `shipped_in`. An
    executor that hand-stamps `shipped` during the Dispatch phase leaves exactly
    that, and the shipped-handoff sweep fails closed on it — the record can never
    archive, and this landing is the one caller holding the SHA that would repair it.
    So it stamps the SHA and leaves `deployment_state` alone. Every other terminal
    state, and a `shipped` baton that already cites a commit, stays refused: a
    re-landing must never overwrite a citation it did not write.

    This op stamps `deployment_state` and `shipped_in` and nothing else: `pickup_ready`
    and `status` on the tracker row belong to the `handoff.transition` ship verb, which
    the driver runs over every returned row reporting `deployment_state: shipped`
    (`land-wave.py :: _ship_closed_tracker_rows`). The returned row carries that state.

    `shipped_in_kind: ship-commit` is written in lockstep with every `shipped_in`
    (DR-096; `handoff.schema.json` requires it once a `shipped` baton carries a
    `shipped_in`). A confirm-and-close's prior SHA is a ship commit too — it names
    where the work landed.
    """
    no_commit = bool(shipped_in) and _NO_COMMIT_TOKEN_RE.fullmatch(shipped_in) is not None
    if not shipped_in or not (no_commit or _SHA_HEX_RE.fullmatch(shipped_in)):
        raise LandingRefused(
            "closing a dispatched baton needs a resolvable `shipped_in` SHA — commit "
            "the wave's work first, then land with shipped_in=<sha>. This module does "
            "not commit, so a stamp written before the commit would cite nothing."
        )
    if not no_commit:
        if refusals is None:
            refusals = shipped_in_refusals(worktree_root, [shipped_in])
        refused_reason = refusals.get(shipped_in.lower())
        if refused_reason:
            raise LandingRefused(refused_reason)
    baton_abs = worktree_root / baton_path
    if not baton_abs.is_file():
        raise LandingRefused(f"baton does not exist on disk: {baton_path}")

    seen: Dict[str, Optional[str]] = {}

    def _close(old: str) -> str:
        state = _read_field(old, "deployment_state")
        seen["state"] = state
        cited = _read_field(old, "shipped_in") not in (None, "null", "~")
        if state in BATON_CODED_STATES and (state != "shipped" or cited):
            raise MutateAbort(
                f"baton is already terminal (deployment_state: {state}) — this "
                f"close would have stamped `shipped` with shipped_in {shipped_in}, "
                "so the two are not the same end state however close they read: "
                "a baton in any other terminal state carries nothing linking it "
                "to the commit holding its work, and the shipped-handoff sweep "
                "cannot archive it. Whoever made it terminal first (an XS "
                "executor stamping lifecycle frontmatter is the usual cause) "
                "took a decision this landing cannot now record."
            )
        text = _set_field(old, "deployment_state", "shipped")
        text = _set_field(text, "shipped_in", shipped_in)
        return _set_field(text, "shipped_in_kind", "no-commit" if no_commit else "ship-commit")

    stamped = True
    detail = None
    try:
        locked_rmw(baton_abs, _close, repo_root=worktree_root)
    except MutateAbort as exc:
        stamped = False
        detail = str(exc)

    return {
        "baton": baton_path,
        "closed": stamped,
        "shipped_in": shipped_in,
        # The baton's terminal state as it stands AFTER this call, so a driver can tell a
        # row it may hand to the shipped-transition ceremony from one another terminal
        # decision already owns. This op flips `deployment_state` only; the tracker row's
        # `pickup_ready` is the ceremony's, which is why the row names the state rather
        # than the op reaching into a second field.
        "deployment_state": "shipped" if stamped else seen.get("state"),
        "note": detail,
    }


def _verified_prior_sha(
    worktree_root: Path, prior: Any
) -> Tuple[Optional[str], Optional[str]]:
    """`(sha, None)` for a usable per-baton prior SHA, `(None, reason)` otherwise.

    A confirm-and-close XS verifies work that shipped long before this wave, in
    a commit the executor names. Stamping the landing's own `shipped_in` there
    cites the closure commit and loses the one SHA that says where the work is.
    The prior SHA comes from an agent, so it is honoured only as a full 40-hex
    COMMIT present in this repo's object store (read in process, no spawn); an
    abbreviated or absent one falls back to the landing's SHA and is named.
    `(None, None)` means none was reported.

    Limitation (Review: coordinator:code-reviewer): this checks that an object
    of kind `commit` exists on disk, not that it is reachable from any ref or
    otherwise part of this repo's HISTORY — a loose commit object left over
    from a reset, or one written directly, passes identically to a properly-
    landed one. A ref-reachability check would need a spawn (or its
    read-in-process equivalent) this function exists to avoid, and the threat
    model here is an honest-but-fallible agent misreporting a SHA, not an
    adversarial one, so that cost is not paid — the guarantee is deliberately
    "the object exists", not "the object is history".
    """
    if prior in (None, ""):
        return None, None
    if not isinstance(prior, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", prior):
        return None, f"not a full 40-hex SHA: {prior!r}"
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import read_object_header

    try:
        found = read_object_header(resolve_git_common_dir(worktree_root), prior)
    except Exception as exc:  # noqa: BLE001 - any read failure is "cannot verify"
        return None, f"object store unreadable: {type(exc).__name__}: {exc}"
    if found is None or found[0] != "commit":
        return None, f"no commit {prior} in this repo"
    return prior.lower(), None


def _baton_kind(baton_abs: Path) -> Optional[str]:
    return _read_field(baton_abs.read_text(encoding="utf-8"), "kind")


def _admits_execution_phase(kind: Optional[str]) -> bool:
    """True when this baton's kind may carry `handoff_phase` (H-CROSS-EXEC-2).

    Takes the kind the caller already read, never the path: the fallback branch
    needs that same kind for its own message, and reading the file twice to
    answer one question is how three reads and two evaluations of one predicate
    appeared per row (Review: coordinator:overengineering-reviewer).

    Read before choosing the S-lane landing, so a kind that can never take the
    stamp routes to the plan approval up front instead of being refused and then
    landed by hand. `authorize_execution` keeps its own check inside the lock —
    this read decides the ROUTE, that one guards the WRITE.

    Negative spec: the admitted set must be THIS tree's `HANDOFF_PHASE_KINDS`,
    never one read from a published mirror or a vendored schema elsewhere. Same-tree
    is what makes the fallback and any widening of the set ship in one publish; read
    them from different places and a kind the source admits but the reader does not
    (e.g. `spinoff` while the mirror sat at 10.4.0) drops from a named refusal to a
    quiet approval in the window between the two.
    """
    return kind in _EXECUTION_PHASE_KINDS


def authorize_execution(
    worktree_root: Path,
    baton_path: str,
    plan_path: str,
    authorized_by: str,
    note: str,
) -> Dict[str, Any]:
    """Park an S-lane plan onto its baton and stamp it execution-ready.

    The S lane (`route: spec-dispatch`) produces a light four-part spec, not a
    decision-weight plan. Sending it round a full review/integrate cycle and then
    handing back an un-actioned baton is what made the EM's own sizing fight the
    rest of the skill: if calling something S condemned it to the queue, the honest
    S got inflated to M. Stamping it execution-ready instead means `/execute-plan`
    resolves it as a straight dispatch — mise-en-place tier — which is what an S
    was always supposed to mean.

    **This writes a MARK, never work.** The blitz-em decides `ready`; this function
    performs the stamp. That separation is the point: an EM that could stamp its own
    records could also edit them, and "park the spec" would quietly become "do the
    work". The EM returns a verdict and touches nothing.

    The stamp is the four-field byte-identical contract H-CROSS-EXEC-1 requires when
    `handoff_phase: execution` — by/at/sha/note, all present and non-empty, or the
    record fails validation. `sha` is the git blob hash of the PLAN BODY, computed
    in-process (no spawn): it is the content-binding witness `/pickup` recomputes,
    so a plan edited after authorization no longer matches its own stamp and the
    authorization is visibly stale rather than silently carried.

    `note` is attributed to the WAVE, never phrased as a PM utterance. The field
    exists to be self-attesting about who named execution, and a session writing a
    sentence that reads like the PM's is the one way this stamp could lie.

    **`handoff_phase` is legal only on the kinds `HANDOFF_PHASE_KINDS` admits
    (H-CROSS-EXEC-2, `schema_validate.py::_cf_handoff_phase_kind_gate`).** A
    stamp written onto any other kind writes a shape `pickup-assemble apply`
    refuses on claim — the write here would "succeed" and the baton would die at
    pickup instead — so this function refuses first, as a MutateAbort surfaced
    through the ordinary `execution_ready: False` / `note` result. `land_wave`
    never reaches that refusal for a whole kind: it reads the kind first
    (`_admits_execution_phase`) and lands such a plan on the ordinary approval,
    named on the row as `fell_back_from: spec-dispatch`. The refusal here stays the
    guard on the write, for any other caller.

    `kind: spinoff` is admitted as of schema 10.5.0 (DoE ruling, 2026-09-11) and
    is the S lane's usual carrier. Before that it was not, and this refusal fired
    on two consecutive landings — correctly, but on every S the blitz could mint,
    since replan batons are spinoffs by construction.
    """
    baton_abs = worktree_root / baton_path
    plan_abs = worktree_root / plan_path
    if not plan_abs.is_file():
        raise LandingRefused(f"plan does not exist on disk: {plan_path}")
    if not baton_abs.is_file():
        raise LandingRefused(f"baton does not exist on disk: {baton_path}")

    rel_plan = plan_abs.relative_to(worktree_root).as_posix()
    body_sha = _git_blob_sha(plan_abs.read_bytes())
    stamped_at = _now_iso()

    def _stamp(old: str) -> str:
        existing = _read_field(old, "handoff_phase")
        if existing == "execution":
            raise MutateAbort("baton is already stamped handoff_phase: execution")
        kind = _read_field(old, "kind")
        if kind not in _EXECUTION_PHASE_KINDS:
            raise MutateAbort(
                f"cannot stamp handoff_phase: execution — kind is {kind!r}, "
                f"which H-CROSS-EXEC-2 does not admit "
                f"({', '.join(sorted(_EXECUTION_PHASE_KINDS))}); pickup would "
                "refuse this baton on claim"
            )
        governing = _read_field(old, "governing_plan")
        if governing and governing != rel_plan:
            raise MutateAbort(
                f"baton already governed by {governing!r}; refusing to repoint it to {rel_plan!r}. "
                "Clear governing_plan by hand if the repoint is intended"
            )
        text = _set_field(old, "governing_plan", rel_plan)
        text = _set_field(text, "handoff_phase", "execution")
        text = _set_field(text, "execution_authorized_by", authorized_by)
        text = _set_field(text, "execution_authorized_at", stamped_at)
        text = _set_field(text, "execution_authorized_sha", body_sha)
        # Single-quoted with YAML's own doubling escape: the note is prose and the
        # one field guaranteed to contain apostrophes. Double-quoting would need
        # backslash escaping that `_scan_fields` would then have to mirror exactly.
        text = _set_field(
            text, "execution_authorized_note", "'" + note.replace("'", "''") + "'"
        )
        return text

    stamped = True
    detail = None
    try:
        locked_rmw(baton_abs, _stamp, repo_root=worktree_root)
    except MutateAbort as exc:
        stamped = False
        detail = str(exc)

    return {
        "baton": baton_path,
        "plan": rel_plan,
        "execution_ready": stamped,
        "authorized_sha": body_sha,
        "note": detail,
        "already_in_state": (not stamped) and (detail or "").startswith("baton is already stamped"),
    }


def _git_blob_sha(data: bytes) -> str:
    """`git hash-object` of `data`, computed in-process.

    Spawning git here would cost ~25ms of process creation to reproduce four lines
    of hashing, on a box where the load norm is fifty peers. The format is stable
    and specified: `blob <len>\0<data>`, sha1.
    """
    import hashlib

    header = f"blob {len(data)}\0".encode("utf-8")
    return hashlib.sha1(header + data).hexdigest()


def _now_iso() -> str:
    """Authorization timestamp. Isolated for the same reason as `_today`."""
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def mint_replan_baton(
    worktree_root: Path,
    source_baton_path: str,
    brief: str,
    handoff_id: str,
    deliverable_id: str,
    title: str,
    branch: str,
    summary: str,
    replan_of: str,
) -> Dict[str, Any]:
    """Write one replan baton carrying the gate's brief verbatim.

    The brief is written UNEDITED. It was authored by the readiness gate for a
    session that will not have this context, and a landing that summarised it would
    be compressing the one artifact whose whole purpose is to survive the context
    boundary.

    `replan_of` stamps the source baton's own id (the wave verdict's `batonId`) —
    the machine link `land_wave` was missing (state/bug-backlog/2026-09-22-blitz-
    land-replan-baton-leaves-its-original-a-live-candidate.yaml): without it the
    source stayed a live `ready_to_fire` candidate forever, and `close-handoff
    --reason displaced` was the only EM recourse, which throws the lineage away.
    `land_wave` reads this same value back to stamp the source's own
    `continued_into` in the same landing — see its call site.
    """
    stem = id_slug(re.sub(r"[^a-z0-9]+", "-", title.lower()), 60)
    if not stem.startswith("replan-"):
        stem = f"replan-{stem}"
    out = Path(record_homes.record_path(str(worktree_root), "handoffs", f"{_today()}-{stem}.md"))
    if out.exists():
        raise LandingRefused(f"replan baton already exists: {out.name}")

    body = (
        "---\n"
        f'title: "{title}"\n'
        f"created: {_today()}\n"
        f'branch: "{branch}"\n'
        "predecessor: none\n"
        "status: open\n"
        "kind: spinoff\n"
        "deployment_state: ready_to_fire\n"
        "category: infra\n"
        f'summary: "{summary}"\n'
        "pickup_ready: true\n"
        f'deliverable_id: "{deliverable_id}"\n'
        f'handoff_id: "{handoff_id}"\n'
        "initiative: null\n"
        f'forked_from: "{source_baton_path}"\n'
        f'replan_of: "{replan_of}"\n'
        "---\n\n"
        f"# {title}\n\n"
        "Minted by a plan-blitz readiness gate. The brief below is the gate's own, verbatim.\n\n"
        "---\n\n"
        f"{brief}\n"
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    create_exclusive(out, body)
    return {"path": out.relative_to(worktree_root).as_posix(), "handoff_id": handoff_id}


def _continue_replanned_source(
    worktree_root: Path, source_path: str, continued_into: str
) -> Dict[str, Any]:
    """Stamp the replanned SOURCE `deployment_state: continued`, pointing at
    the replan this same landing just minted.

    Reuses `handoff_archive_transition._supersede_continued` — the same
    status->claimed / deployment_state->continued / continued_into primitive
    `handoff.transition`'s own `supersede` verb and `supersede-archive-handoff
    --continued-into` both write (see that module's docstring § Supersede-verb
    split) — rather than re-deriving the field set a second time. Deliberately
    NOT `handoff_transition._supersede` or the `handoff.archive_transition`
    op's own mode="supersede": both also archive (git-mv + commit) once the
    flip lands, which this module's own negative-spec forbids ("Does NOT
    commit" — see the module docstring). `_supersede_continued` is the pure
    write half with no archival discharge, so the source stays resident in
    state/handoffs/ exactly as `mint_replan_baton`'s own sibling left it,
    picked up by an ordinary archival sweep like any other terminal baton.

    The ENGINE minted the successor THIS call, so the edge is attested by
    construction — no `attested_succession` plumbing is needed here (that
    machinery guards `handoff.archive_transition`'s own generic dispatch
    surface, reachable from other processes; this is a direct in-process call
    from the one function that just wrote the successor to disk).

    Never raises: a failure here (lock contention, a validation refusal) is
    reported on the minted row rather than failing the whole `replan` verdict
    — the mint already landed and is real work done, and
    `roadmap.plan_gate`'s own `replanned` withdrawal rule (keyed on `forked_from`/
    `replan_of`, not on the source's `deployment_state`) still drops the source
    from the next wave even when this stamp did not reach disk.
    """
    from coordinator_core.ops.handoff_archive_transition import _supersede_continued

    source_abs = worktree_root / source_path
    try:
        return _supersede_continued(source_abs, continued_into, worktree_root)
    except Exception as exc:  # noqa: BLE001 - reported, never raised past the mint
        return {"exit_code": 1, "error": f"{type(exc).__name__}: {exc}"}


def _field_unset(value: Optional[str]) -> bool:
    return value is None or value in ("", "null", "~")


def join_xs_sizing_to_baton(
    worktree_root: Path, baton_path: str, entry: Dict[str, Any]
) -> Dict[str, Any]:
    """Stamp `handoff_id`, `deliverable_id` and `sizing_object` on the baton an `xsRuns` entry names.

    These are the three fields `emit-dispatch-workflow --sizing --baton` refuses on in turn.
    A field the baton already carries is kept; the sizing's `deliverable_id` (else the
    entry's `deliverableId`) fills only a missing one, and a baton `deliverable_id` or
    `sizing_object` that differs from the entry's is reported in `conflicts`, never
    overwritten. The `handoff_id` is derived from the baton's file stem (deterministic, so a
    re-land mints the same id) and matches `^hnd-<slug>-[0-9a-f]{6}$`.

    Returns `{baton, sizing, stamped, handoff_id, deliverable_id, conflicts, note}`; raises
    LandingRefused when the sizing citation is unusable or the baton is absent.
    """
    import hashlib

    from coordinator_core.frontmatter.primitives import read_fm_field_unquoted

    if baton_path.startswith("/") or ".." in baton_path.split("/"):
        raise LandingRefused(f"baton path is outside the worktree: {baton_path}")
    baton_abs = worktree_root / baton_path
    if not baton_abs.is_file():
        raise LandingRefused(f"baton does not exist on disk: {baton_path}")
    sizing_rel = _rel(entry.get("sizingObject"), worktree_root)
    if sizing_rel.startswith("/") or ".." in sizing_rel.split("/"):
        raise LandingRefused(f"xsRuns sizingObject is outside the worktree: {sizing_rel}")
    sizing_abs = worktree_root / sizing_rel
    if not sizing_abs.is_file():
        raise LandingRefused(f"xsRuns sizing does not exist on disk: {sizing_rel}")
    try:
        sizing = yaml.safe_load(sizing_abs.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise LandingRefused(f"xsRuns sizing unreadable: {sizing_rel}: {exc}") from exc
    dlv = str(
        (sizing.get("deliverable_id") if isinstance(sizing, dict) else None)
        or entry.get("deliverableId")
        or ""
    ).strip()
    if _field_unset(dlv):
        raise LandingRefused(
            f"sizing {sizing_rel} carries no deliverable_id and the entry names none"
        )

    stem = Path(baton_path).stem
    derived_hid = (
        f"hnd-{id_slug(re.sub(r'[^a-z0-9]+', '-', stem.lower()), 40)}-"
        f"{hashlib.sha1(baton_path.encode('utf-8')).hexdigest()[:6]}"
    )
    state: Dict[str, Any] = {"stamped": [], "conflicts": []}

    def _join(old: str) -> str:
        text = old
        span = _frontmatter_span(old)
        fm = old[span[0] : span[1]] if span else ""
        state["stamped"], state["conflicts"] = [], []

        hid = read_fm_field_unquoted(fm, "handoff_id")
        state["handoff_id"] = derived_hid if _field_unset(hid) else hid
        if _field_unset(hid):
            text = _set_field(text, "handoff_id", json.dumps(derived_hid))
            state["stamped"].append("handoff_id")

        held = read_fm_field_unquoted(fm, "deliverable_id")
        state["deliverable_id"] = dlv if _field_unset(held) else held
        if _field_unset(held):
            text = _set_field(text, "deliverable_id", json.dumps(dlv))
            state["stamped"].append("deliverable_id")
        elif held != dlv:
            state["conflicts"].append(
                f"deliverable_id: baton carries {held!r}, sizing {sizing_rel} carries {dlv!r}; kept the baton's"
            )

        owner = read_fm_field_unquoted(fm, "sizing_object")
        if _field_unset(owner):
            text = _set_field(text, "sizing_object", json.dumps(sizing_rel))
            state["stamped"].append("sizing_object")
        elif owner.replace("\\", "/") != sizing_rel:
            state["conflicts"].append(
                f"sizing_object: baton cites {owner!r}, entry names {sizing_rel!r}; kept the baton's"
            )
        if text == old:
            raise MutateAbort("already joined")
        return text

    note = None
    try:
        locked_rmw(baton_abs, _join, repo_root=worktree_root)
    except MutateAbort as exc:
        note = str(exc)
        if state.get("handoff_id") is None:
            raise LandingRefused(f"baton {baton_path} could not be joined: {exc}") from exc
    return {
        "baton": baton_path,
        "sizing": sizing_rel,
        "stamped": state["stamped"],
        "handoff_id": state.get("handoff_id"),
        "deliverable_id": state.get("deliverable_id"),
        "conflicts": state["conflicts"],
        "note": note,
    }


def _link_unsized_xs(
    worktree_root: Path,
    wave_result: Dict[str, Any],
    report: Dict[str, Any],
    refused: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Pair each `routedElsewhere` XS dispatch baton with an existing sizing, both edges.

    A baton citing a sizing gets that sizing stamped; the rest go through `match_sizings`
    in one batch. Ambiguous, absent or conflicted results land in the second list.
    Keys on `route` + `tshirt`, never the entry's `reason` prose.
    """
    from coordinator_core.frontmatter.primitives import read_fm_field_unquoted
    from coordinator_core.roadmap.sizing_match import match_sizings, stamp_sizing_baton

    linked: List[Dict[str, Any]] = []
    unlinked: List[Dict[str, Any]] = []
    cited: List[Tuple[Dict[str, Any], str, str]] = []
    unsized: List[Tuple[Dict[str, Any], str]] = []
    for entry in wave_result.get("routedElsewhere") or []:
        if not isinstance(entry, dict):
            continue
        if entry.get("route") != "dispatch" or entry.get("tshirt") != "XS":
            continue
        try:
            baton_path = _baton_path_for(entry, report)
            text = (worktree_root / baton_path).read_text(encoding="utf-8")
        except (LandingRefused, OSError) as exc:
            refused.append({"baton": entry.get("batonId"), "reason": str(exc)})
            continue
        span = _frontmatter_span(text)
        owner = read_fm_field_unquoted(text[span[0] : span[1]] if span else "", "sizing_object")
        if _field_unset(owner):
            unsized.append((entry, baton_path))
            continue
        try:
            cited.append((entry, baton_path, _rel(owner, worktree_root)))
        except LandingRefused as exc:
            refused.append({"baton": entry.get("batonId"), "reason": str(exc)})

    def _link(entry: Dict[str, Any], baton_path: str, sizing_rel: str, basis: str) -> None:
        # Sizing edge first: a join refusal leaves a one-edge link; a re-land is idempotent.
        try:
            stamp = stamp_sizing_baton(worktree_root, sizing_rel, baton_path)
            if stamp["conflict"]:
                unlinked.append(
                    {"baton": baton_path, "sizing": sizing_rel, "basis": "conflict",
                     "conflict": stamp["conflict"]}
                )
                return
            joined = join_xs_sizing_to_baton(
                worktree_root, baton_path,
                {"sizingObject": sizing_rel, "deliverableId": entry.get("deliverableId")},
            )
            linked.append(
                {"baton": baton_path, "sizing": sizing_rel, "basis": basis,
                 "sizingStamped": stamp["stamped"], "batonStamped": joined["stamped"],
                 "conflicts": joined["conflicts"]}
            )
        except (LandingRefused, MutateAbort, LockTimeout, OSError) as exc:
            refused.append({"baton": entry.get("batonId"), "reason": str(exc)})

    for entry, baton_path, sizing_rel in cited:
        _link(entry, baton_path, sizing_rel, "cited")
    if unsized:
        results = match_sizings(worktree_root, [p for _, p in unsized])
        for (entry, baton_path), match in zip(unsized, results):
            if match["sizing"]:
                _link(entry, baton_path, match["sizing"], match["basis"])
            else:
                unlinked.append(
                    {"baton": baton_path, "sizing": None, "basis": match["basis"],
                     "candidates": match["candidates"]}
                )
    return linked, unlinked


def _spec_join_entry(
    worktree_root: Path, entry: Dict[str, Any], plan_path: Optional[str]
) -> Optional[Dict[str, Any]]:
    """The entry `join_xs_sizing_to_baton` takes, for a `spec-dispatch` ready entry.

    A spec entry names its sizing on the entry's `sizingObject`, else on the
    `sizing_object:` its plan cites. Returns None when it names no sizing (the ordinary
    S-lane shape: no join, lands as before). A named sizing that does not resolve is
    refused by the join itself.
    """
    if entry.get("sizingObject"):
        return entry
    cited = None
    if plan_path:
        plan_abs = worktree_root / plan_path
        if plan_abs.is_file():
            cited = _read_field(plan_abs.read_text(encoding="utf-8"), "sizing_object")
    if _field_unset(cited):
        return None
    return dict(entry, sizingObject=cited)


def _today() -> str:
    """Today's date, read from the clock the caller's records are dated against.

    Isolated in one function so a test can monkeypatch it, and so the import stays
    visible: this is the module's only non-deterministic input.
    """
    from datetime import date

    return date.today().isoformat()


# ---------------------------------------------------------------------------
# Landing
# ---------------------------------------------------------------------------


#: Where an archived baton can be. Two shapes, because the archive move is done by
#: whoever finishes the work and the repos do not agree: agent-klabauter's own convention is
#: a dated `archive/handoffs/<YYYY-MM>/`, while example-game-workbench-repo archives in
#: place under `state/handoffs/archive/`. Only the first was searched, so a
#: example-game-repo XS baton whose own remit WAS the archive move came back from the landing
#: as "no baton on disk carries id ..." — a record-missing refusal for a record
#: sitting one directory away, at the end of a wave that had done everything right
#: (measured 2026-09-11, blitz-2026-09-11 wave 0, `hnd-example-game-repo-control-mcp-proce…`).
#: Both are walked lazily and only when an id is otherwise unresolved, so the added
#: directory costs nothing on the normal path.
_ARCHIVE_SUBDIRS = (("archive", "handoffs"), ("state", "handoffs", "archive"))


def _archived_records_this_wave_names(
    worktree_root: Path,
    wave_result: Dict[str, Any],
    live_records: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Archived baton records for the ids this wave names and the live scan missed.

    The XS lane's own correct close-out ARCHIVES its baton: an executor that
    finishes an XS remit `git mv`s the record into ``archive/handoffs/<YYYY-MM>/``,
    which is exactly where the live scan does not look. So a well-behaved dispatch
    produced a landing refusal — "no baton on disk carries id ..." — reading as a
    missing record when the record is right there and terminal. Measured 2026-09-10,
    wave 0 of run 20260910T000000Z: two of eight dispatched batons archived
    themselves and both refused at the landing, in a report whose other entries
    landed fine, so the refusal looked like data loss rather than success.

    Lazy for the reason ``plan_gate.scan_batons`` is: agent-klabauter's archive holds ~3x
    the live tree and parsing all of it costs more than the rest of the landing,
    for an answer that is normally "nothing was missing". Nothing is read unless
    this wave names an id the live scan could not resolve, and then only the
    archive is walked, once.

    Resolving is all this does. It stamps nothing: ``close_dispatched`` already
    reads an archived record's terminal ``deployment_state`` and reports
    ``stamped: False`` with the reason, which is the honest answer for work that
    closed itself — and is a ``closed`` entry rather than a refusal.
    """
    from coordinator_core.roadmap.plan_gate import (
        _baton_record,
        _iter_record_paths,
        _read_baton_fields,
    )

    known: Set[str] = set()
    for record in live_records:
        known.update(record["ids"])
        known.add(record["path"])

    wanted = {
        ident
        for key in _VERDICT_KEYS
        for entry in (wave_result.get(key) or [])
        if isinstance(entry, dict)
        for ident in (entry.get("batonId"),)
        if ident and ident not in known
    }
    if not wanted:
        return []

    found: List[Dict[str, Any]] = []
    for subdir in _ARCHIVE_SUBDIRS:
        for path in _iter_record_paths(worktree_root, subdir, recursive=True):
            fm = _read_baton_fields(path)
            if not fm:
                continue
            rel = path.relative_to(worktree_root).as_posix()
            record = _baton_record(rel, path, fm, live=False)
            if wanted & (set(record["ids"]) | {rel}):
                found.append(record)
    return found


def _trail_run_dir(worktree_root: Path, wave_result: Dict[str, Any]) -> Optional[Path]:
    """`state/plan-blitz/<ts>` holding the wave's trail, or None when it names none."""
    slot = wave_result.get("trailSlotDir") or wave_result.get("trailDir")
    if not slot:
        return None
    candidate = Path(str(slot).replace("\\", "/"))
    if not candidate.is_absolute():
        candidate = worktree_root / candidate
    try:
        parts = candidate.relative_to(worktree_root).parts
    except ValueError:
        return None
    depth = 4 if len(parts) > 2 and is_month_dir(parts[2]) else 3
    if len(parts) < depth or parts[:2] != ("state", "plan-blitz"):
        return None
    return worktree_root.joinpath(*parts[:depth])


def _located_trail(worktree_root: Path, wave_result: Dict[str, Any]) -> Dict[str, Any]:
    """`wave_result` with its trail dir keys pointed at where a moved trail now sits."""
    out = dict(wave_result)
    for key in ("trailSlotDir", "trailDir"):
        raw = out.get(key)
        if not raw:
            continue
        path = Path(str(raw).replace("\\", "/"))
        if path.is_absolute():
            try:
                path = path.relative_to(worktree_root)
            except ValueError:
                continue
        out[key] = str(worktree_root / locate(str(worktree_root), path.as_posix()))
    return out


def _wave_trail_files(
    worktree_root: Path, run_dir: Path, wave_result: Dict[str, Any]
) -> List[str]:
    """Repo-relative files that belong to this wave only: everything under its slot
    dir, plus the run dir's top-level `wave-<N>.*` files. RUN-NOTES, other waves'
    slots and other `wave-<M>.*` files are never named. A slot that IS the run dir
    contributes no files of its own (it would be every wave's)."""
    slot_raw = wave_result.get("trailSlotDir") or wave_result.get("trailDir")
    slot = Path(str(slot_raw).replace("\\", "/"))
    if not slot.is_absolute():
        slot = worktree_root / slot
    found = set()
    if slot != run_dir and slot.is_dir():
        found.update(p for p in slot.rglob("*") if p.is_file())
    prefix = f"wave-{wave_result.get('waveIndex')}."
    found.update(p for p in run_dir.glob(f"{prefix}*") if p.is_file())
    return sorted(p.relative_to(worktree_root).as_posix() for p in found)


def land_trail(worktree_root: Path, wave_result: Dict[str, Any]) -> Dict[str, Any]:
    """Commit the wave's trail files in one `ceremony.commit_v2` call.

    Paths are the wave's own files (`_wave_trail_files`), named one by one: never a directory
    pathspec. Gitignored ones (`fire-*.mjs`, `.emitted.json`) are dropped by the
    committer; a path a live peer session holds is left out and reported. Never
    raises: a commit failure is reported on the row and the landing proceeds.
    Returns `{committed, sha, paths, skipped_peer_held, error}`.
    """
    out: Dict[str, Any] = {
        "committed": False, "sha": None, "paths": [], "skipped_peer_held": [], "error": None,
    }
    wave_result = _located_trail(worktree_root, wave_result)
    run_dir = _trail_run_dir(worktree_root, wave_result)
    if run_dir is None or not run_dir.is_dir():
        return out
    rels = _wave_trail_files(worktree_root, run_dir, wave_result)
    if not rels:
        return out
    try:
        from coordinator_core.ops.ceremony.commit_v2 import _handler, _peer_claim_warnings

        holds: List[Any] = []
        _peer_claim_warnings(worktree_root, rels, holds)
        held = {path for path, _sid in holds}
        out["skipped_peer_held"] = sorted(held)
        paths = [p for p in rels if p not in held]
        out["paths"] = paths
        if not paths:
            return out
        reply = _handler(
            {
                "paths": paths,
                "message": f"plan-blitz: land trail {run_dir.name} wave {wave_result.get('waveIndex')}",
                "drop_ignored": True,
            },
            repo_root=worktree_root,
        )
    except Exception as exc:  # noqa: BLE001 - reported on the row, never fails the landing
        out["error"] = f"{type(exc).__name__}: {exc}"
        return out
    if reply.get("committed"):
        out["committed"] = True
        out["sha"] = reply.get("sha")
    else:
        out["error"] = str(reply.get("error") or reply)
    return out


def land_wave(
    worktree_root: Path,
    wave_result: Dict[str, Any],
    branch: str = "main",
    limit: int = 8,
    authorized_by: str = "plan-blitz",
    shipped_in: Optional[str] = None,
) -> Dict[str, Any]:
    """Execute a wave result's verdicts and report what the next wave would be.

    Returns `{approved, refused, minted, pulled, surfaced_to_pm, next_wave}`.
    Every list is per-item and names its subject, because a landing that reports
    only counts cannot be reconciled against the trail it landed.

    `next_wave` is computed from a FRESH gate read taken after the writes, not from
    the pre-landing report — the approvals just written are precisely what changes
    it, and reusing the stale read would hand the driver the same wave twice. A
    ``GateReadRefused`` from either read propagates as an error, never as an empty wave.

    It carries ONE subtraction from that read: a baton whose replan this landing just
    minted is dropped, because the mint leaves the source open and the fresh read
    hands back both halves of the pair. `_without_replanned_sources` states the rule
    and its bounds — the subtraction is on the report only, nothing is written to the
    source, and succession is deliberately left unsettled.
    """
    wave_result = _located_trail(worktree_root, _unwrap_wave_result(wave_result))
    report = gate_v2.compute_gate_report(worktree_root)
    # Path resolution walks EVERY record, not just the candidates the report
    # carries: closing a baton makes it terminal and therefore a non-candidate, so
    # resolving against the report alone made an idempotent re-land fail with "no
    # baton carries this id" — which reads as a missing record rather than as work
    # already done.
    from coordinator_core.roadmap.plan_gate import scan_batons

    _, all_records = scan_batons(worktree_root, include_archived=False)
    all_records = all_records + _archived_records_this_wave_names(
        worktree_root, wave_result, all_records
    )
    report = dict(report, _all_records=all_records)

    approved: List[Dict[str, Any]] = []
    closed: List[Dict[str, Any]] = []
    execution_ready: List[Dict[str, Any]] = []
    refused: List[Dict[str, Any]] = []
    noop: List[Dict[str, Any]] = []
    cited = {
        sha
        for entry in wave_result.get("ready") or []
        if isinstance(entry, dict) and entry.get("route") == "dispatch"
        for sha in (
            _verified_prior_sha(worktree_root, entry.get("priorShippedIn"))[0] or shipped_in,
        )
        if sha and _SHA_HEX_RE.fullmatch(sha)
    }
    ship_refusals = shipped_in_refusals(worktree_root, sorted(cited))
    for entry in wave_result.get("ready") or []:
        try:
            pivoted = pivoting_reviewers(entry)
            if pivoted:
                # Refused, not downgraded to a replan: minting a baton here would act
                # on a brief nobody wrote, since an EM that returned `ready` wrote none.
                # The baton keeps no approved plan, so the next sweep replans it — the
                # self-healing path — and the refusal names why in the landing report.
                raise LandingRefused(
                    f"ready verdict contradicted by review: "
                    f"{', '.join(pivoted)} returned a pivot; refusing to stamp "
                    f"{APPROVED_STATUS}"
                )
            baton_path = _baton_path_for(entry, report)
            # A `ready` verdict on a PM-only route is the blitz-em resolving a PM
            # decision — the one thing the skill forbids outright. Refuse it HERE, by
            # name: tolerating it instead would reach `approve_ready` with `plan_path
            # None` and raise TypeError out of the whole op, after earlier `ready`
            # entries had already written to disk, so the caller gets a stack trace and
            # no landing report rather than one named per-baton refusal.
            route = entry.get("route")
            if route in _PM_ONLY_ROUTES:
                raise LandingRefused(
                    f"route: {route} is not a landable `ready` verdict — the exit is "
                    "the PM's, and this lane would be the blitz-em taking it. It "
                    "belongs in surfacedToPm."
                )
            # A route without a plan resolves no planPath — resolving it first would
            # refuse those lanes on a field it is correct for them not to have.
            plan_path = (
                None
                if _carries_no_plan(route)
                else _rel(
                    entry.get("planPath") or _plan_path_from_trail(entry, wave_result),
                    worktree_root,
                )
            )
            # The sizing-object cited by this plan is reconciled against what the
            # wave actually decided BEFORE the route branch below, so every
            # plan-carrying lane (the ordinary approval, the spec-dispatch
            # fallback, and the S-lane execution stamp) attaches the same report —
            # see `_reconcile_sizing_object`'s own docstring.
            sizing_recon = (
                _reconcile_sizing_object(
                    worktree_root,
                    worktree_root / plan_path,
                    _planning_report_size(wave_result, entry),
                    route,
                )
                if plan_path
                else None
            )
            # The gate runs HERE, for every plan-carrying lane, because a wave that
            # reports `ready` without its prep_gate having run is what let two plans
            # land unchecked. A missing plan file is left to the lanes' own refusal.
            gate_verdict = None
            if plan_path and (worktree_root / plan_path).is_file():
                gate_refusal, gate_verdict = prep_gate_refusal(worktree_root, plan_path)
                if gate_refusal:
                    raise LandingRefused(gate_refusal)
            # The S lane parks its spec onto the baton and marks it execution-ready,
            # so `/execute-plan` resolves it as a straight dispatch instead of
            # handing back an un-actioned baton. Everything else takes the ordinary
            # approval, which is what opens the NEXT wave's planning gates.
            if entry.get("route") == "dispatch":
                # XS: the Dispatch phase already did the work. What is owed is the
                # terminal stamp, not an approval — there is no plan to approve.
                prior, rejected = _verified_prior_sha(worktree_root, entry.get("priorShippedIn"))
                if rejected and not shipped_in:
                    raise LandingRefused(
                        f"priorShippedIn rejected ({rejected}) and the landing carries no "
                        "shipped_in to fall back to — land again with shipped_in=<sha>"
                    )
                row = close_dispatched(
                    worktree_root, baton_path, prior or shipped_in or "", ship_refusals
                )
                if rejected:
                    row["prior_shipped_in_rejected"] = rejected
                closed.append(row)
            elif (
                entry.get("route") == "spec-dispatch"
                and _residue_parent(worktree_root, baton_path, plan_path) is not None
            ):
                # An execution stamp would repoint the baton and bind its sha to the
                # residue body; the baton stays on its parent, so the residue plan
                # lands on the ordinary approval.
                row = approve_ready(worktree_root, baton_path, plan_path, report)
                row["fell_back_from"] = "spec-dispatch"
                row["fallback_reason"] = f"plan is residue of the baton's governing plan {row['residue_of']}"
                row["prep_gate"] = gate_verdict
                if sizing_recon is not None:
                    row["sizing_reconciled"] = sizing_recon
                if row["already_in_state"]:
                    noop.append({"baton": entry.get("batonId"), "reason": row.get("note")})
                else:
                    approved.append(row)
            elif entry.get("route") == "spec-dispatch" and not _admits_execution_phase(
                (baton_kind := _baton_kind(worktree_root / baton_path))
            ):
                # The S lane cannot be expressed on this baton's kind, so the plan
                # lands on the ordinary approval instead — the landing every EM made
                # by hand for each such refusal (three in fires 0-18/0-20). Reported
                # on the row, never silent: the gate said "execute straight off the
                # spec" and this delivers "approved, go through execute-plan".
                row = approve_ready(worktree_root, baton_path, plan_path, report)
                row["fell_back_from"] = "spec-dispatch"
                row["fallback_reason"] = (
                    f"kind {baton_kind!r} is not one "
                    f"H-CROSS-EXEC-2 admits ({', '.join(sorted(_EXECUTION_PHASE_KINDS))})"
                )
                row["prep_gate"] = gate_verdict
                if sizing_recon is not None:
                    row["sizing_reconciled"] = sizing_recon
                approved.append(row)
            elif entry.get("route") == "spec-dispatch":
                join_entry = _spec_join_entry(worktree_root, entry, plan_path)
                join_row = (
                    join_xs_sizing_to_baton(worktree_root, baton_path, join_entry)
                    if join_entry is not None
                    else None
                )
                row = authorize_execution(
                    worktree_root,
                    baton_path,
                    plan_path,
                    authorized_by=authorized_by,
                    note=(
                        f"plan-blitz wave {wave_result.get('waveIndex')} readiness gate: "
                        f"S-lane spec parked, execution-ready"
                    ),
                )
                row["prep_gate"] = gate_verdict
                if sizing_recon is not None:
                    row["sizing_reconciled"] = sizing_recon
                if row.get("execution_ready"):
                    if join_row is not None:
                        row["join"] = join_row
                    execution_ready.append(row)
                elif row.get("already_in_state"):
                    noop.append({"baton": entry.get("batonId"), "reason": row.get("note")})
                else:
                    refused.append(
                        {
                            "baton": entry.get("batonId"),
                            "reason": row.get("note")
                            or "authorize_execution declined to stamp",
                        }
                    )
            else:
                sidecar_hint = entry.get("sidecarPath")
                row = approve_ready(
                    worktree_root,
                    baton_path,
                    plan_path,
                    report,
                    review_sidecar=sidecar_hint if isinstance(sidecar_hint, str) else None,
                )
                row["prep_gate"] = gate_verdict
                if sizing_recon is not None:
                    row["sizing_reconciled"] = sizing_recon
                if row["residue_of"] and row["already_in_state"]:
                    noop.append({"baton": entry.get("batonId"), "reason": row.get("note")})
                else:
                    approved.append(row)
        except (LandingRefused, MutateAbort, OSError) as exc:
            refused.append({"baton": entry.get("batonId"), "reason": str(exc)})

    pulled: List[Any] = []
    pulled_without_plan: List[Any] = []
    pulled_records: List[str] = []
    for entry in wave_result.get("pulled") or []:
        baton_id = entry.get("batonId")
        try:
            baton_path = _baton_path_for(entry, report)
            # Same route carve-out as the `ready` lane: a `pulled` entry on a route
            # that carries no plan has none to link, and that is a no-op here, never
            # a refusal.
            #
            # TWO routes carry no plan, not one. `dispatch` (XS) is the obvious one.
            # `pm-decision` is the other and is the one that bit: an XL exit is not a
            # plannable route — the blitz-em scaffolds no sizing object and names no
            # reviewers for it by construction — so `planPath` is absent BY DESIGN and
            # refusing on its absence refuses the pipeline for behaving correctly.
            # Measured 2026-09-10 on example-cockpit-repo: one XL pulled to `pm-decision`
            # refused its whole landing with "verdict carries no planPath", which is a
            # STOP condition, so a run whose every other lane was clean halted on the
            # one baton it had handled exactly right.
            #
            # A pull with no plan named anywhere (the planner declined the baton as a
            # duplicate, so nothing was written) has no edge to repair either. The link is
            # a repair, never the verdict, so a refusal here would stop the loop on a correct
            # outcome. It is still reported by name in `pulled_without_plan`: a verdict that
            # merely DROPPED a real plan's path is indistinguishable here, and the name is
            # what lets a reader tell the two apart.
            named = entry.get("planPath") or _plan_path_from_trail(entry, wave_result)
            plan_path = (
                None
                if _carries_no_plan(entry.get("route")) or not named
                else _rel(named, worktree_root)
            )
            if plan_path is not None:
                plan_abs = worktree_root / plan_path
                baton_abs = worktree_root / baton_path
                if not plan_abs.is_file():
                    raise LandingRefused(f"plan does not exist on disk: {plan_path}")
                if not baton_abs.is_file():
                    raise LandingRefused(f"baton does not exist on disk: {baton_path}")
                # Link only — never stamp. `pulled` is the EM leaving the plan's
                # status exactly where it was; the missing edge is what made the
                # next gate read it as never-planned, not the status.
                _link_baton_to_plan(worktree_root, baton_path, plan_path, report)
            else:
                _clear_fire_hold(worktree_root, baton_path)
                if not _carries_no_plan(entry.get("route")):
                    pulled_without_plan.append(baton_id)
            pulled.append(baton_id)
            pulled_records.append(baton_path)
        except (LandingRefused, MutateAbort, OSError) as exc:
            refused.append({"baton": baton_id, "reason": str(exc)})

    # The fire is over for an entry landed in a lane that links no plan.
    for lane in ("surfacedToPm", "routedElsewhere", "dispatched", "replan"):
        for entry in wave_result.get(lane) or []:
            try:
                _clear_fire_hold(worktree_root, _baton_path_for(entry, report))
            except (LandingRefused, MutateAbort, OSError):
                continue

    xs_linked, xs_unlinked = _link_unsized_xs(worktree_root, wave_result, report, refused)

    xs_joined: List[Dict[str, Any]] = []
    for entry in wave_result.get("xsRuns") or []:
        if not isinstance(entry, dict):
            continue
        try:
            try:
                baton_path = _baton_path_for(entry, report)
            except LandingRefused:
                if not entry.get("record"):
                    raise
                baton_path = _rel(entry["record"], worktree_root)
            xs_joined.append(join_xs_sizing_to_baton(worktree_root, baton_path, entry))
        except (LandingRefused, MutateAbort, LockTimeout, OSError) as exc:
            refused.append({"baton": entry.get("batonId"), "reason": str(exc)})

    minted: List[Dict[str, Any]] = []
    #: Repo-relative paths of the SOURCE batons whose replan was minted in THIS landing.
    #: Read by the `next_wave` build below — see `_without_replanned_sources`.
    replanned_sources: set[str] = set()
    for entry in wave_result.get("replan") or []:
        try:
            from coordinator_core.ops.mint_deliverable_id import mint

            slug = f"replan-{entry['batonId']}"
            deliverable_id, _ = mint(slug=slug)
            # handoff.schema.json pins ^hnd-<slug>-[0-9a-f]{6}$. Reuse the suffix the
            # minter just generated rather than inventing a second one: the two ids
            # then share a visible provenance, and there is only one random draw to
            # reason about.
            suffix = deliverable_id.rsplit("-", 1)[-1]
            source_path = _baton_path_for(entry, report)
            entry_minted = mint_replan_baton(
                worktree_root,
                source_baton_path=source_path,
                brief=entry.get("replanBrief") or entry.get("reason") or "",
                handoff_id=f"hnd-{id_slug(slug, 40)}-{suffix}",
                deliverable_id=deliverable_id,
                title=f"Replan — {entry['batonId']}",
                branch=branch,
                summary="Replan minted by a plan-blitz readiness gate; brief carries the reviewers' rationale.",
                replan_of=entry["batonId"],
            )
            # Same landing, same call: stamp the source `continued` pointing at
            # the replan just minted, so no EM step exists between "replan
            # minted" and "original superseded" — see `_continue_replanned_source`.
            continuation = _continue_replanned_source(
                worktree_root, source_path, entry_minted["handoff_id"]
            )
            entry_minted["source_continued"] = continuation.get("exit_code") == 0
            if continuation.get("exit_code") != 0:
                entry_minted["source_continue_error"] = continuation.get("error")
            minted.append(entry_minted)
            replanned_sources.add(source_path)
        except (LandingRefused, OSError, KeyError) as exc:
            refused.append({"baton": entry.get("batonId"), "reason": str(exc)})

    # Scoped to THIS run's roadmap_id, derived from the batons this wave touched, never
    # repo-wide: an unscoped read handed `next_wave` batons of an unrelated roadmap.
    run_roadmap_id = _wave_roadmap_id(wave_result, all_records)
    after = gate_v2.compute_gate_report(worktree_root, roadmap_id=run_roadmap_id)
    wave = after["waves"][0] if after["waves"] else []
    by_id = {b["id"]: b for b in after["batons"]}
    wave = _without_replanned_sources(wave, by_id, replanned_sources)
    # A gate wave may carry one id twice (a predecessor/continuation pair); `limit` and every
    # downstream count are by unique id.
    wave = list(dict.fromkeys(wave))
    # A baton whose OWN plan already landed as `implemented` is done, not a candidate.
    wave = [
        i
        for i in wave
        if ((by_id.get(i) or {}).get("plan") or {}).get("status") != "implemented"
    ]

    return {
        "trail_commit": land_trail(worktree_root, wave_result),
        "approved": approved,
        # XS batons the wave executed and this landing stamped terminal. Separate
        # from `approved` because they mean the opposite thing downstream: an
        # approval opens a dependent's PLANNING gate, a terminal stamp opens its
        # EXECUTION gate too.
        "closed": closed,
        # S-lane batons carrying a parked spec and a four-field execution stamp.
        # Reported separately from `approved` because they mean a different thing
        # downstream: an approval opens a dependent's PLANNING gate, an execution
        # stamp hands this baton to /execute-plan as a straight dispatch.
        "execution_ready": execution_ready,
        "refused": refused,
        "noop": noop,
        "minted": minted,
        # xsRuns batons joined to their sizing (handoff_id/deliverable_id/sizing_object).
        "xs_joined": xs_joined,
        # Unsized XS dispatch batons in routedElsewhere paired with an existing sizing.
        "xsLinked": xs_linked,
        # The same batons when the match was ambiguous, absent or conflicted; `basis` says which.
        "xsUnlinked": xs_unlinked,
        "pulled": pulled,
        # Repo-relative baton record path per pulled id: the landing commit's candidate
        # collector reads state/handoffs paths, and a pulled record's stamps ride that commit.
        "pulled_records": pulled_records,
        # Pulled batons on a plan-carrying route that named no plan: nothing was linked.
        "pulled_without_plan": pulled_without_plan,
        "surfaced_to_pm": [e.get("batonId") for e in wave_result.get("surfacedToPm") or []],
        "next_wave": {
            "waveIndex": (wave_result.get("waveIndex") or 0) + 1,
            "batons": [_fire_arg(by_id[i], worktree_root) for i in wave[:limit] if i in by_id],
            "remaining": max(0, len(wave) - limit),
            "counts": after["counts"],
        },
    }


#: The verdict keys a real wave result carries. A payload with none of them is not
#: an empty wave — it is the wrong object.
_VERDICT_KEYS = ("ready", "pulled", "replan", "surfacedToPm", "dispatched", "routedElsewhere", "xsRuns")

#: The ONLY routes that produce a plan document — mirrors `PLANNABLE_ROUTES` in
#: coordinator-content-repo `coordinator/workflows/plan-blitz.mjs`. Every other route is a different
#: room and carries no `planPath` by construction: `dispatch` (the wave's Dispatch phase
#: already did the work), and the `ROUTE_EXITS` set — `pm-decision`, `shape`, `roadmap`,
#: `goal-setting` — none of which gets a sizing object or a planner.
#:
#: An ALLOWLIST, deliberately. The plan-free set is open and grows whenever an exit is
#: added; the plannable set is closed and stable, so enumerating the other side is the
#: list that goes stale silently. An UNKNOWN or absent route stays on the refusing side:
#: a legacy wave result carrying no `route` must still get the baton->plan link repair
#: the `pulled` lane exists for, rather than being silently skipped.
_PLANNABLE_ROUTES = frozenset({"plan", "spec-dispatch"})

#: Routes whose exit belongs to the PM. A `ready` verdict on one of these is the
#: blitz-em resolving a PM decision, which the skill forbids in as many words ("The
#: blitz-em is an EM proxy, never a PM proxy") — so the `ready` lane REFUSES them
#: loudly rather than tolerating a missing plan. The `pulled` lane accepts them: leaving
#: such a baton where it is, is exactly the right disposition.
_PM_ONLY_ROUTES = frozenset({"pm-decision", "shape", "roadmap", "goal-setting"})


def _carries_no_plan(route: Optional[str]) -> bool:
    """True when this route produces no plan document, so `planPath` is absent by design."""
    return route is not None and route not in _PLANNABLE_ROUTES


def _unwrap_wave_result(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Accept a wave result, or the task-output envelope that wraps one. Refuse anything else.

    The harness writes a completed workflow's return value to a file as
    ``{"summary": ..., "agentCount": ..., "result": {<the wave result>}, ...}``, and
    that file is the artifact its own notification points a caller at. Handing it
    over whole is the natural mistake, not an exotic one — I made it on the first
    live landing.

    Unwrapped it is harmless. Unrefused it is not: the envelope carries none of the
    verdict keys, so every loop below iterates nothing and the landing returns
    ``approved: [], minted: [], refused: []`` — a clean, complete-looking result for
    work that was never done. That is the silent-success shape this whole module
    exists to refuse elsewhere, and it would be indistinguishable from a wave where
    the EM genuinely pulled everything.
    """
    if not isinstance(payload, dict):
        raise LandingRefused("wave_result must be an object")
    if any(key in payload for key in _VERDICT_KEYS):
        _refuse_incomplete_wave(payload)
        return payload
    inner = payload.get("result")
    if isinstance(inner, dict) and any(key in inner for key in _VERDICT_KEYS):
        # Both halves are read: the workflow writes the reason onto its own return
        # value, the harness records the agent failures onto the envelope around it,
        # and a caller passing the envelope whole must not lose the outer half.
        _refuse_incomplete_wave(inner, payload)
        return inner
    raise LandingRefused(
        "wave_result carries none of "
        + ", ".join(_VERDICT_KEYS)
        + " — this is not a plan-blitz wave result. Pass the workflow's own return "
        "value, or the task-output file's `result` field."
    )


#: Fields by which a wave result DECLARES it did not finish. Read on the wave result
#: and on the task-output envelope alike, because the harness records the agent
#: failures and the workflow records the reason, and either one alone is enough.
_INCOMPLETE_COUNT_KEYS = ("agentErrors", "erroredAgents", "failedAgents")


def _incompleteness(payload: Dict[str, Any]) -> Optional[str]:
    """Why this payload says the wave did not finish, or None when it claims nothing.

    Absence is admitted, not refused: a payload predating these fields carries none
    of them, and a check that failed closed on absence would refuse every wave result
    already on disk without a single unfinished wave among them. Only a POSITIVE
    declaration refuses.
    """
    reason = payload.get("incompleteReason")
    if isinstance(reason, str) and reason.strip():
        return reason.strip()
    if payload.get("completed") is False:
        return "the wave result declares completed: false and names no reason"
    for key in _INCOMPLETE_COUNT_KEYS:
        value = payload.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, int) and value > 0:
            return f"{key}: {value}"
        if isinstance(value, (list, tuple)) and value:
            return f"{key}: {len(value)} agent(s) errored"
    return None


def _refuse_incomplete_wave(*payloads: Dict[str, Any]) -> None:
    """Refuse a landing whose own payload says agents errored mid-wave.

    A session limit or an agent error mid-wave does not merely lose work — it
    MANUFACTURES verdicts, and they are plausible ones. Measured on
    example-market-data-repo 2026-09-11: each of wave 0's three fires had to complete
    three times before its agent set was clean, and verdicts MOVED between runs in
    the direction that matters. One baton came back `pulled` with a long, well-argued
    reason whose substance was that the integration pass had not run, then `ready`
    once it did; another's `converged` row read `skipped: no integration report to
    resolve over` and became `settled: 2, unaddressed: 0`.

    So an unfinished fire hands the driver an absence of judgment wearing the shape of
    a judgment, at exactly the moment the cheap read — lane counts — says the wave is
    done. Landing it writes that absence to disk as a verdict. The skill teaches this
    (tripwire AN-UNFINISHED-WAVE-IS-NOT-A-WAVE-THAT-OPENED-NOTHING) and the teaching
    held on the day it was measured; what it costs is driver diligence spent on every
    landing forever, which is what a mechanical check is for.

    Refused rather than downgraded to a per-baton refusal: the corruption is not
    localised to the lanes that errored. An agent that died is one whose absence
    changed a DIFFERENT baton's verdict, and nothing in the payload says which.
    """
    for payload in payloads:
        if not isinstance(payload, dict):
            continue
        reason = _incompleteness(payload)
        if reason:
            raise LandingRefused(
                f"wave result reports an unfinished wave ({reason}) — refusing to land. "
                "An unfinished fire manufactures verdicts rather than losing them: a "
                "baton whose integration pass never ran returns `pulled` with a reason "
                "that reads as judgment. Re-run the fire until its agent set is clean, "
                "then land that result."
            )


def _plan_path_from_trail(entry: Dict[str, Any], wave_result: Dict[str, Any]) -> Optional[str]:
    """The plan this baton's own planning report names, or None.

    A wave whose readiness gate returns verdict rows WITHOUT `planPath` is
    unlandable in every lane at once — measured 2026-09-11 on agent-klabauter fire 0-1:
    four verdicts, 31 agents and 2.6M tokens, all refused on the missing field,
    with the plans themselves authored and reviewed on disk. The pass that wrote
    each plan also wrote `<trailSlotDir>/<batonId>.planning-report.md` carrying
    `plan:` in its frontmatter, and the result carries `trailSlotDir`, so the
    answer the verdict dropped is recoverable from the wave's own trail rather
    than guessed at. A trail that names no plan either still refuses.
    """
    slot = wave_result.get("trailSlotDir") or wave_result.get("trailDir")
    baton_id = entry.get("batonId")
    if not slot or not baton_id:
        return None
    report = Path(str(slot).replace("\\", "/")) / f"{baton_id}.planning-report.md"
    try:
        text = report.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = re.search(r"^plan:\s*(.+)$", text, re.MULTILINE)
    if not match:
        return None
    named = match.group(1).strip().strip("\"'")
    return named or None


def _rel(path: Optional[str], worktree_root: Path) -> str:
    if not path:
        raise LandingRefused(
            "verdict carries no planPath, and no planning report in the wave's trail "
            "names one for this baton"
        )
    candidate = Path(path)
    if candidate.is_absolute():
        try:
            rel = candidate.relative_to(worktree_root).as_posix()
        except ValueError:
            raise LandingRefused(f"planPath is outside the worktree: {path}")
    else:
        rel = candidate.as_posix()
    return locate(str(worktree_root), rel)


def _baton_path_for(entry: Dict[str, Any], report: Dict[str, Any]) -> str:
    ident = entry.get("batonId")
    for baton in report["batons"]:
        if ident in (baton["id"], baton["stub_id"], baton["path"]):
            return baton["path"]
    for record in report.get("_all_records") or []:
        if ident in record["ids"] or ident == record["path"]:
            return record["path"]
    raise LandingRefused(f"no baton on disk carries id {ident!r}")


def _wave_roadmap_id(
    wave_result: Dict[str, Any], all_records: List[Dict[str, Any]]
) -> Optional[str]:
    """The single ``roadmap_id`` every baton THIS wave touched shares, or ``None`` if the wave
    names no batons, none resolve to a record, or they disagree — an ambiguous scope falls
    back to the repo-wide read rather than guess one roadmap and drop the other's batons."""
    roadmap_id_by_baton = {r["id"]: r.get("roadmap_id") for r in all_records}
    seen: set = set()
    for lane in ("ready", "pulled", "replan", "surfacedToPm"):
        for entry in wave_result.get(lane) or []:
            rid = roadmap_id_by_baton.get(entry.get("batonId"))
            if rid:
                seen.add(rid)
    if len(seen) == 1:
        return next(iter(seen))
    return None


def _without_replanned_sources(
    wave: List[str],
    by_id: Dict[str, Dict[str, Any]],
    replanned_sources: set,
) -> List[str]:
    """Drop, from the wave this landing hands back, any baton whose replan it just minted.

    A `replan` verdict mints a NEW baton and leaves the source open, so the fresh read returns
    BOTH and the next fire would spend a full plan pass on the source as well. The filter is on
    the report, not on disk: nothing is written to the source, it stays visible to the next
    gate read, and succession is deliberately left unsettled. A pair already on disk from an
    EARLIER landing is outside its reach.
    """
    if not replanned_sources:
        return wave
    return [i for i in wave if (by_id.get(i) or {}).get("path") not in replanned_sources]


def _fire_arg(baton: Dict[str, Any], worktree_root: Path) -> Dict[str, Any]:
    """One `batons[]` entry, shaped as the workflow's args contract wants.

    Emitted here so the fire arguments and the gate that produced them cannot drift.
    ``executionOpen`` is the EXECUTION gate, deliberately separate from anything
    planning-related: an XS whose blockers are planned-but-not-coded may be PLANNED here and
    must not be EXECUTED here. ``route`` is None: the v2 report carries ``sizing_objects``,
    not a resolved route.
    """
    return {
        "id": baton["id"],
        "path": (worktree_root / baton["path"]).as_posix(),
        "title": baton["title"],
        "sized": baton["sized"],
        "planPath": (
            (worktree_root / baton["plan"]["path"]).as_posix() if baton.get("plan") else None
        ),
        "executionOpen": baton["execution_gate"]["open"],
        "sizingObjects": baton.get("sizing_objects"),
        "route": None,
    }


