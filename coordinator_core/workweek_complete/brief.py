"""
coordinator_core.workweek_complete.brief — the `workweek-complete` computed-
skill engine's READ-ONLY compute half.

Purpose: computes `coordinator/commands/workweek-complete.md`'s mechanical
step inventory (Step 1a/1b/2/3.5/4-counts/4b-4k-guard-battery/5/6/
7-illegal-path-backstop/7.6/7.7/10-version-check/13-archive/13.5/13.6) into
the canonical 8-key decision-object envelope, and surfaces every
judgment-shaped step as an overridable `judgment_points[]` offer rather than
deciding it for the caller. Mirrors `coordinator_core.workday_complete.brief`
(C2)'s shape — see that module for the shared design rationale.

This module imports its envelope/judgment-point constructors from the shipped
canonical-resolution-engine library (`coordinator_core.resolution.facade`,
`coordinator_core.contract.decision_object.{envelope,judgment}`) rather than
reimplementing them — see the negative-spec below.

Contract (frozen, reviewed): coordinator-content-repo coordinator/docs/wiki/computed-skills.md
Spec backlink: coordinator-content-repo:pln-b1-ceremony-complete-computed--9ffa54, chunk C5

Consumes-manifest (C4 census, plan § Tasks C4 body) — orchestrates,
reimplements none of the following existing atomic CLIs/scripts under
`coordinator/bin/` (every `directives[].cli` value below is a literal name
drawn from exactly this set):
    list-week-changelog, backfill-week-changelog-gaps,
    validate-fast-and-packageability,
    workweek-complete-advisories, query-records,
    detect-initiative-candidates, coordinator-initiative, cruft-sweep,
    check-wsc-inline-budget, reassess-goal-krs,
    workweek-complete-drift-guards, workweek-complete-reverse-drift-gate,
    check-competitor-positioning-nudge, check-no-illegal-paths,
    workweek-trail-scope, check-arch-audit-staleness,
    check-atlas-watch-drift, query-completions, workweek-complete-close,
    check-version-consistency, coordinator-ceremony-hook, emit-cadence,
    workweek-complete-doc-verify

Negative-spec:
    - Does NOT reimplement `build_envelope`/`emit`/`build_judgment_point`/
      `build_disposition`/`resolve_operator_config` — imported from the
      shipped library, mirroring C2's own negative-spec.
    - Does NOT add a mutating code path — every directive names an existing
      CLI for the apply half (`coordinator_core.workweek_complete.apply`) to
      invoke.
    - Does NOT represent `scc`, `node run.js`, or `gh release` as
      `directives[].cli` values — C4's census names these as third-party
      tools/external invocations with no corresponding project script under
      `coordinator/bin/`, so representing any of them as a `directives[].cli`
      value would violate the "every directive names an EXISTING CLI, never
      a phantom verb" rule (AC15c). All three are noted in `narration`
      instead — a deliberate scope line, mirroring C2's own Step 2/Step 5
      exclusion.
    - Does NOT hand-maintain its own copy of the Step 13.5/13.6 close-tail
      directives — AC9's byte-identity check against `workday_complete.
      brief`'s Step 10.5/10.6 pair found the two tails identical in every
      load-bearing field (same two CLIs, empty args, `depends_on=None`),
      differing only in `hard_block` — a key this module's own uniform
      post-build pass stamps onto EVERY directive it builds, tail included,
      not a tail-specific divergence. Both assemblers now consume
      `coordinator_core.ceremony_common.tail.build_ceremony_close_tail`.

Wire-vocabulary note (2026-08-04): the Step 7.5 judgment-point id was renamed
from its prior persona-named form to the current role-based
`jp_step7_5_staff_eng_fire_discretion` per the PM ruling that a persona slug
must never be a wire key/value/enum member (state/sizings/2026-08-04-persona-
wire-vocabulary-rename.yaml; docs/decisions/DR-262 Amendment cl.3). The
`question` field's human-facing "the Staff Engineer" reference is left as-is by design —
persona names remain legal as presentation prose (a publish-time scrub swaps
them), only the identifier moved. Coordinated with coordinator-content-repo via cross-repo
memo (cross-repo/inbox/2026-08-04-coordinator-content-repo-em-correction-the-shard-key-
coupling-is-three-keys-five-files.md) — DoE's reader site moves in the same
window, no back-compat/dual-spelling transition.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from coordinator_core.cadence.period_mode import (
    CATCH_UP_FLAG,
    CONCLUDE_FLAG,
    CONCLUDING_DIRECTIVES,
    NARRATION_LEAD_PREFIX,
    PERIOD_MODE_KEY,
    PeriodMode,
    local_now,
    period_flag_error,
    resolve_period_mode,
    week_window,
)
from coordinator_core.ceremony_common.tail import build_ceremony_close_tail
from coordinator_core.contract.decision_object.envelope import (
    build_envelope,
    emit,
    extend_exit_codes,
)
from coordinator_core.contract.decision_object.judgment import (
    build_disposition,
    build_judgment_point,
    partition_reportable,
)
from coordinator_core.ops import workday_complete_backfill_scan as backfill_scan
from coordinator_core.resolution.facade import resolve_operator_config
from coordinator_core.session import record_homes
from coordinator_core.workweek_start import header
from coordinator_core.workweek_complete.brief_inputs import (
    _resolve_repo_root,
    compute_brief_inputs,
)

_ROOT_UNSET: Any = object()

WorkweekExitCode = extend_exit_codes(
    "WorkweekExitCode",
    BUSINESS_FAIL=1,
    USAGE=2,
    TRANSPORT_FAIL=3,
)

CONSUMES_MANIFEST: tuple[str, ...] = (
    "list-week-changelog",
    "backfill-week-changelog-gaps",
    "validate-fast-and-packageability",
    "workweek-complete-advisories",
    "query-records",
    "detect-initiative-candidates",
    "coordinator-initiative",
    "cruft-sweep",
    "handoff-housekeeping",
    "check-wsc-inline-budget",
    "reassess-goal-krs",
    "workweek-complete-drift-guards",
    "workweek-complete-reverse-drift-gate",
    "check-competitor-positioning-nudge",
    "check-no-illegal-paths",
    "workweek-trail-scope",
    "check-arch-audit-staleness",
    "check-atlas-watch-drift",
    "query-completions",
    "workweek-complete-close",
    "check-version-consistency",
    "coordinator-ceremony-hook",
    "workweek-complete-doc-verify",
    "tier-u-grant-cli",
)


_CEREMONY_NAME = "workweek-complete"

#: Id prefix of the per-missed-week archive directives a `catch_up` brief emits in place of
#: `d_step13_archive_close`; `step_costs.json` carries one row under the same key.
CATCH_UP_ARCHIVE_PREFIX = "d_step13_catch_up_archive"

_ISO_DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_WEEK_STARTING_RE = re.compile(r"\*\*Week starting:\*\*[ \t]*(\d{4}-\d{2}-\d{2})")

#: Stored VERBATIM in the grant record's `note` (write_tier_u_grant never
#: normalizes it). Names the ceremony's Tier-U consumers so an auditor
#: reading a live grant can tell what it was minted for: Step 2's
#: `plugin-ecosystem/run.js` and Step 8's `/parallel-code-review` Test-Output
#: Capture, both of which fire before Step 16's nested `/merge-to-main`.
_TIER_U_GRANT_NOTE = (
    "implicit ceremony grant: /workweek-complete Step 0.9 — bounds Step 2 "
    "(plugin-ecosystem suite) and Step 8 (/parallel-code-review Test-Output "
    "Capture); handed back at d_step13_7_tier_u_grant_handback"
)


def _directive(
    id: str,
    *,
    cli: str,
    args: list[str],
    depends_on: Optional[str] = None,
    already_satisfied: bool = False,
    detail: Optional[str] = None,
) -> dict[str, Any]:
    """One `directives[]` entry. `cli` MUST be a member of `CONSUMES_MANIFEST`
    (enforced by `_build_directives`'s own assertion, mirroring C2's
    `_directive` helper). `detail` is the string the command renders verbatim;
    absent, it names the invocation."""
    return {
        "id": id,
        "cli": cli,
        "args": list(args),
        "depends_on": depends_on,
        "already_satisfied": already_satisfied,
        "detail": detail if detail else " ".join([cli, *args]),
    }


def _resolve_repo_root_for_doc_staleness(start: Optional[Path] = None) -> Optional[str]:
    """Delegates to `brief_inputs._resolve_repo_root`; keeps apply.py's native `str(Path)` form,
    not the forward-slash form the directive args use. Name kept for apply.py's import."""
    root = _resolve_repo_root(start)
    return str(Path(root)) if root else None


def _doc_verify_slug(path: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", path.lower()).strip("_")


def _doc_verify_jp_id(path: str) -> str:
    return f"jp_doc_verify_{_doc_verify_slug(path)}"


def _doc_verify_ack_directive_id(path: str) -> str:
    return f"d_doc_verify_ack_{_doc_verify_slug(path)}"


def _doc_verify_evidence(path: str, findings: list[dict[str, Any]]) -> str:
    rendered = "; ".join(
        f"line {finding.get('line')} `{finding.get('token')}` "
        f"({finding.get('reason')})"
        for finding in findings
    )
    return f"{path}: {len(findings)} finding(s) -- {rendered}"


def _catch_up_archive_directive(week_start: str, *, move_priorities: bool) -> dict[str, Any]:
    week_end = (date.fromisoformat(week_start) + timedelta(days=6)).isoformat()
    args = [
        "archive",
        "--week-only",
        "--week-starting",
        week_start,
        "--week-ending",
        week_end,
        "--version",
        "none",
        "--merge-sha",
        "none",
        "--no-push",
    ]
    if move_priorities:
        args.append("--move-priorities")
    return _directive(
        f"{CATCH_UP_ARCHIVE_PREFIX}_{week_start}",
        cli="workweek-complete-close",
        args=args,
        detail=(
            f"Archive missed week {week_start}..{week_end}: dated files move to "
            f"archive/week-changelogs/{week_start}/, no release, no push."
        ),
    )


def _to_catch_up(
    directives: list[dict[str, Any]], period: PeriodMode, week_anchor: Optional[date]
) -> list[dict[str, Any]]:
    """Rewrites the concluding-mode list for a `catch_up` run: Step 1b stops at the last missed
    week's end, `d_step13_archive_close` becomes one `--week-only` archive per missed week, and
    every id in `CONCLUDING_DIRECTIVES` is absent (never self-skipping)."""
    absent = set(CONCLUDING_DIRECTIVES[_CEREMONY_NAME])
    if period.missed:
        through = date.fromisoformat(period.missed[-1]) + timedelta(days=6)
    else:
        through = date.fromisoformat(period.in_progress) - timedelta(days=1)
    anchor_iso = week_anchor.isoformat() if week_anchor is not None else None
    out: list[dict[str, Any]] = []
    for entry in directives:
        if entry["id"] == "d_step1b_backfill_changelog_gaps":
            args = ["--through", through.isoformat()]
            entry = {
                **entry,
                "args": args,
                "detail": f"{entry['cli']} {' '.join(args)}",
            }
        if entry["id"] == "d_step13_archive_close":
            out.extend(
                _catch_up_archive_directive(week, move_priorities=week == anchor_iso)
                for week in period.missed
            )
            continue
        if entry["id"] in absent:
            continue
        out.append(entry)
    return out


def _build_directives(
    doc_verify_findings_by_doc: Optional[dict[str, list[dict[str, Any]]]] = None,
    repo_root: Optional[str] = _ROOT_UNSET,
    period: Optional[PeriodMode] = None,
    week_anchor: Optional[date] = None,
    no_push: bool = False,
) -> list[dict[str, Any]]:
    """Tier-1 (mechanical, no open question) directive entries — one per
    collapsed workweek-complete.md step: 1a/1b/2/3.5/4-counts/
    4b-4k-guard-battery/5/6/7-illegal-path-backstop/7.6/7.7/10-version-check/
    13-archive/13.5/13.6. Every `cli` value is a literal member of
    `CONSUMES_MANIFEST`.

    The 4b-4k guard battery (10 lettered advisory/drift gates per C4's
    census, coordinator-content-repo coordinator/commands/workweek-complete.md § Step
    4b-4k guard-sweep census) collapses to one directive per underlying
    CLI/subcommand rather than one per lettered step — `hard_block` marks
    the two gates the census identified as hard-blocking (4g reverse-drift,
    plus the Step-10 version-consistency check); the rest are advisory. The
    4c UBT pending-record merge id (`d_step4c_ubt_pending_merge_gate`) was
    never constructed by any directive-builder call here — dead, removed
    from `hard_block_ids`. Vendored-schema drift (formerly 4k) is
    no longer a directive here — the requirement it served was retired by
    PM ruling and is now met by the doctor probe's `vendor_drift` sentinel
    key (`bin/agent-klabauter-doctor-probe.py`), not by a ceremony-time gate. All
    Tier-1 directives here are ungated (`depends_on=None`) — unlike C2's
    workday assembler, no Tier-1 workweek step was named in this chunk's
    spec as gated on a specific judgment point.

    `workweek-complete-drift-guards` bundles several 4b-4k subcommands
    behind one CLI whose per-subcommand severity differs — all three
    remaining subcommands (`description-length`/`enabled-plugins`/
    `cve-recheck`) are advisory-only, per DoE's own per-subcommand
    exit-code docstring (coordinator/bin/workweek-complete-drift-
    guards.py). This module therefore emits ONE directive per subcommand
    (`d_step4b_4k_description_length`, `d_step4b_4k_enabled_plugins`,
    `d_step4b_4k_cve_recheck`) rather than a single `args=[]` directive
    naming the bundling CLI with no subcommand at all — `pcli-drift-gate`
    is deliberately NOT one of them (the ceremony doc's own prose: "no
    directive emits its subcommand" — it stays a by-hand Step 5 invocation)
    and neither is `shellcheck-sweep`/`console-flash-guard`/`multi-event-
    hook-guard` (Step 6 concerns, outside the 4b-4k census).

    Doc-staleness is not computed here: Step 5 runs
    `workweek-complete-doc-staleness` by hand, never as a directive.

    Doc-content-verification gate (chunk C6c) — same delivery shape as
    `d_step4b_4k_arch_audit_staleness`: "is what the doc says still true"
    (the `b644d5a9` incident shape). Adds ONE advisory entry to the battery
    (now eleven):
    `d_step4b_4k_doc_verify` — ordinary advisory entry
          (`hard_block=False`), ungated, always runs; its CLI output
          carries every citation finding across the declared doc registry
          into the Step 5 render, same shape as
          `d_step4b_4k_arch_audit_staleness`.
      (c) One per-doc follow-on directive (`d_doc_verify_ack_<slug>`), gated
          via `depends_on` on that doc's judgment point, ONLY for docs that
          actually carry findings — `doc_verify_findings_by_doc` is
          `BriefInputs`'s findings grouped by doc, never one directive per individual
          finding (AC14 cardinality bound: findings are per-citation and
          unbounded, so the fan-out is bounded by doc count, not finding
          count).

    `no_push` appends `--no-push` to `d_step13_archive_close`, the one directive whose leaf
    (`workweek-complete-close archive`) pushes; the catch-up per-week archives always carry it.
    """
    doc_verify_findings_by_doc = doc_verify_findings_by_doc or {}
    _repo_root = (
        _resolve_repo_root_for_doc_staleness() if repo_root is _ROOT_UNSET else repo_root
    )
    _fire_log = (
        f"{Path(_repo_root).as_posix()}/state/runtime-tripwire-fire-log.tsv"
        if _repo_root
        else "state/runtime-tripwire-fire-log.tsv"
    )
    directives = [
        _directive(
            "d_step0_9_tier_u_grant_write",
            cli="tier-u-grant-cli",
            args=[
                "grant",
                "ceremony",
                _TIER_U_GRANT_NOTE,
                "--ceremony",
                _CEREMONY_NAME,
            ],
        ),
        _directive("d_step1a_list_changelog", cli="list-week-changelog", args=[]),
        _directive(
            "d_step1b_backfill_changelog_gaps",
            cli="backfill-week-changelog-gaps",
            args=[],
        ),
        _directive(
            "d_step2_resolve_validation_cmd",
            cli="validate-fast-and-packageability",
            args=["fast"],
        ),
        _directive(
            "d_step3_5_advisories",
            cli="workweek-complete-advisories",
            args=["tripwire-summary", _fire_log],
        ),
        _directive(
            "d_step4_counts_query_records",
            cli="query-records",
            args=["--type", "improvement", "--format", "json"],
        ),
        _directive(
            "d_step4_counts_initiative_candidates",
            cli="detect-initiative-candidates",
            args=(
                ["--no-stdin", "--root", _repo_root]
                if _repo_root
                else ["--no-stdin"]
            ),
        ),
        _directive(
            "d_step4_counts_coordinator_initiative",
            cli="coordinator-initiative",
            args=["list-unattached"],
        ),
        _directive(
            "d_step4_counts_cruft_sweep",
            cli="cruft-sweep",
            args=(
                ["--repo-root", _repo_root]
                if _repo_root
                else []
            ),
        ),
        _directive(
            "d_step4_counts_handoff_housekeeping",
            cli="handoff-housekeeping",
            args=[],
        ),
        _directive(
            "d_step4_counts_wsc_budget", cli="check-wsc-inline-budget", args=[]
        ),
        _directive("d_step4_counts_goal_krs", cli="reassess-goal-krs", args=[]),
        _directive(
            "d_step4b_4k_description_length",
            cli="workweek-complete-drift-guards",
            args=["description-length"],
        ),
        _directive(
            "d_step4b_4k_enabled_plugins",
            cli="workweek-complete-drift-guards",
            args=["enabled-plugins"],
        ),
        _directive(
            "d_step4b_4k_cve_recheck",
            cli="workweek-complete-drift-guards",
            args=["cve-recheck"],
        ),
        _directive(
            "d_step4b_4k_reverse_drift",
            cli="workweek-complete-reverse-drift-gate",
            args=[],
            already_satisfied=False,
        ),
        _directive(
            "d_step4b_4k_version_consistency",
            cli="check-version-consistency",
            args=(["--repo-root", _repo_root] if _repo_root else []),
        ),
        _directive(
            "d_step4b_4k_competitor_positioning",
            cli="check-competitor-positioning-nudge",
            args=[],
        ),
        _directive(
            "d_step4b_4k_atlas_watch_drift", cli="check-atlas-watch-drift", args=[]
        ),
        _directive(
            "d_step4b_4k_arch_audit_staleness",
            cli="check-arch-audit-staleness",
            args=[],
        ),
        _directive(
            "d_step4b_4k_doc_verify",
            cli="workweek-complete-doc-verify",
            args=[],
        ),
        _directive(
            "d_step5_7_illegal_path_backstop",
            cli="check-no-illegal-paths",
            args=[],
        ),
        _directive("d_step6_query_completions", cli="query-completions", args=[]),
        _directive("d_step7_6_trail_scope", cli="workweek-trail-scope", args=[]),
        _directive(
            "d_step13_archive_close",
            cli="workweek-complete-close",
            args=["--no-push"] if no_push else [],
        ),
        *(
            _directive(
                _doc_verify_ack_directive_id(doc_path),
                cli="workweek-complete-doc-verify",
                args=["--doc", doc_path, "--ack"],
                depends_on=_doc_verify_jp_id(doc_path),
            )
            for doc_path in doc_verify_findings_by_doc
        ),
        *build_ceremony_close_tail(
            post_command_hook_id="d_step13_5_post_command_hook",
            ceremony_name=_CEREMONY_NAME,
        ),
        _directive(
            "d_step13_7_tier_u_grant_handback",
            cli="tier-u-grant-cli",
            args=["revoke", "--only-ceremony", _CEREMONY_NAME],
        ),
    ]
    if period is not None and period.mode == "catch_up":
        directives = _to_catch_up(directives, period, week_anchor)
    # `hard_block` is metadata only — the halt contract in apply.py does not
    # read it; it exists so the skill-body render (C6) can preserve
    # hard-block-vs-advisory granularity per AC9/C8 (see C4's census note on
    # which of the 4b-4k gates are hard-blocking).
    # A grant that could not be minted (or handed back) must not turn a
    # ceremony that otherwise fully succeeded into `PARTIAL_MUTATION`,
    # whose contract tells the operator to stop and reconcile. Both legs
    # are best-effort for the same reason `merge_assemble.apply`'s handler
    # tolerates exit 1: `write_tier_u_grant`/`revoke_tier_u_grant` return
    # False on an INFRA condition (unresolvable sid — routine on a box
    # running dozens of concurrent sessions), and the DR-088 layer-5 guard
    # fails CLOSED, so an unminted grant refuses the Tier-U consumer rather
    # than authorizing it. The failure still reaches the operator, in
    # `report["degraded"]`.
    best_effort_ids = {
        "d_step0_9_tier_u_grant_write",
        "d_step13_7_tier_u_grant_handback",
    }
    hard_block_ids = {
        "d_step4b_4k_reverse_drift",
        "d_step4b_4k_version_consistency",
    }
    for entry in directives:
        assert entry["cli"] in CONSUMES_MANIFEST, (
            f"_build_directives: directive {entry['id']!r} names {entry['cli']!r}, "
            "not a member of CONSUMES_MANIFEST (AC15c: no phantom verbs)"
        )
        entry["hard_block"] = entry["id"] in hard_block_ids
        if not entry.get("detail"):
            entry["detail"] = " ".join([entry["cli"], *entry["args"]])
        if entry["id"] in best_effort_ids:
            entry["best_effort"] = True
    return directives


def _build_judgment_points(
    doc_verify_findings_by_doc: Optional[dict[str, list[dict[str, Any]]]] = None,
    version_recommendation: Optional[dict[str, str]] = None,
    catch_up: bool = False,
) -> list[dict[str, Any]]:
    """Tier-2 (judgment, recommendation required) and Tier-3 (your-call, no
    recommendation) judgment-point entries.

    Tier-2 (recommendation required): `jp_step4_triage_dispatch` (triage
    dispatch + prior-art scan), `jp_step7_rule5_already_reviewed_span`,
    `jp_step7b_observer_dispatch`, `jp_step7_5_staff_eng_fire_discretion`, `jp_step8_5_loe_high_water`,
    `jp_step9_editorial_bucketing`, `jp_step10_semver_judgment`.

    Tier-3 (your-call, no recommendation — `recommendation=None`, `reason`
    naming PM-authority or irreversibility, NEVER `insufficient-evidence`
    per the Staff Engineer F3 against C2's Step 2.5 miscast): `jp_step1c_pm_recollection_match`
    (PM must confirm the week's recollection matches disk — a PM-authority
    confirmation, not a missing-evidence gap), `jp_step9_pm_release_notes_gate`
    (PM-authority: the release-notes framing is the PM's editorial call),
    `jp_step10_5_gh_release_publish` (irreversibility: `gh release` publish
    is an external, irreversible action).

    Doc-content-verification gate (C6c, see `_build_directives` for the
    paired directive shape): one `jp_doc_verify_<slug>` per doc that carries
    at least one finding (AC14's per-doc, not per-finding, cardinality
    bound) — `recommendation=None` with `reason="pm-scoped-tradeoff"`, same
    Tier-3 category as `jp_step7_5_staff_eng_fire_discretion`. Disposition
    vocabulary: `fixed` / `bug-filed` /
    `resolves-cross-repo` / `not-a-defect-with-reason` — no `noted` option.
    That asymmetry is the point (AC14): a citation that fails verification
    is a correctness defect (the `b644d5a9` shape), not a freshness nudge,
    so every disposition in this vocabulary names a resolution, mirroring
    the global fix-by-default discriminator for break-class findings rather
    than offering a passive acknowledgment. `resolves-cross-repo` covers the
    case where the EM's own investigation finds the citation IS valid
    against a sibling root the automated extractor's `sibling_checkers`
    didn't cover — a legitimate non-defect outcome distinct from
    `not-a-defect-with-reason` (e.g. an intentionally-unresolvable
    placeholder). Evidence carries the full per-doc finding list
    (`_doc_verify_evidence`) — never one judgment point per citation, which
    on an unbounded per-line finding set would reproduce the `--force`
    muscle memory the anti-scope forbids. `resolves` on each disposition
    names that doc's own follow-on directive (`d_doc_verify_ack_<slug>`).
    """
    doc_verify_findings_by_doc = doc_verify_findings_by_doc or {}
    doc_verify_points = [
        build_judgment_point(
            None,
            id=_doc_verify_jp_id(doc_path),
            question=(
                f"'{doc_path}' has {len(findings)} content-verification "
                "finding(s) — citation(s) that don't resolve on disk. How "
                "should these be disposed?"
            ),
            dispositions=[
                build_disposition(
                    "fixed",
                    resolves=[_doc_verify_ack_directive_id(doc_path)],
                ),
                build_disposition(
                    "bug-filed",
                    resolves=[_doc_verify_ack_directive_id(doc_path)],
                ),
                build_disposition(
                    "resolves-cross-repo",
                    resolves=[_doc_verify_ack_directive_id(doc_path)],
                ),
                build_disposition(
                    "not-a-defect-with-reason",
                    resolves=[_doc_verify_ack_directive_id(doc_path)],
                ),
            ],
            evidence=_doc_verify_evidence(doc_path, findings),
            reason="pm-scoped-tradeoff",
            revalidate_at_dispatch=True,
            round_trip="terminal",
        )
        for doc_path, findings in doc_verify_findings_by_doc.items()
    ]
    points = [
        build_judgment_point(
            {
                "disposition": "dispatch",
                "rationale": (
                    "The weekly triage/prior-art scan is the primary signal "
                    "for what this week's summary foregrounds; skip only "
                    "when there is nothing new to triage."
                ),
            },
            id="jp_step4_triage_dispatch",
            question="Dispatch the Step 4 triage/prior-art-scan worker for this week?",
            dispositions=[
                build_disposition("dispatch"),
                build_disposition("skip_no_new_work"),
            ],
            evidence="query-records / detect-initiative-candidates this week's row count",
            reason="dispatch-decision",
            revalidate_at_dispatch=False,
            round_trip="round_trip",
            reportable=False,
        ),
        build_judgment_point(
            {
                "disposition": "extend_span",
                "rationale": (
                    "Rule-5's already-reviewed span should extend to cover "
                    "this week's new commits unless a reviewer explicitly "
                    "re-scoped it."
                ),
            },
            id="jp_step7_rule5_already_reviewed_span",
            question="Extend Rule-5's already-reviewed span to include this week's commits?",
            dispositions=[
                build_disposition("extend_span"),
                build_disposition("keep_prior_span"),
            ],
            evidence="Step 7 Rule-5 span vs this week's commit range",
            reason="pm-scoped-tradeoff",
            revalidate_at_dispatch=True,
            round_trip="terminal",
            reportable=False,
        ),
        build_judgment_point(
            {
                "disposition": "dispatch",
                "rationale": (
                    "The weekly strategic observer leaves the paper trail "
                    "Step 8 reads; it has no commit-count floor, so skip "
                    "only when WEEK-SUMMARY.md already carries its review."
                ),
            },
            id="jp_step7b_observer_dispatch",
            question="Dispatch the Step 7b weekly strategic-observer worker?",
            dispositions=[
                build_disposition("dispatch"),
                build_disposition("skip_already_stitched"),
            ],
            evidence=(
                "no producer computes whether WEEK-SUMMARY.md carries a "
                "Strategic Review; skip is a disposition, not an observed fact"
            ),
            reason="dispatch-decision",
            revalidate_at_dispatch=False,
            round_trip="round_trip",
            reportable=False,
        ),
        build_judgment_point(
            None,
            id="jp_step7_5_staff_eng_fire_discretion",
            question="Fire the Step 7.5 the Staff Engineer review this week, or defer it?",
            dispositions=[
                build_disposition("fire"),
                build_disposition("defer"),
            ],
            evidence="Step 7.5 discretionary-fire signal (no fixed cadence)",
            reason="pm-scoped-tradeoff",
            revalidate_at_dispatch=True,
            round_trip="terminal",
        ),
        build_judgment_point(
            None,
            id="jp_step8_5_loe_high_water",
            question="This week's LoE high-water mark — accept computed value or override?",
            dispositions=[
                build_disposition("accept_computed"),
                build_disposition("override"),
            ],
            evidence="Step 8.5 LoE high-water computation",
            reason="pm-scoped-tradeoff",
            revalidate_at_dispatch=True,
            round_trip="terminal",
        ),
        build_judgment_point(
            None,
            id="jp_step9_editorial_bucketing",
            question="Release-notes editorial bucketing/framing for this week — confirm grouping?",
            dispositions=[
                build_disposition("accept_grouping"),
                build_disposition("regroup"),
            ],
            evidence="Step 9 release-notes draft bucketing",
            reason="pm-scoped-tradeoff",
            revalidate_at_dispatch=True,
            round_trip="terminal",
        ),
        build_judgment_point(
            version_recommendation,
            id="jp_step10_semver_judgment",
            question="Step 10 version bump — patch/minor/major?",
            dispositions=[
                build_disposition("patch"),
                build_disposition("minor"),
                build_disposition("major"),
            ],
            evidence="check-version-consistency + this week's changelog diff",
            reason="pm-scoped-tradeoff",
            revalidate_at_dispatch=True,
            round_trip="terminal",
            reportable=False,
        ),
        build_judgment_point(
            None,
            id="jp_step1c_pm_recollection_match",
            question="Does this week's computed summary match the PM's own recollection of the week?",
            dispositions=[
                build_disposition("confirmed_match"),
                build_disposition("flag_discrepancy"),
            ],
            evidence="Step 1c PM-recollection-match confirmation prompt",
            reason="pm-authority",
            revalidate_at_dispatch=False,
            round_trip="terminal",
        ),
        build_judgment_point(
            None,
            id="jp_step9_pm_release_notes_gate",
            question="PM release-notes review gate — approve this week's release-notes framing?",
            dispositions=[
                build_disposition("approved"),
                build_disposition("revise"),
            ],
            evidence="Step 9 PM release-notes review gate",
            reason="pm-authority",
            revalidate_at_dispatch=False,
            round_trip="terminal",
        ),
        build_judgment_point(
            None,
            id="jp_step10_5_gh_release_publish",
            question="Publish this week's `gh release` now? This is irreversible once published.",
            dispositions=[
                build_disposition("publish"),
                build_disposition("hold"),
            ],
            evidence="Step 10.5 gh-release publish confirmation",
            reason="irreversible-external-action",
            revalidate_at_dispatch=True,
            round_trip="terminal",
        ),
    ] + doc_verify_points
    if catch_up:
        absent = set(CONCLUDING_DIRECTIVES[_CEREMONY_NAME])
        points = [point for point in points if point.get("id") not in absent]
    return points


def _reported_narration(reported_points: list[dict[str, Any]]) -> str:
    lines = []
    for point in reported_points:
        recommendation = point.get("recommendation") or {}
        rationale = recommendation.get("rationale", "")
        lines.append(
            f"{point.get('id')} reports (not asked -- gates no directive): "
            f"{point.get('question')} Recommendation rationale: {rationale}"
        )
    return " ".join(lines)


def _read_week_anchor(repo_root: Optional[str]) -> Optional[date]:
    """The dated `Week starting:` of HEADER.md, or `None` (no repo, no file, or the unset sentinel)."""
    if not repo_root:
        return None
    try:
        text = Path(
            record_homes.record_path(str(repo_root), "week-changelog", "HEADER.md")
        ).read_text(
            encoding="utf-8"
        )
    except OSError:
        return None
    m = _WEEK_STARTING_RE.search(text)
    if not m:
        return None
    try:
        return date.fromisoformat(m.group(1))
    except ValueError:
        return None


def _archived_weeks(repo_root: Optional[str]) -> list[str]:
    if not repo_root:
        return []
    root = Path(repo_root) / "archive" / "week-changelogs"
    try:
        return [p.name for p in root.iterdir() if p.is_dir()]
    except OSError:
        return []


#: One `backfill_scan.scan` per `brief()` call, shared by the missed-week derivation and the
#: catch-up lead; keyed by repo root, cleared when `brief()` returns.
_GAP_SCAN_MEMO: dict[str, Any] = {}


def _gap_scan(repo_root: Optional[str]) -> Any:
    """The daily gap scan for `repo_root` (memoised per brief call), or `None` when it cannot run."""
    if not repo_root:
        return None
    key = str(repo_root)
    if key not in _GAP_SCAN_MEMO:
        try:
            _GAP_SCAN_MEMO[key] = backfill_scan.scan(key)
        except Exception:  # noqa: BLE001 - a missed-week source must not fail the brief
            _GAP_SCAN_MEMO[key] = None
    return _GAP_SCAN_MEMO[key]


def _has_week_summary(repo_root: Optional[str], week_start: str) -> bool:
    if not repo_root:
        return False
    return (
        Path(repo_root) / "archive" / "week-changelogs" / week_start / "WEEK-SUMMARY.md"
    ).is_file()


def _gap_days(repo_root: Optional[str]) -> list[date]:
    """Days the daily gap scan reports (rows plus `older_gaps`), oldest first."""
    result = _gap_scan(repo_root)
    if result is None:
        return []
    days: set[date] = set()
    for iso in [*(r.date for r in result.rows), *result.older_gaps]:
        try:
            days.add(date.fromisoformat(iso))
        except ValueError:
            continue
    return sorted(days)


def _gap_weeks(repo_root: Optional[str], days: list[date], chain: date, today: date) -> tuple[str, ...]:
    """Completed weeks on `chain` holding a gap-scan day and no `WEEK-SUMMARY.md`, oldest first."""
    current = week_window(today, chain)[0]
    starts = {week_window(d, chain)[0] for d in days}
    return tuple(
        s.isoformat()
        for s in sorted(starts)
        if s < current and not _has_week_summary(repo_root, s.isoformat())
    )


def _resolve_week_period(
    repo_root: Optional[str],
    now_local: datetime,
    *,
    catch_up: bool,
    conclude: bool,
) -> tuple[PeriodMode, Optional[date]]:
    """The week's mode and its anchor. A missed week is a completed week the daily gap scan
    reports and that has no `archive/week-changelogs/<start>/WEEK-SUMMARY.md`, plus (catch-up)
    unarchived dated-file weeks and HEADER's `Week starting:` walk up to the in-progress week.
    No dated anchor and no gap week means no period arithmetic is possible: an unflagged run
    keeps the full concluding ceremony."""
    anchor = _read_week_anchor(repo_root)
    explicit = "catch_up" if catch_up else "conclude" if conclude else None
    days = _gap_days(repo_root)
    if anchor is None and explicit is None and not days:
        return (
            PeriodMode(
                "conclude",
                "auto-clock",
                now_local.date().isoformat(),
                (),
                "no dated Week starting in HEADER.md; concluding ceremony kept",
            ),
            None,
        )
    archived = set(_archived_weeks(repo_root))
    derived = tuple(
        w
        for w in (header.missed_weeks(Path(repo_root), now_local.date()) if repo_root else ())
        if w not in archived
    )
    chain = anchor
    if chain is None:
        if derived:
            chain = date.fromisoformat(derived[0])
        elif archived:
            chain = max(date.fromisoformat(w) for w in archived if _ISO_DAY_RE.fullmatch(w))
        elif days:
            chain = days[0] - timedelta(days=days[0].weekday())
        else:
            chain = now_local.date()
    gap_weeks = _gap_weeks(repo_root, days, chain, now_local.date())
    period = resolve_period_mode(
        "week", now_local, explicit, week_anchor=chain, concluded=archived
    )
    missed = set(period.missed)
    if period.mode == "catch_up":
        missed |= set(derived)
    missed |= set(gap_weeks)
    if anchor is None:
        missed &= set(gap_weeks) | (set(derived) if period.mode == "catch_up" else set())
    missed = {w for w in missed if not _has_week_summary(repo_root, w)}
    return replace(period, missed=tuple(sorted(missed))), anchor


def _daily_gap_summary(repo_root: Optional[str]) -> str:
    """The daily backfill-scan's uncovered-day count for a catch-up lead; empty when the scan cannot run."""
    result = _gap_scan(repo_root)
    if result is None:
        return ""
    older = f" plus {len(result.older_gaps)} older" if result.older_gaps else ""
    return f" Daily backfill-scan gaps: {len(result.rows)} day(s){older}."


def _catch_up_narration_lead(period: PeriodMode) -> str:
    missed = ", ".join(period.missed) or "no missed weeks"
    lead = f"{NARRATION_LEAD_PREFIX}{missed} backfilled; {period.in_progress} left open."
    if period.source == "auto-clock":
        lead += (
            f" Resolved by the clock ({period.reason}); pass {CONCLUDE_FLAG} to close and "
            "release the current week."
        )
    return lead


def brief(**kwargs: Any) -> tuple[int, dict[str, Any]]:
    """Build the workweek-complete brief envelope; the gap-scan memo never outlives the call."""
    _GAP_SCAN_MEMO.clear()
    try:
        return _brief(**kwargs)
    finally:
        _GAP_SCAN_MEMO.clear()


def _brief(
    *,
    decisions: Optional[dict[str, Any]] = None,
    env: Optional[dict[str, str]] = None,
    catch_up: bool = False,
    conclude: bool = False,
    now_local: Optional[datetime] = None,
    no_push: bool = False,
) -> tuple[int, dict[str, Any]]:
    conflict = period_flag_error(catch_up=catch_up, conclude=conclude)
    if conflict is not None:
        return int(WorkweekExitCode.USAGE), {"error": conflict}
    try:
        resolve_operator_config(env=env)
    except Exception as exc:  # noqa: BLE001 - mirrors workday_complete.brief's own backstop
        return int(WorkweekExitCode.TRANSPORT_FAIL), {"error": str(exc)}

    inputs = compute_brief_inputs()
    period, week_anchor = _resolve_week_period(
        inputs.repo_root,
        now_local if now_local is not None else local_now(),
        catch_up=catch_up,
        conclude=conclude,
    )
    in_catch_up = period.mode == "catch_up"
    directives = _build_directives(
        inputs.doc_verify_findings_by_doc,
        inputs.repo_root,
        period,
        week_anchor,
        no_push=no_push,
    )
    all_judgment_points = _build_judgment_points(
        inputs.doc_verify_findings_by_doc,
        inputs.version_recommendation,
        catch_up=in_catch_up,
    )

    recommendation_carrying = [
        point for point in all_judgment_points if point.get("recommendation") is not None
    ]
    _, reported_points = partition_reportable(recommendation_carrying, directives)
    reported_ids = {point.get("id") for point in reported_points}
    judgment_points = [
        point for point in all_judgment_points if point.get("id") not in reported_ids
    ]

    narration = (
        "`scc`, `node run.js`, and `gh release` have no consumes-manifest "
        "project script and are NOT represented as directives[] entries "
        "— see this module's negative-spec."
    )
    reported_narration = _reported_narration(reported_points)
    if reported_narration:
        narration = f"{narration} {reported_narration}"
    if in_catch_up:
        narration = (
            f"{_catch_up_narration_lead(period)}{_daily_gap_summary(inputs.repo_root)} {narration}"
        )

    envelope = build_envelope(
        artifact={"kind": "ceremony", "name": "workweek-complete"},
        preflight={"consumes_manifest": list(CONSUMES_MANIFEST)},
        gates={},
        directives=directives,
        judgment_points=judgment_points,
        decisions=decisions if decisions is not None else {},
        narration=narration,
        next_move="resolve open judgment_points, then dispatch apply()",
    )
    emit(envelope)
    envelope[PERIOD_MODE_KEY] = period.to_dict()
    return int(WorkweekExitCode.SUCCESS), envelope


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="workweek-complete-assemble brief", add_help=False)
    parser.add_argument(CATCH_UP_FLAG, dest="catch_up", action="store_true")
    parser.add_argument(CONCLUDE_FLAG, dest="conclude", action="store_true")
    parser.add_argument("--no-push", dest="no_push", action="store_true")
    parser.add_argument("--only", dest="only_mode", action="store_true")
    parser.add_argument("--for-date", dest="for_date", default=None)
    try:
        args, _unknown = parser.parse_known_args(argv)
    except SystemExit as exc:
        return int(exc.code) if exc.code is not None else int(WorkweekExitCode.USAGE)
    refusal = period_flag_error(
        catch_up=args.catch_up,
        conclude=args.conclude,
        only_mode=args.only_mode,
        for_date=args.for_date,
    )
    if refusal is not None:
        print(f"workweek-complete-brief: {refusal}", file=sys.stderr)
        return int(WorkweekExitCode.USAGE)

    exit_code, envelope = brief(
        catch_up=args.catch_up,
        conclude=args.conclude,
        **({"no_push": True} if args.no_push else {}),
    )
    print(json.dumps(envelope, indent=2, sort_keys=True))
    return exit_code


if __name__ == "__main__":
    import sys

    raise SystemExit(main(sys.argv[1:]))
