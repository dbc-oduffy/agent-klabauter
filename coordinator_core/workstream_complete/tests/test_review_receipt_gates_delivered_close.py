"""
coordinator_core.workstream_complete.tests.test_review_receipt_gates_delivered_close
— red-first suite for docs/plans/2026-08-27-the-review-gate-measures-the-whole-session.md,
chunk C1 (AC6/AC7/AC13).

Purpose: prove, against the REAL `workstream_complete.brief()` path (never a mock of
the gate under test), that a plan can reach `d-stamp-plan-implemented` today with zero
review logged and nothing observing it — and pin the interface C2/C3/C4 build against,
so the fix chunks have a fixed target rather than a fresh design choice each.

Pinned interface (not yet implemented — every test below is RED at authoring time,
AC13; each case's captured failure lives in this plan's C1 sidecar, not inline here,
per the run-report contract):

  - `workstream_complete.ReviewReceiptGate` — a `NamedTuple(applies, blocks, detail)`,
    the same shape family as `OpenSpineRowGate`/`LandedReconciliationGate`.
  - `workstream_complete._compute_review_receipt_gate(root, sid, target_status)` — the
    SOLE call site (AC7 leg ii) that decides whether `target_status` may be reached
    without a receipt. Reads `state/subagent-share/<sid>/*.md` sidecars; a sidecar
    counts as a receipt iff its frontmatter `agent_type` (the `coordinator:` prefix
    stripped, if present) names a member of
    `coordinator_core.ops.review_trail_write._DELEGATE_REVIEWERS`, AND its body (the
    text after the frontmatter fence) is non-blank (AC5 — a blank sidecar is an
    aborted review, not a pass). No boolean/optional parameter may exist on this
    function that skips the check (AC7 leg ii).
  - `workstream_complete._status_requires_review_receipt(status)` — constraint 2's
    total mapping: `False` for `superseded`/`abandoned`/`closed` only; `True` for every other
    `_LEG_A_TERMINAL_PLAN_STATUS` member AND any unrecognised value (fail toward more
    review, constraint 4).
  - `brief()`'s envelope grows `gates["review_receipt"]` (mirroring
    `gates["open_spine_row_worklist"]`/`gates["landed_reconciliation"]`'s own shape:
    `{"applies": bool, "blocks": bool, "detail": str}`), and — when it blocks — a new
    judgment point `jp-review-receipt-block-stamp` gating `d-stamp-plan-implemented`
    via `depends_on`, mirroring `jp-open-spine-rows-block-stamp`'s wiring pattern
    exactly (see `test_workstream_complete.py::test_open_spine_row_gate_blocks_the_
    implemented_stamp` for the sibling this pattern is copied from).

Negative-spec: this suite does NOT exercise AC2b's claim-window join (baton
`claimed_at` vs. sidecar timestamp) — that join is C4's own scope (AC2b is discharged
by C4, not listed under C1's AC6). A session-id match plus a non-blank, correctly-typed
sidecar is sufficient for this suite's fixtures.

Run scoped only:
    python -m pytest coordinator_core/workstream_complete/tests/test_review_receipt_gates_delivered_close.py -q
"""

from __future__ import annotations

import inspect
import subprocess
import time
from pathlib import Path

import pytest
import yaml

import coordinator_core.workstream_complete as wsc
from coordinator_core.testing import git_setup
from coordinator_core.subagent_sandbox import provision_report
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_SID = "testsid123"


def _gate(disposition: str = "single-session", **overrides) -> wsc.SessionShapeGate:
    """Minimal `SessionShapeGate` fixture, same shape/defaults as
    `test_workstream_complete.py::_gate` — duplicated locally rather than imported,
    since that module is a test file (no public re-export) and this suite's own
    `writes:` scope does not include it."""
    fields = dict(
        sid=_SID,
        disposition=disposition,
        consumed_handoff="",
        diagnostics=[],
        consumed_handoff_paths=(),
        detection={},
    )
    fields.update(overrides)
    return wsc.SessionShapeGate(**fields)


def _patch_gate(monkeypatch: pytest.MonkeyPatch, gate: wsc.SessionShapeGate) -> None:
    monkeypatch.setattr(wsc, "compute_session_shape_gate", lambda root, history=None: gate)


def _write_clean_plan(tmp_path: Path, slug: str, status: str = "draft") -> None:
    plan_path = tmp_path / "docs" / "plans" / f"{slug}.md"
    plan_path.parent.mkdir(parents=True, exist_ok=True)
    plan_path.write_text(
        f"---\ntitle: \"a plan\"\nstatus: {status}\n---\n\n"
        "# a plan\n\n## Tasks\n\n```yaml plan-tasks\n"
        "- id: C1\n  title: Shipped row\n  disposition: coded\n  disposition_ref: abc123\n"
        "\n```\n",
        encoding="utf-8",
    )


def _write_sidecar(
    tmp_path: Path,
    sid: str,
    agent_type: str = "coordinator:code-reviewer",
    body: str = "## Findings\n\nReal review content here.\n",
    stamped_at: str = "2026-08-27T13:00:00+00:00",
    with_receipt: bool = True,
    receipt_key: str = "review_receipt",
) -> Path:
    """Write a reviewer sidecar as the dispatch seam actually writes one.

    C11: the receipt block is produced by ``provision_report``'s OWN splice
    functions, not hand-rolled here. That coupling is the point — the gate's
    contract is with the bytes the dispatch seam emits, so a change to
    ``_splice_review_receipt``'s shape must break these tests rather than
    silently diverge from them. Hand-writing the block would let the writer and
    the reader drift apart, which is the class of defect C11 exists to close.

    ``with_receipt=False`` writes the sidecar WITHOUT any receipt block, leaving
    only the generic provisioning frontmatter every provisioned agent gets. That
    is the fixture proving the gate does not accept the header as a substitute.
    """
    from coordinator_core.subagent_sandbox import provision_report

    sidecar_dir = tmp_path / "state" / "subagent-share" / sid
    sidecar_dir.mkdir(parents=True, exist_ok=True)
    sidecar_path = sidecar_dir / f"{agent_type.replace(':', '')}.deadbeef01.md"
    doc = (
        f"---\nstatus: complete\nagent_type: {agent_type}\nlead_session_id: {sid}\n"
        "commits: []\n---\n\n" + body
    )
    if with_receipt:
        splice = (
            provision_report._splice_review_receipt
            if receipt_key == "review_receipt"
            else provision_report._splice_integrator_receipt
        )
        doc = splice(doc, sid, "deadbeef01", agent_type, stamped_at)
    sidecar_path.write_text(doc, encoding="utf-8")
    return sidecar_path


def _stamp_directive(decision_object) -> dict:
    return next(
        d for d in decision_object["directives"] if d["id"] == "d-stamp-plan-implemented"
    )


def _depends_on(directive: dict) -> list:
    depends_on = directive.get("depends_on")
    if depends_on is None:
        return []
    return [depends_on] if isinstance(depends_on, str) else list(depends_on)


# ---------------------------------------------------------------------------
# (a) no receipt, terminal status requiring one -> must REFUSE
#     today: closes clean -- gates["review_receipt"] does not exist at all.
# ---------------------------------------------------------------------------


def test_no_receipt_blocks_the_implemented_stamp(monkeypatch, tmp_path):
    _patch_gate(monkeypatch, _gate())
    _write_clean_plan(tmp_path, "no-receipt-plan")
    # Deliberately no `state/subagent-share/<sid>/` sidecar at all.

    decision_object = wsc.brief(
        decisions={"governing_plan_slug": "no-receipt-plan", "subject": "x"}, repo_root=tmp_path
    )

    review_receipt_gate = decision_object["gates"]["review_receipt"]
    assert review_receipt_gate["applies"] is True
    assert review_receipt_gate["blocks"] is True

    jp_ids = {jp["id"] for jp in decision_object["judgment_points"]}
    assert "jp-review-receipt-block-stamp" in jp_ids
    assert "jp-review-receipt-block-stamp" in _depends_on(_stamp_directive(decision_object))


# ---------------------------------------------------------------------------
# (b) receipt linking a FILLED sidecar -> must SUCCEED
# ---------------------------------------------------------------------------


def test_filled_reviewer_sidecar_receipt_unblocks_the_implemented_stamp(monkeypatch, tmp_path):
    _patch_gate(monkeypatch, _gate())
    _write_clean_plan(tmp_path, "filled-receipt-plan")
    _write_sidecar(tmp_path, _SID, body="## Findings\n\nReal review content here.\n")

    decision_object = wsc.brief(
        decisions={"governing_plan_slug": "filled-receipt-plan", "subject": "x"}, repo_root=tmp_path
    )

    review_receipt_gate = decision_object["gates"]["review_receipt"]
    assert review_receipt_gate["blocks"] is False

    jp_ids = {jp["id"] for jp in decision_object["judgment_points"]}
    assert "jp-review-receipt-block-stamp" not in jp_ids
    assert "jp-review-receipt-block-stamp" not in _depends_on(_stamp_directive(decision_object))


# ---------------------------------------------------------------------------
# (c) receipt linking a BLANK sidecar -> must REFUSE (AC5: abort is not a pass)
# ---------------------------------------------------------------------------


def test_blank_reviewer_sidecar_receipt_still_blocks_the_implemented_stamp(monkeypatch, tmp_path):
    _patch_gate(monkeypatch, _gate())
    _write_clean_plan(tmp_path, "blank-receipt-plan")
    _write_sidecar(tmp_path, _SID, body="")  # aborted review: frontmatter only, no body

    decision_object = wsc.brief(
        decisions={"governing_plan_slug": "blank-receipt-plan", "subject": "x"}, repo_root=tmp_path
    )

    review_receipt_gate = decision_object["gates"]["review_receipt"]
    assert review_receipt_gate["blocks"] is True

    jp_ids = {jp["id"] for jp in decision_object["judgment_points"]}
    assert "jp-review-receipt-block-stamp" in jp_ids
    assert "jp-review-receipt-block-stamp" in _depends_on(_stamp_directive(decision_object))


# ---------------------------------------------------------------------------
# (d) AC4/AC7 leg i -- enum-exhaustive: every _LEG_A_TERMINAL_PLAN_STATUS member,
#     plus one unrecognised sentinel, no receipt.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status",
    sorted(wsc._LEG_A_TERMINAL_PLAN_STATUS) + ["totally-unrecognised-sentinel-status"],
)
def test_status_requires_review_receipt_is_total_and_names_only_the_escape_hatch(status):
    requires_receipt = wsc._status_requires_review_receipt(status)
    if status in ("superseded", "abandoned", "closed"):
        assert requires_receipt is False, f"{status!r} is constraint 2's escape hatch"
    else:
        assert requires_receipt is True, (
            f"{status!r} is not superseded/abandoned/closed and must require a receipt "
            "(constraint 2's mapping is total, not partial; an unrecognised status "
            "resolves toward requiring review per constraint 4)"
        )


# ---------------------------------------------------------------------------
# AC7 leg ii -- call-site cardinality: the receipt check has exactly one call
# site and no boolean/optional bypass parameter, via inspect.signature (not a
# grep for "override").
# ---------------------------------------------------------------------------


def test_receipt_check_has_exactly_one_call_site_and_no_bypass_parameter():
    gate_fn = wsc._compute_review_receipt_gate

    signature = inspect.signature(gate_fn)
    for parameter in signature.parameters.values():
        is_boolish_default = isinstance(parameter.default, bool)
        assert not is_boolish_default, (
            f"{gate_fn.__name__} carries a boolean-default parameter "
            f"{parameter.name!r} -- a bypassable receipt check is not a floor "
            "(constraint 2)"
        )
        assert parameter.default is not None or parameter.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        ) and parameter.default is inspect.Parameter.empty, (
            f"{gate_fn.__name__} carries an Optional-defaulted parameter "
            f"{parameter.name!r} -- no skip path may exist for the receipt check"
        )

    source = inspect.getsource(wsc)
    call_marker = f"{gate_fn.__name__}("
    def_marker = f"def {gate_fn.__name__}("
    total_occurrences = source.count(call_marker)
    def_occurrences = source.count(def_marker)
    call_site_count = total_occurrences - def_occurrences
    assert call_site_count == 1, (
        f"{gate_fn.__name__} must be wired at exactly one call site inside "
        f"workstream_complete/__init__.py (found {call_site_count}) -- a second "
        "call site is exactly the kind of override key constraint 2 forbids"
    )


# ---------------------------------------------------------------------------
# C3 / AC2 -- review-integrator finishing stamps its OWN receipt at the same
# provision_report._provision seam, distinguishable from the reviewer's
# (AC1/C2) receipt so "review ran" and "findings were applied" stay
# separately legible on the same sidecar shape family.
# ---------------------------------------------------------------------------

_INTEGRATOR_TYPE = "coordinator:review-integrator"
_REVIEWER_TYPE = "coordinator:code-reviewer"


@pytest.fixture
def integrator_git_repo(tmp_path: Path) -> Path:
    """Real, empty git repo -- mirrors test_provision_report.py's own
    ``git_repo`` fixture. ``resolve_git_root`` spawns ``git rev-parse
    --show-toplevel`` (not a bare ``.git``-entry walk — that cheaper walk is
    ``resolve_git_root_cheap``, a different, miss-mode-only resolver this
    seam does not use), so a synthetic ``.git`` marker directory resolves to
    ``None`` here and every ``_provision`` call in this section would
    silently no-op. ``no_console_creationflags()`` suppresses the console
    popup a leaf `git.exe` spawn otherwise triggers headless on Windows."""
    git_setup.run(
        ["git", "init", "-q"], cwd=tmp_path, check=True, **no_console_creationflags()
    )
    git_setup.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=tmp_path,
        check=True,
        **no_console_creationflags(),
    )
    git_setup.run(
        ["git", "config", "user.name", "Test"], cwd=tmp_path, check=True, **no_console_creationflags()
    )
    return tmp_path


@pytest.fixture
def integrator_policy_path(tmp_path: Path) -> Path:
    policy = {
        "confined": [],
        "exempt": [],
        "sanctioned_dirs": [],
        "report_sidecar": [_INTEGRATOR_TYPE, _REVIEWER_TYPE],
    }
    path = tmp_path / "subagent-sandbox-policy.yaml"
    path.write_text(yaml.safe_dump(policy), encoding="utf-8")
    return path


def test_is_review_integrator_matches_only_the_integrator_persona():
    assert provision_report._is_review_integrator("coordinator:review-integrator", "") is True
    assert provision_report._is_review_integrator("", "coordinator:review-integrator") is True
    assert provision_report._is_review_integrator("coordinator:code-reviewer", "") is False
    assert provision_report._is_review_integrator("", "") is False


def test_integrator_receipt_key_is_distinguishable_from_the_reviewer_receipt_key():
    """AC2's own wording -- the two receipts must be separately legible, not
    merely both present under one shared key."""
    review_doc = provision_report._splice_review_receipt(
        "---\n\n## Findings\n\n", "sid1", "agent1", "coordinator:code-reviewer", "2026-08-27T00:00:00Z"
    )
    integrator_doc = provision_report._splice_integrator_receipt(
        "---\n\n## Findings\n\n", "sid1", "agent1", "coordinator:review-integrator", "2026-08-27T00:00:00Z"
    )
    assert "review_receipt:" in review_doc
    assert "integrator_receipt:" not in review_doc
    assert "integrator_receipt:" in integrator_doc
    assert "review_receipt:" not in integrator_doc


def test_provision_stamps_integrator_receipt_on_review_integrator_dispatch(
    integrator_git_repo, integrator_policy_path
):
    payload = {
        "session_id": "leadsid123",
        "agent_type": _INTEGRATOR_TYPE,
        "provision_key": "review-integrator.deadbeef",
    }
    sidecar_path = provision_report._provision(payload, str(integrator_policy_path), str(integrator_git_repo))

    assert sidecar_path is not None
    text = (integrator_git_repo / sidecar_path).read_text(encoding="utf-8")
    assert "integrator_receipt:" in text
    assert "review_receipt:" not in text
    assert "session_id: leadsid123" in text
    assert f"agent_type: {_INTEGRATOR_TYPE}" in text


def test_provision_stamps_review_receipt_not_integrator_receipt_on_reviewer_dispatch(
    integrator_git_repo, integrator_policy_path
):
    payload = {
        "session_id": "leadsid456",
        "agent_type": _REVIEWER_TYPE,
        "provision_key": "code-reviewer.deadbeef",
    }
    sidecar_path = provision_report._provision(payload, str(integrator_policy_path), str(integrator_git_repo))

    assert sidecar_path is not None
    text = (integrator_git_repo / sidecar_path).read_text(encoding="utf-8")
    assert "review_receipt:" in text
    assert "integrator_receipt:" not in text


# ---------------------------------------------------------------------------
# C4 / AC2b — the claim-window join: a receipt's `spawned_at` must not fall
# strictly before the covering baton's own `claimed_at` (read off the
# consumed handoff's frontmatter, the same text `_read_consumed_handoff_
# text` already reads elsewhere on this path -- no new git spawn, no
# `baton_assemble` hop).
# ---------------------------------------------------------------------------


def _write_consumed_handoff(tmp_path: Path, claimed_at: str) -> str:
    handoff_dir = tmp_path / "state" / "handoffs"
    handoff_dir.mkdir(parents=True, exist_ok=True)
    handoff_path = handoff_dir / "2026-08-27-covering-baton.md"
    handoff_path.write_text(
        f"---\nkind: session-handoff\nclaimed_at: {claimed_at}\n---\n\nbody\n",
        encoding="utf-8",
    )
    return "state/handoffs/2026-08-27-covering-baton.md"


def test_receipt_stamped_before_the_claim_window_start_does_not_count(monkeypatch, tmp_path):
    consumed_handoff = _write_consumed_handoff(tmp_path, claimed_at="2026-08-27T12:00:00+00:00")
    _patch_gate(monkeypatch, _gate(consumed_handoff=consumed_handoff))
    _write_clean_plan(tmp_path, "stale-receipt-plan")
    # C11: the receipt block's own `stamped_at` predates this baton's claim --
    # a stale receipt from an EARLIER baton, exactly the hazard AC2b's claim
    # window exists to exclude. Set on the receipt the dispatch seam writes,
    # not on the sidecar header, because the header is not what the gate reads.
    _write_sidecar(tmp_path, _SID, stamped_at="2026-08-27T10:00:00+00:00")

    decision_object = wsc.brief(
        decisions={"governing_plan_slug": "stale-receipt-plan", "subject": "x"}, repo_root=tmp_path
    )

    review_receipt_gate = decision_object["gates"]["review_receipt"]
    assert review_receipt_gate["blocks"] is True

    jp_ids = {jp["id"] for jp in decision_object["judgment_points"]}
    assert "jp-review-receipt-block-stamp" in jp_ids


def test_receipt_stamped_inside_the_claim_window_counts(monkeypatch, tmp_path):
    consumed_handoff = _write_consumed_handoff(tmp_path, claimed_at="2026-08-27T12:00:00+00:00")
    _patch_gate(monkeypatch, _gate(consumed_handoff=consumed_handoff))
    _write_clean_plan(tmp_path, "fresh-receipt-plan")
    _write_sidecar(tmp_path, _SID, stamped_at="2026-08-27T13:00:00+00:00")

    decision_object = wsc.brief(
        decisions={"governing_plan_slug": "fresh-receipt-plan", "subject": "x"}, repo_root=tmp_path
    )

    review_receipt_gate = decision_object["gates"]["review_receipt"]
    assert review_receipt_gate["blocks"] is False

    jp_ids = {jp["id"] for jp in decision_object["judgment_points"]}
    assert "jp-review-receipt-block-stamp" not in jp_ids


def test_generic_provisioning_frontmatter_without_a_receipt_block_does_not_count(
    monkeypatch, tmp_path
):
    """C11 — THE TEST THAT GOES RED IF C2's SPLICE IS REVERTED (AC13).

    The gate's first implementation keyed on the sidecar's top-level
    `agent_type` / `lead_session_id` / `spawned_at`. Those are written for
    EVERY provisioned agent by `_provision`, so the gate passed identically
    with the entire receipt mechanism deleted: AC1 and AC2's stamp was
    decorative and nothing observed its absence.

    This fixture is precisely that state — a reviewer-typed sidecar with a
    non-blank body and correct session id, provisioned exactly as any agent
    is, but carrying NO `review_receipt:` block because no dispatch seam
    stamped one. It MUST block. If someone reverts `_splice_review_receipt`,
    or "simplifies" the gate back to reading the header, this test is what
    fails.
    """
    consumed_handoff = _write_consumed_handoff(tmp_path, claimed_at="2026-08-27T12:00:00+00:00")
    _patch_gate(monkeypatch, _gate(consumed_handoff=consumed_handoff))
    _write_clean_plan(tmp_path, "header-only-plan")
    sidecar = _write_sidecar(tmp_path, _SID, with_receipt=False)

    text = sidecar.read_text(encoding="utf-8")
    # Guard the fixture itself: it must genuinely look eligible on every
    # header field, or this test would pass for the wrong reason.
    assert "review_receipt:" not in text
    assert "agent_type: coordinator:code-reviewer" in text
    assert f"lead_session_id: {_SID}" in text
    assert "Real review content here." in text

    decision_object = wsc.brief(
        decisions={"governing_plan_slug": "header-only-plan", "subject": "x"}, repo_root=tmp_path
    )

    review_receipt_gate = decision_object["gates"]["review_receipt"]
    assert review_receipt_gate["blocks"] is True

    jp_ids = {jp["id"] for jp in decision_object["judgment_points"]}
    assert "jp-review-receipt-block-stamp" in jp_ids


def test_prime_exit_criterion_falsifier_end_to_end(monkeypatch, tmp_path, integrator_git_repo):
    """PROMOTED FALSIFIER for this plan's prime exit criterion (Phase 4 step 3.5).

    Runs `falsifier.how` in full: a baton whose work has had NO review dispatched
    attempts the `d-stamp-plan-implemented` stamp; then a reviewer AND an
    integrator are dispatched over the same work and it attempts again.

    What this covers that no sibling test does: the receipts here are written by
    the REAL `provision_report._provision` — an actual simulated dispatch —
    rather than by `_write_sidecar`'s call to the splice helper. That is what
    discharges `expected_when_true`'s "a receipt ... that no one hand-wrote".

    Measured, not assumed: neuter provisioning's reviewer eligibility (so
    `_provision` stops stamping while the splice helpers stay intact) and FOUR
    tests in this file go red — the three `test_provision_stamps_*` /
    `test_is_review_integrator_*` siblings, and this one. The siblings catch it
    at the WRITER (they assert on the sidecar's bytes); this is the only one
    that catches it at the GATE, i.e. the only one that proves the close
    actually refuses when no receipt was stamped. That end-to-end reach is its
    reason to exist, not exclusivity.

    Arrived red-demonstrated at plan altitude: `baseline_output` at `da0cd0e74`
    records the stamp being reachable with zero review logged, unconditionally.
    """
    from coordinator_core.subagent_sandbox.provision_report import _provision

    consumed_handoff = _write_consumed_handoff(tmp_path, claimed_at="2026-08-27T12:00:00+00:00")
    _patch_gate(monkeypatch, _gate(consumed_handoff=consumed_handoff))
    _write_clean_plan(tmp_path, "falsifier-plan")

    policy = tmp_path / "subagent-sandbox-policy.yaml"
    policy.write_text(
        f"report_sidecar:\n  - coordinator:code-reviewer\n  - {_INTEGRATOR_TYPE}\n",
        encoding="utf-8",
    )

    def _brief():
        return wsc.brief(
            decisions={"governing_plan_slug": "falsifier-plan", "subject": "x"},
            repo_root=tmp_path,
        )

    # --- attempt 1: no review dispatched -> must REFUSE, naming what is missing
    first = _brief()
    assert first["gates"]["review_receipt"]["applies"] is True
    assert first["gates"]["review_receipt"]["blocks"] is True
    assert "dispatch a reviewer" in first["gates"]["review_receipt"]["detail"]
    assert "jp-review-receipt-block-stamp" in {jp["id"] for jp in first["judgment_points"]}
    stamp = next(
        (d for d in first["directives"] if d["id"] == "d-stamp-plan-implemented"), None
    )
    assert stamp is not None
    assert "jp-review-receipt-block-stamp" in (stamp.get("depends_on") or [])

    # --- dispatch a reviewer, mechanically -- RRI-M4: the review-integrator
    # is retired, so "findings were applied" is read directly off the
    # reviewer's own sidecar's verified `findings_ledger` stamp, never a
    # separate integrator dispatch.
    from coordinator_core.ops.review_findings_ledger import _stamp_frontmatter_key

    rel = _provision(
        {"agent_id": "aaaa111122223333", "agent_type": "coordinator:code-reviewer", "session_id": _SID},
        str(policy),
        str(tmp_path),
    )
    assert rel, "_provision declined to provision coordinator:code-reviewer"
    sidecar = tmp_path / rel
    # The receipt must already be there, stamped at DISPATCH, before the
    # agent has written a single word of findings -- that is what makes
    # blank-vs-filled meaningful rather than a proxy for "did it finish".
    assert "receipt:" in sidecar.read_text(encoding="utf-8")
    doc = sidecar.read_text(encoding="utf-8") + "\n## Findings\n\nA real finding.\n"
    doc = _stamp_frontmatter_key(
        doc,
        "findings_ledger",
        "{rows: 1, applied: 1, em_rejected: 0, suspended: 0, verified_at: 2026-08-27T13:05:00Z}",
    )
    sidecar.write_text(doc, encoding="utf-8")

    # --- attempt 2: must SUCCEED, and the verified ledger must be legible
    second = _brief()
    gate_2 = second["gates"]["review_receipt"]
    assert gate_2["blocks"] is False
    assert "review receipt found" in gate_2["detail"]
    assert "findings ledger verified" in gate_2["detail"]
    assert "jp-review-receipt-block-stamp" not in {jp["id"] for jp in second["judgment_points"]}


def test_stale_same_session_receipt_with_no_consumed_handoff_still_counts(monkeypatch, tmp_path):
    """F6 (docs/plans/2026-08-27-the-review-gate-measures-the-whole-session.md):
    pins the accepted-but-unglamorous behavior `_resolve_baton_claim_window_start`'s
    corrected docstring now names explicitly. No consumed handoff -> the claim
    window is unbounded below, so a receipt stamped EARLIER in the SAME session
    still counts -- no `claimed_at` bound could ever exclude it, since a
    same-session receipt matches `sid` by construction. Session-id + non-blank
    body (AC5) is the only floor in this case, and this test documents that as a
    product decision rather than an unnoticed hole."""
    _patch_gate(monkeypatch, _gate(consumed_handoff=""))
    _write_clean_plan(tmp_path, "stale-same-session-plan")
    # A receipt stamped well before "now", from no consumed handoff (single
    # session, no baton to bound against) -- this must still unblock the close.
    _write_sidecar(tmp_path, _SID, stamped_at="2020-01-01T00:00:00+00:00")

    decision_object = wsc.brief(
        decisions={"governing_plan_slug": "stale-same-session-plan", "subject": "x"}, repo_root=tmp_path
    )

    review_receipt_gate = decision_object["gates"]["review_receipt"]
    assert review_receipt_gate["blocks"] is False


def test_verified_findings_ledger_is_reported_but_never_required(monkeypatch, tmp_path):
    """AC2 at the READING end, RRI-M4 repoint: "findings were applied" stays
    separately legible without becoming a second gate.

    Two halves, because either alone would let a defect through:
      (a) a reviewer receipt with no verified findings_ledger UNBLOCKS, and
          the detail says the ledger is absent -- requiring one would block
          every close whose review found nothing to apply, which the plan
          never asked for;
      (b) a verified findings_ledger stamp ALONE (no review_receipt) does
          not unblock -- it is not a substitute for review having happened
          (constraint 4: ambiguity resolves toward requiring review).
    """
    from coordinator_core.ops.review_findings_ledger import _stamp_frontmatter_key

    consumed_handoff = _write_consumed_handoff(tmp_path, claimed_at="2026-08-27T12:00:00+00:00")
    _patch_gate(monkeypatch, _gate(consumed_handoff=consumed_handoff))

    # (a) reviewer receipt only, no findings_ledger stamp
    _write_clean_plan(tmp_path, "reviewer-only-plan")
    _write_sidecar(tmp_path, _SID, stamped_at="2026-08-27T13:00:00+00:00")
    gate_a = wsc.brief(
        decisions={"governing_plan_slug": "reviewer-only-plan", "subject": "x"}, repo_root=tmp_path
    )["gates"]["review_receipt"]
    assert gate_a["blocks"] is False
    assert "no verified findings ledger" in gate_a["detail"]

    # (b) a verified findings_ledger stamp with no review_receipt -- wipe the
    # reviewer sidecar first
    for stale in (tmp_path / "state" / "subagent-share" / _SID).glob("*.md"):
        stale.unlink()
    _write_clean_plan(tmp_path, "ledger-only-plan")
    sidecar = _write_sidecar(
        tmp_path,
        _SID,
        stamped_at="2026-08-27T13:00:00+00:00",
        with_receipt=False,
    )
    doc = _stamp_frontmatter_key(
        sidecar.read_text(encoding="utf-8"),
        "findings_ledger",
        "{rows: 1, applied: 1, em_rejected: 0, suspended: 0, verified_at: 2026-08-27T13:05:00Z}",
    )
    sidecar.write_text(doc, encoding="utf-8")
    gate_b = wsc.brief(
        decisions={"governing_plan_slug": "ledger-only-plan", "subject": "x"},
        repo_root=tmp_path,
    )["gates"]["review_receipt"]
    assert gate_b["blocks"] is True


# ---------------------------------------------------------------------------
# C3 (docs/plans/2026-08-30-the-close-time-review-floor-excludes-its-mandatory-
# reviewer.md): the gate reads `CLOSE_RECEIPT_REVIEWERS`, not
# `DELEGATE_REVIEWERS` — so Kira (`coordinator:overengineering-reviewer`), the
# one reviewer the PM mandates on EVERY close, is able to satisfy the floor
# she is stamped a receipt for. `DELEGATE_REVIEWERS` alone would leave this
# gate refusing the only reviewer a `single-session` close is allowed to
# dispatch (the plan's own problem statement) -- these three cases pin that
# fix, and only that fix: session-id and blank-body still block identically
# for a Kira sidecar as for any other.
# ---------------------------------------------------------------------------

_KIRA_TYPE = "coordinator:overengineering-reviewer"


def test_kira_only_sidecar_with_valid_receipt_clears_the_gate(monkeypatch, tmp_path):
    _patch_gate(monkeypatch, _gate())
    _write_clean_plan(tmp_path, "kira-only-plan")
    _write_sidecar(
        tmp_path,
        _SID,
        agent_type=_KIRA_TYPE,
        body="## Findings\n\nNo overengineering found.\n",
    )

    decision_object = wsc.brief(
        decisions={"governing_plan_slug": "kira-only-plan", "subject": "x"}, repo_root=tmp_path
    )

    review_receipt_gate = decision_object["gates"]["review_receipt"]
    assert review_receipt_gate["blocks"] is False

    jp_ids = {jp["id"] for jp in decision_object["judgment_points"]}
    assert "jp-review-receipt-block-stamp" not in jp_ids
    assert "jp-review-receipt-block-stamp" not in _depends_on(_stamp_directive(decision_object))


def test_staff_game_dev_only_sidecar_with_valid_receipt_clears_the_gate(monkeypatch, tmp_path):
    _patch_gate(monkeypatch, _gate())
    _write_clean_plan(tmp_path, "ue-reviewer-only-plan")
    _write_sidecar(
        tmp_path,
        _SID,
        agent_type="game-dev:staff-game-dev",
        body="## Findings\n\nNo UE findings.\n",
    )

    decision_object = wsc.brief(
        decisions={"governing_plan_slug": "ue-reviewer-only-plan", "subject": "x"},
        repo_root=tmp_path,
    )

    assert decision_object["gates"]["review_receipt"]["blocks"] is False


def test_staff_game_dev_sidecar_with_blank_body_still_blocks(monkeypatch, tmp_path):
    _patch_gate(monkeypatch, _gate())
    _write_clean_plan(tmp_path, "ue-reviewer-blank-plan")
    _write_sidecar(tmp_path, _SID, agent_type="game-dev:staff-game-dev", body="")

    decision_object = wsc.brief(
        decisions={"governing_plan_slug": "ue-reviewer-blank-plan", "subject": "x"},
        repo_root=tmp_path,
    )

    assert decision_object["gates"]["review_receipt"]["blocks"] is True


def test_kira_sidecar_with_foreign_session_id_still_blocks(monkeypatch, tmp_path):
    _patch_gate(monkeypatch, _gate())
    _write_clean_plan(tmp_path, "kira-foreign-sid-plan")
    # The sidecar lives under THIS session's own directory (as a real dispatch
    # would place it), but the receipt block's own `session_id` names a
    # foreign session -- (b)'s check, distinct from the directory-listing
    # miss the plain-`is_dir()` branch above already covers.
    sidecar_dir = tmp_path / "state" / "subagent-share" / _SID
    sidecar_dir.mkdir(parents=True, exist_ok=True)
    sidecar_path = sidecar_dir / f"{_KIRA_TYPE.replace(':', '')}.deadbeef02.md"
    doc = (
        f"---\nstatus: complete\nagent_type: {_KIRA_TYPE}\nlead_session_id: {_SID}\n"
        "commits: []\n---\n\n## Findings\n\nNo overengineering found.\n"
    )
    doc = provision_report._splice_review_receipt(
        doc, "some-other-session-id", "deadbeef02", _KIRA_TYPE, "2026-08-27T13:00:00+00:00"
    )
    sidecar_path.write_text(doc, encoding="utf-8")

    decision_object = wsc.brief(
        decisions={"governing_plan_slug": "kira-foreign-sid-plan", "subject": "x"},
        repo_root=tmp_path,
    )

    review_receipt_gate = decision_object["gates"]["review_receipt"]
    assert review_receipt_gate["blocks"] is True

    jp_ids = {jp["id"] for jp in decision_object["judgment_points"]}
    assert "jp-review-receipt-block-stamp" in jp_ids
    assert "jp-review-receipt-block-stamp" in _depends_on(_stamp_directive(decision_object))


def test_date_only_stamped_at_does_not_crash_the_whole_brief(monkeypatch, tmp_path):
    """A hand-written receipt carrying a date-only `stamped_at` must degrade,
    never raise.

    Reported 2026-08-31 by example-retrieval-repo-ue-addon-em with a reproduction.
    `_parse_review_receipt_timestamp` returned `fromisoformat` unmodified, so
    `2026-08-31` parsed SUCCESSFULLY into a naive datetime -- never reaching the
    `None` degrade path the docstring promises -- and the unconditional
    `stamped_at > now` comparison against an aware `datetime.now(timezone.utc)`
    raised `TypeError`. That escaped to `brief()`'s structural backstop, so the
    close computed none of its eight keys: one hand-authored sidecar took down the
    entire ceremony, with an error naming no file, no field, and no gate.

    The assertion is deliberately about `brief()` returning AT ALL, not about the
    gate's verdict. The defect was never in the gate's logic -- it was that the
    exception escaped the gate and killed everything around it, so a test pinned to
    `blocks is True/False` would pass against a fix that left the blast radius
    intact.
    """
    _patch_gate(monkeypatch, _gate())
    _write_clean_plan(tmp_path, "date-only-stamp-plan")
    sidecar_dir = tmp_path / "state" / "subagent-share" / _SID
    sidecar_dir.mkdir(parents=True, exist_ok=True)
    (sidecar_dir / f"{_KIRA_TYPE.replace(':', '')}.deadbeef03.md").write_text(
        f"---\nstatus: complete\nagent_type: {_KIRA_TYPE}\nlead_session_id: {_SID}\n"
        "commits: []\n"
        "review_receipt:\n"
        f"  session_id: '{_SID}'\n"
        "  agent_id: 'deadbeef03'\n"
        f"  agent_type: '{_KIRA_TYPE}'\n"
        "  stamped_at: '2026-08-31'\n"
        "---\n\n## Findings\n\nNo overengineering found.\n",
        encoding="utf-8",
    )

    decision_object = wsc.brief(
        decisions={"governing_plan_slug": "date-only-stamp-plan", "subject": "x"},
        repo_root=tmp_path,
    )

    assert decision_object["gates"]["review_receipt"] is not None
    assert "review_receipt" in decision_object["gates"]


def test_naive_timestamp_is_normalized_to_utc_aware(monkeypatch, tmp_path):
    """The parser's own contract: an aware datetime or `None`, never naive.

    Pins the fix at the parser rather than at either call site. There are two
    consumers and only one of them is guarded by a claim window, so a call-site
    fix at the windowed comparison alone would leave the unconditional
    `stamped_at > now` site live -- which is the site that actually raised in the
    reported incident.
    """
    from datetime import datetime, timezone

    assert wsc._parse_review_receipt_timestamp("2026-08-31").tzinfo is not None
    assert wsc._parse_review_receipt_timestamp("2026-08-31") == datetime(
        2026, 8, 31, tzinfo=timezone.utc
    )
    assert wsc._parse_review_receipt_timestamp("2026-08-30T22:34:29Z").tzinfo is not None
    assert wsc._parse_review_receipt_timestamp("garbage") is None
    assert wsc._parse_review_receipt_timestamp("") is None
    assert wsc._parse_review_receipt_timestamp(None) is None
    # The comparison that raised, now total over every value the parser returns.
    for raw in ("2026-08-31", "2026-08-30T22:34:29Z", "2026-08-31T09:05:12.022931+00:00"):
        parsed = wsc._parse_review_receipt_timestamp(raw)
        assert isinstance(parsed > datetime.now(timezone.utc), bool)


# ---------------------------------------------------------------------------
# C4 (docs/plans/2026-09-11-review-receipt-records-completion-not-dispatch.md):
# the gate reads `review_trail.receipt_credit`'s completion-writer-aware
# predicate for the `review_receipt` leg, over EVERY extant share root, and
# names the "dispatched, never completed" case with its own detail text.
# ---------------------------------------------------------------------------


def _splice_completion(doc_text: str, session_id: str) -> str:
    """Insert a `review_completion:` block the same way SubagentStop's own
    writer does -- before the closing frontmatter fence, same shape
    `review_trail.receipt_credit._has_own_completion` reads (a dict with a
    matching `session_id`)."""
    marker = "---\n\n"
    idx = doc_text.find(marker)
    if idx == -1:
        return doc_text
    block = f"review_completion:\n  session_id: '{session_id}'\n"
    return doc_text[:idx] + block + doc_text[idx:]


def _write_completed_sidecar(
    tmp_path: Path,
    sid: str,
    agent_type: str = _REVIEWER_TYPE,
    body: str = "## Findings\n\nReal review content here.\n",
    stamped_at: str = "2026-08-27T13:00:00+00:00",
) -> Path:
    """A sidecar carrying BOTH a `review_receipt` block and its own
    session-matching `review_completion` block -- the shape a reviewer
    leaves behind when it actually stops, not merely gets dispatched."""
    sidecar_dir = tmp_path / "state" / "subagent-share" / sid
    sidecar_dir.mkdir(parents=True, exist_ok=True)
    sidecar_path = sidecar_dir / f"{agent_type.replace(':', '')}.deadbeef03.md"
    doc = (
        f"---\nstatus: complete\nagent_type: {agent_type}\nlead_session_id: {sid}\n"
        "commits: []\n---\n\n" + body
    )
    doc = provision_report._splice_review_receipt(doc, sid, "deadbeef03", agent_type, stamped_at)
    doc = _splice_completion(doc, sid)
    sidecar_path.write_text(doc, encoding="utf-8")
    return sidecar_path


def _write_twin_sidecar(
    tmp_path: Path,
    sid: str,
    agent_type: str = _REVIEWER_TYPE,
    body: str = "## Findings\n\nReal review content here.\n",
    stamped_at: str = "2026-08-27T13:00:00+00:00",
    name: str = "coordinatorcode-reviewer-run-report.deadbeef04.md",
) -> Path:
    """The `provision-sidecar.py` twin shape: a filled, `agent_id: ''`,
    completion-less findings sidecar for the same session + receipt
    `agent_type`."""
    sidecar_dir = tmp_path / "state" / "subagent-share" / sid
    sidecar_dir.mkdir(parents=True, exist_ok=True)
    sidecar_path = sidecar_dir / name
    doc = (
        f"---\nstatus: complete\nagent_type: {agent_type}\nlead_session_id: {sid}\n"
        "commits: []\n---\n\n" + body
    )
    doc = provision_report._splice_review_receipt(doc, sid, "", agent_type, stamped_at)
    sidecar_path.write_text(doc, encoding="utf-8")
    return sidecar_path


def test_completion_stamped_filled_reviewer_passes(monkeypatch, tmp_path):
    _patch_gate(monkeypatch, _gate())
    _write_clean_plan(tmp_path, "completed-reviewer-plan")
    _write_completed_sidecar(tmp_path, _SID)

    decision_object = wsc.brief(
        decisions={"governing_plan_slug": "completed-reviewer-plan", "subject": "x"},
        repo_root=tmp_path,
    )

    review_receipt_gate = decision_object["gates"]["review_receipt"]
    assert review_receipt_gate["blocks"] is False


def test_completion_stamped_unfilled_run_report_with_filled_twin_passes(monkeypatch, tmp_path):
    """The pipeline twin shape: a completion-stamped but UNFILLED run-report
    (the receipt holder) beside a filled, completion-less, `agent_id: ''`
    findings twin of the same session + receipt `agent_type` -- content
    authored under this session's own completion writer, just on the twin
    file rather than the run-report itself."""
    _patch_gate(monkeypatch, _gate())
    _write_clean_plan(tmp_path, "twin-shape-plan")
    _write_completed_sidecar(tmp_path, _SID, body="")
    _write_twin_sidecar(tmp_path, _SID)

    decision_object = wsc.brief(
        decisions={"governing_plan_slug": "twin-shape-plan", "subject": "x"}, repo_root=tmp_path
    )

    review_receipt_gate = decision_object["gates"]["review_receipt"]
    assert review_receipt_gate["blocks"] is False


def test_twin_shape_run_report_not_completed_blocks_dispatched_never_completed(
    monkeypatch, tmp_path
):
    """The run-report never gained its OWN completion block -- the session's
    completion writer is nonetheless live (another sidecar in the same
    session carries one). This must block, and its detail must name
    "dispatched, never completed", naming this receipt's own path."""
    _patch_gate(monkeypatch, _gate())
    _write_clean_plan(tmp_path, "twin-shape-no-completion-plan")
    # The run-report holds the review_receipt but no completion of its own.
    sidecar_dir = tmp_path / "state" / "subagent-share" / _SID
    sidecar_dir.mkdir(parents=True, exist_ok=True)
    run_report_path = sidecar_dir / f"{_REVIEWER_TYPE.replace(':', '')}.deadbeef05.md"
    doc = (
        f"---\nstatus: complete\nagent_type: {_REVIEWER_TYPE}\nlead_session_id: {_SID}\n"
        "commits: []\n---\n\n"
    )
    doc = provision_report._splice_review_receipt(
        doc, _SID, "deadbeef05", _REVIEWER_TYPE, "2026-08-27T13:00:00+00:00"
    )
    run_report_path.write_text(doc, encoding="utf-8")
    # A second, unrelated sidecar makes the session's completion writer live.
    _write_completed_sidecar(
        tmp_path, _SID, agent_type=_INTEGRATOR_TYPE, body="## Findings\n\napplied.\n"
    )

    decision_object = wsc.brief(
        decisions={"governing_plan_slug": "twin-shape-no-completion-plan", "subject": "x"},
        repo_root=tmp_path,
    )

    review_receipt_gate = decision_object["gates"]["review_receipt"]
    assert review_receipt_gate["blocks"] is True
    assert "dispatched, never completed" in review_receipt_gate["detail"]
    assert str(run_report_path.as_posix()) in review_receipt_gate["detail"]


def test_filled_reviewer_no_completion_next_to_completion_stamped_non_reviewer_blocks(
    monkeypatch, tmp_path
):
    """The session flag is key-driven, not vocabulary-driven: a
    completion-stamped sidecar of a NON-reviewer-vocabulary `agent_type`
    still flips `session_has_completion`, and the session's only reviewer
    (filled body, no completion block) still must block with the same
    "dispatched, never completed" detail."""
    _patch_gate(monkeypatch, _gate())
    _write_clean_plan(tmp_path, "vocab-blind-plan")
    _write_sidecar(tmp_path, _SID, body="## Findings\n\nReal review content here.\n")
    _write_completed_sidecar(
        tmp_path,
        _SID,
        agent_type="coordinator:some-other-persona",
        body="## Notes\n\nnot a reviewer.\n",
    )

    decision_object = wsc.brief(
        decisions={"governing_plan_slug": "vocab-blind-plan", "subject": "x"}, repo_root=tmp_path
    )

    review_receipt_gate = decision_object["gates"]["review_receipt"]
    assert review_receipt_gate["blocks"] is True
    assert "dispatched, never completed" in review_receipt_gate["detail"]


def test_receipt_under_second_share_root_only_still_counts(monkeypatch, tmp_path):
    """Substrate finding 3: `_write_sidecar` writes under the LEGACY root
    (`state/subagent-share`), the second entry in `share_roots` -- the
    current (`.coordinator-local/subagent-share`) root never exists in this
    fixture at all. The widened loop (step 1) must still find it."""
    _patch_gate(monkeypatch, _gate())
    _write_clean_plan(tmp_path, "second-root-plan")
    _write_sidecar(tmp_path, _SID, body="## Findings\n\nReal review content here.\n")
    from coordinator_core.session.machinery_paths import share_root as _current_share_root

    assert not Path(_current_share_root(str(tmp_path))).is_dir()

    decision_object = wsc.brief(
        decisions={"governing_plan_slug": "second-root-plan", "subject": "x"}, repo_root=tmp_path
    )

    review_receipt_gate = decision_object["gates"]["review_receipt"]
    assert review_receipt_gate["blocks"] is False


# ---------------------------------------------------------------------------
# MK2 (coordinator-content-repo docs/plans/2026-09-27-review-inside-execute-plan.md): a
# plan-bearing close whose governing plan carries a valid review_stamp is
# discharged by the stamp alone -- no per-reviewer receipt required, and
# supersession is never re-checked (a later foreign commit to a declared
# write must not brick the close).
# ---------------------------------------------------------------------------


def test_review_stamp_on_governing_plan_clears_the_gate_with_no_reviewer_receipt(
    integrator_git_repo,
):
    repo = integrator_git_repo
    plans_dir = repo / "docs" / "plans"
    plans_dir.mkdir(parents=True)
    plan_path = plans_dir / "stamped-plan.md"
    plan_path.write_text(
        "---\ntitle: \"a plan\"\nstatus: executing\n---\n\n# a plan\n",
        encoding="utf-8",
    )
    git_setup.run(["git", "add", "-A"], cwd=repo, check=True, **no_console_creationflags())
    git_setup.run(
        ["git", "commit", "-q", "-m", "init"], cwd=repo, check=True, **no_console_creationflags()
    )
    head_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True,
        **no_console_creationflags(),
    ).stdout.strip()
    head_tree = subprocess.run(
        ["git", "log", "-1", "--format=%T", head_sha], cwd=repo, check=True, capture_output=True,
        text=True, **no_console_creationflags(),
    ).stdout.strip()

    plan_path.write_text(
        plan_path.read_text(encoding="utf-8").replace(
            "status: executing\n",
            "status: executing\nreview_stamp:\n"
            f"  terminal_commit_sha: {head_sha}\n"
            f"  terminal_tree_sha: {head_tree}\n",
        ),
        encoding="utf-8",
    )

    gate = wsc._compute_review_receipt_gate(repo, "no-such-session", "implemented", None, plan_path)
    assert gate.blocks is False
    assert "review_stamp" in gate.detail


def test_review_stamp_close_survives_a_later_foreign_commit_to_a_declared_write(
    integrator_git_repo,
):
    """MK1/MK2: mint's supersession leg (asked with supersession=True) refuses
    a later commit touching a declared write, but the CLOSE gate here always
    calls `check(..., supersession=False)` -- a later, unrelated commit must
    not brick the close."""
    repo = integrator_git_repo
    plans_dir = repo / "docs" / "plans"
    plans_dir.mkdir(parents=True)
    plan_path = plans_dir / "stamped-plan.md"
    plan_path.write_text(
        "---\ntitle: \"a plan\"\nstatus: executing\nscope:\n  - docs/plans/stamped-plan.md\n---\n\n# a plan\n",
        encoding="utf-8",
    )
    git_setup.run(["git", "add", "-A"], cwd=repo, check=True, **no_console_creationflags())
    git_setup.run(
        ["git", "commit", "-q", "-m", "init"], cwd=repo, check=True, **no_console_creationflags()
    )
    head_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True,
        **no_console_creationflags(),
    ).stdout.strip()
    head_tree = subprocess.run(
        ["git", "log", "-1", "--format=%T", head_sha], cwd=repo, check=True, capture_output=True,
        text=True, **no_console_creationflags(),
    ).stdout.strip()

    plan_path.write_text(
        plan_path.read_text(encoding="utf-8").replace(
            "status: executing\n",
            "status: executing\nreview_stamp:\n"
            f"  terminal_commit_sha: {head_sha}\n"
            f"  terminal_tree_sha: {head_tree}\n",
        ),
        encoding="utf-8",
    )
    git_setup.run(["git", "add", "-A"], cwd=repo, check=True, **no_console_creationflags())
    git_setup.run(
        ["git", "commit", "-q", "-m", "unrelated later touch"], cwd=repo, check=True,
        **no_console_creationflags(),
    )

    gate = wsc._compute_review_receipt_gate(repo, "no-such-session", "implemented", None, plan_path)
    assert gate.blocks is False


# ---------------------------------------------------------------------------
# klab #59: a swept review reads as swept, not unrun; a tombstone never credits
# (receipt wins).
# ---------------------------------------------------------------------------


def _tombstone(tmp_path: Path, sid: str) -> None:
    from coordinator_core.review_trail.sweep_tombstone import record_swept

    record_swept(
        str(tmp_path), sid, [f"state/subagent-share/{sid}/x.md"], "prune", time.time()
    )


def test_tombstoned_session_with_no_dir_blocks_naming_the_sweep(tmp_path):
    _tombstone(tmp_path, _SID)
    gate = wsc._compute_review_receipt_gate(tmp_path, _SID, "implemented", None, None)
    assert gate.blocks is True
    assert "swept by prune" in gate.detail
    assert "re-dispatch a reviewer" in gate.detail


def test_tombstoned_session_with_empty_dir_blocks_naming_the_sweep(tmp_path):
    _tombstone(tmp_path, _SID)
    (tmp_path / "state" / "subagent-share" / _SID).mkdir(parents=True)
    gate = wsc._compute_review_receipt_gate(tmp_path, _SID, "implemented", None, None)
    assert gate.blocks is True
    assert "swept by prune" in gate.detail


def test_untombstoned_session_keeps_the_unrun_detail(tmp_path):
    gate = wsc._compute_review_receipt_gate(tmp_path, _SID, "implemented", None, None)
    assert gate.blocks is True
    assert "swept by" not in gate.detail
    assert "no counting review receipt" in gate.detail


def test_tombstone_plus_real_counting_receipt_passes(tmp_path):
    _tombstone(tmp_path, _SID)
    _write_sidecar(tmp_path, _SID)
    gate = wsc._compute_review_receipt_gate(tmp_path, _SID, "implemented", None, None)
    assert gate.blocks is False
