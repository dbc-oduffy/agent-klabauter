"""Regression coverage for the 2026-08-03 break-class defect: a `/handoff`
ceremony that minted its successor and then DELETED it, reporting the deletion
as a successful rollback.

Reproduced live in agent-klabauter over a `status: open` predecessor. d6
(`handoff.supersede_predecessor`) raised on its DR-242 gate
(`claimed_or_shipped_at_path` -> False), its own `_cleanup_successor` unlinked
the successor d1 had just scaffolded, `_D1_COMPENSATORS` then ran, and the
report read `status: partial` with
`compensation: [{d5, True, True}, {d1, True, True}]`. The gate is DETERMINISTIC
on the same inputs, so the module's sanctioned resume path (re-run the
identical command) could never converge: every attempt minted and deleted the
same file. Under context pressure that is the exact save-state loss `/handoff`
exists to prevent.

The distinction under test is DEGRADED vs FAILED:

- **degraded** -- the directive declined for a known, anticipated, reported
  reason. Nothing was composed, nothing is half-applied. Compensation must NOT
  fire. d6's DR-242 gate and d4's `tracker-not-queue-backed` are the two
  instances.
- **failed** -- the directive did not achieve its effect. Compensation fires
  exactly as it always has.

Both halves are asserted here. A compensation path nobody has watched fire is
indistinguishable from one that was quietly disabled, so
`test_a_genuine_failure_still_compensates` is as load-bearing as the guard it
sits beside.

Spec backlink: the fix lives in `coordinator_core/baton_assemble/apply.py`'s
`_dispatch_handoff_supersede_predecessor` (DR-242 gate) and `_collect_degraded`.
"""

from __future__ import annotations

import pytest

from coordinator_core import baton_assemble as ba
from coordinator_core.baton_assemble import apply as ba_apply
from pathlib import Path

pytestmark = pytest.mark.complete


def _live_handoff_path(harness, name: str):
    """The one live handoff named `name`. Trap: d1 scaffolds into a <YYYY-MM> month shard, and
    `live_handoffs()` returns bare names, so joining a name to `state/handoffs/` misses it."""
    found = list((harness.repo / "state" / "handoffs").rglob(name))
    assert len(found) == 1, found
    return found[0]

# The whole-ceremony harness has ONE home -- `coordinator_core/
# test_baton_assemble.py`'s `_ReplayHarness`, which drives a real `apply()` run
# against a real git repo and the REAL `handoff.archive_transition` op, faking
# only the four subprocess-shaped directives (d1/d2/d4/d5). d6 is deliberately
# never faked: it is the directive under test here. Importing it rather than
# restating it is deliberate -- a second copy would drift from the first, and
# the fidelity of its d1 fake (it renders through the generator's own
# scaffolder) is exactly what makes the pristine-scaffold predicate and the
# adoption candidate-match real in these tests instead of asserted away.
from coordinator_core.test_baton_assemble import (  # noqa: E402
    _FAKE_OPERATOR_CONFIG,
    _PRED_REL,
    _PREDECESSOR_FM,
    _REPO_AGENT_KLABAUTER_BIN,
    _ReplayHarness,
)


@pytest.fixture(autouse=True)
def _stub_operator_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """The sibling module's autouse fixture of the same name, restated because
    an autouse fixture is module-scoped and does not cross into this one. The
    VALUES have one home -- both are imported above, never re-derived here.

    Without it this suite's HOME quarantine makes `resolve_operator_config()`
    fail loud by design and every `apply()` run aborts at d1. `_resolve_agent_klabauter_
    bin` must point at the REAL in-repo `coordinator/bin`: the
    pristine-scaffold predicate decides whether to DELETE a file by re-rendering
    `coordinator-doc-new`'s own template, and a non-existent bin makes it
    decline for the wrong reason (generator unavailable), quietly asserting
    nothing in exactly the tests here that turn on it."""
    monkeypatch.setattr(ba, "resolve_operator_config", lambda: dict(_FAKE_OPERATOR_CONFIG))
    monkeypatch.setattr(ba_apply, "_resolve_agent_klabauter_bin", lambda: _REPO_AGENT_KLABAUTER_BIN)


def _never_claimed_predecessor_fm() -> list[str]:
    """`_PREDECESSOR_FM` with the claim stripped.

    HISTORICAL NOTE (2026-09-12): this shape alone no longer produces a
    decline, and the tests below no longer use it on its own. A never-claimed
    predecessor whose successor THIS RUN minted is now ADMITTED -- DR-242
    Amendment A2 section 7.3, in force, engine-attested door; see
    `handoff_archive_transition._attested_succession_refusal`. That admission
    is the whole point of
    docs/plans/2026-09-12-supersede-admits-an-apply-minted-success.md, and it
    is what coordinator-content-repo reported as a defect on this very shape.

    Kept because `_declining_harness` still composes it: the decline now comes
    from the SECOND half of that harness's shape, not this one.
    """
    return [
        line
        for line in _PREDECESSOR_FM
        if not line.startswith(("claimed_at:", "claimed_by:"))
    ]


def _unidentifiable_predecessor_fm() -> list[str]:
    """A never-claimed predecessor that ALREADY carries a DIFFERENT
    `continued_into`.

    This is what still declines, and why: clause 4 of DR-242 Amendment A2
    section 7.3 -- predecessor-side evidence always takes precedence. A
    predecessor that already records where it continued is decided by that
    field, and an attestation naming some other successor may not override it.

    WHY THIS SUITE CHANGED VEHICLES (2026-09-12). Every guard below is about
    what a DECLINE must and must not do -- the successor survives it,
    compensation never fires, the report names it honestly. None of that is
    about WHICH shape declines. The suite previously used "never claimed" as
    its vehicle, and that shape is now admitted, so the guards were repaired by
    swapping the vehicle, never by weakening an assertion. The invariants are
    byte-identical; only the input that triggers them moved.
    """
    return _never_claimed_predecessor_fm() + [
        'continued_into: "state/handoffs/a-previously-recorded-successor.md"'
    ]


def _declining_harness(tmp_path, monkeypatch) -> _ReplayHarness:
    return _ReplayHarness(
        tmp_path, monkeypatch, predecessor_fm=_unidentifiable_predecessor_fm()
    )


def _admitted_harness(tmp_path, monkeypatch) -> _ReplayHarness:
    """The shape that now LANDS: never claimed, but identity-checkable."""
    return _ReplayHarness(
        tmp_path, monkeypatch, predecessor_fm=_never_claimed_predecessor_fm()
    )


class TestADegradeCompensatesNothing:
    """Guard 1 of 3 -- THE regression guard. Fails against pre-fix `apply.py`
    on the first assertion of `test_the_minted_successor_survives_the_decline`:
    `live_handoffs()` came back `["predecessor.md"]`, the successor having been
    minted and then deleted."""

    def test_the_minted_successor_survives_the_decline(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        harness = _declining_harness(tmp_path, monkeypatch)
        exit_code, report = harness.run()

        successors = [n for n in harness.live_handoffs() if n != "predecessor.md"]
        assert len(successors) == 1, (
            "the minted successor must survive an anticipated decline -- it is "
            f"the irreversible artifact of the ceremony; report={report}"
        )
        assert _live_handoff_path(harness, successors[0]).is_file()
        assert exit_code == ba_apply.APPLY_EXIT_OK, report
        # d7 (`handoff-carry-gate`) is a precondition gate that runs BEFORE d1
        # scaffolds the successor -- see `_build_directives`'s d7 block in
        # `coordinator_core/baton_assemble/__init__.py`, which explicitly
        # prepends it ahead of d1 for exactly this predecessor-with-carried-
        # items shape. It lands (not degrades) here: the never-claimed
        # predecessor still has readable `carried_items` frontmatter, so the
        # gate itself is satisfied -- only d6's DR-242 supersede gate declines.
        # d4 (render-project-tracker) was retired 2026-08-14 -- see
        # `_build_directives`'s own note in coordinator_core/baton_assemble/
        # __init__.py. The retirement landed without updating this list.
        # d1t (task-list carry) exists only when a session id resolves, so it
        # is environment-conditional and not part of the pinned order.
        assert [d for d in report["landed"] if d != "d1t"] == [
            "d7", "d1", "d2", "d5", "d6",
        ]

    def test_the_decline_triggers_no_compensation_pass_at_all(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        harness = _declining_harness(tmp_path, monkeypatch)
        _, report = harness.run()

        assert "compensation" not in report, (
            "compensation is a reaction to FAILURE -- an anticipated decline "
            f"must not trigger it; report={report}"
        )

    def test_the_surviving_successor_is_committed_not_left_loose(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A run that ends `ok` reaches `_scoped_commit`, so the operator is not
        handed an uncommitted baton to finish by hand -- the "relocated
        transcription" the module's own resume model exists to end."""
        harness = _declining_harness(tmp_path, monkeypatch)
        _, report = harness.run()

        assert report["commit_sha"]

    def test_the_predecessor_is_left_untouched_by_the_decline(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """DR-242's substance is unchanged: a predecessor that fails the gate
        is still never superseded, and the predecessor is left byte-identical.

        WHAT CHANGED (2026-09-12): the op IS now composed. The refusal moved to
        `handoff_archive_transition`'s own `mode == "supersede"` choke point,
        which is where it always belonged -- this wrapper's pre-check was
        defense in depth, and keeping it as an early return is what made a
        never-claimed predecessor unfixable (the coordinator-content-repo defect). What this
        guard protects is unchanged and is asserted below: nothing is mutated,
        nothing is archived, and no succession edge is written."""
        harness = _declining_harness(tmp_path, monkeypatch)
        harness.run()

        assert harness.archived_predecessor() is None
        # UNCHANGED, not absent: this vehicle declines via clause 4, so the
        # predecessor arrives already carrying its own recorded edge. The
        # guarantee is that the decline did not OVERWRITE it with the successor
        # this run minted -- which is clause 4's whole point.
        assert (
            harness.continued_into()
            == "state/handoffs/a-previously-recorded-successor.md"
        )
        assert "deployment_state: continued" not in harness.predecessor_text()


class TestAGenuineFailureStillCompensates:
    """Guard 2 of 3 -- the safety half, proving the fix did not disable the
    compensation path it narrows. Same never-claimed predecessor, but a
    directive genuinely raises."""

    def test_a_genuine_failure_still_compensates(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        harness = _declining_harness(tmp_path, monkeypatch)
        harness.fail_at = "d5"
        exit_code, report = harness.run()

        assert exit_code == ba_apply.apply_base.APPLY_EXIT_PARTIAL_MUTATION, report
        assert report["failed_directive"] == "d5"
        assert report["compensation"] == [
            {"directive_id": "d1", "attempted": True, "succeeded": True}
        ]
        # d1's pristine scaffold is removed exactly as it was before this fix.
        assert harness.live_handoffs() == ["predecessor.md"]

    def test_compensation_still_declines_to_delete_operator_content(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The compensator's own pristine gate is untouched: a scaffold
        carrying real prose survives a genuine failure, as it did before."""
        harness = _declining_harness(tmp_path, monkeypatch)
        harness.d1_body = "## What Was Accomplished\n\nReal operator prose.\n"
        harness.fail_at = "d5"
        assert harness.run()[0] == ba_apply.apply_base.APPLY_EXIT_PARTIAL_MUTATION

        stranded = [n for n in harness.live_handoffs() if n != "predecessor.md"]
        assert len(stranded) == 1
        assert "Real operator prose." in _live_handoff_path(harness, stranded[0]).read_text(
            encoding="utf-8"
        )


class TestTheReportDistinguishesTheTwoCases:
    """Guard 3 of 3. The live mis-read, twice over: `partial` read as "a
    directive declined as designed". `status` answers "did every directive that
    ran apply"; the top-level `degraded` list answers "did any directive
    decline". They are different questions and a caller can now separate them
    from either field."""

    def test_decline_reports_ok_and_failure_reports_partial(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        declined = _declining_harness(tmp_path, monkeypatch)
        _, decline_report = declined.run()

        failed = _declining_harness(tmp_path / "second", monkeypatch)
        failed.fail_at = "d5"
        _, failure_report = failed.run()

        assert decline_report["status"] == "ok"
        assert failure_report["status"] == "partial"
        assert "failed_directive" not in decline_report
        assert failure_report["failed_directive"] == "d5"
        assert [d["directive_id"] for d in decline_report["degraded"]] == ["d6"]

    def test_the_degrade_row_names_the_directive_the_cli_and_the_reason(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        harness = _declining_harness(tmp_path, monkeypatch)
        _, report = harness.run()

        assert len(report["degraded"]) == 1, report
        row = report["degraded"][0]
        assert row["directive_id"] == "d6"
        assert row["cli"] == "handoff.supersede_predecessor"
        assert row["reason"] == "predecessor-not-claimed-or-shipped"
        assert row["predecessor"] == _PRED_REL
        # The row now also relays the choke point's OWN refusal text, so a
        # reader learns which clause declined rather than only that something
        # did. Asserted by substring, not by whole-dict equality: the message
        # is the op's to word (docs/wiki/guard-messaging.md), and pinning it
        # verbatim here would make this suite a second owner of that text.
        assert "clause 4" in row["error"], row

    def test_a_clean_run_reports_an_empty_degraded_list(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Present-as-[] -- "nothing declined" and "this report does not say"
        must not read the same.

        Uses a conforming predecessor id (not the shared `_PREDECESSOR_FM`'s
        `HID-PRED`, which does not match handoff.schema.json's `handoff_id`
        pattern) -- this was the only test in this module whose run reached
        d6's real `handoff.archive_transition` compose, which validates the
        predecessor's frontmatter against the live schema. Every sibling test
        here declines before d6 composes, so the shared fixture's
        non-conforming id never gets validated there.

        2026-08-28: that real compose is GONE and does not come back --
        `handoff.archive_transition` is killed on the 200ms bar
        (`op_budget_suspension.SUSPENDED_OPS`), so this run now degrades like
        every other and the schema-validation coverage this docstring claimed
        is no longer here. The supersede return is faked to what the op
        produced before it was killed, because the subject under test is the
        REPORT contract (present-as-`[]`), not the op. Only d6's own op is
        faked -- every other in-process op still composes for real."""
        conforming_predecessor_fm = [
            line.replace("HID-PRED", "hnd-pred-a1b2c3") for line in _PREDECESSOR_FM
        ]
        harness = _ReplayHarness(
            tmp_path, monkeypatch, predecessor_fm=conforming_predecessor_fm
        )
        _real_invoke = ba_apply._invoke_op_in_process

        def _invoke(op_name, params, repo_root):
            if op_name != "handoff.archive_transition":
                return _real_invoke(op_name, params, repo_root)
            return {"exit_code": 0, "superseded": True, "moved": True}

        monkeypatch.setattr(ba_apply, "_invoke_op_in_process", _invoke)
        exit_code, report = harness.run()

        assert exit_code == ba_apply.APPLY_EXIT_OK, report
        assert report["degraded"] == []


class TestCollectDegradedNormalization:
    """`_collect_degraded` reads two in-tree degrade shapes: a single dict (d4,
    d6) and d3's LIST of per-field degrade rows. Both flatten to the same row
    shape, so a caller never branches on which handler produced the entry."""

    def test_a_list_valued_degrade_flattens_to_one_row_per_entry(self) -> None:
        report = {
            "results": [
                {
                    "id": "d3",
                    "detail": {
                        "cli": "handoff.author_fork",
                        "degraded": [
                            {"field": "origin_branch", "reason": "unresolvable"},
                            {"field": "origin_sha", "reason": "unresolvable"},
                        ],
                    },
                }
            ]
        }
        assert ba_apply._collect_degraded(report) == [
            {
                "directive_id": "d3",
                "cli": "handoff.author_fork",
                "field": "origin_branch",
                "reason": "unresolvable",
            },
            {
                "directive_id": "d3",
                "cli": "handoff.author_fork",
                "field": "origin_sha",
                "reason": "unresolvable",
            },
        ]

    def test_a_null_degrade_contributes_no_row(self) -> None:
        report = {
            "results": [
                {"id": "d4", "detail": {"cli": "render-project-tracker", "degraded": None}},
                {"id": "d5", "detail": {"cli": "session-claim-cli"}},
                {"id": "d1", "already_satisfied": True, "detail": None},
            ]
        }
        assert ba_apply._collect_degraded(report) == []

    def test_a_report_with_no_results_key_is_not_an_error(self) -> None:
        assert ba_apply._collect_degraded({"landed": []}) == []


class TestTheDeclineIsVisibleAtTheHandlerSeam:
    """The unit-level shape of the degrade the report rows above are built
    from, asserted without a whole `apply()` run."""

    def test_a_choke_point_refusal_returns_a_degrade_and_keeps_the_successor(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Renamed from `..._never_composes_the_op` (2026-09-12).

        The op IS composed now, deliberately: this wrapper stopped pre-empting
        the decision, and `handoff_archive_transition`'s own
        `mode == "supersede"` block makes the call. Asserting "never composed"
        pinned the early return that made a never-claimed predecessor
        unfixable -- the coordinator-content-repo defect. What this guard is actually for is
        unchanged and asserted below: a refusal comes back as a DEGRADE, and
        the successor this run minted survives it."""
        from coordinator_core.test_baton_assemble import (
            _seed_filled_successor,
            _write_artifact,
        )

        successor_rel = "state/handoffs/2026-08-03-successor-declined.md"
        successor_abs = _seed_filled_successor(tmp_path / successor_rel)
        _write_artifact(tmp_path / _PRED_REL, ["title: never claimed"])

        calls: list[tuple] = []

        def _fake_invoke(op_name, params, repo_root):
            calls.append((op_name, params))
            return {
                "exit_code": 1,
                "transition": {
                    "exit_code": 1,
                    "superseded": False,
                    # The STRUCTURED discriminator is what apply keys on. It is
                    # set on every `mode='supersede'` choke-point refusal; the
                    # prose beside it is the op's to reword freely, which is
                    # exactly why the wrapper no longer prefix-matches it.
                    "choke_point_refusal": True,
                    "error": (
                        "mode='supersede' refused: state/handoffs/predecessor.md "
                        "was never claimed or shipped, and the attested succession "
                        "(DR-242 Amendment A2 section 7.3) was not admitted — "
                        "clause 3 (identity-checked edge): this predecessor carries "
                        "handoff_id 'hnd-pred-1a2b4c' but the successor carries no "
                        "'predecessor_id' to check it against"
                    ),
                },
            }

        monkeypatch.setattr(ba_apply, "_invoke_op_in_process", _fake_invoke)

        result = ba_apply._dispatch_handoff_supersede_predecessor(
            [_PRED_REL, successor_rel, successor_rel], tmp_path
        )

        assert len(calls) == 1, "the wrapper now composes and lets the op decide"
        # The attestation is a ContextVar, not a param -- there is deliberately
        # no `attested_succession` key to assert on. `test_archive_transition_
        # attested_succession.py` pins that a supplied param is IGNORED.
        assert "attested_succession" not in calls[0][1]["transition"]
        assert successor_abs.exists(), (
            "a choke-point refusal must not delete the successor this run minted"
        )
        assert result["result"] is None
        assert result["degraded"]["reason"] == "predecessor-not-claimed-or-shipped"
        assert result["degraded"]["predecessor"] == _PRED_REL
        assert "clause 3" in result["degraded"]["error"]


class TestAKilledArchiveTransitionDegradesToo:
    """Guard 4 of 4 (2026-08-28) -- the SECOND door onto the 2026-08-03 defect
    this module was written for, reached without touching the DR-242 gate.

    `handoff.archive_transition` was killed on the 200ms bar
    (`op_budget_suspension.SUSPENDED_OPS`, p50 250ms), so `get_op_handler`
    raises `OpSuspendedError` from inside d6's `try:` block. That landed in the
    generic `except Exception: _cleanup_successor(); raise`, which is exactly
    the deterministic mint-then-delete loop the module docstring records --
    only now it fired for EVERY `/handoff` in the repo, not just an unclaimed
    predecessor. Live repro, agent-klabauter 2026-08-28: three consecutive
    `baton-assemble apply handoff` runs, each `status: partial`,
    `failed_directive: d6`, `compensation: [d5, d1] succeeded: true`, successor
    gone every time.

    A suspension refusal fires BEFORE the op is composed, so the predecessor is
    byte-identical and nothing is half-applied -- the same not-applicable shape
    the DR-242 gate degrades on, which is why it degrades rather than raises.

    THE TRAP, stated here because the cheap fix is the wrong one: widening d6's
    tolerance until the symptom stops (catching `Exception`, or keying on the
    message text) also swallows a genuine `superseded is False` return, which is
    the half-applied succession this directive exists to eliminate. The negative
    case is in this same class, one test below, for that reason.
    """

    def _seam_args(self, tmp_path, *, filled: bool = True):
        from coordinator_core.test_baton_assemble import (
            _render_real_scaffold,
            _seed_filled_successor,
            _write_artifact,
        )

        successor_rel = "state/handoffs/2026-08-28-successor-suspended.md"
        successor_abs = (
            _seed_filled_successor(tmp_path / successor_rel)
            if filled
            else _render_real_scaffold(tmp_path / successor_rel)
        )
        # CLAIMED, unlike `_declining_harness` above: the DR-242 gate must pass
        # so the handler reaches the op-composition seam under test.
        _write_artifact(tmp_path / _PRED_REL, list(_PREDECESSOR_FM))
        return successor_rel, successor_abs

    def test_a_killed_housekeeping_op_degrades_and_keeps_the_successor(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from coordinator_core.op_budget_suspension import OpSuspendedError

        successor_rel, successor_abs = self._seam_args(tmp_path)

        def _suspended(op_name, params, repo_root):
            raise OpSuspendedError(f"{op_name} is off: p50 250ms against a 200ms bar")

        monkeypatch.setattr(ba_apply, "_invoke_op_in_process", _suspended)

        result = ba_apply._dispatch_handoff_supersede_predecessor(
            [_PRED_REL, successor_rel, successor_rel], tmp_path
        )

        assert successor_abs.exists(), (
            "a suspension refusal composes nothing, so the successor d1 minted "
            "must survive -- deleting it is the mint-then-delete loop this "
            "module exists to prevent"
        )
        assert result["result"] is None
        # Renamed from "archive-transition-off" 2026-08-28 with d6's rewire
        # onto `handoff.housekeeping`: the reason names WHICH op is off, and
        # after the rewire `handoff.archive_transition`'s key is never resolved
        # on this path at all -- so the old string named an op that could no
        # longer be the cause of this degrade.
        assert result["degraded"]["reason"] == "housekeeping-off"
        assert result["degraded"]["predecessor"] == _PRED_REL
        assert result["degraded"]["continued_into"] == successor_rel

    def test_a_half_applied_succession_still_raises_and_still_cleans_up(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The negative half, co-located deliberately. `superseded is False` is
        reached only AFTER the op has run, where the predecessor may be
        half-stamped -- it must keep raising. A fix that made the suspension
        case degrade by broadening the `except` would turn this green while
        silently restoring the stranding defect."""
        successor_rel, successor_abs = self._seam_args(tmp_path, filled=False)
        monkeypatch.setattr(ba_apply, "_successor_unfilled_reasons", lambda root, rel: [])

        monkeypatch.setattr(
            ba_apply,
            "_invoke_op_in_process",
            lambda op_name, params, repo_root: {
                "exit_code": 0,
                "superseded": False,
                "retained": True,
                "retain_reason": "live-child",
            },
        )

        with pytest.raises(RuntimeError, match="did not supersede"):
            ba_apply._dispatch_handoff_supersede_predecessor(
                [_PRED_REL, successor_rel, successor_rel], tmp_path
            )

        assert not successor_abs.exists(), (
            "a genuine half-applied succession still aborts the mint -- the "
            "pristine scaffold is removed exactly as it was before this fix"
        )


def test_the_module_under_test_is_importable_without_a_repo() -> None:
    """Guards the import idiom above -- this package had no `tests/` directory
    before 2026-08-03, so the seam is new."""
    assert ba.KINDS
