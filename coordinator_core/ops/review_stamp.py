"""
coordinator_core.ops.review_stamp — mint/check the plan's `review_stamp` record.

Purpose: coordinator-content-repo docs/plans/2026-09-27-review-inside-execute-plan.md, row MK1.
Binds a plan to the ONE terminal commit that carries its execute-review wave's
verdicts, so `implemented` can never be reached with no code review recorded
against the reviewed tree.

  - `mint(plan_path, repo_root, build_test_path=...)`: resolves the terminal
    commit carrying an `Inline-Review: applies <stem>` trailer whose
    integration sidecar's `plan_id` matches this plan, reads the prep,
    integration and delivery sidecars it names, and writes `review_stamp:`
    into the plan frontmatter. Refuses (raises `MintRefusal`) on a FAIL
    delivery verdict, a missing/non-pass build/test record, any unresolved
    finding, any confinement violation, any foreign claim, or zero reviewed
    files unless the exit criterion is met (`verdict.mint_refusal` owns the rule).
    Writes nothing else in the plan.
  - `mint(..., repair=True)` (CLI: `mint --repair`): EXPLICIT, never-default
    repair path for a run that landed after the review-integrator
    retirement (commit 3d44bfb122) but before step b' shipped
    `review_mint.wave_bookkeeping` -- its integration sidecar predates the
    fields `mint` reads (no `prep_sidecar`), or no sidecar resolves at all
    (a pre-fix `Inline-Review: applies None` trailer). Terminal-commit
    resolution is UNCHANGED (`_resolve_terminal_commit`, including its
    None-trailer/receipt-session fallback); repair only widens what happens
    once resolution comes up short:
      1. still tries the normal walk first;
      2. if it resolves a sidecar that lacks `prep_sidecar`, or resolves
         nothing at all, repair locates the run's session_id (the resolved
         sidecar's `lead_session_id`, else the plan's own
         `<stem>.workflow.mjs.emitted.json` receipt `session_id`), then its
         `.coordinator-local/subagent-share/<session_id>/` dir;
      3. within that dir it heuristically discovers a prep-shaped sidecar
         (carries `product_files` + `whole_diff_sidecars`) and this run's
         wave sidecars (reviewer-agent_type sidecars, excluding the prep
         sidecar, the resolved integration sidecar, and any `*.blocks.md`
         companion file), then calls
         `review_mint.wave_bookkeeping.bookkeep_wave` over them to build a
         fresh bookkeeping record in the same shape `mint` already reads;
      4. mints against that record exactly as it would a normal one -- the
         same refusal predicates apply unchanged (FAIL delivery, non-pass
         build/test, unresolved findings, confinement violations, foreign
         claims, zero reviewed files unless the exit criterion is met --
         `verdict.mint_refusal`), plus a repair-specific refusal when
         no prep sidecar or zero wave sidecars are discoverable.
    A run whose sidecar already carries `prep_sidecar` is unaffected by
    `--repair` -- it takes the normal path even with the flag set.
  - `accept(plan_path, repo_root, pm_utterance=..., pm_utterance_ref=...)`: resolves exactly as
    `mint`; when the verdict gate refuses, writes `review_stamp_acceptance:` (a top-level key,
    bound to the stamp's terminal) and the stamp in one write. `criterion_refusal` honours an
    acceptance of the criterion gate while the stamp's terminal still equals the bound one.
  - `mint_receipt(record_path, repo_root, resolved=...)`: the same stamp, assembled
    by the same `_assemble_stamp`, written onto a mise inventory record (`run_id`
    frontmatter, never the spine). No criterion block, no trailer-walk or repair
    path: `resolved` is required.
  - `check(plan_path, repo_root, supersession=...)`: returns `None` when the
    existing stamp is still valid, or a one-line refusal string. Tree
    equality and ancestry are always checked; the supersession check (a
    later commit touching a spine `scope:` path) runs only when asked —
    `/workstream-complete` (MK2) never re-runs it, since a shared tree can
    legitimately touch the same file in a later, unrelated plan.

Zero git spawns in `mint` beyond the one commit-trailer walk plus one `%T`
read. `check` makes at most four spawns, all argv-only:
  - `git log -1 --format=%T <terminal>` (tree equality)
  - `git merge-base --is-ancestor <terminal> HEAD` (ancestry)
  - `git log --format=%H <terminal>..HEAD -- <writes>` (supersession, only
    when `supersession=True`)
  - `git diff --quiet -w --ignore-blank-lines <terminal> HEAD -- <writes>` (only
    when that log is non-empty: a whitespace-only delta does not block)

Negative-spec:
  - `--override-reason` does not reach this refusal anywhere it is wired
    (plan_status_transition._stamp_implemented, close_out_and_stamp) — the
    same standing as `_refuse_if_live_foreign_holder`.
  - Never restates the product-file exclusion rule anywhere else:
    `PRODUCT_FILE_EXCLUDED_PREFIXES` is its one home.

Spec backlink: docs/plans/2026-09-27-review-inside-execute-plan.md § Design,
row MK1.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from coordinator_core.frontmatter.primitives import (
    rebuild,
    read_fm_field_unquoted,
    split_frontmatter,
)
from coordinator_core.git.literal_pathspec import git_pathspec
from coordinator_core.git.run import run_git
from coordinator_core.completion_receipts.verdict import (
    with_body_prep_fields,
    effective_test_verdict,
    mint_refusal,
    superseding_delivery,
)
from coordinator_core.session.claimed_write import replace_text
from coordinator_core.session.record_homes import home_dir


#: The product-file rule's one home. A diff line touching only these prefixes
#: is bookkeeping, never product code — prep's `product_files` and the
#: delivery verifier both cite this constant, never restate it.
PRODUCT_FILE_EXCLUDED_PREFIXES = (
    "state/",
    "archive/",
    "tasks/",
    "cross-repo/",
    "docs/plans/",
    "docs/research/",
    ".coordinator-local/",
)

#: Bound on the commit-trailer walk `mint` runs looking for this plan's
#: terminal commit. A plan whose terminal sits further back than this is a
#: known miss — cheap direction, mirrors guard_terminal_review's own bound.
_COMMIT_WALK_BOUND = 500

_APPLIES_RE = re.compile(r"^applies\s+(\S+)")
_BODY_INLINE_REVIEW_RE = re.compile(r"^Inline-Review:\s*(.+?)\s*$")

_FIELD_SEP = "\x1f"
_MULTI_SEP = "\x1e"
_HEADER_SENTINEL = "\x02"


#: The ISO instant this op is published to agent-klabauter. A plan is
#: "subject" (must carry a valid review_stamp to reach `implemented`) only
#: when authorized/created strictly after this instant — see
#: `is_subject_plan`. DELETE-WHEN: never (this is a permanent historical
#: cutoff, not a rolling window).
_REVIEW_STAMP_CUTOFF = "2026-09-28T00:00:00Z"

#: The slate's own delivery is exempt — its plans predate the stamp op by
#: construction and cannot have minted one. DELETE-WHEN: this deliverable
#: closes (dlv-coordinator-agent-klabauter-restructure-to-beat-v-9a5ca9).
_SLATE_EXEMPT_DELIVERABLE = "dlv-coordinator-agent-klabauter-restructure-to-beat-v-9a5ca9"


def is_subject_plan(fm_data: Dict[str, Any]) -> bool:
    """True when `fm_data` (a parsed plan frontmatter mapping) must carry a
    valid `review_stamp` to reach `implemented` — approved strictly after
    `_REVIEW_STAMP_CUTOFF`, per the EM ruling in § Contract. The slate's own
    delivery is never subject."""
    if fm_data.get("deliverable_id") == _SLATE_EXEMPT_DELIVERABLE:
        return False
    auth_at = fm_data.get("execution_authorized_at")
    if isinstance(auth_at, str) and auth_at:
        return auth_at > _REVIEW_STAMP_CUTOFF
    created = fm_data.get("created")
    if created:
        return str(created) > _REVIEW_STAMP_CUTOFF[:10]
    return False


def subject_refusal(plan_path: Path, repo_root: Path, fm_text: str) -> Optional[str]:
    """The one `implemented` gate both stamping paths call: `None` when the plan
    is not subject or its stamp verifies (supersession on), else the refusal."""
    try:
        fm_data = yaml.safe_load(fm_text) or {}
    except yaml.YAMLError:
        fm_data = {}
    if not (isinstance(fm_data, dict) and is_subject_plan(fm_data)):
        return None
    return check(plan_path, repo_root, supersession=True)


class MintRefusal(Exception):
    """Raised by `mint` when the stamp cannot be assembled. Message is the
    one-line refusal, guard-messaging register."""


class _GitUnavailable(Exception):
    pass


def _run_git(args: List[str], cwd: str) -> str:
    result = run_git(args, cwd=cwd)
    if result.timed_out:
        raise _GitUnavailable("git timed out")
    if result.returncode != 0:
        raise _GitUnavailable(result.stderr.strip() or "git command failed")
    return result.stdout


def is_product_path(path: str) -> bool:
    """True when the repo-relative POSIX `path` is outside every `PRODUCT_FILE_EXCLUDED_PREFIXES`
    prefix: the one product-file rule prep, the review floor and the stored-reply match read."""
    return not path.replace("\\", "/").removeprefix("./").startswith(PRODUCT_FILE_EXCLUDED_PREFIXES)


def product_files(diff_path: Path) -> List[str]:
    """The product (non-bookkeeping) files named in a unified diff at
    `diff_path` — one home for the product-file rule (§ module docstring).
    Reads `+++ b/<path>` / `--- a/<path>` lines; a path under any
    `PRODUCT_FILE_EXCLUDED_PREFIXES` prefix is excluded."""
    if not diff_path.exists():
        return []
    text = diff_path.read_text(encoding="utf-8", errors="replace")
    files: List[str] = []
    seen = set()
    for line in text.splitlines():
        if line.startswith("+++ b/") or line.startswith("--- a/"):
            path = line.split("\t", 1)[0][6:]
            if path in ("dev/null",) or path in seen:
                continue
            seen.add(path)
            if is_product_path(path):
                files.append(path)
    return files


def _load_sidecar(path: Path, *, prep: bool = False) -> Optional[Dict[str, Any]]:
    """Frontmatter of the sidecar. `prep=True` also lifts a body-form `product_files` count and
    `run_base_sha` into the mapping when the frontmatter has none (the test-runner writes it in prose)."""
    if not path.exists():
        return None
    text = path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
    split = split_frontmatter(text)
    if split is None:
        return None
    try:
        data = yaml.safe_load(split.fm_text) or {}
    except yaml.YAMLError:
        return None
    if not isinstance(data, dict):
        return None
    return with_body_prep_fields(data, text) if prep else data


def _find_sidecar_by_stem(repo_root: Path, stem: str, session_id: Optional[str] = None) -> Optional[Path]:
    share_root = repo_root / ".coordinator-local" / "subagent-share"
    if not share_root.exists():
        return None
    # A bookkeeping stem is plan-scoped, so each re-run writes the same name under its own
    # session dir; the anchor commit's Session-Id trailer names the run that wrote its record.
    matches = sorted(share_root.glob(f"**/{stem}.md"))
    if session_id and len(matches) > 1:
        own = share_root / session_id / f"{stem}.md"
        if own in matches:
            return own
    return matches[0] if matches else None


def _read_plan_frontmatter(plan_path: Path):
    text = plan_path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
    split = split_frontmatter(text)
    if split is None:
        raise MintRefusal(f"review-stamp: no parseable YAML frontmatter in {plan_path}")
    return text, split


def _receipt_session_id(plan_path: Path) -> Optional[str]:
    """The `session_id` recorded in `<plan-stem>.workflow.mjs.emitted.json`,
    the emit receipt `archive_plans._FIRE_SCRIPT_SUFFIXES` names as living
    beside the plan (dispatch_emit/op.py's one producer). `None` on any
    absence/parse failure -- this is a best-effort fallback identity, never
    a hard requirement."""
    receipt_path = plan_path.with_name(plan_path.stem + ".workflow.mjs.emitted.json")
    if not receipt_path.exists():
        return None
    try:
        import json

        data = json.loads(receipt_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return None
    session_id = data.get("session_id") if isinstance(data, dict) else None
    return session_id if isinstance(session_id, str) and session_id else None


def _prep_record(repo_root: Path, integration_data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    prep = integration_data.get("prep")
    if not isinstance(prep, dict):
        prep_rel = integration_data.get("prep_sidecar")
        prep = _load_sidecar(repo_root / prep_rel, prep=True) if prep_rel else None
    return prep if isinstance(prep, dict) else None


def _reviewed_file_count(repo_root: Path, integration_data: Dict[str, Any]) -> Optional[int]:
    """Product files the run's prep recorded; `None` when no prep record is readable."""
    prep = _prep_record(repo_root, integration_data)
    return None if prep is None else _count(prep.get("product_files"))


_PROCESS_SUBJECT_SUFFIX = " (process files)"  # mirrors ceremony.commit_v2._PROCESS_SUBJECT_SUFFIX


def _based_at(repo_root: Path, integration_data: Dict[str, Any], sha: str) -> bool:
    """True when the run's recorded `run_base_sha` prefix-matches `sha` (>= 7 chars), or `sha` is
    the process-files half commit landed directly on that base (a split commit copies the
    Inline-Review trailer onto both halves, so the older run's newest trailer carrier is the half)."""
    prep = _prep_record(repo_root, integration_data)
    base = str((prep or {}).get("run_base_sha") or "").strip().lower()
    sha = sha.lower()
    if len(base) < 7 or len(sha) < 7:
        return False
    if sha.startswith(base) or base.startswith(sha):
        return True
    try:
        parent = _run_git(["rev-parse", "--verify", "-q", f"{sha}^"], cwd=str(repo_root)).strip().lower()
        subject = _run_git(["log", "-1", "--format=%s", sha], cwd=str(repo_root)).strip()
    except _GitUnavailable:
        return False
    return subject.endswith(_PROCESS_SUBJECT_SUFFIX) and (parent.startswith(base) or base.startswith(parent))


def _delivery_verdict(integration_data: Dict[str, Any]) -> Optional[str]:
    delivery = integration_data.get("delivery")
    return delivery.get("verdict") if isinstance(delivery, dict) else None


_NO_TERMINAL_COMMIT = "review-stamp: no terminal commit found"


def _carries_stamp(fm_text: str) -> bool:
    try:
        data = yaml.safe_load(fm_text) or {}
    except yaml.YAMLError:
        return True
    return isinstance(data, dict) and data.get("review_stamp") is not None


def _not_coded_rows(plan_path: Path) -> List[str]:
    """Ids of the non-deferred spine rows whose canonical disposition is neither `coded` nor a
    resolved deferral (spun off, backlogged, wont_do, voided), less the EM-discharged and
    foreign-landed rows (`drop_em_discharged`); empty for a plan with no readable spine."""
    from coordinator_core.frontmatter.body_blocks import LocateStatus
    from coordinator_core.ops.dispatch_emit.spine_read import (
        NON_DISPATCHABLE_DISPOSITIONS,
        drop_em_discharged,
        load_rows_memo,
        with_canonical_disposition,
    )

    text = plan_path.read_text(encoding="utf-8", errors="replace")
    located = load_rows_memo(text)
    if located.status is not LocateStatus.LOCATED:
        return []
    open_ids = []
    for raw in map(with_canonical_disposition, located.rows):
        if not isinstance(raw, dict) or raw.get("deferred") is True or raw.get("deferred_until"):
            continue
        if raw.get("disposition") not in NON_DISPATCHABLE_DISPOSITIONS:
            open_ids.append(str(raw.get("id")))
    return drop_em_discharged(plan_path, text, located.rows, open_ids)


def _mint_judge_only(
    plan_path: Path,
    repo_root: Path,
    split: Any,
    plan_id: str,
    build_test_path: Optional[str],
    no_trailer: MintRefusal,
) -> Dict[str, Any]:
    """Mint the stamp of a plan no run record covers (hand-coded rows, a halted run finished by hand).

    The only evidence is the newest `criterion-rejudge` record bound to the plan, which
    `reverify-delivery record` writes from the judge's task output. Predicates, all required:
    the record is `met` with an observation; it was judged at HEAD or an ancestor; every
    `_not_coded_rows` names no row; the register gate passes; `--build-test`, when given, passes.
    The stamp carries no `delivery` block: no delivery verifier ran. Reads nothing from a parameter."""
    route = (
        f"; for a hand-worked plan: emit-dispatch-workflow --plan {_rel_or_abs(plan_path, repo_root)} "
        "--rejudge --out <x>.workflow.mjs, fire it, reverify-delivery record --result-json <task output>, "
        "then mint again"
    )
    from datetime import datetime, timezone

    from coordinator_core.ops.dispatch_emit.verdict_supersession import latest_criterion_record

    record = latest_criterion_record(repo_root, plan_id, datetime.min.replace(tzinfo=timezone.utc))
    if record is None:
        raise MintRefusal(str(no_trailer) + route)
    rel = record["record_path"]
    criterion = record.get("criterion") if isinstance(record.get("criterion"), dict) else {}
    status = criterion.get("status")
    if status != "met":
        raise MintRefusal(f"review-stamp: refusing to mint: newest judge result {rel} is {status}, not met")
    observation = str(criterion.get("observation") or "").strip()
    if not observation:
        raise MintRefusal(f"review-stamp: refusing to mint: judge result {rel} records no observation")
    head = str(record.get("head_sha") or "")
    if not head:
        raise MintRefusal(f"review-stamp: refusing to mint: judge result {rel} records no head_sha")
    result = run_git(["merge-base", "--is-ancestor", head, "HEAD"], cwd=str(repo_root))
    if result.timed_out or result.returncode != 0:
        raise MintRefusal(
            f"review-stamp: refusing to mint: judge result {rel} was judged at {head}, "
            "which is not HEAD or an ancestor of it; re-judge at HEAD"
        )
    open_rows = _not_coded_rows(plan_path)
    if open_rows:
        raise MintRefusal(f"review-stamp: refusing to mint: spine rows not coded: {', '.join(open_rows)}")

    from coordinator_core.ops.dispatch_emit.register_gate import register_gate, register_writeback

    try:
        plan_rel = Path(plan_path).resolve().relative_to(Path(repo_root).resolve()).as_posix()
    except ValueError:
        raise MintRefusal(f"review-stamp: {plan_path} is outside {repo_root}; register gate cannot run") from None
    judged = {"criterion": dict(criterion)}
    gap = register_gate(repo_root, plan_rel, judged)
    if gap is not None:
        raise MintRefusal(f"review-stamp: refusing to mint: judge result {rel}: {gap}")

    build_test_data: Dict[str, Any] = {}
    build_test_sidecar = None
    if build_test_path:
        loaded = _load_sidecar(Path(build_test_path))
        if loaded is None:
            raise MintRefusal(f"review-stamp: no build/test record at {build_test_path}")
        if effective_test_verdict(loaded) != "pass":
            raise MintRefusal(f"review-stamp: refusing to mint: build/test verdict at {build_test_path} is not pass")
        build_test_data = loaded
        build_test_sidecar = str(build_test_path).replace("\\", "/")
    stamp = _assemble_stamp(
        repo_root,
        terminal_sha=head,
        terminal_tree_sha=None,
        run_base_sha=record.get("run_base_sha"),
        integration_path=repo_root / rel,
        integration_data={},
        prep_data={},
        slices=0,
        delivery_verdict=None,
        tests_status="pass" if build_test_path else "not_run",
        build_test_data=build_test_data,
        build_test_sidecar=build_test_sidecar,
        criterion_block={"status": "met", "observation": observation, "sidecar": rel},
        with_delivery=False,
    )
    written = register_writeback(repo_root, plan_rel, judged, head, verdict_ref=rel)
    if "register_writeback_error" in written:
        raise MintRefusal(f"review-stamp: refusing to mint: register write-back failed: {written['register_writeback_error']}")
    _write_stamp(plan_path, split, stamp)
    return stamp


def _resolve_terminal_commit(
    repo_root: Path, plan_id: str, plan_path: Optional[Path] = None, *, repair: bool = False
):
    """Newest-first walk of `_COMMIT_WALK_BOUND` commits, looking for an
    `Inline-Review: applies <stem>` trailer whose integration sidecar's
    frontmatter `plan_id` equals this plan's. One git spawn.

    Repair-path fallback (example-retrieval-repo cc6525cf0, plan pln-mcp-index-start-
    takes-a-verb-a-1fb99b): a commit already landed by the pre-fix engine
    carries a sidecar with NO `plan_id` at all (the bug this fallback
    exists to route around, § module docstring `mint`). When `plan_path` is
    supplied, a candidate sidecar missing `plan_id` is still accepted if its
    `lead_session_id` (or legacy `dispatched_by`) matches the `session_id`
    the plan's own `<stem>.workflow.mjs.emitted.json` emit receipt recorded
    -- the receipt is written by the SAME run that dispatched the sidecar,
    so a session-id join is as strong an identity claim as `plan_id` itself
    for a pre-fix commit. Narrow: only fires when the sidecar's `plan_id` is
    absent (never overrides a *mismatched* `plan_id`), and only when a
    receipt with a `session_id` exists.

    Returns (commit_sha, integration_sidecar_path, integration_data) or
    raises MintRefusal."""
    # The body (%B) rides after the header line: a commit whose Inline-Review line
    # landed outside git's trailer block (a non-trailer line in the same paragraph)
    # still carries the anchor, and the trailer field alone would miss it.
    fmt = f"{_HEADER_SENTINEL}%H{_FIELD_SEP}%(trailers:key=Session-Id,valueonly=true,unfold=true,separator={_MULTI_SEP}){_FIELD_SEP}%(trailers:key=Inline-Review,valueonly=true,unfold=true,separator={_MULTI_SEP})%n%B"
    try:
        out = _run_git(
            ["log", "--no-merges", f"-{_COMMIT_WALK_BOUND}", f"--pretty=format:{fmt}"],
            cwd=str(repo_root),
        )
    except _GitUnavailable as exc:
        raise MintRefusal(f"review-stamp: git log failed: {exc}") from exc

    receipt_session_id = _receipt_session_id(plan_path) if plan_path is not None else None
    share_root = repo_root / ".coordinator-local" / "subagent-share"
    receipt_share_dir_exists = bool(
        repair and receipt_session_id and (share_root / receipt_session_id).is_dir()
    )
    repair_candidate_sha: Optional[str] = None
    empty_match = None

    for record in out.split(_HEADER_SENTINEL)[1:]:
        header, _, body = record.partition("\n")
        sha, _, rest = header.partition(_FIELD_SEP)
        commit_session, _, trailer_field = rest.partition(_FIELD_SEP)
        commit_session = commit_session.strip()
        anchors = [t for t in trailer_field.split(_MULTI_SEP) if t]
        anchors += [
            m.group(1)
            for m in map(_BODY_INLINE_REVIEW_RE.match, body.splitlines())
            if m and m.group(1) not in anchors
        ]
        for trailer in anchors:
            m = _APPLIES_RE.match(trailer.strip())
            if not m:
                continue
            stem = m.group(1)
            if receipt_share_dir_exists and repair_candidate_sha is None:
                # Repair-only, weakest fallback: a trailer whose stem names no
                # readable sidecar at all (the example-retrieval-repo cc6525cf0 shape,
                # literally `applies None`). Newest-first walk, so the FIRST
                # such commit seen is the newest one -- accepted only when the
                # plan's own emit-receipt session has a real subagent-share
                # dir, i.e. some evidence a run actually happened for it.
                repair_candidate_sha = sha
            sidecar_path = _find_sidecar_by_stem(repo_root, stem, commit_session)
            if sidecar_path is None:
                continue
            data = _load_sidecar(sidecar_path)
            if data is None:
                continue
            sidecar_plan_id = data.get("plan_id")
            matched = str(sidecar_plan_id or "") == plan_id
            if not matched and not sidecar_plan_id and receipt_session_id:
                sidecar_session_id = data.get("lead_session_id") or data.get("dispatched_by")
                matched = bool(sidecar_session_id) and sidecar_session_id == receipt_session_id
            if not matched:
                continue
            if _reviewed_file_count(repo_root, data) == 0:
                # An evidence-only run reviews no product hunk; an older trailer may cover the real diff.
                if empty_match is None:
                    empty_match = (sha, sidecar_path, data)
                continue
            # ...unless that older trailer FAILed delivery: then the newer zero-file run is the
            # verify-only re-run that supersedes it.
            if empty_match is not None and (
                _delivery_verdict(data) == "FAIL" or _based_at(repo_root, empty_match[2], sha)
            ):
                return empty_match
            return sha, sidecar_path, data
    if empty_match is not None:
        return empty_match
    if repair and repair_candidate_sha is not None:
        return repair_candidate_sha, None, {}
    raise MintRefusal(
        f"{_NO_TERMINAL_COMMIT} within {_COMMIT_WALK_BOUND} commits carrying "
        f"an Inline-Review trailer whose integration sidecar's plan_id equals {plan_id!r} "
        "(and, for a pre-fix None-trailer commit, no sidecar's lead_session_id matched the "
        "plan's own emit receipt session_id either)"
    )


#: Repair-only heuristic (§ module docstring `mint(..., repair=True)`): a
#: sidecar carrying both fields is shaped like a prep sidecar even with no
#: `prep_sidecar:` pointer anywhere left to follow it by.
_PREP_SHAPE_FIELDS = ("product_files", "whole_diff_sidecars")


def _repair_discover_prep_sidecar(share_dir: Path) -> Optional[Path]:
    for path in sorted(share_dir.glob("*.md")):
        if path.name.endswith(".blocks.md"):
            continue
        data = _load_sidecar(path)
        if data and all(field in data for field in _PREP_SHAPE_FIELDS):
            return path
        # The test-runner's real prep carries product_files in its body and no whole_diff_sidecars.
        if data is not None and "product_files" not in data and "review" not in str(data.get("agent_type") or ""):
            if _load_sidecar(path, prep=True).get("product_files") is not None:
                return path
    return None


def _repair_discover_wave_sidecars(share_dir: Path, exclude: set) -> List[Path]:
    """Reviewer-shaped sidecars under `share_dir`, oldest-name-first,
    excluding `exclude` (the prep sidecar and, when one resolved, the
    integration sidecar) and any `*.blocks.md` companion file. Repair-only
    heuristic -- see `_repair_discover_prep_sidecar`."""
    waves: List[Path] = []
    for path in sorted(share_dir.glob("*.md")):
        if path.name.endswith(".blocks.md") or path in exclude:
            continue
        data = _load_sidecar(path)
        if data is None:
            continue
        agent_type = str(data.get("agent_type") or "")
        if "review" not in agent_type:
            continue
        waves.append(path)
    return waves


def _repair_build_bookkeeping_record(
    repo_root: Path,
    plan_id: str,
    integration_path: Optional[Path],
    integration_data: Dict[str, Any],
    plan_path: Path,
    terminal_sha: str,
) -> tuple[Path, Dict[str, Any]]:
    """`--repair`'s core: assemble a bookkeeping record shaped exactly like
    `mint`'s normal read, via `review_mint.wave_bookkeeping.bookkeep_wave`
    over this run's wave sidecars, with the paths `terminal_sha` changed as
    the run diff. Raises `MintRefusal` when the session_id, its
    subagent-share dir, a prep-shaped sidecar, any wave sidecar or the
    commit's changed paths cannot be discovered."""
    session_id = (
        integration_data.get("lead_session_id")
        or integration_data.get("dispatched_by")
        or _receipt_session_id(plan_path)
    )
    if not session_id:
        raise MintRefusal(
            "review-stamp: --repair could not determine a session_id to locate wave sidecars "
            "(no lead_session_id/dispatched_by on the resolved sidecar and no emit receipt)"
        )
    share_dir = repo_root / ".coordinator-local" / "subagent-share" / session_id
    if not share_dir.is_dir():
        raise MintRefusal(f"review-stamp: --repair found no subagent-share dir for session {session_id!r}")

    prep_path = _repair_discover_prep_sidecar(share_dir)
    if prep_path is None:
        raise MintRefusal(
            f"review-stamp: --repair could not locate a prep-shaped sidecar under {share_dir}; "
            "produce one with coordinator:test-runner execute-review prep"
        )
    prep_rel = str(prep_path.relative_to(repo_root)).replace("\\", "/")

    exclude = {prep_path}
    if integration_path is not None:
        exclude.add(integration_path)
    wave_paths = _repair_discover_wave_sidecars(share_dir, exclude)
    if not wave_paths:
        raise MintRefusal(f"review-stamp: --repair found no wave sidecars under {share_dir}")

    from coordinator_core.ops.review_mint.wave_bookkeeping import bookkeep_wave, review_wave_bookkeeping_stem

    record_stem = review_wave_bookkeeping_stem(plan_id, session_id) + ".repair"
    try:
        changed = _run_git(
            ["diff-tree", "-r", "--root", "--no-commit-id", "--no-renames", "--name-only", "-z", terminal_sha],
            cwd=str(repo_root),
        )
    except _GitUnavailable as exc:
        raise MintRefusal(f"review-stamp: --repair could not read {terminal_sha}'s changed paths: {exc}") from exc
    record = bookkeep_wave(
        wave_paths,
        repo_root=repo_root,
        session_id=session_id,
        plan_id=plan_id,
        prep_sidecar=prep_rel,
        record_stem=record_stem,
        run_diff=list(filter(None, changed.split("\0"))),
    )
    return Path(record["sidecar_path"]), record


def _count(value: Any) -> int:
    """A count that arrives either as the number itself (a stage return) or
    as the list it counts (a legacy sidecar)."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    return len(value) if isinstance(value, (list, tuple)) else 0


def _committed_prep(
    repo_root: Path, integration_path: Optional[Path], prep_data: Dict[str, Any], terminal_sha: Optional[str]
) -> Dict[str, Any]:
    """`prep_data`, or on a zero-file prep the run's engine `review.prep` record measured
    `run_base_sha..terminal_sha` over its own reviewed files.

    A relayed prep can lose `product_files` and `slices[].files`; the engine's stored reply is the
    truth. Returns `prep_data` unchanged (no read) when it already counts a file, when there is no
    run record or terminal sha, or when no single engine record matches. The committed range is
    restricted to the record's files (peers commit inside the range) and excludes
    `PRODUCT_FILE_EXCLUDED_PREFIXES`; an empty result stays empty, so `mint_refusal` still refuses."""
    if integration_path is None or not terminal_sha:
        return prep_data
    if max(_count(prep_data.get("slice_files")), _count(prep_data.get("product_files"))) > 0:
        return prep_data
    from coordinator_core.ops import review_prep
    from coordinator_core.ops.dispatch_emit.ask_fanout_contract import recorded_run_base

    run_key = integration_path.stem.removesuffix(".review-wave-bookkeeping")
    base = prep_data.get("run_base_sha")
    if not (isinstance(base, str) and base):
        base = recorded_run_base(repo_root, run_key)
    reply = review_prep.stored_reply_for_run(repo_root, integration_path.parent.name, base, run_key=run_key)
    if reply is None:
        return prep_data
    block = review_prep.prep_block(reply)
    prep = {**prep_data, **block}
    prep["run_base_sha"] = block["run_base_sha"] or base
    if prep_data.get("foreign_claims"):
        prep["foreign_claims"] = prep_data["foreign_claims"]
    reviewed = [f for f in block["slice_files"] if not f.startswith(PRODUCT_FILE_EXCLUDED_PREFIXES)]
    if not (prep["run_base_sha"] and reviewed):
        return {**prep, "slice_files": [], "product_files": 0}
    try:
        out = _run_git(
            ["diff", "--name-only", "-z", f"{prep['run_base_sha']}..{terminal_sha}", "--"]
            + [git_pathspec(f) for f in reviewed],
            cwd=str(repo_root),
        )
    except _GitUnavailable:
        return prep
    changed = set(filter(None, out.split("\0")))
    files = [f for f in reviewed if f in changed]
    return {**prep, "slice_files": files, "product_files": len(files), "basis": "range"}


def _drop_review_stamp_block(fm_text: str, key: str = "review_stamp") -> str:
    """`fm_text` without any top-level `<key>:` block (the key line and its indented body)."""
    kept: list[str] = []
    skipping = False
    for line in fm_text.split("\n"):
        if line.startswith(f"{key}:"):
            skipping = True
            continue
        if skipping and (not line.strip() or line[0] in " \t"):
            continue
        skipping = False
        kept.append(line)
    return "\n".join(kept)


def _block_lines(key: str, value: Dict[str, Any]) -> str:
    """`value` as a top-level `<key>:` frontmatter block, built by hand rather than routed
    through insert_fm_field_raw's single-line contract."""
    raw_yaml = yaml.safe_dump({key: value}, default_flow_style=False, sort_keys=False).strip()
    return f"{key}:\n" + "\n".join(f"  {ln}" for ln in raw_yaml.splitlines()[1:]) + "\n"


def _write_stamp(
    plan_path: Path, split: Any, stamp: Dict[str, Any], *, acceptance: Optional[Dict[str, Any]] = None
) -> None:
    """Replace `plan_path`'s `review_stamp:` block with `stamp` (and, when given, its
    `review_stamp_acceptance:` block) in one write, changing nothing else."""
    new_fm = _drop_review_stamp_block(split.fm_text).rstrip() + "\n" + _block_lines("review_stamp", stamp)
    if acceptance is not None:
        new_fm = (
            _drop_review_stamp_block(new_fm, "review_stamp_acceptance").rstrip()
            + "\n"
            + _block_lines("review_stamp_acceptance", acceptance)
        )
    replace_text(plan_path, rebuild(split, new_fm))


_RUN_REPORT_LIFECYCLE = frozenset({"open", "dispatched", "in_flight", "complete", "blocked", "thrashing"})


def _rel_or_abs(path: Any, root: Path) -> str:
    """`path` repo-relative when it sits under `root`, else as given: a remedy names the real file."""
    try:
        return Path(path).resolve().relative_to(root.resolve()).as_posix()
    except (TypeError, ValueError, OSError):
        return str(path)


@dataclass
class _Resolved:
    """What `mint` and `accept` share: the structural resolution and the verdict gate's answer.
    `gate_refusal` is `mint_refusal`'s message (None: the stamp mints); `attestation_refusal`
    is the unattested-indeterminate-criterion message `mint` raises ahead of it.
    `judge_only_stamp` is set when the judge-only path already wrote the stamp."""

    plan_path: Path = None  # type: ignore[assignment]
    repo_root: Path = None  # type: ignore[assignment]
    split: Any = None
    plan_id: str = ""
    terminal_sha: str = ""
    terminal_tree_sha: Optional[str] = None
    run_base_sha: Any = None
    integration_path: Optional[Path] = None
    integration_data: Dict[str, Any] = field(default_factory=dict)
    prep_data: Dict[str, Any] = field(default_factory=dict)
    slices: int = 0
    delivery_verdict: Any = None
    tests_status: str = ""
    build_test_data: Dict[str, Any] = field(default_factory=dict)
    build_test_sidecar: Any = None
    criterion_block: Optional[Dict[str, Any]] = None
    gate_refusal: Optional[str] = None
    attestation_refusal: Optional[str] = None
    judge_only_stamp: Optional[Dict[str, Any]] = None
    zero_claim_basis: bool = False


_ALREADY_MET = "criterion already met"


def _replacement_of(repo_root: Path, record_path: Path, plan_id: str) -> Optional[str]:
    """The last superseding-review record in the `supersedes` chain replacing `record_path` for
    `plan_id` (repo-relative), else None. A `supersedes` holding a commit id matches no path."""
    from coordinator_core.ops.dispatch_emit.verdict_supersession import repo_rel

    replaced_by: Dict[str, str] = {}
    for path in sorted(Path(home_dir(str(repo_root), "superseding-reviews")).glob("*/*.md")):
        data = _load_sidecar(path)
        if not data or data.get("kind") != "superseding-review" or str(data.get("plan_id") or "") != plan_id:
            continue
        earlier = data.get("supersedes")
        if isinstance(earlier, str) and earlier:
            replaced_by[earlier] = repo_rel(repo_root, path)
    current = repo_rel(repo_root, record_path)
    seen = {current}
    last = None
    while current in replaced_by and replaced_by[current] not in seen:
        current = last = replaced_by[current]
        seen.add(current)
    return last


def _resolve_mint(
    plan_path: Path,
    repo_root: Path,
    *,
    build_test_path: Optional[str],
    repair: bool = False,
    resolved: Optional[tuple] = None,
    superseding_record: Optional[Path] = None,
    criterion_open_ok: bool = False,
    terminal_tree_sha: Optional[str] = None,
    judge_only_ok: bool = True,
) -> _Resolved:
    """Resolve the terminal commit, prep, delivery, build/test and criterion for `plan_path`
    and run the verdict gate over them. Raises `MintRefusal` on a structural gap; a verdict
    refusal is returned on the result, never raised. Writes nothing."""
    if not repo_root.exists():
        raise MintRefusal(f"review-stamp: repo root does not exist: {repo_root}")

    text, split = _read_plan_frontmatter(plan_path)
    plan_id = read_fm_field_unquoted(split.fm_text, "plan_id")
    if not plan_id:
        raise MintRefusal(f"review-stamp: refusing to mint: {plan_path} carries no plan_id")

    if superseding_record is not None:
        record_path = superseding_record if superseding_record.is_absolute() else repo_root / superseding_record
        record = _load_sidecar(record_path)
        if record is None:
            raise MintRefusal(f"review-stamp: could not read superseding record {record_path}")
        if record.get("kind") != "superseding-review":
            real = sorted(Path(home_dir(str(repo_root), "superseding-reviews")).glob(f"*/{record_path.stem}.md"))
            hint = (
                f"the record with this stem is {real[-1].relative_to(repo_root).as_posix()}"
                if real
                else "write one with op review_mint.record_superseding_review"
            )
            raise MintRefusal(f"review-stamp: {record_path} is not a superseding-review record; {hint}")
        if str(record.get("plan_id") or "") != plan_id:
            raise MintRefusal(
                f"review-stamp: superseding record plan_id {record.get('plan_id')!r} does not match {plan_id!r}"
            )
        replacement = _replacement_of(repo_root, record_path, plan_id)
        if replacement is not None:
            raise MintRefusal(
                f"review-stamp: superseding record {record_path} was replaced; mint against {replacement}"
            )
        commit_range = record.get("commit_range")
        head = commit_range.get("head") if isinstance(commit_range, dict) else None
        if not head:
            raise MintRefusal(f"review-stamp: superseding record {record_path} carries no commit_range.head")
        resolved = (str(head), record_path, record)

    # A caller that just landed the terminal commit owns terminal_sha: a re-verify of an
    # earlier run record at an older head must not pull the stamp back behind it.
    landed_here = resolved is not None and superseding_record is None
    if resolved is not None:
        terminal_sha, integration_path, integration_data = resolved
    else:
        try:
            terminal_sha, integration_path, integration_data = _resolve_terminal_commit(
                repo_root, plan_id, plan_path, repair=repair
            )
        except MintRefusal as no_trailer:
            if (
                not judge_only_ok
                or repair
                or not str(no_trailer).startswith(_NO_TERMINAL_COMMIT)
                or _carries_stamp(split.fm_text)
            ):
                raise
            return _Resolved(
                judge_only_stamp=_mint_judge_only(plan_path, repo_root, split, plan_id, build_test_path, no_trailer)
            )

    prep_data = integration_data.get("prep")
    if not isinstance(prep_data, dict):
        prep_rel = integration_data.get("prep_sidecar")
        if not prep_rel:
            if not repair:
                if integration_path is None:
                    raise MintRefusal(
                        f"review-stamp: refusing to mint: no terminal commit resolved for plan_id {plan_id!r}"
                    )
                raise MintRefusal(
                    f"review-stamp: integration sidecar {integration_path} carries no prep_sidecar; "
                    "rerun with mint --repair to rebuild the record from the run's wave sidecars"
                )
            integration_path, integration_data = _repair_build_bookkeeping_record(
                repo_root, plan_id, integration_path, integration_data, plan_path, terminal_sha
            )
            prep_rel = integration_data.get("prep_sidecar")
            if not prep_rel:
                raise MintRefusal(
                    "review-stamp: --repair assembled a bookkeeping record with no prep_sidecar -- "
                    f"see {integration_path}"
                )
        prep_path = repo_root / prep_rel
        prep_data = _load_sidecar(prep_path, prep=True)
        if prep_data is None:
            raise MintRefusal(f"review-stamp: could not read prep sidecar {prep_path}")
    prep_data = _committed_prep(repo_root, integration_path, prep_data, terminal_sha)
    integration_data = _with_stated_reason(integration_data, repo_root)

    run_base_sha = prep_data.get("run_base_sha")
    from coordinator_core.ops.dispatch_emit.reverify_delivery import load_delivery

    delivery_data = load_delivery(repo_root, integration_data, prep_data) or {}
    original_unbacked = _unbacked_claims(delivery_data)
    exempt_rerun = False
    if superseding_record is not None:
        delivery_data = superseding_delivery(integration_data, delivery_data)
    if integration_path is not None:
        from coordinator_core.ops.dispatch_emit.verdict_supersession import (
            latest_criterion_supersession,
            latest_delivery_supersession,
            latest_foreign_claims_supersession,
            latest_tests_supersession,
        )

        run_rel = integration_path.relative_to(repo_root).as_posix()
        reverified = latest_delivery_supersession(repo_root, run_rel)
        if reverified is not None:
            null_slot = delivery_data.get("verdict") is None
            if null_slot:
                _require_same_diff_sha(repo_root, run_rel, terminal_sha)
                exempt_rerun = reverified.get("exempt") is True
            delivery_data = reverified
            if not landed_here and not null_slot:
                terminal_sha = str(reverified.get("head_sha") or terminal_sha)
            reverified_criterion = latest_criterion_supersession(repo_root, run_rel)
            if reverified_criterion is not None:
                integration_data = {**integration_data, "criterion": reverified_criterion}
            reverified_claims = latest_foreign_claims_supersession(repo_root, run_rel)
            if reverified_claims is not None:
                prep_data = {**prep_data, "foreign_claims": reverified_claims}
            reverified_tests = latest_tests_supersession(repo_root, run_rel)
            if reverified_tests is not None:
                integration_data = {**integration_data, "tests": reverified_tests}
    frozen_claims = prep_data.get("foreign_claims")
    if isinstance(frozen_claims, list) and frozen_claims:
        from coordinator_core.ops.dispatch_emit.reverify_delivery import live_held_claims

        prep_data = {**prep_data, "foreign_claims": live_held_claims(repo_root, frozen_claims)}
    prior_criterion = integration_data.get("criterion")
    if isinstance(prior_criterion, dict) and prior_criterion.get("status") in _UNMET_CRITERION:
        from datetime import datetime, timezone

        from coordinator_core.ops.dispatch_emit.verdict_supersession import _instant, latest_criterion_record

        floor = _instant(integration_data.get("recorded_at")) or datetime.min
        rejudged = latest_criterion_record(repo_root, plan_id, floor.replace(tzinfo=floor.tzinfo or timezone.utc))
        verdict = rejudged["criterion"] if rejudged else None
        if verdict and verdict["status"] == "met" and str(verdict.get("observation") or "").strip():
            integration_data = {**integration_data, "criterion": {**verdict, "sidecar": rejudged["record_path"]}}
    delivery_verdict = delivery_data.get("verdict")

    slices = integration_data.get("slices")
    if not isinstance(slices, int) or isinstance(slices, bool):
        slices = _count(prep_data.get("slices"))

    build_test_data: Optional[Dict[str, Any]]
    if build_test_path:
        build_test_data = _load_sidecar(Path(build_test_path))
        if build_test_data is None:
            raise MintRefusal(f"review-stamp: no build/test record at {build_test_path}")
        if "status" not in build_test_data and "test_verdict" not in build_test_data:
            raise MintRefusal(
                f"review-stamp: --build-test expects a build/test record (frontmatter with `status: pass` "
                f"plus run/failed counts), not a delivery-verdict or run record; {build_test_path} has no `status`"
            )
        build_test_sidecar = str(build_test_path).replace("\\", "/")
    else:
        build_test_data = integration_data.get("tests")
        if not isinstance(build_test_data, dict):
            raise MintRefusal("review-stamp: refusing to mint: no build/test record (--build-test required)")
        build_test_sidecar = build_test_data.get("sidecar")
        if effective_test_verdict(build_test_data) != "pass" and integration_path is not None:
            from datetime import timezone

            from coordinator_core.ops.dispatch_emit.verdict_supersession import _instant, latest_tests_record

            floor = _instant(integration_data.get("recorded_at"))
            cured = (
                latest_tests_record(repo_root, plan_id, floor.replace(tzinfo=floor.tzinfo or timezone.utc))
                if floor is not None
                else None
            )
            if cured and effective_test_verdict(cured["tests"]) == "pass":
                build_test_data = {**cured["tests"], "sidecar": cured["record_path"]}
                build_test_sidecar = build_test_data["sidecar"]
    tests_status = effective_test_verdict(build_test_data)
    criterion = integration_data.get("criterion")
    criterion_status = criterion.get("status") if isinstance(criterion, dict) else None

    narrowing_receipt = None
    if criterion_status == "not_met" and delivery_verdict == "PASS" and tests_status == "pass":
        from coordinator_core.ops.dispatch_emit.verdict_supersession import _newest_supersession
        from coordinator_core.ops.plan_narrow_criterion import criterion_waiver

        newest = _newest_supersession(repo_root, integration_path.relative_to(repo_root).as_posix()) \
            if integration_path is not None else None
        narrowing_receipt = criterion_waiver(
            text, criterion, (newest or {}).get("recorded_at") or integration_data.get("recorded_at")
        )
    attestation_receipt = None
    attestation_refusal = None
    if criterion_status == "indeterminate":
        from coordinator_core.ops.operator_attestation import attested

        attestation_receipt, attestation_problem = attested(
            split.fm_text, run_git=lambda args: _run_git(args, cwd=str(repo_root))
        )
        if attestation_problem and not criterion_open_ok:
            attestation_refusal = (
                f"review-stamp: refusing to mint: exit criterion is indeterminate; {attestation_problem}"
            )
    gate_integration = {**integration_data, "delivery": delivery_data}
    if narrowing_receipt:
        gate_integration["criterion"] = {**criterion, "status": "not_run"}
    if attestation_receipt:
        gate_integration["criterion"] = {**criterion, "status": "met"}
    gate_refusal = mint_refusal(
        gate_integration,
        prep_data,
        build_test_data,
        criterion_open_ok=criterion_open_ok,
        delivery_exempt=delivery_verdict is None
        and not _unbacked_claims(delivery_data)
        and (
            # A recorded exempt re-run stands on its own evidence, whatever the run first stated.
            exempt_rerun
            and not original_unbacked
            and tests_status == "pass"
            and _criterion_judged(gate_integration.get("criterion"))
            or _verifier_absence_is_benign(integration_data.get("delivery_not_run"))
            # An in-run mint records an open criterion rather than gating on it, so a judged one
            # is not a precondition of the exemption there.
            and (criterion_open_ok or _criterion_judged(gate_integration.get("criterion")))
            and (
                _zero_claim_basis(integration_data, delivery_data)
                and tests_status == "pass"
                or _delivery_verifier_not_run(plan_path, repo_root, text)
            )
        ),
    )

    if not landed_here:
        # A caller-held tree describes the commit the caller just landed, not a
        # superseding or walked terminal commit.
        terminal_tree_sha = None
    criterion_block = None
    if isinstance(criterion, dict) and criterion_status:
        criterion_block = {
            "status": "not_run" if narrowing_receipt else "met" if attestation_receipt else criterion_status,
            "observation": narrowing_receipt or attestation_receipt or criterion.get("observation"),
            "sidecar": criterion.get("sidecar"),
        }
    return _Resolved(
        plan_path=plan_path,
        repo_root=repo_root,
        split=split,
        plan_id=plan_id,
        terminal_sha=terminal_sha,
        terminal_tree_sha=terminal_tree_sha,
        run_base_sha=run_base_sha,
        integration_path=integration_path,
        integration_data=integration_data,
        prep_data=prep_data,
        slices=slices,
        delivery_verdict=delivery_verdict,
        tests_status=tests_status,
        build_test_data=build_test_data,
        build_test_sidecar=build_test_sidecar,
        criterion_block=criterion_block,
        gate_refusal=gate_refusal,
        attestation_refusal=attestation_refusal,
        zero_claim_basis=_zero_claim_basis(integration_data, delivery_data),
    )


def _zero_claim_basis(integration_data: Dict[str, Any], delivery_data: Dict[str, Any]) -> bool:
    """True when the run record names a benign reason (roster or tier) for the absent delivery
    verdict and no delivery stage listed an unbacked claim: with nothing to back, passing tests
    (plus a met criterion, outside an in-run mint) are the whole delivery evidence. An absent reason is not benign here."""
    not_run = integration_data.get("delivery_not_run")
    return (
        isinstance(not_run, str)
        and bool(not_run)
        and _verifier_absence_is_benign(not_run)
        and not _unbacked_claims(delivery_data)
    )


def _unbacked_claims(delivery_data: Dict[str, Any]) -> int:
    """How many unbacked claims a delivery stage listed; a null verdict that lists any is a claim
    the verifier could not back, never an exemption."""
    return _count(delivery_data.get("claims_unbacked")) + _count(delivery_data.get("unbacked"))


def _require_same_diff_sha(repo_root: Path, run_rel: str, terminal_sha: str) -> None:
    """A re-run record clearing a null delivery slot must name the run's terminal commit as its
    `diff_sha`; a missing or different one raises `MintRefusal`."""
    from coordinator_core.ops.dispatch_emit.verdict_supersession import DIFF_SHA_KEY, latest_delivery_binding

    binding = latest_delivery_binding(repo_root, run_rel)
    if binding is None:
        return
    record, diff_sha = binding["record_path"], binding[DIFF_SHA_KEY]
    if not diff_sha:
        raise MintRefusal(
            f"review-stamp: refusing to mint: delivery-verdict record {record} carries no {DIFF_SHA_KEY}, "
            "so it is not bound to the reviewed diff; re-verify the run's terminal commit"
        )
    if diff_sha != terminal_sha:
        raise MintRefusal(
            f"review-stamp: refusing to mint: delivery-verdict record {record} is bound to {diff_sha}, "
            f"not the run's terminal commit {terminal_sha}; re-verify the run's terminal commit"
        )


def _with_stated_reason(integration_data: Dict[str, Any], repo_root: Path) -> Dict[str, Any]:
    """`integration_data` with a staged-pointer `delivery_not_run` replaced by the reason it points at;
    unchanged when the field is absent or the roster has no resolver."""
    from coordinator_core.ops.review_mint import roster

    # A roster without the resolver stages no pointers, so the stored value is the reason.
    resolve = getattr(roster, "delivery_not_run_reason", None)
    if resolve is None or "delivery_not_run" not in integration_data:
        return integration_data
    reason = resolve(integration_data["delivery_not_run"], repo_root)
    return {**integration_data, "delivery_not_run": reason}


def _command_arg(value: str) -> str:
    """`value` quoted for a printed command when it holds whitespace."""
    return f'"{value}"' if any(c.isspace() for c in value) else value


def _reverify_commands(plan_path: Path, repo_root: Path, run_record: str) -> str:
    """The two commands, complete but for the task output, that re-verify `run_record`."""
    plan = Path(_rel_or_abs(plan_path, repo_root))
    out = plan.with_name(f"{plan.stem}.reverify.workflow.mjs").as_posix()
    record = _command_arg(run_record)
    return (
        f"`emit-dispatch-workflow --plan {_command_arg(plan.as_posix())} --reverify-delivery {record} "
        f"--out {_command_arg(out)}`, fire it, then "
        f"`reverify-delivery record --run-record {record} --result-json <task output>`, then mint again"
    )


def _verifier_absence_is_benign(not_run: Any) -> bool:
    """True when the run record names no reason for the absent delivery verdict, or names that the
    roster, tier or size kept the verifier off; any other reason is a verifier that ran and failed."""
    from coordinator_core.ops.review_mint.roster import is_compile_not_run_reason

    if not isinstance(not_run, str) or not not_run:
        return True
    return is_compile_not_run_reason(not_run) or not_run.startswith("tier ")


def _criterion_judged(criterion: Any) -> bool:
    """True for a `met` criterion with a non-blank observation: with no delivery verdict, the
    judge's observation is the only delivery evidence."""
    return (
        isinstance(criterion, dict)
        and criterion.get("status") == "met"
        and bool(str(criterion.get("observation") or "").strip())
    )


def _delivery_verifier_not_run(plan_path: Path, repo_root: Path, plan_text: str) -> bool:
    """True when the roster names no delivery-verifier (any tier, derivable or not), or its
    `tiers` keep it off the plan's review tier, by the filter `compose_execute_review` applies.
    Unreadable roster, or a rostered verifier at an underivable tier: False, so an absent
    verdict still refuses."""
    from coordinator_core.ops.dispatch_emit.emit import derive_review_tier
    from coordinator_core.ops.review_mint.execute_review import _DELIVERY_VERIFIER_AGENT_TYPE
    from coordinator_core.ops.review_mint.op import load_fragment
    from coordinator_core.ops.review_mint.roster import (
        RosterFragmentError,
        agent_not_run_at_tier,
        parse_execute_review,
    )

    try:
        review = parse_execute_review(load_fragment(repo_root))
        if not any(a.agent_type == _DELIVERY_VERIFIER_AGENT_TYPE for a in review.review_wave):
            return True
        tier = derive_review_tier(plan_path, repo_root=repo_root, plan_text=plan_text)
        if tier is None:
            return False
    except (OSError, ValueError, RosterFragmentError):
        return False
    return agent_not_run_at_tier(review, _DELIVERY_VERIFIER_AGENT_TYPE, tier)


def _stamp_of(r: _Resolved, superseding_record: Optional[Path]) -> Dict[str, Any]:
    stamp = _assemble_stamp(
        r.repo_root,
        terminal_sha=r.terminal_sha,
        terminal_tree_sha=r.terminal_tree_sha,
        run_base_sha=r.run_base_sha,
        integration_path=r.integration_path,
        integration_data=r.integration_data,
        prep_data=r.prep_data,
        slices=r.slices,
        delivery_verdict=r.delivery_verdict,
        tests_status=r.tests_status,
        build_test_data=r.build_test_data,
        build_test_sidecar=r.build_test_sidecar,
        criterion_block=r.criterion_block,
    )
    if superseding_record is not None:
        stamp["superseding_record"] = stamp["integration_sidecar"]
    return stamp


def _accept_hint(plan_path: Path, repo_root: Path) -> str:
    return (
        f"; PM-accepted: review-stamp accept --plan {_rel_or_abs(plan_path, repo_root)} "
        "--pm-utterance <verbatim> --pm-utterance-ref <ref>"
    )


def _gate_refusal_with_hints(r: _Resolved) -> str:
    """`r.gate_refusal` with the clearing route for each gate it names, ending in the accept alternative."""
    refusal = r.gate_refusal
    plan_path, repo_root = r.plan_path, r.repo_root
    if r.delivery_verdict == "FAIL":
        from coordinator_core.ops.dispatch_emit.reverify_delivery import resolve_delivery_in_force

        hint_path, _ = resolve_delivery_in_force(
            repo_root, r.plan_id, str(plan_path) if plan_path else None,
            str(r.integration_path) if r.integration_path is not None else None,
        )
        try:
            hint = hint_path.relative_to(repo_root).as_posix() if hint_path is not None else '""'
        except ValueError:
            hint = hint_path.as_posix()
        refusal += (
            "; a fix-forward clears this by re-verifying delivery at HEAD: "
            + _reverify_commands(plan_path, repo_root, hint)
        )
    if r.delivery_verdict is None and "delivery verdict is" in refusal:
        from coordinator_core.ops.dispatch_emit.verdict_supersession import DELIVERY_NOT_RUN_KEY

        not_run = r.integration_data.get(DELIVERY_NOT_RUN_KEY)
        run_hint = _rel_or_abs(r.integration_path, repo_root) if r.integration_path is not None else '""'
        if isinstance(not_run, str) and not_run:
            refusal += f"; delivery not run: {not_run}"
        if r.zero_claim_basis:
            refusal += (
                "; the plan lists no delivery claims, so delivery is exempt once the criterion is met "
                "with an observation and the tests pass (a delivery re-run returns no verdict here); "
                f"re-judge: emit-dispatch-workflow --plan {plan_path} --rejudge --out <x>.workflow.mjs, "
                "fire it, reverify-delivery record --result-json <task output>, record the test-runner's "
                "verdict, then mint again"
            )
        else:
            refusal += "; a re-run clears this: " + _reverify_commands(plan_path, repo_root, run_hint)
    if "exit criterion is" in refusal:
        refusal += (
            f"; a re-judge clears this: emit-dispatch-workflow --plan {plan_path} --rejudge "
            "--out <x>.workflow.mjs, fire it, reverify-delivery record --result-json <task output>, "
            "then mint again (a hand-run judge leaves no record mint can read)"
        )
    if (
        "build/test verdict is" in refusal
        and r.build_test_data.get("test_verdict") is None
        and r.build_test_data.get("status") in _RUN_REPORT_LIFECYCLE
    ):
        from coordinator_core.completion_receipts.test_verdict import RECORD_VERB

        refusal += f"; record the runner's verdict: {RECORD_VERB} --result-json <runner result>"
    elif "build/test verdict is" in refusal:
        from coordinator_core.completion_receipts.test_verdict import RECORD_VERB

        refusal += (
            "; re-run the plan's tests with the test-runner, record its verdict "
            f"({RECORD_VERB} --result-json <runner result> --plan <plan>), then re-mint "
            "(or re-mint with --build-test <test-runner sidecar>)"
        )
    return refusal + _accept_hint(plan_path, repo_root)


def _settle_register_rows(
    plan_path: Path,
    repo_root: Path,
    criterion: Optional[Dict[str, Any]],
    sha: str,
    report: Optional[Dict[str, Any]],
) -> None:
    """Write `criterion`'s passing row verdicts (met, wired, observed) to the still-open rows of the
    plan's register sizing; `criterion` None writes nothing. `report` gains `register_sizing` on a
    write and `register_open` (ids still blocking a ship) for any plan with a register. Raises
    `MintRefusal`, the sizing untouched, when the write fails."""
    from coordinator_core.ops import requirement_register as rr
    from coordinator_core.ops.dispatch_emit import register_gate as rg

    try:
        plan_rel = Path(plan_path).resolve().relative_to(Path(repo_root).resolve()).as_posix()
    except ValueError:
        return
    sizing_rel, _, _, pins = rg.register_target(repo_root, plan_rel)

    def read() -> Any:
        text = rg.read_rel(repo_root, sizing_rel) if sizing_rel else None
        return rr.read_register(text) if text is not None else None

    register = read()
    if register is None:
        return
    open_ids = {str(o[rr.ROW_ID]) for o in rr.unreconciled_rows(register)}
    judged = (criterion or {}).get(rr.JUDGE_ROWS_KEY)
    if open_ids and isinstance(judged, list) and not rr.pin_drift(register, pins):
        producers = rg.producer_register_rows(repo_root, plan_rel)
        passing = [
            row for row in judged
            if isinstance(row, dict)
            and str(row.get(rr.ROW_ID)) in open_ids
            and row.get(rr.JUDGE_CLAIM, rr.CLAIM_THIS_PLAN) == rr.CLAIM_THIS_PLAN
            and row.get(rr.ROW_STATUS) == rr.STATUS_MET
            and row.get(rr.ROW_WIRED) is True
            and row.get(rr.JUDGE_EVIDENCE_ENTRY_POINT) != rr.EVIDENCE_HAND_BUILT
            and str(row.get(rr.JUDGE_OBSERVED_REF) or "").strip()
            and (
                str(row.get(rr.ROW_ID)) not in producers
                or str(row.get(rr.JUDGE_CONSUMER_OBSERVED_REF) or "").strip()
            )
        ]
        # A verdict with no command/observed carries its observed_ref as the wired evidence here,
        # so the write does not depend on the writer synthesising it.
        passing = [
            row if rr.wired_evidence(row) else {
                **row,
                "command": f"criterion judge verdict at {sha}",
                "observed": str(row[rr.JUDGE_OBSERVED_REF]).strip(),
            }
            for row in passing
        ]
        if passing:
            written = rg.register_writeback(
                repo_root, plan_rel, {"criterion": {**criterion, rr.JUDGE_ROWS_KEY: passing}}, sha,
                also_claim=[str(row[rr.ROW_ID]) for row in passing],
            )
            if "register_writeback_error" in written:
                raise MintRefusal(
                    "review-stamp: refusing to mint: register write-back failed: "
                    f"{written['register_writeback_error']}"
                )
            if report is not None and "register_sizing" in written:
                report["register_sizing"] = written["register_sizing"]
            register = read()
    if report is not None:
        report["register_open"] = [str(o[rr.ROW_ID]) for o in rr.unreconciled_rows(register)]


def mint(
    plan_path: Path,
    repo_root: Path,
    *,
    build_test_path: Optional[str],
    repair: bool = False,
    resolved: Optional[tuple] = None,
    superseding_record: Optional[Path] = None,
    criterion_open_ok: bool = False,
    terminal_tree_sha: Optional[str] = None,
    report: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Assemble and write `review_stamp:` into `plan_path`'s frontmatter.
    Returns the written stamp dict. Raises `MintRefusal` on any refusal
    condition; writes nothing in that case. `repair=True` is the explicit,
    never-default repair path for a pre-b' run -- see module docstring.

    Reads the run's stage returns off the engine's own record (`prep`,
    `delivery`, `tests`, `criterion` -- `wave_bookkeeping.bookkeep_wave`'s
    `stage_returns`) and falls back to the prep/delivery sidecars' frontmatter
    only for a record that predates them. `resolved` is `(terminal_sha,
    record_path, record)` from a caller that just landed the terminal commit
    itself (`dispatch.land_run`): the trailer walk is skipped.
    `criterion_open_ok` mints over a `not_met`/`indeterminate` criterion, recording its
    status on the stamp (see `verdict.mint_refusal`). `terminal_tree_sha` is the
    tree of the terminal commit when the caller already holds it (the commit
    reply's `tree`); when given, the `log -1 --format=%T` read is skipped.

    A met stamp also settles the plan's register rows (`_settle_register_rows`, which documents
    `report`), except for a landing caller (`resolved` or `criterion_open_ok`), which writes the
    register itself."""
    settles = resolved is None and not criterion_open_ok
    r = _resolve_mint(
        plan_path,
        repo_root,
        build_test_path=build_test_path,
        repair=repair,
        resolved=resolved,
        superseding_record=superseding_record,
        criterion_open_ok=criterion_open_ok,
        terminal_tree_sha=terminal_tree_sha,
    )
    if r.judge_only_stamp is not None:
        if settles:  # `_mint_judge_only` already wrote the rows; this only reports the open ones
            _settle_register_rows(plan_path, repo_root, None, "", report)
        return r.judge_only_stamp
    if r.attestation_refusal:
        raise MintRefusal(r.attestation_refusal + _accept_hint(plan_path, repo_root))
    if r.gate_refusal is not None:
        raise MintRefusal(_gate_refusal_with_hints(r))
    stamp = _stamp_of(r, superseding_record)
    if settles and (stamp.get("criterion") or {}).get("status") == "met":
        _settle_register_rows(
            plan_path, repo_root, r.integration_data.get("criterion"), r.terminal_sha, report
        )
    _write_stamp(plan_path, r.split, stamp)
    return stamp


def accept(
    plan_path: Path,
    repo_root: Path,
    *,
    pm_utterance: str,
    pm_utterance_ref: str,
    build_test_path: Optional[str] = None,
    repair: bool = False,
    resolved: Optional[tuple] = None,
    superseding_record: Optional[Path] = None,
) -> Dict[str, Any]:
    """Record the PM's acceptance of the verdict refusal `mint` would raise, and write the stamp it
    binds. Resolves exactly as `mint` does; when the verdict gate refuses, writes
    `review_stamp_acceptance` and the `review_stamp` (verdicts as they are) in one frontmatter
    write and returns both. Raises `MintRefusal`, writing nothing, on an empty utterance or ref, a
    plan `mint` would stamp anyway, any structural gap, or an acceptance bound to another terminal."""
    if not str(pm_utterance or "").strip() or not str(pm_utterance_ref or "").strip():
        raise MintRefusal("review-stamp: refusing to accept: --pm-utterance and --pm-utterance-ref are both required")
    r = _resolve_mint(
        plan_path,
        repo_root,
        build_test_path=build_test_path,
        repair=repair,
        resolved=resolved,
        superseding_record=superseding_record,
        judge_only_ok=False,
    )
    refusal = r.gate_refusal
    if refusal is None:
        raise MintRefusal(f"review-stamp: nothing to accept for {plan_path}; run mint")
    try:
        existing = (yaml.safe_load(r.split.fm_text) or {}).get("review_stamp_acceptance")
    except yaml.YAMLError:
        existing = None
    bound = existing.get("terminal_commit_sha") if isinstance(existing, dict) else None
    if bound and bound != r.terminal_sha:
        raise MintRefusal(
            f"review-stamp: refusing to accept: an acceptance is already bound to {bound}, "
            f"not the resolved terminal {r.terminal_sha}"
        )
    stamp = _stamp_of(r, superseding_record)
    acceptance = {
        "pm_utterance": str(pm_utterance),
        "pm_utterance_ref": str(pm_utterance_ref),
        "refusal": refusal,
        "terminal_commit_sha": stamp["terminal_commit_sha"],
        "accepted_at": stamp["stamped_at"],
    }
    _write_stamp(plan_path, r.split, stamp, acceptance=acceptance)
    return {"review_stamp": stamp, "review_stamp_acceptance": acceptance}


def _assemble_stamp(
    repo_root: Path,
    *,
    terminal_sha: str,
    terminal_tree_sha: Optional[str],
    run_base_sha: Any,
    integration_path: Path,
    integration_data: Dict[str, Any],
    prep_data: Dict[str, Any],
    slices: int,
    delivery_verdict: Any,
    tests_status: str,
    build_test_data: Dict[str, Any],
    build_test_sidecar: Any,
    criterion_block: Optional[Dict[str, Any]],
    with_delivery: bool = True,
) -> Dict[str, Any]:
    """The `review_stamp` mapping both `mint` and `mint_receipt` write: one home for its
    key set and order, so the plan stamp and the inventory receipt cannot drift.
    `with_delivery=False` omits the `delivery` block (a judge-only stamp: no verifier ran);
    a None `delivery_verdict` omits it too. `criterion_block` is None for a receipt, which carries no criterion. Reads the terminal
    commit's tree (one git spawn) only when `terminal_tree_sha` is absent."""
    if not terminal_tree_sha:
        try:
            tree_out = _run_git(["log", "-1", "--format=%T", terminal_sha], cwd=str(repo_root))
        except _GitUnavailable as exc:
            raise MintRefusal(f"review-stamp: could not read tree sha of {terminal_sha}: {exc}") from exc
        terminal_tree_sha = tree_out.strip()

    from datetime import datetime, timezone

    brief_conformance = integration_data.get("brief_conformance") or {}
    stamp: Dict[str, Any] = {
        "terminal_commit_sha": terminal_sha,
        "terminal_tree_sha": terminal_tree_sha,
        "run_base_sha": run_base_sha,
        "integration_sidecar": str(integration_path.relative_to(repo_root)).replace("\\", "/"),
        "slices": slices,
        "fixes_applied": integration_data.get("fixes_applied"),
        "em_may_think_differently": integration_data.get("em_may_think_differently") or [],
        "unresolved": [],
        "brief_conformance": {
            "items": brief_conformance.get("items"),
            "met": brief_conformance.get("met"),
            "unmet": brief_conformance.get("unmet"),
        },
        "delivery": {
            "verdict": delivery_verdict,
            "product_files": _count(prep_data.get("product_files")),
        },
        "build_test": {
            "verdict": "pass" if tests_status == "pass" else "not_run",
            "ran": build_test_data.get("run"),
            "failed": build_test_data.get("failed"),
            "sidecar": build_test_sidecar,
        },
        "stamped_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if not stamp["run_base_sha"]:
        del stamp["run_base_sha"]  # the schema types it a string; a run without a recorded base has none to state
    if not with_delivery or delivery_verdict is None:
        del stamp["delivery"]
    if criterion_block is not None:
        stamp["criterion"] = criterion_block
    return stamp


def mint_receipt(
    record_path: Path,
    repo_root: Path,
    *,
    resolved: Optional[tuple] = None,
    terminal_tree_sha: Optional[str] = None,
) -> Dict[str, Any]:
    """Write `review_stamp:` onto a mise inventory record (frontmatter `run_id`, no
    `plan_id`). `resolved` is `(terminal_sha, integration_path, integration_data)` from the
    caller that just landed the terminal commit; it is required, since an inventory record
    has no `plan_id` to join a trailer walk on. Raises `MintRefusal` and writes nothing on a
    missing `run_id`, missing `resolved`, a non-PASS delivery, or any `mint_refusal`
    condition. The stamp has no criterion block and is never written onto the spine."""
    if not repo_root.exists():
        raise MintRefusal(f"review-stamp: repo root does not exist: {repo_root}")
    _, split = _read_plan_frontmatter(record_path)
    if not read_fm_field_unquoted(split.fm_text, "run_id"):
        raise MintRefusal(f"review-stamp: refusing to mint: {record_path} carries no run_id")
    if resolved is None:
        raise MintRefusal(
            "review-stamp: refusing to mint a receipt without a resolved terminal commit "
            "(an inventory record carries no plan_id to walk trailers by)"
        )
    terminal_sha, integration_path, integration_data = resolved
    if integration_path is None:
        raise MintRefusal("review-stamp: refusing to mint a receipt: resolved carries no integration sidecar")

    prep_data = integration_data.get("prep")
    if not isinstance(prep_data, dict):
        prep_rel = integration_data.get("prep_sidecar")
        prep_data = _load_sidecar(repo_root / prep_rel, prep=True) if prep_rel else None
        if prep_data is None:
            raise MintRefusal(f"review-stamp: refusing to mint a receipt: no prep record for {integration_path}")
    prep_data = _committed_prep(repo_root, integration_path, prep_data, terminal_sha)
    frozen_claims = prep_data.get("foreign_claims")
    if isinstance(frozen_claims, list) and frozen_claims:
        from coordinator_core.ops.dispatch_emit.reverify_delivery import live_held_claims

        prep_data = {**prep_data, "foreign_claims": live_held_claims(repo_root, frozen_claims)}

    from coordinator_core.ops.dispatch_emit.reverify_delivery import load_delivery

    delivery_data = load_delivery(repo_root, integration_data, prep_data) or {}
    delivery_verdict = delivery_data.get("verdict")

    build_test_data = integration_data.get("tests")
    if not isinstance(build_test_data, dict):
        raise MintRefusal("review-stamp: refusing to mint a receipt: no build/test record on the run record")
    tests_status = effective_test_verdict(build_test_data)
    refusal = mint_refusal(
        {**integration_data, "delivery": delivery_data}, prep_data, build_test_data, criterion_open_ok=True
    )
    if refusal is not None:
        raise MintRefusal(refusal)

    slices = integration_data.get("slices")
    if not isinstance(slices, int) or isinstance(slices, bool):
        slices = _count(prep_data.get("slices"))
    stamp = _assemble_stamp(
        repo_root,
        terminal_sha=terminal_sha,
        terminal_tree_sha=terminal_tree_sha,
        run_base_sha=prep_data.get("run_base_sha"),
        integration_path=integration_path,
        integration_data=integration_data,
        prep_data=prep_data,
        slices=slices,
        delivery_verdict=delivery_verdict,
        tests_status=tests_status,
        build_test_data=build_test_data,
        build_test_sidecar=build_test_data.get("sidecar"),
        criterion_block=None,
    )
    _write_stamp(record_path, split, stamp)
    return stamp


def _review_only_route(plan_path: Path, run_base: str) -> str:
    """The `--review-only` remedy clause naming the plan's `coded` rows, or "" when none read.

    `run_base` is the stamped terminal commit, never the original run base: the late delta
    is what follows it, and the prep's slice id is keyed on the base, so the original base
    collides with that run's frozen diff ("review prep returned no slices").
    """
    from coordinator_core.ops.dispatch_emit.spine_read import SpineReadError, coded_row_ids

    try:
        rows = sorted(coded_row_ids(plan_path))
    except (OSError, SpineReadError):
        return ""
    if not rows:
        return ""
    return (
        f"; review the late delta: emit-dispatch-workflow --plan {plan_path} "
        f"--review-only --run-base {run_base} --rows {','.join(rows)}"
    )


def _superseding_record_route(plan_path: Path, run_base: str) -> str:
    """The remedy clause that records a finished late-delta review against the plan and re-mints its stamp."""
    return (
        f"; once it is reviewed: record-superseding-review --plan {plan_path} --session-id <session-id> "
        f"--base {run_base} --head <reviewed-sha> --from-share, then "
        f"review-stamp mint --plan {plan_path} --superseding-record <printed path>"
    )


_ATTRIBUTION_FMT = (
    f"{_HEADER_SENTINEL}%H{_FIELD_SEP}%(trailers:key=Session-Id,valueonly=true,unfold=true,separator={_MULTI_SEP})"
    f"{_FIELD_SEP}%(trailers:key=Inline-Review,valueonly=true,unfold=true,separator={_MULTI_SEP})%n%B"
)


def _unforeign_commits(repo_root: Path, log_out: str, plan_id: str) -> List[str]:
    """Shas from an `_ATTRIBUTION_FMT` log that are NOT attributed to another plan.

    A commit is foreign only when an `Inline-Review: applies <stem>` anchor resolves to a
    sidecar whose `plan_id` is set and differs from `plan_id`. Unanchored commits, unreadable
    sidecars and sidecars without a `plan_id` stay counted: absence of attribution never exempts.
    """
    kept: List[str] = []
    for record in log_out.split(_HEADER_SENTINEL)[1:]:
        header, _, body = record.partition("\n")
        sha, _, rest = header.partition(_FIELD_SEP)
        session, _, trailer_field = rest.partition(_FIELD_SEP)
        anchors = [t for t in trailer_field.split(_MULTI_SEP) if t]
        anchors += [
            m.group(1)
            for m in map(_BODY_INLINE_REVIEW_RE.match, body.splitlines())
            if m and m.group(1) not in anchors
        ]
        foreign = False
        for trailer in anchors:
            m = _APPLIES_RE.match(trailer.strip())
            sidecar_path = _find_sidecar_by_stem(repo_root, m.group(1), session.strip() or None) if m else None
            data = _load_sidecar(sidecar_path) if sidecar_path is not None else None
            sidecar_plan_id = str((data or {}).get("plan_id") or "")
            if sidecar_plan_id and sidecar_plan_id != plan_id:
                foreign = True
            elif sidecar_plan_id:
                foreign = False
                break
        if not foreign:
            kept.append(sha)
    return kept


def check(plan_path: Path, repo_root: Path, *, supersession: bool = False) -> Optional[str]:
    """Returns `None` when the plan's `review_stamp` is still valid, or a
    one-line refusal string. At most four git spawns (see module
    docstring)."""
    text = plan_path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
    split = split_frontmatter(text)
    if split is None:
        return "review-stamp: no parseable YAML frontmatter"
    try:
        fm_data = yaml.safe_load(split.fm_text) or {}
    except yaml.YAMLError:
        return "review-stamp: frontmatter is not valid YAML"
    stamp = fm_data.get("review_stamp") if isinstance(fm_data, dict) else None
    if not stamp:
        return "review-stamp: no review_stamp on this plan"

    terminal = stamp.get("terminal_commit_sha")
    expected_tree = stamp.get("terminal_tree_sha")
    if not terminal or not expected_tree:
        return "review-stamp: stamp is missing terminal_commit_sha/terminal_tree_sha"

    try:
        tree_out = _run_git(["log", "-1", "--format=%T", terminal], cwd=str(repo_root))
    except _GitUnavailable as exc:
        return f"review-stamp: could not resolve terminal commit {terminal}: {exc}"
    if tree_out.strip() != expected_tree:
        return f"review-stamp: terminal commit {terminal}'s tree no longer matches the stamped tree"

    result = run_git(["merge-base", "--is-ancestor", terminal, "HEAD"], cwd=str(repo_root))
    if result.timed_out or result.returncode == 127:
        return f"review-stamp: could not check ancestry for {terminal}: git did not run"
    if result.returncode == 1:
        # `merge-base --is-ancestor` exits 1 specifically for "genuinely not an
        # ancestor" -- both refs resolved, the relationship just doesn't hold.
        return f"review-stamp: terminal commit {terminal} is not an ancestor of HEAD"
    if result.returncode != 0:
        # Any other non-zero (>1, or a signal) means a ref failed to resolve at all
        # (bad/garbage-collected sha, rewritten history) -- a different failure mode
        # from "not an ancestor" and worth telling the operator apart.
        detail = result.stderr.strip() or "git command failed"
        return f"review-stamp: could not resolve {terminal} or HEAD for ancestry check: {detail}"

    if supersession:
        writes = fm_data.get("scope") or []
        if isinstance(writes, str):
            writes = [writes]
        writes = [str(w) for w in writes if isinstance(w, str)]
        if writes:
            # The plan's own close-out (falsifier, exit_criterion_met, the stamp itself) is written
            # after the terminal commit by design; it is never a later change to the reviewed work.
            own = Path(plan_path).resolve()
            try:
                own_rel = own.relative_to(Path(repo_root).resolve()).as_posix()
            except ValueError:
                own_rel = None
            writes = [git_pathspec(w) for w in writes]
            spec = [*writes, f":(exclude){own_rel}"] if own_rel else writes
            try:
                out = _run_git(["log", f"--pretty=format:{_ATTRIBUTION_FMT}", f"{terminal}..HEAD", "--", *spec], cwd=str(repo_root))
            except _GitUnavailable as exc:
                return f"review-stamp: could not check supersession: {exc}"
            own_plan_id = str(fm_data.get("plan_id") or "")
            if _unforeign_commits(repo_root, out, own_plan_id):
                ws = run_git(
                    ["diff", "--quiet", "-w", "--ignore-blank-lines", terminal, "HEAD", "--", *spec],
                    cwd=str(repo_root),
                )
                if ws.returncode == 0:
                    return None
                return (
                    f"review-stamp: a later commit touches a declared write of this plan "
                    f"since the stamped terminal commit {terminal}"
                    + _review_only_route(plan_path, terminal)
                    + _superseding_record_route(plan_path, terminal)
                )

    return None


_UNMET_CRITERION = ("not_met", "indeterminate")


def criterion_refusal(plan_path: Path, fm_text: str, *, ledger_met: Optional[str] = None) -> Optional[str]:
    """Refusal when the plan's `review_stamp` records an unmet criterion that no re-judge
    has since turned `met`; `None` otherwise (no stamp, or a `met` one). A `met` replaces
    the unmet status only through `rejudge`, from a bound judge sidecar. A non-blank
    `ledger_met` (the run's met-ledger observation) discharges an `indeterminate` criterion;
    a judged `not_met` still refuses."""
    try:
        fm_data = yaml.safe_load(fm_text) or {}
    except yaml.YAMLError:
        return None
    stamp = fm_data.get("review_stamp") if isinstance(fm_data, dict) else None
    criterion = stamp.get("criterion") if isinstance(stamp, dict) else None
    status = criterion.get("status") if isinstance(criterion, dict) else None
    if status not in _UNMET_CRITERION:
        return None
    if status != "not_met" and isinstance(ledger_met, str) and ledger_met.strip():
        return None
    acceptance = fm_data.get("review_stamp_acceptance")
    if (
        isinstance(acceptance, dict)
        and acceptance.get("terminal_commit_sha") == stamp.get("terminal_commit_sha")
        and "exit criterion is" in str(acceptance.get("refusal") or "")
    ):
        return None
    return (
        f"review_stamp criterion is {status}; emit-dispatch-workflow --plan {plan_path} --rejudge "
        "--out <x>.workflow.mjs, fire it, reverify-delivery record --result-json <task output>, "
        f"then: review-stamp.py rejudge --plan {plan_path}"
    )


def refresh_register_rows(plan_path: Path, repo_root: Path, record: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Write a newer met record's passing row verdicts back to the plan's register sizing for a
    stamp whose criterion is already met. `None` when nothing was written."""
    if record is None or record["criterion"].get("status") != "met":
        return None
    from coordinator_core.ops.dispatch_emit.register_gate import register_gate, register_writeback

    try:
        plan_rel = Path(plan_path).resolve().relative_to(Path(repo_root).resolve()).as_posix()
    except ValueError:
        return None
    judged = {"criterion": dict(record["criterion"])}
    rel = record["record_path"]
    if register_gate(repo_root, plan_rel, judged, verdict_covers_unclaimed=True) is not None:
        return None
    written = register_writeback(
        repo_root, plan_rel, judged, str(record.get("head_sha") or ""), verdict_ref=rel
    )
    if "register_sizing" not in written:
        return None
    return {"status": "rejudged", "reason": f"register rows refreshed per {rel}", **written}


def rejudge(plan_path: Path, repo_root: Path) -> Dict[str, Any]:
    """Record a fresh, plan-bound `met` criterion verdict into the existing stamp's criterion
    block. The verdict is read only off an engine-written record under `state/delivery-verdicts/`
    (`reverify-delivery record`, from the Workflow's task output), never a parameter or a
    hand-written file. Returns `{"status": "rejudged"|"unchanged", "reason": ..., "record": ...}`;
    `record` is the newest criterion record bound to the plan regardless of the stamp's age (None
    when there is none) and `reason` names it. A not_met/indeterminate newest record, or none
    bound and newer than the stamp, writes nothing."""
    from datetime import datetime, timezone

    from coordinator_core.ops.dispatch_emit.verdict_supersession import _instant, latest_criterion_record

    _, split = _read_plan_frontmatter(plan_path)
    fm_data = yaml.safe_load(split.fm_text) or {}
    plan_id = str(fm_data.get("plan_id") or "") if isinstance(fm_data, dict) else ""
    newest = (
        latest_criterion_record(repo_root, plan_id, datetime.min.replace(tzinfo=timezone.utc))
        if plan_id
        else None
    )
    newest_rel = newest["record_path"] if newest else None

    def named(reason: str) -> str:
        if newest is None:
            return f"{reason}; no judge result is recorded for this plan"
        if newest_rel not in reason:
            reason = f"{reason}; newest judge result {newest_rel}"
        judged_said, recorded = newest["criterion"].get("judge_status"), newest["criterion"].get("status")
        if judged_said and judged_said != recorded:
            reason = f"{reason}; judge said {judged_said}, recorded as {recorded}"
        return reason

    def outcome(status: str, reason: str) -> Dict[str, Any]:
        return {"status": status, "reason": named(reason), "record": newest_rel}

    stamp = fm_data.get("review_stamp") if isinstance(fm_data, dict) else None
    if not isinstance(stamp, dict) or not isinstance(stamp.get("criterion"), dict):
        raise MintRefusal(
            named(
                f"review-stamp: {plan_path} carries no review_stamp criterion to re-judge; with no stamp, "
                "record the re-judge (emit-dispatch-workflow --rejudge, fire, reverify-delivery record) "
                "and run review-stamp mint, which reads the newer met verdict"
            )
        )
    if not plan_id:
        raise MintRefusal(f"review-stamp: {plan_path} carries no plan_id")
    criterion = stamp["criterion"]
    already_met = criterion.get("status") == "met"
    stamped_at = _instant(stamp.get("stamped_at"))
    if stamped_at is None:
        if already_met:
            return outcome("unchanged", _ALREADY_MET)
        raise MintRefusal(named("review-stamp: the stamp carries no parseable stamped_at"))

    record = latest_criterion_record(repo_root, plan_id, stamped_at)
    if already_met:
        # A met criterion keeps its status; a newer met record's row verdicts still refresh the
        # sizing register rows the stamp left partial.
        refreshed = refresh_register_rows(plan_path, repo_root, record)
        if refreshed is None:
            return outcome("unchanged", _ALREADY_MET)
        return {**refreshed, "reason": named(refreshed["reason"]), "record": newest_rel}
    if record is None:
        return outcome(
            "unchanged",
            "no recorded judge result bound to this plan is newer than the stamp; run "
            f"emit-dispatch-workflow --plan {plan_path} --rejudge --out <x>.workflow.mjs, fire it, "
            "then reverify-delivery record --result-json <task output>",
        )
    result = record["criterion"]
    rel = record["record_path"]
    if result["status"] != "met":
        return outcome("unchanged", f"newest judge result {rel} is {result['status']}, not met")
    observation = str(result.get("observation") or "").strip()
    if not observation:
        return outcome("unchanged", f"judge result {rel} records no observation")
    from coordinator_core.ops.dispatch_emit.register_gate import register_gate, register_writeback

    try:
        plan_rel = Path(plan_path).resolve().relative_to(Path(repo_root).resolve()).as_posix()
    except ValueError:
        return outcome("unchanged", f"{plan_path} is outside {repo_root}; register gate cannot run")
    judged = {"criterion": dict(result)}
    gap = register_gate(repo_root, plan_rel, judged, verdict_covers_unclaimed=True)
    if gap is not None:
        return outcome("unchanged", f"judge result {rel}: {gap}")

    # Only the schema's three keys: the plan schema is DoE-owned and closed, and the sidecar
    # record already carries when and at which head the judge ran.
    stamp["criterion"] = {"status": "met", "observation": observation, "sidecar": rel}
    _write_stamp(plan_path, split, stamp)
    out = outcome("rejudged", f"criterion met per {rel}")
    out.update(register_writeback(repo_root, plan_rel, judged, str(record.get("head_sha") or ""), verdict_ref=rel))
    return out


def write_register(plan_path: Path, repo_root: Path) -> Dict[str, Any]:
    """Write `review_stamp.register` from the plan's current register tally. Returns
    `{"status": "registered"|"unchanged", "reason": ...}`; refuses (MintRefusal, no write) with
    no stamp, no tally, or a non-zero count."""
    from coordinator_core.ops.requirement_register import plan_register_tally, register_owed

    _, split = _read_plan_frontmatter(plan_path)
    fm_data = yaml.safe_load(split.fm_text) or {}
    stamp = fm_data.get("review_stamp") if isinstance(fm_data, dict) else None
    if not isinstance(stamp, dict):
        raise MintRefusal(f"review-stamp: {plan_path} has no review_stamp; run review-stamp mint")
    tally = plan_register_tally(split.fm_text, repo_root)
    if tally is None:
        raise MintRefusal(f"review-stamp: {plan_path} has no resolvable register_claims sizing")
    owed = register_owed(tally)
    if owed:
        counts = ", ".join(f"{k}={v}" for k, v in owed.items())
        raise MintRefusal(
            f"review-stamp: register {counts} in {tally['sizing']}; settle those rows, then re-run"
        )
    if stamp.get("register") == tally:
        return {"status": "unchanged", "reason": "register already recorded"}
    stamp["register"] = tally
    _write_stamp(plan_path, split, stamp)
    return {"status": "registered", "reason": f"register tally recorded for {tally['sizing']}"}


def backfill_register(root: Path, repo_root: Path) -> Dict[str, Any]:
    """Sweep `root` for implemented plans whose review_stamp lacks `register` (and which carry
    register_claims), calling `write_register` on each. Returns `{"registered": [...],
    "unchanged": [...], "refused": [(path, reason), ...], "unreadable": [...]}`; a MintRefusal is
    recorded per plan and never aborts the sweep. `unreadable` lists files whose frontmatter failed
    to read or parse (MintRefusal on a frontmatter-less file is a non-plan, not listed)."""
    out: Dict[str, Any] = {"registered": [], "unchanged": [], "refused": [], "unreadable": []}
    for plan_path in sorted(root.rglob("*.md")):
        try:
            _, split = _read_plan_frontmatter(plan_path)
            fm = yaml.safe_load(split.fm_text)
        except MintRefusal:
            continue
        except (OSError, yaml.YAMLError):
            out["unreadable"].append(str(plan_path))
            continue
        if not isinstance(fm, dict) or fm.get("status") != "implemented" or not fm.get("register_claims"):
            continue
        stamp = fm.get("review_stamp")
        if not isinstance(stamp, dict) or "register" in stamp:
            continue
        try:
            result = write_register(plan_path, repo_root)
        except MintRefusal as exc:
            out["refused"].append((str(plan_path), str(exc)))
            continue
        out["registered" if result["status"] == "registered" else "unchanged"].append(str(plan_path))
    return out


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="review-stamp")
    sub = parser.add_subparsers(dest="verb", required=True)

    mint_p = sub.add_parser("mint", help="Mint the review_stamp for a plan.")
    mint_p.add_argument("--plan", required=True)
    mint_p.add_argument("--build-test", required=False, default=None)
    mint_p.add_argument("--repo-root", required=False, default=None)
    mint_p.add_argument(
        "--superseding-record",
        required=False,
        default=None,
        help="Path to a superseding-review record to mint against instead of an Inline-Review trailer.",
    )
    mint_p.add_argument(
        "--repair",
        action="store_true",
        help="Explicit, never-default repair path for a pre-b' run whose sidecar predates "
        "wave_bookkeeping's fields (see module docstring mint(..., repair=True)).",
    )

    acc_p = sub.add_parser(
        "accept", help="Record a PM-accepted verdict refusal and write the stamp it binds."
    )
    acc_p.add_argument("--plan", required=True)
    acc_p.add_argument("--pm-utterance", required=True)
    acc_p.add_argument("--pm-utterance-ref", required=True)
    acc_p.add_argument("--build-test", required=False, default=None)
    acc_p.add_argument("--repo-root", required=False, default=None)
    acc_p.add_argument("--superseding-record", required=False, default=None)
    acc_p.add_argument("--repair", action="store_true")

    check_p = sub.add_parser("check", help="Check an existing review_stamp.")
    check_p.add_argument("--plan", required=True)
    check_p.add_argument("--repo-root", required=False, default=None)
    check_p.add_argument("--supersession", action="store_true")

    rj_p = sub.add_parser(
        "rejudge", help="Record a recorded, plan-bound judge `met` result into the stamp's criterion."
    )
    rj_p.add_argument("--plan", required=True)
    rj_p.add_argument("--repo-root", required=False, default=None)

    rg_p = sub.add_parser("register", help="Write review_stamp.register from the plan's register tally.")
    rg_p_target = rg_p.add_mutually_exclusive_group(required=True)
    rg_p_target.add_argument("--plan")
    rg_p_target.add_argument(
        "--backfill-under",
        metavar="ROOT",
        help="Sweep ROOT: register every implemented plan whose review_stamp lacks register.",
    )
    rg_p.add_argument("--repo-root", required=False, default=None)

    pf_p = sub.add_parser("product-files", help="Print the product-file count of a diff.")
    pf_p.add_argument("--diff", required=True)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)

    if args.verb == "product-files":
        files = product_files(Path(args.diff))
        print(len(files))
        return 0

    backfill_root = getattr(args, "backfill_under", None)
    plan_path = Path(backfill_root if backfill_root else args.plan)
    from coordinator_core.git.repo_root import show_toplevel

    repo_root = Path(args.repo_root) if getattr(args, "repo_root", None) else None
    if repo_root is None:
        top = show_toplevel(str(plan_path if backfill_root else plan_path.parent))
        repo_root = Path(top) if top else Path.cwd()

    if args.verb == "mint":
        report: Dict[str, Any] = {}
        try:
            stamp = mint(
                plan_path,
                repo_root,
                report=report,
                build_test_path=args.build_test,
                repair=bool(getattr(args, "repair", False)),
                superseding_record=Path(args.superseding_record) if args.superseding_record else None,
            )
        except MintRefusal as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"review-stamp: minted for {plan_path} at {stamp['terminal_commit_sha']}")
        if report.get("register_sizing"):
            print(f"review-stamp: register rows written to {report['register_sizing']}")
        if report.get("register_open"):
            print(f"review-stamp: register rows still open: {', '.join(report['register_open'])}")
        return 0

    if args.verb == "accept":
        try:
            done = accept(
                plan_path,
                repo_root,
                pm_utterance=args.pm_utterance,
                pm_utterance_ref=args.pm_utterance_ref,
                build_test_path=args.build_test,
                repair=args.repair,
                superseding_record=Path(args.superseding_record) if args.superseding_record else None,
            )
        except MintRefusal as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(
            f"review-stamp: accepted for {plan_path} at {done['review_stamp']['terminal_commit_sha']}"
        )
        return 0

    if args.verb == "rejudge":
        try:
            result = rejudge(plan_path, repo_root)
        except MintRefusal as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"review-stamp: {result['status']}: {result['reason']}")
        return 0 if result["status"] == "rejudged" or result["reason"].startswith(_ALREADY_MET) else 1

    if args.verb == "register" and backfill_root:
        swept = backfill_register(plan_path, repo_root)
        for p in swept["registered"]:
            print(f"review-stamp: registered: {p}")
        for p in swept["unchanged"]:
            print(f"review-stamp: unchanged: {p}")
        for p, reason in swept["refused"]:
            print(f"review-stamp: refused: {p}: {reason}", file=sys.stderr)
        for p in swept["unreadable"]:
            print(f"review-stamp: unreadable: {p}", file=sys.stderr)
        return 1 if swept["refused"] else 0

    if args.verb == "register":
        try:
            result = write_register(plan_path, repo_root)
        except MintRefusal as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"review-stamp: {result['status']}: {result['reason']}")
        return 0

    if args.verb == "check":
        reason = check(plan_path, repo_root, supersession=args.supersession)
        if reason is not None:
            print(reason, file=sys.stderr)
            return 1
        print(f"review-stamp: valid for {plan_path}")
        return 0

    parser.error(f"unknown verb {args.verb!r}")
    return 2


from coordinator_core.ipc import register_op  # noqa: E402 — after CLI-safe module body
from coordinator_core.lifecycle import main_worktree_root  # noqa: E402 — the dispatcher hands common_dir ops <worktree>/.git


@register_op("review_stamp.mint")
def _mint_handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    plan_path = Path(params["plan"])
    root = main_worktree_root(repo_root) if repo_root else Path(params.get("repo_root") or ".")
    record = params.get("superseding_record")
    report: Dict[str, Any] = {}
    stamp = mint(
        plan_path,
        root,
        build_test_path=params.get("build_test"),
        repair=bool(params.get("repair", False)),
        superseding_record=Path(record) if record else None,
        report=report,
    )
    return {"status": "minted", "review_stamp": stamp, **report}


@register_op("review_stamp.rejudge")
def _rejudge_handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    root = main_worktree_root(repo_root) if repo_root else Path(params.get("repo_root") or ".")
    return rejudge(Path(params["plan"]), root)


@register_op("review_stamp.check")
def _check_handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    plan_path = Path(params["plan"])
    root = main_worktree_root(repo_root) if repo_root else Path(params.get("repo_root") or ".")
    reason = check(plan_path, root, supersession=bool(params.get("supersession", False)))
    return {"status": "valid" if reason is None else "refused", "reason": reason}


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
