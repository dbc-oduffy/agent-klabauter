"""
coordinator_core.test_baton_assemble -- co-located pytest for
coordinator_core.baton_assemble (compute half) + coordinator_core.baton_assemble.apply
(mutating half).

Mirrors the test_sizing_assemble.py / test_pickup_apply.py idiom: import the
module directly, exercise it in-process against tmp_path fixtures (no
subprocess round-trip to a real CLI). Covers:

  (a) decision-object key shapes -- the 8-key envelope, directive
      id/cli/args/depends_on fields, judgment_point dispositions/resolves/
      recommendation/reason fields -- come from the Tier-B constructors, not
      a hand-rolled dict literal (module's own negative-spec).
  (b) brief() is read-only: mutates no input, writes no disk.
  (c) the kind-parametrized cascade -- handoff vs spinoff parent-discovery
      order and companion-id fields.
  (d) a CLI smoke per subcommand (brief/apply) + the usage-error path.
  (e) a spy proving brief() calls resolve_operator_config() (B0's shared
      resolver) rather than re-deriving its own roots.
  (f) apply_base runner tests -- closed-dispatch rejection, per-directive
      halt, no-op, partial-mutation reporting -- asserted once against
      baton_assemble.apply's OWN composition of the factored runner
      (coordinator_core.contract.apply_base), per this chunk's own
      instruction. apply_base's domain-agnostic behavior against a
      synthetic dispatch table is already covered directly by
      coordinator_core/contract/test_apply_base.py (C2) -- this file proves
      baton's *wiring* to that runner, not the runner's own internals a
      second time.

Spec backlink: coordinator-content-repo coordinator-content-repo:pln-b4-baton-branch-lifecycle-comp-780d48,
chunk C3 (depends C1-C2).

Run: python -m pytest coordinator_core/test_baton_assemble.py -q
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

import coordinator_core.baton_assemble as ba
import coordinator_core.baton_assemble.apply as ba_apply
from coordinator_core.ops.deliverable_carry import DroppedDeliverableJoinError
from coordinator_core.ops.fleet._common import plan_claim_dir
from coordinator_core.session import claims as session_claims
from coordinator_core.session.claimed_plan import resolve_claimed_plan_path
from coordinator_core.session import shape as session_shape
from coordinator_core.session_hub_path import hub_for_common, session_dir_for
from coordinator_core.session.touch_record import append_event
from coordinator_core.win_portability import no_console_creationflags

# Real-git spawn is load-bearing: the CLI smoke tests round-trip a real
# subprocess against baton_assemble's own trampoline, and apply_base runner
# tests exercise brief()/apply()'s wiring against ACTUAL claim/plan-sidecar
# on-disk state — no mock stands in for either.
pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_FAKE_OPERATOR_CONFIG = {
    "settings_home": "/fake/settings-home",
    "agent_klabauter_bin": "/fake/settings-home/bin",
    "content_root": "/fake/content-root",
}


#: The generator `coordinator-doc-new` lives in THIS repo, beside
#: `coordinator_core` -- resolved off the test file's own location, never off a
#: settings-home lookup, because this suite runs under a HOME quarantine that
#: makes `resolve_operator_config()` fail loud by design.
_REPO_AGENT_KLABAUTER_BIN = Path(__file__).resolve().parents[1] / "coordinator" / "bin"


@pytest.fixture(autouse=True)
def _stub_operator_config(monkeypatch):
    """Every test gets a fixed, machine-independent operator config unless a
    test explicitly monkeypatches its own spy -- brief()'s own call to
    resolve_operator_config() must never depend on THIS dev machine's real
    settings-home layout.

    `_resolve_agent_klabauter_bin` is pinned to the REAL in-repo `coordinator/bin`
    rather than the fake, and that difference is load-bearing:
    `_is_pristine_generator_scaffold` decides whether to DELETE a file by
    re-rendering `coordinator-doc-new`'s own template, so pointing it at a
    non-existent bin would make every such check decline for the wrong reason
    (generator unavailable) and quietly assert nothing. Machine-independent
    either way -- the path is derived from this file's location, not HOME."""
    monkeypatch.setattr(ba, "resolve_operator_config", lambda: dict(_FAKE_OPERATOR_CONFIG))
    monkeypatch.setattr(ba_apply, "_resolve_agent_klabauter_bin", lambda: _REPO_AGENT_KLABAUTER_BIN)


def _write_artifact(path: Path, fm_lines: list[str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fm = "".join(f"{line}\n" for line in fm_lines)
    path.write_text(f"---\n{fm}---\n\n# Artifact\n\nBody.\n", encoding="utf-8")
    return path


def _seed_handoff_claim(
    repo_root: Path,
    session_id: str,
    basename: str,
    claimed_at: str | None = None,
    stage: str | None = None,
) -> None:
    claims_dir = hub_for_common(repo_root / ".git") / "handoff-claims" / basename
    claims_dir.mkdir(parents=True, exist_ok=True)
    (claims_dir / "session_id").write_text(session_id, encoding="utf-8")
    if claimed_at is not None:
        (claims_dir / "claimed_at").write_text(claimed_at, encoding="utf-8")
    if stage is not None:
        (claims_dir / "stage").write_text(stage, encoding="utf-8")


def _seed_claimed_predecessor(
    repo_root: Path, rel: str = "state/handoffs/predecessor.md"
) -> Path:
    """C5/AC8, DR-242 (`docs/decisions/DR-242-successor-named-child-is-not-
    evidence-of-succ.md`): seed a predecessor handoff's frontmatter with
    `claimed_at`/`claimed_by` so it honestly satisfies
    `coordinator_core.archival.claimed_or_shipped_at_path` --
    a supersede-dispatch test exercises a legitimate succession target this
    way, rather than the bare never-claimed shape DR-242 exists to refuse.
    Shared by `TestDispatchHandoffSupersedePredecessor` so there is exactly
    one place in this file that knows what a legitimate supersede target
    looks like (mirrors `_StubHarness._seed_claimed_frontmatter` in
    `coordinator/bin/tests/test_handoff_archive_transition.py`'s CLI-layer
    sibling)."""
    return _write_artifact(
        repo_root / rel,
        ["claimed_at: 2026-07-20T10:00:00Z", "claimed_by: test-session"],
    )


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=15,
        stdin=subprocess.DEVNULL,
        **no_console_creationflags(),
    )


def _init_repo(repo: Path) -> None:
    """Real git repo (not merely a directory) -- needed by the
    `_invoke_op_in_process` regression tests below because
    `coordinator_core.lifecycle.git_common_dir` shells out to
    `git rev-parse --path-format=absolute --git-common-dir`, which requires
    an actual `.git` to resolve against."""
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "work/test/2026-01-01")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    with open(repo / ".git" / "info" / "exclude", "a", encoding="utf-8") as fh:
        fh.write(".coordinator-local/\n")  # as a real checkout's .gitignore: the session hub is not dirt
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")


# ---------------------------------------------------------------------------
# (a) decision-object key shapes
# ---------------------------------------------------------------------------


class TestDecisionObjectKeyShapes:
    def test_envelope_has_exactly_the_8_canonical_keys(self, tmp_path):
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "h1.md",
            ['deliverable_id: DEL-1', "initiative: init-1", 'predecessor: "none"'],
        )
        result = ba.brief("handoff", str(artifact), repo_root=tmp_path)
        decision = result.decision_object
        assert set(decision.keys()) == {
            "artifact",
            "preflight",
            "gates",
            "directives",
            "judgment_points",
            "decisions",
            "narration",
            "next_move",
        }

    def test_directive_shape_has_id_cli_args_depends_on(self, tmp_path):
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "h1.md",
            ['deliverable_id: DEL-1', 'predecessor: "none"'],
        )
        decision = ba.brief("handoff", str(artifact), repo_root=tmp_path).decision_object
        assert decision["directives"], "expected at least one directive"
        for directive in decision["directives"]:
            assert {"id", "cli", "args", "depends_on", "already_satisfied"} <= set(directive.keys())
            assert isinstance(directive["id"], str)
            assert isinstance(directive["cli"], str)
            assert isinstance(directive["args"], list)

    def test_judgment_point_shape_has_dispositions_resolves_recommendation_reason(self, tmp_path):
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "h1.md",
            ['deliverable_id: DEL-1', 'predecessor: "none"'],
        )
        decision = ba.brief("handoff", str(artifact), repo_root=tmp_path).decision_object
        assert decision["judgment_points"], "expected at least one judgment point"
        for jp in decision["judgment_points"]:
            assert "dispositions" in jp
            assert "recommendation" in jp
            assert "reason" in jp
            assert jp["recommendation"] is None  # untrusted-gate constructor: structurally None
            for disposition in jp["dispositions"]:
                assert "value" in disposition
                assert "resolves" in disposition


# ---------------------------------------------------------------------------
# (b) brief() is read-only
# ---------------------------------------------------------------------------


class TestBriefIsReadOnly:
    def test_brief_mutates_no_input_and_writes_no_disk(self, tmp_path):
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "h1.md",
            ['deliverable_id: DEL-1', 'predecessor: "none"'],
        )
        original_text = artifact.read_text(encoding="utf-8")
        decisions = {"jcc": {"disposition": "proceed"}}
        decisions_copy = dict(decisions)

        files_before = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*") if p.is_file())
        ba.brief("handoff", str(artifact), decisions=decisions, repo_root=tmp_path)
        files_after = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*") if p.is_file())

        assert artifact.read_text(encoding="utf-8") == original_text
        assert decisions == decisions_copy
        assert files_before == files_after


# ---------------------------------------------------------------------------
# (c) kind-parametrized cascade
# ---------------------------------------------------------------------------


class TestKindParametrizedCascade:
    def test_handoff_kind_resolves_predecessor_order_and_predecessor_id_companion(self, tmp_path):
        """`artifact` (h1.md) carries no `handoff_id` of its own -- the
        non-handoff (plan->execute) lineage-source tier, per
        `resolve_lineage`'s `own_handoff_id` discriminator -- so its OWN
        `predecessor:` field is what gets carried. See
        `TestHandoffInputBecomesItsOwnPredecessor` below for the sibling
        (and far more common) case where `artifact_path` IS itself a real
        handoff record."""
        predecessor = _write_artifact(
            tmp_path / "state" / "handoffs" / "predecessor.md",
            ["handoff_id: hnd-1-1a2b3c"],
        )
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "h1.md",
            [
                "deliverable_id: DEL-1",
                f"predecessor: {predecessor.relative_to(tmp_path)}",
            ],
        )
        decision = ba.brief("handoff", str(artifact), repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]
        assert lineage["kind"] == "handoff"
        assert lineage["predecessor_id"] == "hnd-1-1a2b3c"

        clis = {d["cli"] for d in decision["directives"]}
        # 2026-07-25: handoff.stamp_phase is deliberately NOT emitted -- d1's
        # scaffold already stamps handoff_phase:continuation unconditionally,
        # so a dedicated stamp directive here would always be a no-op (see
        # coordinator_core/baton_assemble/__init__.py's module docstring).
        assert "handoff.stamp_phase" not in clis
        # 2026-08-14: render-project-tracker (d4) retired alongside the
        # renderer -- no directive named it here after that removal.
        assert "render-project-tracker" not in clis
        assert "handoff.author_fork" not in clis

        jp_ids = {jp["id"] for jp in decision["judgment_points"]}
        assert "j-continuation-vs-fork" in jp_ids

    def test_spinoff_kind_resolves_origin_companion_fields(self, tmp_path):
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "origin.md",
            [
                "deliverable_id: DEL-2",
                "handoff_id: hnd-2-1a2b3d",
                "claimed_by: sid-origin",
                "plan_id: PLAN-2",
                "goal_id: GOAL-2",
            ],
        )
        decision = ba.brief("spinoff", str(artifact), repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]
        assert lineage["kind"] == "spinoff"
        assert lineage["origin_handoff_id"] == "hnd-2-1a2b3d"
        assert lineage["origin_session"] == "sid-origin"
        assert lineage["origin_plan_id"] == "PLAN-2"
        assert lineage["origin_goal_id"] == ["GOAL-2"]

        clis = {d["cli"] for d in decision["directives"]}
        assert "handoff.author_fork" in clis
        assert "handoff.stamp_phase" not in clis
        assert "render-project-tracker" not in clis

        jp_ids = {jp["id"] for jp in decision["judgment_points"]}
        assert "j-continuation-vs-fork" not in jp_ids

    def test_spinoff_kind_no_longer_inherits_stub_hit_mints_fresh(self, tmp_path):
        """2026-08-05 PM ruling (widening the roadmap-baton-kind-skip fix):
        a spinoff does NOT inherit `deliverable_id` from its progenitor
        (`artifact_path`) by default, even when the progenitor is a
        handoff-schema-shaped hit (carries a `kind` field) that DOES resolve
        one. Before this ruling, that hit was silently carried and labeled
        `discovery == "stub"` (this test used to pin
        `test_spinoff_kind_reports_stub_tier_on_hit`'s exact assertion,
        `lineage["discovery"] == "stub"`) -- the `"stub"` tier is retired
        for the inherit path it used to name (see `resolve_lineage`'s own
        docstring). The default path now mints fresh regardless of the
        progenitor's own `deliverable_id` field, reported as
        `discovery == "mint"`, and the progenitor's id (`DEL-STUB-1`) must
        NOT appear on the fork."""
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "origin-stub-hit.md",
            ["deliverable_id: DEL-STUB-1", "handoff_id: hnd-stub-1-1a2b54", "kind: session-handoff"],
        )
        decision = ba.brief("spinoff", str(artifact), repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]
        assert lineage["discovery"] == "mint"
        assert lineage["deliverable_id"] != "DEL-STUB-1"
        assert lineage["deliverable_id"] is None

    def test_spinoff_kind_no_longer_inherits_plan_hit_mints_fresh(self, tmp_path):
        """2026-08-05 PM ruling, sibling of the stub-hit case above: a
        progenitor with NO `kind` field (a `docs/plans/*.md` plan document
        never carries one) that DOES resolve a `deliverable_id` used to be
        carried and labeled `discovery == "plan"` (this test used to pin
        `test_spinoff_kind_reports_plan_tier_on_non_stub_hit`'s exact
        assertion, `lineage["discovery"] == "plan"`) -- also retired. The
        default path mints fresh here too, and the progenitor's id
        (`DEL-PLAN-1`) must not appear on the fork."""
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "origin-plan-hit.md",
            ["deliverable_id: DEL-PLAN-1"],
        )
        decision = ba.brief("spinoff", str(artifact), repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]
        assert lineage["discovery"] == "mint"
        assert lineage["deliverable_id"] != "DEL-PLAN-1"
        assert lineage["deliverable_id"] is None

    def test_spinoff_kind_initiative_still_inherits_from_progenitor(self, tmp_path):
        """2026-08-05 PM ruling named `deliverable_id` ONLY -- `initiative`
        keeps inheriting from the progenitor's frontmatter exactly as
        before this ruling, unchanged."""
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "origin-initiative-hit.md",
            ["deliverable_id: DEL-INIT-1", "initiative: INIT-CARRIED", "kind: session-handoff"],
        )
        decision = ba.brief("spinoff", str(artifact), repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]
        assert lineage["discovery"] == "mint"
        assert lineage["deliverable_id"] is None
        assert lineage["initiative"] == "INIT-CARRIED"

    def test_spinoff_explicit_deliverable_id_carried_unchanged(self, tmp_path):
        """The one opt-in this ruling sanctions for `resolve_lineage` itself
        (distinct from `coordinator-doc-new`'s own separate `--deliverable-
        id` flag, which never routes through this function -- see
        `resolve_lineage`'s docstring): a caller-supplied
        `explicit_deliverable_id` is carried through UNCHANGED, never
        re-minted, and reports `discovery == "explicit"` even though the
        progenitor's own frontmatter resolves a DIFFERENT id that must not
        win."""
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "origin-explicit-hit.md",
            ["deliverable_id: DEL-PROGENITOR-SHOULD-NOT-WIN", "kind: session-handoff"],
        )
        lineage = ba.resolve_lineage(
            "spinoff",
            str(artifact),
            tmp_path,
            explicit_deliverable_id="DEL-EXPLICIT-CARRY",
        )
        assert lineage["deliverable_id"] == "DEL-EXPLICIT-CARRY"
        assert lineage["discovery"] == "explicit"

    def test_handoff_kind_cascade_unaffected_by_spinoff_no_inherit_ruling(self, tmp_path):
        """The 2026-08-05 PM ruling is spinoff-only -- `kind == "handoff"`'s
        claimed-plan -> predecessor -> mint cascade must resolve the SAME
        tier and id it always has: a predecessor artifact's own
        `deliverable_id` is still carried (never re-minted) and labeled
        `discovery == "artifact"`, exactly as
        `test_handoff_kind_resolves_predecessor_order_and_predecessor_id_
        companion` already establishes for the predecessor_id companion
        field -- this test pins the `deliverable_id`/`discovery` pair that
        sibling test does not assert."""
        predecessor = _write_artifact(
            tmp_path / "state" / "handoffs" / "predecessor.md",
            ["handoff_id: hnd-1-1a2b3c"],
        )
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "h1.md",
            [
                "deliverable_id: DEL-1",
                f"predecessor: {predecessor.relative_to(tmp_path)}",
            ],
        )
        decision = ba.brief("handoff", str(artifact), repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]
        assert lineage["deliverable_id"] == "DEL-1"
        assert lineage["discovery"] == "artifact"

    def test_spinoff_kind_bare_slug_mint_reports_mint_tier(self, tmp_path):
        """C8 (AC14): the bare-slug mint-fallback case (no `deliverable_id`
        resolvable from `artifact_path`) reports `discovery == "mint"` --
        the spinoff branch's own second tier, matching the handoff branch's
        `"mint"` fallback value."""
        decision = ba.brief("spinoff", "a-fresh-mint-slug-c8", repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]
        assert lineage["discovery"] == "mint"
        assert lineage["standalone_no_predecessor_reason"] is None

    def test_spinoff_kind_bare_slug_mint_does_not_self_reference_origin_handoff(self, tmp_path):
        """Regression for the 2026-07-27 live break: the sanctioned
        `/spinoff <slug>` invocation (coordinator/skills/spinoff/SKILL.md)
        passes the NEW artifact's own mint slug as `artifact_path` -- there
        is no distinct existing origin file for `resolve_lineage` to read.
        Before this fix, `lineage["origin_handoff"]` unconditionally echoed
        `artifact_path` (the about-to-be-scaffolded output itself), so a
        live spinoff landed with `origin_handoff` pointing at its OWN path
        and `origin_handoff_id` null (the origin-handoff file never having
        existed for its `handoff_id` to be read from).

        `origin_handoff`/`origin_handoff_id` must come out None here -- NOT
        the mint slug's normalized path -- so the dispatcher passes them
        through unset and `handoff.author_fork`'s own self-resolution
        (`_resolve_origin_handoff`, tested end-to-end in
        `test_handoff_author_fork.py::TestStampMode::
        test_stamp_mode_self_resolves_when_caller_supplies_nothing`) can
        supply the session's ACTUAL held baton instead of a self-reference.
        A bare `is not None`-only assertion would have passed against the
        original bug (the self-referential value IS non-None) -- this
        asserts the specific wrong value is absent, not mere presence.
        """
        decision = ba.brief("spinoff", "a-fresh-mint-slug", repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]
        assert lineage["origin_handoff"] is None
        assert lineage["origin_handoff_id"] is None
        # The output path IS the normalized mint slug (bare-slug mint
        # convention) -- confirming the bug's exact failure mode (echoing
        # this same value into origin_handoff) is what's being guarded.
        assert lineage["output_path"].endswith("-a-fresh-mint-slug.md")
        assert lineage["origin_handoff"] != lineage["output_path"]

        d3 = next(d for d in decision["directives"] if d["id"] == "d3")
        assert d3["args"][0] == ""  # origin_handoff slot -- empty, not self-referential
        assert d3["args"][1] == ""  # origin_handoff_id slot

    def test_spinoff_d3_args_widened_with_goal_id_and_d1_output_path(self, tmp_path):
        """d3 (2026-07-27 stamping rewrite, Option A): args widen to 6 slots
        -- origin_goal_id (";"-joined) is threaded through where it was
        previously dropped entirely, and slot 5 carries d1's OWN `--out`
        target (the file d3 will STAMP), never `lineage["artifact_path"]`
        (the origin this spinoff forks FROM)."""
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "origin.md",
            [
                "deliverable_id: DEL-3",
                "handoff_id: hnd-3-1a2b3e",
                "claimed_by: sid-origin-3",
                "plan_id: PLAN-3",
                "goal_id: GOAL-3",
            ],
        )
        decision = ba.brief("spinoff", str(artifact), repo_root=tmp_path).decision_object
        d1 = next(d for d in decision["directives"] if d["id"] == "d1")
        d3 = next(d for d in decision["directives"] if d["id"] == "d3")

        out_arg = next(a for a in d1["args"] if a.startswith("--out="))
        d1_out = out_arg[len("--out="):]

        assert len(d3["args"]) == 6
        assert d3["args"] == [str(artifact), "hnd-3-1a2b3e", "sid-origin-3", "PLAN-3", "GOAL-3", d1_out]

    def test_spinoff_d3_args_null_goal_id_joins_to_empty_string(self, tmp_path):
        """No `goal_id` on the origin artifact -- `lineage["origin_goal_id"]`
        is None, and the ';'.join(...) convention must degrade to the empty
        string (not the literal 'None'), so the dispatcher's split-back-apart
        sees "no goal ids", not a one-element ["None"] list."""
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "origin-no-goal.md",
            ["deliverable_id: DEL-4", "handoff_id: hnd-4-1a2b3f"],
        )
        decision = ba.brief("spinoff", str(artifact), repo_root=tmp_path).decision_object
        d3 = next(d for d in decision["directives"] if d["id"] == "d3")
        assert d3["args"][4] == ""

class TestHandoffInputBecomesItsOwnPredecessor:
    """2026-07-27 break-class fix regression: when `artifact_path` fed to
    `brief handoff` is ITSELF a real handoff record (carries its own
    `handoff_id` -- the common case, since d1's `coordinator-doc-new` mints
    one unconditionally), it must become the new successor's `predecessor`
    DIRECTLY -- per `coordinator/CLAUDE.md § Handoff Lineage` / `handoff/
    SKILL.md § Predecessor identification`: "the predecessor is whatever
    handoff this session was opened with -- period." Before this fix,
    `resolve_lineage` instead read a `predecessor:` field OFF of
    `artifact_path` -- walking one generation too far to artifact_path's own
    PARENT -- which meant `d6` superseded the grandparent while the true
    parent (`artifact_path` itself) was left claimed-but-never-continued.
    Reproduces the exact shape from the live incident: `artifact_path` is
    `state/handoffs/2026-07-27-execute-....md`, carrying its own
    `predecessor: state/handoffs/2026-07-26-....md` (its grandparent-to-be)
    and its own `handoff_id`."""

    def test_predecessor_is_the_passed_artifact_not_its_grandparent(self, tmp_path):
        grandparent = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-26-workstream-complete.md",
            ["handoff_id: hnd-grandparent-1a2b47"],
        )
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-27-execute-workstream-complete.md",
            [
                "deliverable_id: DEL-1",
                "handoff_id: hnd-session-opened-with-1a2b51",
                f"predecessor: {grandparent.relative_to(tmp_path)}",
            ],
        )
        decision = ba.brief("handoff", str(artifact), repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]
        assert lineage["predecessor"] == str(artifact)
        assert lineage["predecessor_id"] == "hnd-session-opened-with-1a2b51"
        assert lineage["predecessor"] != str(grandparent)
        assert lineage["predecessor_id"] != "hnd-grandparent-1a2b47"

        d6 = next(d for d in decision["directives"] if d["cli"] == "handoff.supersede_predecessor")
        assert d6["args"][0] == str(artifact)
        assert d6["args"][0] != str(grandparent)

    def test_no_own_handoff_id_falls_back_to_predecessor_handoff_field(self, tmp_path):
        """A plan (no `handoff_id` of its own) carries its lineage pointer
        as `predecessor_handoff:` (the plan-authoring field name, e.g. this
        repo's own `docs/plans/2026-07-24-computed-skills-b4-baton-branch-
        lifecycle.md` frontmatter) rather than the handoff-record field
        `predecessor:` -- confirmed read here too."""
        predecessor = _write_artifact(
            tmp_path / "state" / "handoffs" / "predecessor.md",
            ["handoff_id: hnd-1-1a2b3c"],
        )
        plan = _write_artifact(
            tmp_path / "docs" / "plans" / "2026-07-26-some-plan.md",
            [
                "deliverable_id: DEL-1",
                f"predecessor_handoff: {predecessor.relative_to(tmp_path)}",
            ],
        )
        decision = ba.brief("handoff", str(plan), repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]
        assert lineage["predecessor"] == str(predecessor.relative_to(tmp_path))
        assert lineage["predecessor_id"] == "hnd-1-1a2b3c"


    def test_predecessor_is_the_passed_artifact_even_without_own_handoff_id(self, tmp_path):
        """2026-08-06 break-class fix regression: `artifact_path` is a real
        handoff record (carries `kind:`) but -- the common case, since
        `handoff_id` is an optional-omit field on d1's own scaffold -- has
        NO `handoff_id` of its own. It must still become the new successor's
        `predecessor` DIRECTLY, not fall through to its own `predecessor:`
        field (the grandparent). Live reproduction: a consumed, in-flight
        handoff whose own `predecessor:` names an already-archived
        grandparent."""
        grandparent = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-26-workstream-complete.md",
            ["kind: session-handoff"],
        )
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-27-execute-workstream-complete.md",
            [
                "deliverable_id: DEL-1",
                "kind: session-handoff",
                f"predecessor: {grandparent.relative_to(tmp_path)}",
            ],
        )
        decision = ba.brief("handoff", str(artifact), repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]
        assert lineage["predecessor"] == str(artifact)
        assert lineage["predecessor"] != str(grandparent)
        assert lineage["predecessor_id"] is None

        d6 = next(d for d in decision["directives"] if d["cli"] == "handoff.supersede_predecessor")
        assert d6["args"][0] == str(artifact)
        assert d6["args"][0] != str(grandparent)


class TestArchiveAwareResolution:
    """2026-07-28 break-class fix: `resolve_lineage(kind="handoff", ...)`
    used to silently degrade a caller-named `artifact_path` that no longer
    exists at its live location (typically the predecessor handoff this
    session was opened with, already swept to `archive/handoffs/` by the
    boot sweep) to empty frontmatter -- indistinguishable from the bare-slug
    mint convention. Covers the archive-search resolution and its fail-loud
    not-found counterpart, plus the bare-slug regression guard."""

    def test_archived_predecessor_resolves_and_d6_is_emitted(self, tmp_path):
        archived_dir = tmp_path / "archive" / "handoffs" / "2026-07"
        archived_dir.mkdir(parents=True)
        predecessor = _write_artifact(
            archived_dir / "2026-07-20-earlier-session.md",
            ["deliverable_id: DEL-1", "handoff_id: hnd-archived-1a2b41", 'predecessor: "none"'],
        )
        live_path = tmp_path / "state" / "handoffs" / "2026-07-20-earlier-session.md"

        decision = ba.brief("handoff", str(live_path), repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]

        assert lineage["deliverable_id"] == "DEL-1"
        assert lineage["predecessor_id"] == "hnd-archived-1a2b41"
        assert lineage["predecessor"] is not None
        assert lineage["predecessor_is_live"] is False

        clis = {d["cli"] for d in decision["directives"]}
        assert "handoff.supersede_predecessor" in clis
        d6 = next(d for d in decision["directives"] if d["cli"] == "handoff.supersede_predecessor")
        assert d6["args"][0] == lineage["predecessor"]

    def test_predecessor_named_via_bare_field_but_only_archived_is_not_reported_live(self, tmp_path):
        """2026-08-06 break-class fix: `lineage["predecessor_is_live"]` used
        to be a pure STRING-containment check (`does the path spell
        state/handoffs/...?`), true even when the named file does not
        actually exist there -- exactly the shape a `predecessor:`/
        `predecessor_handoff:` frontmatter field produces when it was
        written before the boot sweep archived that predecessor and the
        field itself was never rewritten (the `else`-branch field-walk below
        never routes through the archive-aware resolver, unlike the
        artifact_path-is-itself-a-handoff branch above)."""
        archived_dir = tmp_path / "archive" / "handoffs" / "2026-07"
        _write_artifact(archived_dir / "predecessor.md", ["handoff_id: hnd-archived-1a2b41"])
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "h1.md",
            [
                "deliverable_id: DEL-1",
                "predecessor: state/handoffs/predecessor.md",
            ],
        )
        decision = ba.brief("handoff", str(artifact), repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]
        assert lineage["predecessor"] == "state/handoffs/predecessor.md"
        assert lineage["predecessor_is_live"] is False

    def test_qualified_path_resolving_nowhere_raises(self, tmp_path):
        (tmp_path / "state" / "handoffs").mkdir(parents=True)
        missing = tmp_path / "state" / "handoffs" / "2026-07-20-never-existed.md"
        with pytest.raises(ValueError, match="never-existed"):
            ba.brief("handoff", str(missing), repo_root=tmp_path)

    def test_bare_slug_mint_still_unaffected_by_archive_search(self, tmp_path):
        """Regression guard: the bare-slug mint convention must not attempt
        an archive search (nothing to find, nothing to raise about) --
        `was_bare_slug` routes around `_resolve_qualified_path_or_raise`
        entirely.

        C3 shift (docs/plans/2026-08-01-deliverable-id-carry-onto-executing-
        handoff.md): `deliverable_id` used to come out `None` here (the old
        `_fm_field(fm, ...)` read against empty frontmatter) -- C1 routes
        EVERY `kind="handoff"` resolution through `resolve_deliverable_and_
        initiative`, which always resolves to a CONCRETE id (mint-from-slug
        when, as here, no claimed plan/predecessor supplies one) rather than
        leaving the field null for a downstream `coordinator-doc-new` call to
        fill in later. The archive-search-skipped assertion this test exists
        for is unchanged; only the incidental `deliverable_id` value shifted.
        """
        decision = ba.brief("handoff", "a-fresh-mint-slug", repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]
        assert lineage["deliverable_id"].startswith("dlv-")
        assert lineage["discovery"] == "mint"
        assert lineage["predecessor"] is None


class TestSelfResolutionFromClaimLedger:
    """2026-07-28: kind="handoff" self-resolves its predecessor from the
    current session's own claim ledger when `artifact_path` is omitted --
    the kind=handoff analogue of kind=spinoff's pre-existing self-resolution.
    """

    def _seed_handoff_claim(
        self,
        repo_root: Path,
        session_id: str,
        basename: str,
        claimed_at: str | None = None,
        stage: str | None = None,
    ) -> None:
        claims_dir = hub_for_common(repo_root / ".git") / "handoff-claims" / basename
        claims_dir.mkdir(parents=True, exist_ok=True)
        (claims_dir / "session_id").write_text(session_id, encoding="utf-8")
        if claimed_at is not None:
            (claims_dir / "claimed_at").write_text(claimed_at, encoding="utf-8")
        if stage is not None:
            (claims_dir / "stage").write_text(stage, encoding="utf-8")

    def test_omitted_artifact_path_self_resolves_single_held_claim(self, tmp_path, monkeypatch):
        _init_repo(tmp_path)
        predecessor = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-20-held.md",
            ["deliverable_id: DEL-9", "handoff_id: hnd-held-1a2b48"],
        )
        self._seed_handoff_claim(tmp_path, "sid-held", predecessor.name)
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-held")

        decision = ba.brief("handoff", "", repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]
        assert lineage["predecessor_id"] == "hnd-held-1a2b48"
        assert lineage["deliverable_id"] == "DEL-9"
        # AC-2: a single held claim stays byte-identical to pre-fix behavior --
        # no `additional_predecessors` populated, exactly one d6 directive
        # with the UNCHANGED bare id "d6" (never "d6-1" or similarly suffixed).
        assert lineage.get("additional_predecessors") is None
        d6_ids = [
            d["id"] for d in decision["directives"] if d["cli"] == "handoff.supersede_predecessor"
        ]
        assert d6_ids == ["d6"]

    def test_zero_held_claims_produces_standalone_brief(self, tmp_path, monkeypatch):
        """2026-08-03 break-class fix: a memo-pickup session (resolvable
        session id, ZERO held handoff claims, no artifact-path) must NOT
        hard-fail -- the `/handoff` skill explicitly sanctions a standalone,
        no-predecessor brief for exactly this shape ("Neither? This handoff
        has no predecessor -- write standalone."). Asserts the brief
        succeeds, carries no predecessor, and names the standalone reason
        explicitly rather than merely leaving `predecessor` unexplained-None
        (which also happens for unrelated reasons elsewhere in this
        module)."""
        _init_repo(tmp_path)
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-nothing-held")

        decision = ba.brief("handoff", "", repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]

        assert lineage["predecessor"] is None
        assert lineage["predecessor_id"] is None
        assert lineage.get("additional_predecessors") is None
        assert lineage["standalone_no_predecessor_reason"] is not None
        assert "ZERO handoff claims" in lineage["standalone_no_predecessor_reason"]
        # No d6 (`handoff.supersede_predecessor`) directive -- nothing to
        # supersede when there is no predecessor.
        d6_ids = [
            d["id"] for d in decision["directives"] if d["cli"] == "handoff.supersede_predecessor"
        ]
        assert d6_ids == []
        # No `plan_ledger_no_claim` judgment point either -- this is the
        # top-level self-resolution path (`allow_standalone=True`), not the
        # `is_plan_input` ledger read inside `resolve_lineage`, which keeps
        # its own separate fail-loud-then-judgment-point contract.
        assert lineage["plan_ledger_no_claim"] is None

    def test_single_and_multi_claim_paths_carry_standalone_reason_none(self, tmp_path, monkeypatch):
        """Regression: the single-held-claim and multi-held-claim paths are
        UNCHANGED by the standalone fix -- both still resolve a real
        predecessor and both now also carry the new
        `standalone_no_predecessor_reason` key, always `None` when a
        predecessor genuinely resolved."""
        _init_repo(tmp_path)
        single = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-20-single-held.md",
            ["deliverable_id: DEL-9", "handoff_id: hnd-single-1a2b52"],
        )
        self._seed_handoff_claim(tmp_path, "sid-single-held", single.name)
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-single-held")

        decision = ba.brief("handoff", "", repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]
        assert lineage["predecessor"] == single.relative_to(tmp_path).as_posix()
        assert lineage["standalone_no_predecessor_reason"] is None

    def test_two_held_claims_produce_primary_and_additional_predecessor(self, tmp_path, monkeypatch):
        """AC-1 (2026-07-29 break-class fix): a session holding 2 held
        handoff claims produces a brief whose lineage names one primary
        `predecessor` and one entry in `additional_predecessors`, and whose
        directive list contains 2 d6 directives -- no ValueError (this used
        to hard-fail here as "ambiguous"). `claimed_at` is seeded
        DISAGREEING with basename sort order, to prove the earliest-CLAIMED
        (not earliest-basename) entry becomes primary."""
        _init_repo(tmp_path)
        first_claimed = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-21-second-alpha.md",
            ["deliverable_id: DEL-1", "handoff_id: hnd-first-claimed-1a2b46"],
        )
        second_claimed = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-20-first-alpha.md",
            ["deliverable_id: DEL-2", "handoff_id: hnd-second-claimed-1a2b50"],
        )
        self._seed_handoff_claim(
            tmp_path, "sid-multi", first_claimed.name, claimed_at="2026-07-20T09:00:00Z"
        )
        self._seed_handoff_claim(
            tmp_path, "sid-multi", second_claimed.name, claimed_at="2026-07-20T10:00:00Z"
        )
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-multi")

        decision = ba.brief("handoff", "", repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]

        assert lineage["predecessor"] == first_claimed.relative_to(tmp_path).as_posix()
        assert lineage["additional_predecessors"] == [second_claimed.relative_to(tmp_path).as_posix()]

        d6s = [
            d for d in decision["directives"] if d["cli"] == "handoff.supersede_predecessor"
        ]
        assert {d["id"] for d in d6s} == {"d6", "d6-2"}
        args_by_id = {d["id"]: d["args"][0] for d in d6s}
        assert args_by_id["d6"] == lineage["predecessor"]
        assert args_by_id["d6-2"] == lineage["additional_predecessors"][0]

    def test_additional_predecessor_resolves_through_archive_fallback(self, tmp_path, monkeypatch):
        """AC-4: an ADDITIONAL predecessor already swept to
        `archive/handoffs/` resolves through the SAME archive-aware fallback
        the primary predecessor gets (`_resolve_qualified_path_or_raise`) --
        never dropped, never raised."""
        _init_repo(tmp_path)
        primary = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-20-primary.md",
            ["deliverable_id: DEL-1", "handoff_id: hnd-primary-1a2b4e"],
        )
        archived_dir = tmp_path / "archive" / "handoffs" / "2026-07"
        archived_dir.mkdir(parents=True)
        archived_extra = _write_artifact(
            archived_dir / "2026-07-19-archived-extra.md",
            ["deliverable_id: DEL-2", "handoff_id: hnd-extra-1a2b45"],
        )
        self._seed_handoff_claim(
            tmp_path, "sid-multi", primary.name, claimed_at="2026-07-20T09:00:00Z"
        )
        self._seed_handoff_claim(
            tmp_path, "sid-multi", archived_extra.name, claimed_at="2026-07-20T10:00:00Z"
        )
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-multi")

        decision = ba.brief("handoff", "", repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]

        assert lineage["predecessor"] == primary.relative_to(tmp_path).as_posix()
        assert lineage["additional_predecessors"] == [archived_extra.relative_to(tmp_path).as_posix()]

        d6s = [
            d for d in decision["directives"] if d["cli"] == "handoff.supersede_predecessor"
        ]
        assert len(d6s) == 2

    def test_missing_claimed_at_falls_back_to_mtime_then_basename_sort(self, tmp_path, monkeypatch):
        """DR-291: no `claimed_at` at all for either held claim (both sort
        on the same high sentinel) -- the composite key falls through to
        `claim_mtime`, and only when THAT also ties does basename decide.
        Both claim dirs are given an explicit, equal `os.utime` mtime here
        so basename genuinely is what decides -- pinning basename as the
        terminal tiebreak under the mtime leg, not the whole fallback as it
        was pre-DR-291."""
        import os

        _init_repo(tmp_path)
        earlier_by_name = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-20-aaa.md",
            ["deliverable_id: DEL-1", "handoff_id: hnd-a-1a2b40"],
        )
        later_by_name = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-20-bbb.md",
            ["deliverable_id: DEL-2", "handoff_id: hnd-b-1a2b43"],
        )
        self._seed_handoff_claim(tmp_path, "sid-multi", later_by_name.name)
        self._seed_handoff_claim(tmp_path, "sid-multi", earlier_by_name.name)
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-multi")

        claims_root = hub_for_common(tmp_path / ".git") / "handoff-claims"
        tied_mtime = 1_800_000_000.0
        for basename in (earlier_by_name.name, later_by_name.name):
            os.utime(claims_root / basename, (tied_mtime, tied_mtime))

        decision = ba.brief("handoff", "", repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]
        assert lineage["predecessor"] == earlier_by_name.relative_to(tmp_path).as_posix()
        assert lineage["additional_predecessors"] == [later_by_name.relative_to(tmp_path).as_posix()]

    def test_same_second_claimed_at_tie_broken_by_mtime_not_basename(self, tmp_path, monkeypatch):
        """DR-291 regression: two held claims share an IDENTICAL `claimed_at`
        (same-second tie). Seeds the alphabetically-LATER basename FIRST so
        it gets the earlier `claimed_at`-file mtime, then asserts PRIMARY is
        that first-seeded (earlier-mtime) claim -- proving the tie is broken
        by `claim_mtime`, not by falling straight to basename. Sets mtimes
        explicitly with `os.utime` rather than relying on real-time ordering,
        since `_seed_handoff_claim` may write both files within the same
        filesystem mtime tick."""
        import os

        _init_repo(tmp_path)
        tied = "2026-08-06T08:53:44Z"
        # Alphabetically later basename, seeded (and mtime-stamped) FIRST.
        first_seeded = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-20-zzz-later-name.md",
            ["deliverable_id: DEL-1", "handoff_id: hnd-z-1a2b41"],
        )
        # Alphabetically earlier basename, seeded (and mtime-stamped) SECOND.
        second_seeded = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-20-aaa-earlier-name.md",
            ["deliverable_id: DEL-2", "handoff_id: hnd-a-1a2b44"],
        )
        self._seed_handoff_claim(tmp_path, "sid-tied", first_seeded.name, claimed_at=tied)
        self._seed_handoff_claim(tmp_path, "sid-tied", second_seeded.name, claimed_at=tied)
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-tied")

        claims_root = hub_for_common(tmp_path / ".git") / "handoff-claims"
        earlier_mtime = 1_800_000_000.0
        later_mtime = 1_800_000_100.0
        os.utime(
            claims_root / first_seeded.name / "claimed_at", (earlier_mtime, earlier_mtime)
        )
        os.utime(
            claims_root / second_seeded.name / "claimed_at", (later_mtime, later_mtime)
        )

        decision = ba.brief("handoff", "", repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]
        assert lineage["predecessor"] == first_seeded.relative_to(tmp_path).as_posix()
        assert lineage["additional_predecessors"] == [second_seeded.relative_to(tmp_path).as_posix()]

    def test_mixed_claimed_at_presence_prefers_claim_with_known_time(self, tmp_path, monkeypatch):
        """DR-291: per-claim degradation, not set-wide. One held claim has a
        `claimed_at`, the other doesn't -- the one WITH a known claim time
        must be PRIMARY regardless of basename order (the basename here is
        deliberately alphabetically LATER than the unknown-time claim's, so
        a basename-driven or set-wide-degraded result would get this wrong)."""
        _init_repo(tmp_path)
        known = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-20-zzz-known.md",
            ["deliverable_id: DEL-1", "handoff_id: hnd-known-1a2b42"],
        )
        unknown = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-20-aaa-unknown.md",
            ["deliverable_id: DEL-2", "handoff_id: hnd-unknown-1a2b47"],
        )
        self._seed_handoff_claim(
            tmp_path, "sid-mixed", known.name, claimed_at="2026-07-20T09:00:00Z"
        )
        self._seed_handoff_claim(tmp_path, "sid-mixed", unknown.name)
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-mixed")

        decision = ba.brief("handoff", "", repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]
        assert lineage["predecessor"] == known.relative_to(tmp_path).as_posix()
        assert lineage["additional_predecessors"] == [unknown.relative_to(tmp_path).as_posix()]

    def test_apply_stage_claim_outranks_brief_stage_despite_later_claimed_at(
        self, tmp_path, monkeypatch
    ):
        """AC-8 / D2 (docs/decisions/ new DR): the `stage_rank` leading leg
        ranks an `apply`-stage claim ahead of a `brief`-stage one even when
        the `brief`-stage claim's `claimed_at` is EARLIER -- proving
        `stage_rank` genuinely leads `claimed_at`, not merely breaks a tie
        under it."""
        _init_repo(tmp_path)
        applied = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-20-applied.md",
            ["deliverable_id: DEL-1", "handoff_id: hnd-applied-1a2b60"],
        )
        briefed = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-20-briefed.md",
            ["deliverable_id: DEL-2", "handoff_id: hnd-briefed-1a2b61"],
        )
        # `briefed` claimed FIRST (earlier claimed_at) but stays `brief` stage
        # -- a mere reservation. `applied` claimed LATER but is a worked
        # (`apply`-stage) baton, and must still come out PRIMARY.
        self._seed_handoff_claim(
            tmp_path,
            "sid-stage",
            briefed.name,
            claimed_at="2026-07-20T09:00:00Z",
            stage="brief",
        )
        self._seed_handoff_claim(
            tmp_path,
            "sid-stage",
            applied.name,
            claimed_at="2026-07-20T10:00:00Z",
            stage="apply",
        )
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-stage")

        decision = ba.brief("handoff", "", repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]
        assert lineage["predecessor"] == applied.relative_to(tmp_path).as_posix()
        assert lineage["additional_predecessors"] == [briefed.relative_to(tmp_path).as_posix()]
        assert lineage["predecessor_ordering_degraded"] is False

    def test_degradation_signal_absent_on_cleanly_ordered_set(self, tmp_path, monkeypatch):
        """AC-6: a multi-claim set the composite key actually orders (distinct
        `claimed_at` values, both `apply`-stage) reports `degraded is False`
        -- an always-on signal fails this AC, so this direction must be
        asserted, not just the PRESENT direction below."""
        _init_repo(tmp_path)
        first = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-20-first.md",
            ["deliverable_id: DEL-1", "handoff_id: hnd-first-1a2b62"],
        )
        second = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-20-second.md",
            ["deliverable_id: DEL-2", "handoff_id: hnd-second-1a2b63"],
        )
        self._seed_handoff_claim(
            tmp_path, "sid-clean", first.name, claimed_at="2026-07-20T09:00:00Z", stage="apply"
        )
        self._seed_handoff_claim(
            tmp_path, "sid-clean", second.name, claimed_at="2026-07-20T10:00:00Z", stage="apply"
        )
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-clean")

        decision = ba.brief("handoff", "", repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]
        assert lineage["predecessor_ordering_degraded"] is False

    def test_degradation_signal_present_on_fully_tied_set(self, tmp_path, monkeypatch):
        """AC-6: two held claims tying on every leg through basename (no
        readable claim metadata at all -- no `claimed_at`, no `stage`, and an
        identical claim-dir mtime for both) reports `degraded is True`, so a
        caller can distinguish this from an ordered pick without re-deriving
        the key."""
        import os

        _init_repo(tmp_path)
        one = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-20-aaa.md",
            ["deliverable_id: DEL-1", "handoff_id: hnd-tied-a-1a2b64"],
        )
        two = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-20-bbb.md",
            ["deliverable_id: DEL-2", "handoff_id: hnd-tied-b-1a2b65"],
        )
        self._seed_handoff_claim(tmp_path, "sid-tied-all", one.name)
        self._seed_handoff_claim(tmp_path, "sid-tied-all", two.name)
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-tied-all")

        claims_root = hub_for_common(tmp_path / ".git") / "handoff-claims"
        tied_mtime = 1_800_000_000.0
        for basename in (one.name, two.name):
            os.utime(claims_root / basename, (tied_mtime, tied_mtime))

        decision = ba.brief("handoff", "", repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]
        assert lineage["predecessor_ordering_degraded"] is True

    # Three behaviours the
    # diff newly introduces were previously unpinned: unknown-stage ranks
    # with `brief`, a tie among non-primary claims only (pinning the
    # set-level `degraded` semantics), and per-claim (not set-wide)
    # application of the stage leg.

    def test_unrecognized_stage_ranks_with_brief(self, tmp_path, monkeypatch):
        """AC-8: an unrecognized `stage` value (garbage, not merely missing)
        is NOT privileged into rank 0 -- it ranks with `brief`, same as a
        missing/unreadable stage file. The garbage-stage claim's `claimed_at`
        is deliberately EARLIER than the genuinely `apply`-staged claim's, so
        a bug that treats unknown-stage as rank 0 (or falls through to
        `claimed_at` alone) would wrongly pick the garbage-stage claim as
        primary."""
        _init_repo(tmp_path)
        garbage = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-20-garbage.md",
            ["deliverable_id: DEL-1", "handoff_id: hnd-garbage-1a2b70"],
        )
        applied = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-20-applied2.md",
            ["deliverable_id: DEL-2", "handoff_id: hnd-applied2-1a2b71"],
        )
        self._seed_handoff_claim(
            tmp_path,
            "sid-garbage-stage",
            garbage.name,
            claimed_at="2026-07-20T09:00:00Z",
            stage="not-a-real-stage",
        )
        self._seed_handoff_claim(
            tmp_path,
            "sid-garbage-stage",
            applied.name,
            claimed_at="2026-07-20T10:00:00Z",
            stage="apply",
        )
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-garbage-stage")

        decision = ba.brief("handoff", "", repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]
        assert lineage["predecessor"] == applied.relative_to(tmp_path).as_posix()
        assert lineage["additional_predecessors"] == [garbage.relative_to(tmp_path).as_posix()]

    def test_degradation_signal_present_when_tie_is_among_non_primary_claims_only(
        self, tmp_path, monkeypatch
    ):
        """AC-6/Finding 2: `degraded` is a SET-LEVEL signal -- it can be True
        even when the PRIMARY pick itself rests on a real ordering fact, as
        long as some OTHER adjacent pair in the sorted set ties. Three held
        claims: one clean `apply`-stage primary with a distinct earliest
        `claimed_at`, and two `brief`-stage claims that tie on everything
        (no readable metadata). `degraded` must be True (the tie exists
        somewhere in the set) while the primary is still cleanly the
        apply-stage claim, not a tiebreak artifact."""
        _init_repo(tmp_path)
        primary = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-20-primary.md",
            ["deliverable_id: DEL-1", "handoff_id: hnd-primary-1a2b72"],
        )
        tied_a = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-20-tied-a.md",
            ["deliverable_id: DEL-2", "handoff_id: hnd-tied-a2-1a2b73"],
        )
        tied_b = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-20-tied-b.md",
            ["deliverable_id: DEL-3", "handoff_id: hnd-tied-b2-1a2b74"],
        )
        self._seed_handoff_claim(
            tmp_path,
            "sid-nonprimary-tie",
            primary.name,
            claimed_at="2026-07-20T09:00:00Z",
            stage="apply",
        )
        self._seed_handoff_claim(tmp_path, "sid-nonprimary-tie", tied_a.name)
        self._seed_handoff_claim(tmp_path, "sid-nonprimary-tie", tied_b.name)
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-nonprimary-tie")

        claims_root = hub_for_common(tmp_path / ".git") / "handoff-claims"
        import os

        tied_mtime = 1_800_000_000.0
        for basename in (tied_a.name, tied_b.name):
            os.utime(claims_root / basename, (tied_mtime, tied_mtime))

        decision = ba.brief("handoff", "", repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]
        assert lineage["predecessor"] == primary.relative_to(tmp_path).as_posix()
        assert lineage["predecessor_ordering_degraded"] is True

    def test_unreadable_stage_degrades_only_its_own_claim_not_the_whole_set(
        self, tmp_path, monkeypatch
    ):
        """AC-8: the stage leg is applied PER-CLAIM, not set-wide -- one
        claim with an unreadable `stage` file (here, a directory in place of
        the file, forcing an OSError on read) must not re-rank the OTHER
        claims. The other two claims have distinct, cleanly-ordered
        `apply`-stage `claimed_at` values and must sort correctly between
        themselves regardless of the third claim's unreadable stage."""
        _init_repo(tmp_path)
        earliest = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-20-earliest.md",
            ["deliverable_id: DEL-1", "handoff_id: hnd-earliest-1a2b75"],
        )
        latest = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-20-latest.md",
            ["deliverable_id: DEL-2", "handoff_id: hnd-latest-1a2b76"],
        )
        unreadable = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-20-unreadable.md",
            ["deliverable_id: DEL-3", "handoff_id: hnd-unreadable-1a2b77"],
        )
        self._seed_handoff_claim(
            tmp_path,
            "sid-unreadable-stage",
            earliest.name,
            claimed_at="2026-07-20T09:00:00Z",
            stage="apply",
        )
        self._seed_handoff_claim(
            tmp_path,
            "sid-unreadable-stage",
            latest.name,
            claimed_at="2026-07-20T10:00:00Z",
            stage="apply",
        )
        self._seed_handoff_claim(
            tmp_path,
            "sid-unreadable-stage",
            unreadable.name,
            claimed_at="2026-07-20T08:00:00Z",
        )
        # Replace the `stage` file with a directory -- read_text() raises
        # OSError (IsADirectoryError), the exact unreadable-stage edge.
        claims_root = hub_for_common(tmp_path / ".git") / "handoff-claims"
        (claims_root / unreadable.name / "stage").mkdir()
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-unreadable-stage")

        decision = ba.brief("handoff", "", repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]
        assert lineage["predecessor"] == earliest.relative_to(tmp_path).as_posix()
        assert lineage["additional_predecessors"] == [
            latest.relative_to(tmp_path).as_posix(),
            unreadable.relative_to(tmp_path).as_posix(),
        ]

    def test_no_resolvable_session_id_raises(self, tmp_path, monkeypatch):
        _init_repo(tmp_path)
        monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
        monkeypatch.delenv("MUSE_SESSION_ID", raising=False)
        monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
        monkeypatch.delenv("COORDINATOR_SESSION_ID", raising=False)
        with pytest.raises(ValueError, match="no current session id"):
            ba.brief("handoff", "", repo_root=tmp_path)

    def test_spinoff_kind_does_not_self_resolve_and_stays_mandatory(self, tmp_path):
        """kind=spinoff keeps requiring a truthy artifact_path -- self-
        resolution is a handoff-only addition; an empty artifact_path for
        spinoff must NOT attempt claim-ledger self-resolution and must
        instead behave exactly like the existing bare/empty-path convention
        (empty lineage, no exception raised by this chunk's own addition)."""
        decision = ba.brief("spinoff", "", repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]
        assert lineage["origin_handoff"] is None


class TestClaimedPlanDeliverableIdCarry:
    """C3 (docs/plans/2026-08-01-deliverable-id-carry-onto-executing-handoff.md):
    pins the end-to-end join `resolve_lineage` (C1) wires between a session's
    claimed plan and its executing handoff -- AC7 (the load-bearing join),
    AC8 (the `plan-claims/` fallback tier specifically), and AC4 (the
    `DroppedDeliverableJoinError` fail-loud guard survives relocation into
    `coordinator_core.ops.deliverable_carry`)."""

    @staticmethod
    def _seed_plan_claim(repo_root: Path, session_id: str, plan_slug: str) -> None:
        """Seed ONLY the `plan-claims/<slug>/session_id` ledger entry -- no
        `session-shape.json` write at all -- via the SAME `plan_claim_dir`
        helper production uses (`coordinator_core.ops.fleet._common`), so an
        AC8 fixture can never hand-roll a claim-dir layout that drifts from
        the real one. Mirrors `TestSelfResolutionFromClaimLedger.
        _seed_handoff_claim`'s pattern for the handoff-claims sibling ledger.
        """
        common_dir = repo_root / ".git"
        claim_dir = plan_claim_dir(common_dir, Path(f"{plan_slug}.md"))
        claim_dir.mkdir(parents=True, exist_ok=True)
        (claim_dir / "session_id").write_text(session_id, encoding="utf-8")

    def test_ac7_authored_handoff_carries_claimed_plans_deliverable_id_value(
        self, tmp_path, monkeypatch
    ):
        """AC7, the load-bearing assertion: a session holding a plan claim
        for a plan whose frontmatter carries a KNOWN deliverable_id produces
        an authored handoff carrying THAT id -- not one derived from the
        handoff's own mint-slug. Asserts on the id VALUE (not merely on
        `discovery`), which is the regression this test must catch if the
        wire from `resolve_claimed_plan_path` into `resolve_lineage` is ever
        cut."""
        _init_repo(tmp_path)
        plan_slug = "2026-08-01-ac7-claimed-plan"
        _write_artifact(
            tmp_path / "docs" / "plans" / f"{plan_slug}.md",
            ["deliverable_id: dlv-ac7-claimed-plan-abc123"],
        )
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-ac7")
        assert session_claims.claim_plan(plan_slug, cwd=str(tmp_path)) is True

        decision = ba.brief(
            "handoff", "fresh-handoff-ac7", repo_root=tmp_path
        ).decision_object
        lineage = decision["artifact"]["lineage"]

        assert lineage["deliverable_id"] == "dlv-ac7-claimed-plan-abc123"
        assert lineage["discovery"] == "plan"

    def test_ac8_fallback_tier_resolves_when_session_shape_json_is_absent(
        self, tmp_path, monkeypatch
    ):
        """AC8: with `session-shape.json` entirely absent (tier (a) never
        wrote, e.g. the documented best-effort write raised/skipped), the
        `plan-claims/*/session_id` ledger scan (tier (b)) still resolves the
        plan and the carry still happens."""
        _init_repo(tmp_path)
        plan_slug = "2026-08-01-ac8-shape-absent"
        _write_artifact(
            tmp_path / "docs" / "plans" / f"{plan_slug}.md",
            ["deliverable_id: dlv-ac8-shape-absent-xyz789"],
        )
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-ac8-absent")
        self._seed_plan_claim(tmp_path, "sid-ac8-absent", plan_slug)
        assert not (session_dir_for(tmp_path / ".git", "sid-ac8-absent")).exists()

        decision = ba.brief(
            "handoff", "fresh-handoff-ac8-absent", repo_root=tmp_path
        ).decision_object
        lineage = decision["artifact"]["lineage"]

        assert lineage["deliverable_id"] == "dlv-ac8-shape-absent-xyz789"
        assert lineage["discovery"] == "plan"

    def test_ac8_fallback_tier_resolves_when_session_shape_json_lacks_plan_key(
        self, tmp_path, monkeypatch
    ):
        """AC8, second half: `session-shape.json` PRESENT but missing its
        `plan` key (e.g. only `pickup` was ever written) -- the ledger scan
        still resolves the plan rather than trusting the shape file's
        silence as "nothing claimed"."""
        _init_repo(tmp_path)
        plan_slug = "2026-08-01-ac8-shape-no-plan-key"
        _write_artifact(
            tmp_path / "docs" / "plans" / f"{plan_slug}.md",
            ["deliverable_id: dlv-ac8-no-plan-key-def456"],
        )
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-ac8-no-plan-key")
        self._seed_plan_claim(tmp_path, "sid-ac8-no-plan-key", plan_slug)
        assert session_shape.session_shape_set(
            "sid-ac8-no-plan-key", {"pickup": {"deliverable_id": "dlv-decoy-should-not-be-used"}}, str(tmp_path)
        )

        decision = ba.brief(
            "handoff", "fresh-handoff-ac8-no-plan-key", repo_root=tmp_path
        ).decision_object
        lineage = decision["artifact"]["lineage"]

        assert lineage["deliverable_id"] == "dlv-ac8-no-plan-key-def456"
        assert lineage["discovery"] == "plan"

    def test_ac4_dropped_join_survives_relocation_absent_field(self, tmp_path, monkeypatch):
        """AC4: under an active claimed plan whose `deliverable_id` field is
        ABSENT entirely, authoring raises `DroppedDeliverableJoinError`
        rather than silently minting from slug -- proving the guard was
        carried across the new `resolve_lineage` call path (C1) rather than
        bypassed."""
        _init_repo(tmp_path)
        plan_slug = "2026-08-01-ac4-absent-field"
        _write_artifact(
            tmp_path / "docs" / "plans" / f"{plan_slug}.md", ["title: AC4 Plan"]
        )
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-ac4-absent")
        assert session_claims.claim_plan(plan_slug, cwd=str(tmp_path)) is True

        with pytest.raises(DroppedDeliverableJoinError):
            ba.brief("handoff", "fresh-handoff-ac4-absent", repo_root=tmp_path)

    def test_ac4_dropped_join_survives_relocation_literal_null(self, tmp_path, monkeypatch):
        """AC4, the literal-`null` variant: `read_frontmatter_field` normalizes
        a literal `null` scalar to the empty string (indistinguishable from
        absent at that layer, per `deliverable_carry`'s own docstring) -- the
        guard must fire identically."""
        _init_repo(tmp_path)
        plan_slug = "2026-08-01-ac4-literal-null"
        _write_artifact(
            tmp_path / "docs" / "plans" / f"{plan_slug}.md", ["deliverable_id: null"]
        )
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-ac4-null")
        assert session_claims.claim_plan(plan_slug, cwd=str(tmp_path)) is True

        with pytest.raises(DroppedDeliverableJoinError):
            ba.brief("handoff", "fresh-handoff-ac4-null", repo_root=tmp_path)


class TestC1bResolveClaimedPlanPathBlastRadius:
    """C1b (docs/plans/2026-08-10-a-commit-trailer-that-names-the-session.md
    § C1b): non-regression coverage for `resolve_claimed_plan_path`'s
    `baton_assemble/__init__.py` lineage-resolution caller, after C1a changed
    its tier-(b) N>1 tie-break from alphabetical-by-slug to
    earliest-`claimed_at`. Tier (a) precedence, and the N<=1 return shape,
    are UNCHANGED by C1a -- this class pins that directly against
    `resolve_claimed_plan_path` rather than through the full `ba.brief()`
    deliverable-id-carry cascade (already covered by
    `TestClaimedPlanDeliverableIdCarry` above)."""

    @staticmethod
    def _seed_plan_claim_with_claimed_at(
        repo_root: Path, session_id: str, plan_slug: str, claimed_at: str
    ) -> None:
        common_dir = repo_root / ".git"
        claim_dir = plan_claim_dir(common_dir, Path(f"{plan_slug}.md"))
        claim_dir.mkdir(parents=True, exist_ok=True)
        (claim_dir / "session_id").write_text(session_id, encoding="utf-8")
        (claim_dir / "claimed_at").write_text(claimed_at, encoding="utf-8")

    def test_single_claim_resolution_byte_identical_before_and_after_c1a(
        self, tmp_path, monkeypatch
    ):
        """N<=1 held claims: `resolve_claimed_plan_path`'s return value is
        untouched by C1a -- tier (b) exercised with `session-shape.json`
        entirely absent, exactly one claim held."""
        _init_repo(tmp_path)
        plan_slug = "2026-08-10-c1b-single-claim"
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-c1b-single")
        self._seed_plan_claim_with_claimed_at(
            tmp_path, "sid-c1b-single", plan_slug, "2026-08-10T09:00:00Z"
        )

        resolved = resolve_claimed_plan_path(cwd=tmp_path)

        assert resolved == f"docs/plans/{plan_slug}.md"

    def test_multi_claim_tier_b_only_picks_earliest_claimed_at_not_alphabetical(
        self, tmp_path, monkeypatch
    ):
        """N>1 held claims, tier (a) session-shape.json absent so this is
        exercised via tier (b) ONLY: C1a's tie-break is deterministic
        earliest-`claimed_at`, not alphabetical-by-slug. Slugs are seeded
        so alphabetical order DISAGREES with claim order -- a regression to
        the pre-C1a alphabetical tie-break would pick the wrong plan."""
        _init_repo(tmp_path)
        earlier_claimed_but_later_alpha = "2026-08-10-zzz-claimed-first"
        later_claimed_but_earlier_alpha = "2026-08-10-aaa-claimed-second"
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-c1b-multi")
        self._seed_plan_claim_with_claimed_at(
            tmp_path, "sid-c1b-multi", earlier_claimed_but_later_alpha,
            "2026-08-10T09:00:00Z",
        )
        self._seed_plan_claim_with_claimed_at(
            tmp_path, "sid-c1b-multi", later_claimed_but_earlier_alpha,
            "2026-08-10T10:00:00Z",
        )

        resolved = resolve_claimed_plan_path(cwd=tmp_path)

        assert resolved == f"docs/plans/{earlier_claimed_but_later_alpha}.md"


class TestUnrecognizedKind:
    def test_unrecognized_kind_raises_value_error(self, tmp_path):
        artifact = _write_artifact(tmp_path / "state" / "handoffs" / "h1.md", ["deliverable_id: DEL-1"])
        with pytest.raises(ValueError):
            ba.brief("bogus-kind", str(artifact), repo_root=tmp_path)

    def test_d2_lint_frontmatter_args_use_file_flag_not_bare_positional(self, tmp_path):
        """Regression for the live failure: `lint-frontmatter.py`'s CLI
        trampoline (schema_validate._parse_argv) rejects a bare positional
        path with "unknown argument" (rc=2) -- it requires `--file <path>`.
        `_build_directives` must emit the flagged shape, and (2026-08-03
        break-class fix) must name d1's COMPUTED `--out` -- the artifact this
        run authors -- not `artifact_path`, the INPUT it was handed. Linting
        the input made d2 validate a file the run never wrote, so a
        pre-existing defect in a predecessor baton rolled the whole assembly
        back. d1's `--out` is computed statically at brief() time, so no
        runtime result-threading is involved."""
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "h1.md",
            ['deliverable_id: DEL-1', 'predecessor: "none"'],
        )
        decision = ba.brief("handoff", str(artifact), repo_root=tmp_path).decision_object
        d1 = next(d for d in decision["directives"] if d["id"] == "d1")
        d2 = next(d for d in decision["directives"] if d["id"] == "d2")
        d1_out = next(a.split("=", 1)[1] for a in d1["args"] if a.startswith("--out="))
        assert d2["cli"] == "lint-frontmatter"
        assert d2["args"] == ["--file", d1_out]
        assert d2["args"][1] != str(artifact)


# ---------------------------------------------------------------------------
# (g) d1's --out/--title threading -- 2026-07-26 break-class fix regression.
# Live failure: d1 omitted both --out and --title, so `coordinator-doc-new`
# scaffolded a placeholder-titled file at a placeholder-derived path instead
# of the caller-supplied artifact_path, and d2's lint then failed with
# "file not found" against the path d1 never created.
#
# 2026-07-27: for kind="handoff" specifically, d1's `--out` is no longer the
# caller-supplied `artifact_path` verbatim -- `artifact_path` is the INPUT
# lineage source (plan or predecessor handoff), and echoing it into `--out`
# destroyed it the moment d1 fired (`coordinator-doc-new`'s `--out` write is
# an unconditional overwrite). See `TestD1OutNeverEqualsInputArtifact` below
# for the destructive-collision regression and
# `TestNoDirectiveWritesOverInputBackstop` for the general guard. This
# class now asserts d1's `--out` is a COMPUTED, DIFFERENT path following
# the `state/handoffs/<date>-<slug>.md` convention.
# ---------------------------------------------------------------------------


class TestD1OutAndTitleThreading:
    def test_d1_args_contain_computed_out_different_from_artifact_path(self, tmp_path):
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "h1.md",
            ['deliverable_id: DEL-1', 'predecessor: "none"'],
        )
        decision = ba.brief("handoff", str(artifact), repo_root=tmp_path).decision_object
        d1 = next(d for d in decision["directives"] if d["id"] == "d1")
        out_arg = next(a for a in d1["args"] if a.startswith("--out="))
        out_value = out_arg[len("--out="):]
        assert out_value != str(artifact)
        import re

        assert re.search(
            r"state[/\\]handoffs[/\\]\d{4}-\d{2}[/\\]\d{4}-\d{2}-\d{2}-h1\.md$", out_value
        )

    def test_d1_args_contain_title_when_supplied(self, tmp_path):
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "h1.md",
            ['deliverable_id: DEL-1', 'predecessor: "none"'],
        )
        decision = ba.brief(
            "handoff", str(artifact), repo_root=tmp_path, title="my one-line title"
        ).decision_object
        d1 = next(d for d in decision["directives"] if d["id"] == "d1")
        assert "--title=my one-line title" in d1["args"]

    def test_d1_args_omit_title_entirely_when_not_supplied(self, tmp_path):
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "h1.md",
            ['deliverable_id: DEL-1', 'predecessor: "none"'],
        )
        decision = ba.brief("handoff", str(artifact), repo_root=tmp_path).decision_object
        d1 = next(d for d in decision["directives"] if d["id"] == "d1")
        assert not any(arg.startswith("--title") for arg in d1["args"])

    def test_d1_existing_type_and_deliverable_id_args_unchanged(self, tmp_path):
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "h1.md",
            ['deliverable_id: DEL-1', 'predecessor: "none"'],
        )
        decision = ba.brief("handoff", str(artifact), repo_root=tmp_path).decision_object
        d1 = next(d for d in decision["directives"] if d["id"] == "d1")
        assert "--type=handoff" in d1["args"]
        assert "--deliverable-id=DEL-1" in d1["args"]


# ---------------------------------------------------------------------------
# (g2) 2026-08-05 -- `brief()`'s `explicit_deliverable_id` param, the missing
# caller for `resolve_lineage`'s own `explicit_deliverable_id` kwarg. Spinoff
# accepts and carries it (never re-minted); kind="handoff" rejects it loud
# rather than silently ignoring it (its own claimed-plan -> predecessor ->
# mint cascade already owns that tier).
# ---------------------------------------------------------------------------


class TestBriefExplicitDeliverableIdThreading:
    def test_spinoff_explicit_deliverable_id_lands_in_lineage_and_d1_args(self, tmp_path):
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "origin.md",
            ["deliverable_id: DEL-PROGENITOR", "kind: session-handoff"],
        )
        decision = ba.brief(
            "spinoff",
            str(artifact),
            repo_root=tmp_path,
            explicit_deliverable_id="DEL-EM-SUPPLIED",
        ).decision_object
        lineage = decision["artifact"]["lineage"]
        assert lineage["deliverable_id"] == "DEL-EM-SUPPLIED"
        assert lineage["discovery"] == "explicit"
        d1 = next(d for d in decision["directives"] if d["id"] == "d1")
        assert "--deliverable-id=DEL-EM-SUPPLIED" in d1["args"]

    def test_spinoff_without_flag_still_mints_and_does_not_inherit(self, tmp_path):
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "origin.md",
            ["deliverable_id: DEL-PROGENITOR", "kind: session-handoff"],
        )
        decision = ba.brief("spinoff", str(artifact), repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]
        assert lineage["discovery"] == "mint"
        assert lineage["deliverable_id"] is None
        d1 = next(d for d in decision["directives"] if d["id"] == "d1")
        assert "--deliverable-id=" in d1["args"]
        assert not any(
            arg.startswith("--deliverable-id=DEL-PROGENITOR") for arg in d1["args"]
        )

    def test_handoff_kind_rejects_explicit_deliverable_id_loudly(self, tmp_path):
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "h1.md",
            ['deliverable_id: DEL-1', 'predecessor: "none"'],
        )
        with pytest.raises(ValueError, match="spinoff-only"):
            ba.brief(
                "handoff",
                str(artifact),
                repo_root=tmp_path,
                explicit_deliverable_id="DEL-SHOULD-NOT-LAND",
            )

    def test_handoff_kind_unaffected_when_flag_absent(self, tmp_path):
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "h1.md",
            ['deliverable_id: DEL-1', 'predecessor: "none"'],
        )
        decision = ba.brief("handoff", str(artifact), repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]
        assert lineage["deliverable_id"] == "DEL-1"
        assert lineage["discovery"] == "artifact"


# ---------------------------------------------------------------------------
# (h) 2026-07-27 destructive-collision fix regression -- bug backlog
# `2026-07-27-baton-assemble-handoff-brief-computes-a-fe36a5dea88e.yaml`.
# Live incident: `baton-assemble brief handoff docs/plans/2026-07-26-priority-
# ledger.md` (the plan->execute execution-handoff trigger) came back with
# d1's `--out` set to that SAME plan path -- firing d1 verbatim would have
# scaffolded a blank handoff over a just-PM-authorized plan carrying
# `execution_authorized_*` stamps.
# ---------------------------------------------------------------------------


class TestD1OutNeverEqualsInputArtifact:
    def test_plan_path_input_produces_d1_out_different_from_the_plan(self, tmp_path):
        """Reproduces the exact live incident shape: a PLAN artifact (not a
        handoff) fed to `brief("handoff", ...)`, as the plan->execute
        execution-handoff trigger legitimately does (mirrors
        TestD5ClaimPlanArgs's own plan-path fixture convention)."""
        plan = _write_artifact(
            tmp_path / "docs" / "plans" / "2026-07-26-priority-ledger.md",
            ['deliverable_id: DEL-1', 'predecessor: "none"'],
        )
        decision = ba.brief("handoff", str(plan), repo_root=tmp_path).decision_object
        d1 = next(d for d in decision["directives"] if d["id"] == "d1")
        out_arg = next(a for a in d1["args"] if a.startswith("--out="))
        out_value = out_arg[len("--out="):]
        assert out_value != str(plan)
        assert out_value != "docs/plans/2026-07-26-priority-ledger.md"

    def test_predecessor_handoff_input_produces_d1_out_different_from_predecessor(self, tmp_path):
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-20-earlier-session.md",
            ['deliverable_id: DEL-1', 'predecessor: "none"'],
        )
        decision = ba.brief("handoff", str(artifact), repo_root=tmp_path).decision_object
        d1 = next(d for d in decision["directives"] if d["id"] == "d1")
        out_arg = next(a for a in d1["args"] if a.startswith("--out="))
        out_value = out_arg[len("--out="):]
        assert out_value != str(artifact)

    def test_lineage_carries_output_path_distinct_from_artifact_path(self, tmp_path):
        plan = _write_artifact(
            tmp_path / "docs" / "plans" / "2026-07-26-priority-ledger.md",
            ['deliverable_id: DEL-1'],
        )
        decision = ba.brief("handoff", str(plan), repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]
        assert lineage["output_path"] != lineage["artifact_path"]
        assert lineage["artifact_path"] == str(plan)


class TestNoDirectiveWritesOverInputBackstop:
    """Unit-level coverage of `_assert_no_directive_writes_over_input` --
    the general backstop, independent of `_compute_fresh_output_path`'s
    own correctness. Proves the guard actually fires against an EXISTING
    input, stays silent against a not-yet-existing one (the bare-slug mint
    convention's legitimate `output_path == artifact_path` shape), and
    does not false-positive on legitimate same-path READ directives (d2's
    `--file <input>` lint target)."""

    def test_raises_when_a_directive_out_flag_equals_an_existing_input_path(self, tmp_path):
        real = tmp_path / "same" / "path.md"
        real.parent.mkdir(parents=True, exist_ok=True)
        real.write_text("existing content\n", encoding="utf-8")
        directives = [
            {"id": "dX", "cli": "some-cli", "args": [f"--out={real}"], "depends_on": None},
        ]
        # The guard formats the offending path with `!r`, which DOUBLES every
        # backslash on Windows -- matching `re.escape(str(real))` therefore
        # compared the raw path against a repr-escaped message and failed for a
        # reason that had nothing to do with the guard (which fires correctly).
        # `repr(...)` here mirrors the message's own rendering on both
        # platforms rather than hard-coding either one's separator.
        with pytest.raises(ValueError, match=re.escape(repr(str(real)))):
            ba._assert_no_directive_writes_over_input(directives, str(real), tmp_path)

    def test_no_raise_when_input_path_does_not_exist_on_disk(self, tmp_path):
        """The bare-slug mint case: `output_path` legitimately equals
        `artifact_path` because there is no PRE-EXISTING file at that path
        to destroy -- the guard must stay silent here."""
        not_yet_real = str(tmp_path / "state" / "handoffs" / "2026-07-27-fresh-slug.md")
        directives = [
            {"id": "dX", "cli": "some-cli", "args": [f"--out={not_yet_real}"], "depends_on": None},
        ]
        ba._assert_no_directive_writes_over_input(directives, not_yet_real, tmp_path)

    def test_no_raise_when_out_flag_differs_from_input_path(self, tmp_path):
        real = tmp_path / "same" / "path.md"
        real.parent.mkdir(parents=True, exist_ok=True)
        real.write_text("existing content\n", encoding="utf-8")
        directives = [
            {"id": "dX", "cli": "some-cli", "args": ["--out=different/path.md"], "depends_on": None},
        ]
        ba._assert_no_directive_writes_over_input(directives, str(real), tmp_path)

    def test_no_raise_on_bare_positional_match_read_only_directive(self, tmp_path):
        """d2's `--file <input>` shape: a bare positional arg equal to the
        input path is a legitimate READ target, not a write collision --
        the guard must not false-positive on it, even against an existing
        input."""
        real = tmp_path / "same" / "path.md"
        real.parent.mkdir(parents=True, exist_ok=True)
        real.write_text("existing content\n", encoding="utf-8")
        directives = [
            {"id": "d2", "cli": "lint-frontmatter", "args": ["--file", str(real)], "depends_on": ["d1"]},
        ]
        ba._assert_no_directive_writes_over_input(directives, str(real), tmp_path)

    def test_no_raise_when_input_path_is_empty(self, tmp_path):
        directives = [
            {"id": "dX", "cli": "some-cli", "args": ["--out="], "depends_on": None},
        ]
        ba._assert_no_directive_writes_over_input(directives, "", tmp_path)

    def test_real_brief_call_never_raises_for_a_plan_input(self, tmp_path):
        """End-to-end: the fixed `brief()` composes `_build_directives` +
        the backstop guard without tripping it for the exact live-incident
        input shape."""
        plan = _write_artifact(
            tmp_path / "docs" / "plans" / "2026-07-26-priority-ledger.md",
            ['deliverable_id: DEL-1'],
        )
        # Must not raise.
        ba.brief("handoff", str(plan), repo_root=tmp_path)


# ---------------------------------------------------------------------------
# 2026-07-27 follow-up regression: same-day handoff chains. `f560a361`'s
# `_compute_fresh_output_path` re-dates to TODAY, which is a no-op (and
# therefore a collision with the input itself) when the input is ALREADY
# dated today -- routine for this fleet's multi-handoff-per-day chains, not
# an edge case. Disambiguation follows the `<date>_<HHMMSS>_<slug>.md`
# convention already used fleet-wide for same-day chains (see
# `handoff_author_fork._fork_handoff_filename` and the many
# `state/handoffs/<date>_<HHMMSS>_*.md` files already on disk) rather than
# inventing a new scheme.
# ---------------------------------------------------------------------------


class TestSameDayChainOutputPathDisambiguation:
    def test_today_dated_input_produces_a_disambiguated_out_not_a_collision(self, tmp_path):
        """Reproduces the exact regression shape: `brief handoff
        state/handoffs/<today>-<slug>.md` where the input already exists on
        disk, today-dated. Must NOT raise (the plain re-date collides with
        the input), and the computed `--out` must be neither the input's
        own path nor any other existing file."""
        import datetime

        today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / f"{today}-priority-ledger-execute.md",
            ['deliverable_id: DEL-1', 'predecessor: "none"'],
        )
        # Must not raise -- this is the exact collision the backstop
        # correctly refused before the derivation was fixed.
        decision = ba.brief("handoff", str(artifact), repo_root=tmp_path).decision_object
        d1 = next(d for d in decision["directives"] if d["id"] == "d1")
        out_arg = next(a for a in d1["args"] if a.startswith("--out="))
        out_value = out_arg[len("--out="):]
        assert out_value != str(artifact)
        assert not (tmp_path / out_value).exists()
        # Disambiguated via the established `<date>_<HHMMSS>_<slug>.md`
        # same-day-chain convention.
        assert re.search(
            rf"state[/\\]handoffs[/\\]{today[:7]}[/\\]{today}_\d{{6}}_priority-ledger-execute\.md$",
            out_value,
        )

    def test_disambiguated_candidate_also_checked_for_a_different_existing_file(self, tmp_path):
        """The disambiguation must not silently overwrite a DIFFERENT
        existing handoff either -- if even the HHMMSS-qualified candidate
        happens to already exist on disk, a further numeric suffix is
        appended and re-checked."""
        import datetime

        today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / f"{today}-chain-slug.md",
            ['deliverable_id: DEL-1', 'predecessor: "none"'],
        )
        now = datetime.datetime.now(datetime.timezone.utc)
        time_str = now.strftime("%H%M%S")
        # Pre-seed the FIRST disambiguation candidate so the function must
        # keep looking.
        _write_artifact(
            tmp_path / "state" / "handoffs" / f"{today}_{time_str}_chain-slug.md",
            ["deliverable_id: DEL-9"],
        )
        out_value = ba._compute_fresh_output_path(str(artifact), tmp_path)
        assert out_value != str(artifact)
        assert not (tmp_path / out_value).exists()

    def test_root_none_skips_the_existence_check_and_stays_idempotent(self, tmp_path):
        """`root=None` (the `_build_directives` defensive-fallback shape,
        and direct unit tests constructing a `lineage` dict by hand) must
        keep the pre-collision-check idempotent behaviour unchanged -- no
        disk access at all."""
        import datetime

        today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        out_value = ba._compute_fresh_output_path(f"state/handoffs/{today}-x.md")
        assert out_value == f"state/handoffs/{today[:7]}/{today}-x.md"

    def test_flat_same_day_handoff_still_forces_disambiguation_of_the_sharded_candidate(
        self, tmp_path
    ):
        import datetime

        today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        flat = _write_artifact(
            tmp_path / "state" / "handoffs" / f"{today}-flat-twin.md",
            ["deliverable_id: DEL-1", 'predecessor: "none"'],
        )
        out_value = ba._compute_fresh_output_path(str(flat), tmp_path)
        assert re.search(
            rf"^state/handoffs/{today[:7]}/{today}_\d{{6}}_flat-twin\.md$", out_value
        ), out_value

    def test_sharded_same_day_handoff_forces_disambiguation(self, tmp_path):
        import datetime

        today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        sharded = _write_artifact(
            tmp_path / "state" / "handoffs" / today[:7] / f"{today}-shard-twin.md",
            ["deliverable_id: DEL-1", 'predecessor: "none"'],
        )
        out_value = ba._compute_fresh_output_path(str(sharded), tmp_path)
        assert re.search(
            rf"^state/handoffs/{today[:7]}/{today}_\d{{6}}_shard-twin\.md$", out_value
        ), out_value

    def test_brief_end_to_end_same_day_chain_succeeds(self, tmp_path):
        """Brief-level reproduction matching the dispatch brief's literal
        repro command shape: a same-day chain must work end to end."""
        import datetime

        today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / f"{today}-priority-ledger-execute.md",
            ['deliverable_id: DEL-1', 'predecessor: "none"'],
        )
        # Must not raise.
        ba.brief("handoff", str(artifact), repo_root=tmp_path)


class TestStandaloneHandoffSlugFromTitle:
    """2026-08-04 break-class fix, Defect B: with no `artifact_path` to
    derive a slug from (the standalone-handoff mint case),
    `_compute_fresh_output_path` used to compute a dangling
    `state/handoffs/<date>-.md` (`Path("").stem == ""`). It now derives the
    slug from the caller-supplied `title`, via the SAME house slugifier
    `coordinator-doc-new` itself uses (ported, importable copy at
    `coordinator_core.ops.ceremony.completion_entry._slug_from_title`)."""

    def test_empty_artifact_path_with_title_derives_slug_from_title(self, tmp_path):
        import datetime

        today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        out_value = ba._compute_fresh_output_path(
            "", tmp_path, title="Some Standalone Title!"
        )
        assert out_value == (
            Path("state") / "handoffs" / today[:7] / f"{today}-some-standalone-title.md"
        ).as_posix()

    def test_empty_artifact_path_and_no_title_falls_back_to_untitled(self, tmp_path):
        """Defect B's 'also handle' case: no title AND no artifact path must
        not produce a dangling `<date>-.md` -- falls back to a deterministic,
        non-empty slug instead.

        2026-08-10 PM ruling (`_mint_last_resort_slug`): that terminal slug is
        `untitled-<8 hex>`, NOT the bare literal `untitled` this test asserted
        before. The literal was itself a defect -- two standalone handoffs
        minted on the same date collided on one
        `state/handoffs/<date>-untitled.md` path and fought over it, and the
        `<date>_<HHMMSS>_..`/`-N` disambiguation ladder papered over only the
        same-second half of that. The per-call `secrets.token_hex(4)` nonce is
        non-colliding by construction. So the expectation asserted here is the
        SHAPE -- `untitled-` plus a hex nonce -- since the nonce is
        deliberately not reproducible; the invariant Defect B actually pinned
        (never a dangling `-.md`, always a non-empty slug) is asserted
        unchanged."""
        import datetime

        today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        out_value = ba._compute_fresh_output_path("", tmp_path)
        assert re.fullmatch(
            rf"state/handoffs/{today[:7]}/{today}-untitled-[0-9a-f]{{8}}\.md", out_value
        ), out_value
        assert not out_value.endswith("-.md")

    def test_two_standalone_mints_on_one_day_do_not_collide_on_one_path(self, tmp_path):
        """The defect the 2026-08-10 ruling replaced the literal `untitled`
        FOR: two same-day standalone mints with nothing at all to derive from
        must not resolve to the same path. Pins the collision-freedom the
        nonce buys, so a future simplification back to a literal slug fails
        here rather than in the fleet."""
        first = ba._compute_fresh_output_path("", tmp_path)
        second = ba._compute_fresh_output_path("", tmp_path)
        assert first != second

    def test_nonempty_artifact_path_ignores_title(self, tmp_path):
        """Non-regression: when `artifact_path` DOES resolve to a stem, the
        slug still derives from it alone -- `title` is only ever consulted
        in the empty-artifact_path case."""
        import datetime

        today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        artifact = _write_artifact(
            tmp_path / "docs" / "plans" / "2026-07-26-some-plan.md",
            ['deliverable_id: DEL-1', 'predecessor: "none"'],
        )
        out_value = ba._compute_fresh_output_path(
            str(artifact), tmp_path, title="Totally Different Title"
        )
        assert out_value == f"state/handoffs/{today[:7]}/{today}-some-plan.md"

    def test_brief_end_to_end_standalone_handoff_succeeds_with_slugified_title(
        self, tmp_path, monkeypatch
    ):
        """Brief-level reproduction of the live break: a standalone handoff
        (no artifact_path, title supplied) must produce a decision object
        whose d1 `--out` is a slugified, date-prefixed path -- never a
        dangling `<date>-.md`."""
        import datetime

        _init_repo(tmp_path)
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-standalone-slug")
        today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")

        decision = ba.brief(
            "handoff", "", repo_root=tmp_path, title="stamp the scope guard"
        ).decision_object
        d1 = next(d for d in decision["directives"] if d["id"] == "d1")
        out_arg = next(a for a in d1["args"] if a.startswith("--out="))
        out_value = out_arg[len("--out="):]
        assert out_value == f"state/handoffs/{today[:7]}/{today}-stamp-the-scope-guard.md"


# ---------------------------------------------------------------------------
# 2026-07-29 follow-up: successor-derivation archive-collision fix. Evidence:
# coordinator-content-repo state/handoffs/2026-07-29_175200_confinement-band-split-plan-
# awaiting-review.md § Session Ledger -- `baton-assemble apply handoff`'s
# first brief timestamped the predecessor's basename (a live same-day
# collision, correctly disambiguated); a concurrent session then archived
# the predecessor mid-flight, and the RE-BRIEF stopped timestamping because
# `_compute_fresh_output_path`'s existence check only looked at the LIVE
# `state/handoffs/` directory -- producing a plain candidate that collided
# with the now-archived record. `handoff_creation_guard.assert_no_archived_twin`
# correctly refused it (twice), but only after the assembler had already
# handed it an unusable path.
# ---------------------------------------------------------------------------


# This class's 5 fixture
# `handoff_id` sites were remapped from the pre-sweep `HID-{slug}` shape to
# `hnd-{slug}-<hex>` for consistency with the rest of this file, even though
# these particular fixtures never reach `validate_frontmatter`.
class TestSuccessorDerivationSurvivesPredecessorArchival:
    def test_archived_only_same_day_collision_is_disambiguated(self, tmp_path):
        """The predecessor exists ONLY under archive/handoffs/ (same basename,
        dated today) -- nothing live. Before the fix, `_exists` never looked
        there, so the plain `<date>-<slug>.md` candidate was returned
        unchanged and collided with the archived record the moment
        `coordinator-doc-new` fired. After the fix, this must disambiguate
        exactly like the live-collision case."""
        import datetime

        today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        slug = "earlier-session"
        archived_dir = tmp_path / "archive" / "handoffs" / "2026-07"
        archived_dir.mkdir(parents=True)
        _write_artifact(
            archived_dir / f"{today}-{slug}.md",
            ["deliverable_id: DEL-1", f"handoff_id: hnd-{slug}-1a2b3c", 'predecessor: "none"'],
        )
        # Nothing exists at the live location -- reproduces "predecessor was
        # archived mid-flight" exactly (the caller still names the live path).
        live_path = tmp_path / "state" / "handoffs" / f"{today}-{slug}.md"

        out_value = ba._compute_fresh_output_path(str(live_path), tmp_path)
        assert not (tmp_path / out_value).exists()
        assert out_value != f"state/handoffs/{today}-{slug}.md"
        assert re.search(
            rf"state[/\\]handoffs[/\\]{today[:7]}[/\\]{today}_\d{{6}}_{slug}\.md$", out_value
        )

    def test_derivation_rule_is_identical_whether_predecessor_is_live_or_archived(
        self, tmp_path
    ):
        """Stability requirement: swap the SAME predecessor between a live
        location and an archived one and confirm both derivations follow the
        identical disambiguation rule (a `<date>_<HHMMSS>_<slug>.md` shape),
        not two different rules that happen to diverge only because one
        input shape was missed by the existence check."""
        import datetime

        today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        slug = "chain-slug"

        live_repo = tmp_path / "live-case"
        live_predecessor = _write_artifact(
            live_repo / "state" / "handoffs" / f"{today}-{slug}.md",
            ["deliverable_id: DEL-1", f"handoff_id: hnd-{slug}-1a2b3c", 'predecessor: "none"'],
        )
        live_out = ba._compute_fresh_output_path(str(live_predecessor), live_repo)

        archived_repo = tmp_path / "archived-case"
        archived_dir = archived_repo / "archive" / "handoffs" / "2026-07"
        archived_dir.mkdir(parents=True)
        _write_artifact(
            archived_dir / f"{today}-{slug}.md",
            ["deliverable_id: DEL-1", f"handoff_id: hnd-{slug}-1a2b3c", 'predecessor: "none"'],
        )
        archived_live_named_path = archived_repo / "state" / "handoffs" / f"{today}-{slug}.md"
        archived_out = ba._compute_fresh_output_path(
            str(archived_live_named_path), archived_repo
        )

        pattern = rf"state[/\\]handoffs[/\\]{today[:7]}[/\\]{today}_\d{{6}}_{slug}\.md$"
        assert re.search(pattern, live_out), live_out
        assert re.search(pattern, archived_out), archived_out

    def test_brief_end_to_end_archived_predecessor_same_day_does_not_collide(self, tmp_path):
        """Full `brief("handoff", ...)` reproduction of the reported
        scenario: the predecessor this session opened with has since been
        swept to archive/handoffs/, same-day-dated. Must not raise, and the
        computed d1 `--out` must not equal the archived predecessor's own
        basename."""
        import datetime

        today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        slug = "confinement-band-split"
        archived_dir = tmp_path / "archive" / "handoffs" / "2026-07"
        archived_dir.mkdir(parents=True)
        _write_artifact(
            archived_dir / f"{today}-{slug}.md",
            ["deliverable_id: DEL-1", f"handoff_id: hnd-{slug}-1a2b3c", 'predecessor: "none"'],
        )
        live_named_path = tmp_path / "state" / "handoffs" / f"{today}-{slug}.md"

        decision = ba.brief("handoff", str(live_named_path), repo_root=tmp_path).decision_object
        d1 = next(d for d in decision["directives"] if d["id"] == "d1")
        out_arg = next(a for a in d1["args"] if a.startswith("--out="))
        out_value = out_arg[len("--out="):]
        assert out_value != f"state/handoffs/{today}-{slug}.md"
        assert not (tmp_path / out_value).exists()

    def test_archived_collision_end_to_end_via_coordinator_doc_new_does_not_trip_guard(
        self, tmp_path
    ):
        """Integration proof: firing the ACTUAL `coordinator-doc-new` CLI
        with brief()'s computed `--out` for an archived, same-day-dated
        predecessor succeeds -- `handoff_creation_guard.assert_no_archived_twin`
        (coordinator/tests/test_coordinator_doc_new_handoff_archived_twin_guard.py)
        is never tripped, because the derivation no longer hands it a
        colliding path. The guard itself is untouched and stays covered by
        its own dedicated test file -- this only proves this module's output
        is now guard-safe."""
        import datetime
        import os
        import subprocess as sp
        import sys

        today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        slug = "guard-safe-check"
        _init_repo(tmp_path)
        archived_dir = tmp_path / "archive" / "handoffs" / "2026-07"
        archived_dir.mkdir(parents=True)
        _write_artifact(
            archived_dir / f"{today}-{slug}.md",
            ["deliverable_id: DEL-1", f"handoff_id: hnd-{slug}-1a2b3c", 'predecessor: "none"'],
        )
        live_named_path = tmp_path / "state" / "handoffs" / f"{today}-{slug}.md"

        decision = ba.brief("handoff", str(live_named_path), repo_root=tmp_path).decision_object
        d1 = next(d for d in decision["directives"] if d["id"] == "d1")
        out_arg = next(a for a in d1["args"] if a.startswith("--out="))
        out_value = out_arg[len("--out="):]

        repo_root_here = Path(__file__).resolve().parents[1]
        bin_dir = repo_root_here / "coordinator" / "bin"
        cli = bin_dir / "coordinator-doc-new.py"
        env = dict(os.environ)
        env.pop("COORDINATOR_SESSION_ID", None)
        env.pop("CLAUDE_SESSION_ID", None)
        env.pop("MUSE_SESSION_ID", None)
        env["CLAUDE_CODE_SESSION_ID"] = "test-session-successor-derivation"
        # Rung-1-pin AGENT_KLABAUTER_ROOT (cc_invoke._resolve_agent_klabauter_root's cheapest,
        # highest-precedence rung): this module's own autouse
        # `_quarantine_real_home` fixture (conftest.py) redirects HOME to a
        # per-test throwaway dir for every test here, so the CLI subprocess's
        # own machine-local/settings-home ladder can never resolve
        # repos.agent_klabauter on its own -- it would otherwise fail loud
        # with "repos.agent_klabauter is not set" regardless of the real
        # machine's actual registration.
        env["COORDINATOR_ENGINE_ROOT"] = str(repo_root_here)
        no_console = {"creationflags": getattr(sp, "CREATE_NO_WINDOW", 0)}
        result = sp.run(
            [sys.executable, str(cli), "--type", "handoff", "--out", out_value],
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
            **no_console,
        )
        assert result.returncode == 0, result.stderr
        assert (tmp_path / out_value).is_file()


class TestArchiveScanIsMemoizedAndDegradesOnUnreadableSubdir:
    """2026-07-29 review finding 2 (P2): the non-colliding common case (the
    live `_compute_fresh_output_path` candidate is fresh) is exactly the
    case where `Path.exists()` returns False and the archive fallback used
    to run a full recursive `rglob` over all three archive subtrees, up to
    3x per call via the disambiguation ladder. Fixed by memoizing the
    archive basename index for the lifetime of one
    `_compute_fresh_output_path` invocation and by degrading an unreadable
    archive subdir to "treat as clear" instead of propagating an OSError."""

    def test_walk_count_is_one_not_per_probe(self, tmp_path, monkeypatch):
        # Populate all three archive subdirs so a naive per-probe walk would
        # visit all of them repeatedly; assert `rglob` is invoked exactly
        # once per archive subdir (one walk total), not once per `_exists`
        # probe in the disambiguation ladder.
        for subdir in ("cross-repo/archive", "archive/handoffs", "archive/completed"):
            (tmp_path / subdir).mkdir(parents=True)

        call_count = {"n": 0}
        real_rglob = Path.rglob

        def counting_rglob(self, pattern):
            call_count["n"] += 1
            return real_rglob(self, pattern)

        monkeypatch.setattr(Path, "rglob", counting_rglob)

        # No live candidate exists anywhere, so every probe in the ladder
        # falls through to the archive fallback -- the shape that used to
        # pay the walk cost repeatedly.
        out_value = ba._compute_fresh_output_path(
            str(tmp_path / "state" / "handoffs" / "2026-01-01-never-collides.md"),
            tmp_path,
        )
        assert out_value  # sanity: derivation still succeeds

        # One `rglob("*")` call per archive subdir (3), regardless of how
        # many `_exists` probes the ladder ran -- NOT 3x that.
        assert call_count["n"] == 3, call_count["n"]

    def test_unreadable_archive_subdir_degrades_to_treat_as_clear(self, tmp_path, monkeypatch):
        # Simulate a permission-denied archive subdirectory: `is_dir()`
        # reports True (so the fallback attempts to walk it) but `rglob`
        # raises OSError. Pre-fix behaviour was a bare `Path.exists()`
        # check that never raised on this shape at all; post-fix must match
        # that fail-open posture rather than crashing the derivation.
        import datetime

        today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        archive_dir = tmp_path / "archive" / "handoffs"
        archive_dir.mkdir(parents=True)

        def raising_rglob(self, pattern):
            raise OSError("permission denied (simulated)")

        monkeypatch.setattr(Path, "rglob", raising_rglob)

        out_value = ba._compute_fresh_output_path(
            str(tmp_path / "state" / "handoffs" / "2026-01-01-unreadable-archive.md"),
            tmp_path,
        )
        assert out_value == f"state/handoffs/{today[:7]}/{today}-unreadable-archive.md"


class TestArchiveProbeIsNarrowedToNeededBasenames:
    """2026-08-13 break-class fix (hot-path-over-acquisition sweep, residual
    #3): the prior fix built ONE full basename index of all three archive
    subtrees (`rglob("*")` per subdir) to answer a disambiguation ladder
    that only ever asks about 1-3 KNOWN basenames -- a ~1,681:1
    read:need ratio at the real corpus size. This pins the narrowing: the
    archive probe must search for the SPECIFIC basename(s) the ladder
    needs, never a wildcard that enumerates the whole subtree."""

    def test_never_globs_the_whole_archive_subtree(self, tmp_path, monkeypatch):
        for subdir in ("cross-repo/archive", "archive/handoffs", "archive/completed"):
            (tmp_path / subdir).mkdir(parents=True)
        (tmp_path / "archive" / "handoffs" / "2026-01-01-never-collides.md").write_text("x")

        real_rglob = Path.rglob

        def asserting_rglob(self, pattern):
            assert pattern != "*", (
                "archive probe must search a specific basename, not a "
                "wildcard that walks the whole subtree"
            )
            return real_rglob(self, pattern)

        monkeypatch.setattr(Path, "rglob", asserting_rglob)

        out_value = ba._compute_fresh_output_path(
            str(tmp_path / "state" / "handoffs" / "2026-01-01-never-collides.md"),
            tmp_path,
        )
        # The candidate collides (present under archive/handoffs), so the
        # ladder disambiguates -- proving the collision is still detected
        # via the narrowed, non-wildcard probe.
        assert out_value != "state/handoffs/2026-01-01-never-collides.md"

    def test_targeted_probe_touches_far_fewer_paths_than_a_full_index(self, tmp_path, monkeypatch):
        # A large decoy corpus the narrowed probe must never fully visit.
        decoy_dir = tmp_path / "archive" / "handoffs" / "2020-01"
        decoy_dir.mkdir(parents=True)
        for i in range(500):
            (decoy_dir / f"2020-01-{i:03d}-decoy.md").write_text("x")
        (tmp_path / "cross-repo" / "archive").mkdir(parents=True)
        (tmp_path / "archive" / "completed").mkdir(parents=True)

        visited = {"n": 0}
        real_rglob = Path.rglob

        def counting_rglob(self, pattern):
            result = list(real_rglob(self, pattern))
            visited["n"] += len(result)
            return iter(result)

        monkeypatch.setattr(Path, "rglob", counting_rglob)

        out_value = ba._compute_fresh_output_path(
            str(tmp_path / "state" / "handoffs" / "2026-01-01-not-a-decoy.md"),
            tmp_path,
        )
        assert out_value.endswith("-not-a-decoy.md")
        # A full-index build would have visited all 500 decoys; the
        # targeted probe visits none, since none of them match the one
        # basename being asked about.
        assert visited["n"] == 0, visited["n"]

    def test_unit_glob_metacharacter_does_not_spuriously_match(self, tmp_path):
        """A candidate basename containing glob metacharacters must NOT be
        treated as a glob PATTERN (the regression this same sweep fixed at
        `ops/fleet/memo_send.py` and `ops/ceremony/branch_resolution.py`):
        `rglob()` interprets its argument as a pattern, so a basename like
        `2026-07-2[0-9]-foo.md` could spuriously match an unrelated
        archived file and wrongly report a collision. Matching must stay
        literal, mirroring
        `test_memo_send.py::TestInReplyToExistenceGate.
        test_unit_glob_metacharacter_does_not_spuriously_match`."""
        (tmp_path / "cross-repo" / "archive").mkdir(parents=True)
        (tmp_path / "archive" / "completed").mkdir(parents=True)
        handoffs = tmp_path / "archive" / "handoffs" / "2026-07"
        handoffs.mkdir(parents=True)
        # A real archived file that a glob PATTERN interpretation of the
        # bracket-bearing candidate below would spuriously match.
        (handoffs / "2026-07-25-foo.md").write_text("x")

        candidate_path = (
            tmp_path / "state" / "handoffs" / "2026-07-2[0-9]-foo.md"
        )
        out_value = ba._compute_fresh_output_path(str(candidate_path), tmp_path)
        # No collision under LITERAL matching (no file named exactly
        # `<today>-2026-07-2[0-9]-foo.md` exists anywhere) -- the plain,
        # un-disambiguated candidate is returned, proving the bracket
        # expression was never treated as a glob pattern (a pattern
        # interpretation would have spuriously matched the archived
        # `2026-07-25-foo.md` above and forced the HHMMSS-disambiguated
        # branch instead).
        assert out_value.endswith("-2026-07-2[0-9]-foo.md")
        assert "_" not in Path(out_value).name


class TestBareSlugArtifactPathNormalization:
    """Regression for the reproduced live break: `baton-assemble apply
    spinoff windows-host-validation-review-assemble-seam` scaffolded an
    extensionless file literally named `windows-host-validation-review-
    assemble-seam` at the repo ROOT and committed it there, instead of
    `state/handoffs/<date>-<slug>.md`. Covers `_normalize_artifact_path`
    both directly and through `brief()`'s full directive-emission surface,
    for BOTH kinds (kind-agnostic normalization point)."""

    def test_bare_slug_normalizes_to_state_handoffs_dated_md(self):
        normalized = ba._normalize_artifact_path("some-bare-slug")
        assert normalized.startswith("state" + "/" + "handoffs" + "/") or normalized.startswith(
            "state" + "\\" + "handoffs" + "\\"
        )
        assert normalized.endswith("-some-bare-slug.md")
        # date component is a real YYYY-MM-DD stamp, not a placeholder
        import re

        assert re.search(r"\d{4}-\d{2}-\d{2}-some-bare-slug\.md$", normalized)

    def test_already_qualified_path_passes_through_byte_identical(self):
        qualified = "state/handoffs/2026-07-26-foo.md"
        assert ba._normalize_artifact_path(qualified) == qualified

    def test_path_shaped_but_no_extension_passes_through_unchanged(self):
        # Contains a separator -- ALREADY looks like a path (per the
        # normalization contract: "contains a separator, or ends `.md`"),
        # even though it lacks the `.md` suffix. Treating this as a bare
        # slug would double-nest an already-directed path under
        # state/handoffs/, which is wrong for any caller that already
        # named a directory.
        already_directed = "docs/plans/some-slug"
        assert ba._normalize_artifact_path(already_directed) == already_directed

    def test_md_suffix_with_no_directory_passes_through_unchanged(self):
        # No separator, but DOES end `.md` -- per the same contract this
        # also counts as "already looks like a path" (a bare filename the
        # caller explicitly extensioned) and must not be re-homed under
        # state/handoffs/ or re-dated.
        bare_filename = "some-slug.md"
        assert ba._normalize_artifact_path(bare_filename) == bare_filename

    def test_empty_string_passes_through_unchanged(self):
        assert ba._normalize_artifact_path("") == ""

    @pytest.mark.parametrize("kind", ["handoff", "spinoff"])
    def test_brief_d1_out_and_d2_file_use_the_same_normalized_value(self, kind, tmp_path):
        """The desync guard: d1's `--out` and the path d2 lints must be the
        SAME value when brief() is handed a bare slug -- both are sourced
        from `lineage["artifact_path"]`, so normalizing at that single point
        keeps them synchronized."""
        decision = ba.brief(kind, "a-bare-slug", repo_root=tmp_path).decision_object
        d1 = next(d for d in decision["directives"] if d["id"] == "d1")
        d2 = next(d for d in decision["directives"] if d["id"] == "d2")

        out_arg = next(a for a in d1["args"] if a.startswith("--out="))
        out_value = out_arg[len("--out="):]
        file_flag_index = d2["args"].index("--file")
        file_value = d2["args"][file_flag_index + 1]

        assert out_value == file_value
        assert out_value != "a-bare-slug"  # actually normalized, not a passthrough
        assert out_value.endswith("-a-bare-slug.md")

    def test_brief_envelope_artifact_path_matches_lineage_artifact_path(self, tmp_path):
        decision = ba.brief("handoff", "a-bare-slug", repo_root=tmp_path).decision_object
        assert decision["artifact"]["path"] == decision["artifact"]["lineage"]["artifact_path"]

    def test_brief_with_already_qualified_path_is_unaffected(self, tmp_path):
        """Non-regression: a fully-qualified path (the pre-existing calling
        convention every other test in this file uses) must be completely
        unaffected by the normalization added for the bare-slug case."""
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "h1.md",
            ['deliverable_id: DEL-1', 'predecessor: "none"'],
        )
        decision = ba.brief("handoff", str(artifact), repo_root=tmp_path).decision_object
        assert decision["artifact"]["path"] == str(artifact)
        assert decision["artifact"]["lineage"]["artifact_path"] == str(artifact)


class TestD5ClaimPlanArgs:
    """Authoring a handoff/spinoff is a RELINQUISHMENT of the plan claim, not
    an acquisition: d5 must name the ``release-or-relinquish`` subcommand
    (class ``plan``) and hand it a bare slug (no directory, no ``.md``),
    never the raw ``artifact_path``. See
    coordinator_core.session.claims.release_or_relinquish_artifact's own
    boundary/no-op-when-not-holder contract for the receiving side (it calls
    ``release_artifact`` unchanged, then may additionally write a DR-205
    relinquishment marker)."""

    def test_d5_releases_the_plan_claim_rather_than_claiming_it(self, tmp_path):
        artifact = _write_artifact(
            tmp_path / "docs" / "plans" / "2026-07-26-some-plan.md",
            ['deliverable_id: DEL-1', 'predecessor: "none"'],
        )
        decision = ba.brief("handoff", str(artifact), repo_root=tmp_path).decision_object
        d5 = next(d for d in decision["directives"] if d["id"] == "d5")
        assert d5["args"][0] == "release-or-relinquish"
        assert d5["args"][1] == "plan"

    def test_d5_third_arg_is_bare_slug_not_path(self, tmp_path):
        artifact = _write_artifact(
            tmp_path / "docs" / "plans" / "2026-07-26-some-plan.md",
            ['deliverable_id: DEL-1', 'predecessor: "none"'],
        )
        decision = ba.brief("handoff", str(artifact), repo_root=tmp_path).decision_object
        d5 = next(d for d in decision["directives"] if d["id"] == "d5")
        assert d5["args"] == ["release-or-relinquish", "plan", "2026-07-26-some-plan"]


class TestD5EmissionDiscriminator:
    """d5 (`session-claim-cli release-or-relinquish plan <slug>`) must fire ONLY
    on the handoff path, never on the spinoff path -- same asymmetry as d6's
    own discriminator (TestD6EmissionDiscriminator above). A handoff is a
    RELINQUISHMENT of the plan claim (the successor must find it unclaimed);
    a spinoff is a FORK -- the authoring session keeps executing its own
    plan, and releasing that claim would drop its own live execution lock,
    letting a concurrent session claim the same plan out from under it."""

    def test_d5_emitted_for_handoff(self, tmp_path):
        artifact = _write_artifact(
            tmp_path / "docs" / "plans" / "2026-07-26-some-plan.md",
            ['deliverable_id: DEL-1', 'predecessor: "none"'],
        )
        decision = ba.brief("handoff", str(artifact), repo_root=tmp_path).decision_object
        ids = {d["id"] for d in decision["directives"]}
        assert "d5" in ids

    def test_d5_not_emitted_for_spinoff_fork_kind(self, tmp_path):
        """A fork must not dispose of its origin's plan claim: the session
        authoring a spinoff is not relinquishing anything -- it forks a
        side-topic while continuing to execute the plan it already holds.
        Releasing that claim here would let a concurrent session claim the
        same plan out from under the still-executing spinoff author."""
        artifact = _write_artifact(
            tmp_path / "docs" / "plans" / "2026-07-26-some-plan.md",
            ['deliverable_id: DEL-1', 'predecessor: "none"'],
        )
        decision = ba.brief("spinoff", str(artifact), repo_root=tmp_path).decision_object
        ids = {d["id"] for d in decision["directives"]}
        clis = {d["cli"] for d in decision["directives"]}
        assert "d5" not in ids
        assert "session-claim-cli" not in clis

    def test_d5_not_emitted_for_standalone_handoff_with_no_plan_artifact(
        self, tmp_path, monkeypatch
    ):
        """2026-08-04 break-class fix: a STANDALONE handoff (no predecessor,
        no plan -- `lineage["artifact_path"]` empty) has no plan claim to
        relinquish, so d5 must be ABSENT entirely, not emitted with an empty
        basename (which `session-claim-cli` correctly rejects, aborting the
        whole mint -- the reproduced live break)."""
        _init_repo(tmp_path)
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-standalone-d5")

        decision = ba.brief(
            "handoff", "", repo_root=tmp_path, title="some standalone title"
        ).decision_object
        lineage = decision["artifact"]["lineage"]
        assert lineage["standalone_no_predecessor_reason"] is not None
        ids = {d["id"] for d in decision["directives"]}
        clis = {d["cli"] for d in decision["directives"]}
        assert "d5" not in ids
        assert "session-claim-cli" not in clis

    def test_d5_still_emitted_with_correct_basename_when_plan_artifact_present(
        self, tmp_path
    ):
        """Non-regression: d5 must still fire, unchanged, whenever there IS a
        plan artifact -- the plan->execute case this directive exists for."""
        artifact = _write_artifact(
            tmp_path / "docs" / "plans" / "2026-07-26-some-plan.md",
            ['deliverable_id: DEL-1', 'predecessor: "none"'],
        )
        decision = ba.brief("handoff", str(artifact), repo_root=tmp_path).decision_object
        d5 = next(d for d in decision["directives"] if d["id"] == "d5")
        assert d5["args"] == ["release-or-relinquish", "plan", "2026-07-26-some-plan"]


class TestBatonNeverClaims:
    """PM-facing contract: authoring a baton (handoff or spinoff) must never
    emit a claim-acquiring subcommand -- a successor session picking up the
    baton and running /execute-plan must find the plan unclaimed. Guards
    against a future re-introduction of a claiming directive anywhere in the
    assembled directive set, not just at d5.

    Two checks, deliberately not merged into one:
      1. A cli-agnostic DENYLIST match on args[0] -- catches a re-introduced
         "claim-plan"/"claim-artifact" call issued through ANY cli name
         (survives a future rename of "session-claim-cli" itself, since it
         never inspects the cli field).
      2. A session-claim-cli-SCOPED ALLOWLIST match -- for any directive
         whose cli IS "session-claim-cli", args[0] must be one of that CLI's
         own documented NON-acquiring subcommands (see session-claim-cli's
         own `_SUBCOMMANDS` docstring list, minus claim-plan/claim-artifact).
         This is the fail-closed half check 1 alone cannot provide: a FUTURE
         subcommand rename (e.g. session-claim-cli grows an "acquire-plan"
         alias for claim-plan) would silently pass check 1 forever, because
         check 1 can only enumerate names it already knows are dangerous.
         Check 2 instead enumerates names already known SAFE, so anything
         new/unrecognized on this specific CLI fails loud until someone
         explicitly re-vets it and adds it to the allowlist -- the guard's
         own stated purpose (surviving future refactors) requires the
         fail-closed direction, not just fail-on-known-bad."""

    CLAIM_ACQUIRING_SUBCOMMANDS = {"claim-plan", "claim-artifact"}

    # session-claim-cli's own subcommand list (its module header comment),
    # minus the two acquiring ones above -- anything on this CLI outside
    # this set is presumptively unvetted, not presumptively safe.
    SESSION_CLAIM_CLI_NON_ACQUIRING_SUBCOMMANDS = {
        "release-artifact",
        "release-or-relinquish",
        "clear-claim-if-dead",
        "is-session-live",
        "list-stale-claim-handoffs",
    }

    def _assert_no_claim_acquiring_directive(self, decision):
        for directive in decision["directives"]:
            args = directive.get("args") or []
            cli = directive.get("cli")
            if args and args[0] in self.CLAIM_ACQUIRING_SUBCOMMANDS:
                raise AssertionError(
                    f"directive {directive['id']!r} emits claim-acquiring "
                    f"subcommand {args[0]!r} -- authoring a baton must "
                    f"release claims, never acquire them"
                )
            if cli == "session-claim-cli" and args:
                if args[0] not in self.SESSION_CLAIM_CLI_NON_ACQUIRING_SUBCOMMANDS:
                    raise AssertionError(
                        f"directive {directive['id']!r} calls session-claim-cli "
                        f"subcommand {args[0]!r}, not on the allowlist of known-"
                        f"non-acquiring subcommands "
                        f"{sorted(self.SESSION_CLAIM_CLI_NON_ACQUIRING_SUBCOMMANDS)} "
                        f"-- an unrecognized session-claim-cli subcommand emitted "
                        f"from baton authoring must be vetted (and, if genuinely "
                        f"non-acquiring, added to the allowlist) before this "
                        f"guard can pass, not silently allowed through"
                    )

    def test_handoff_brief_never_emits_a_claim_acquiring_subcommand(self, tmp_path):
        artifact = _write_artifact(
            tmp_path / "docs" / "plans" / "2026-07-26-some-plan.md",
            ['deliverable_id: DEL-1', 'predecessor: "none"'],
        )
        decision = ba.brief("handoff", str(artifact), repo_root=tmp_path).decision_object
        self._assert_no_claim_acquiring_directive(decision)

    def test_spinoff_brief_never_emits_a_claim_acquiring_subcommand(self, tmp_path):
        artifact = _write_artifact(
            tmp_path / "docs" / "plans" / "2026-07-26-some-plan.md",
            ['deliverable_id: DEL-1', 'predecessor: "none"'],
        )
        decision = ba.brief("spinoff", str(artifact), repo_root=tmp_path).decision_object
        self._assert_no_claim_acquiring_directive(decision)


# ---------------------------------------------------------------------------
# (d) CLI smoke + usage-error path
# ---------------------------------------------------------------------------


class TestCliSmoke:
    def test_brief_subcommand_smoke(self, tmp_path, capsys):
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "h1.md",
            ['deliverable_id: DEL-1', 'predecessor: "none"'],
        )
        # main() resolves repo_root internally via resolve_repo_root(); patch
        # brief's positional call surface indirectly by cwd'ing is overkill
        # here -- call brief() directly for the CLI's own arg-parse/dispatch
        # smoke via the module-level main() entrypoint, exercised against a
        # real git worktree root (this agent-klabauter checkout itself is one)
        # so resolve_repo_root() succeeds without extra fixture machinery.
        import os

        old_cwd = Path.cwd()
        try:
            os.chdir(tmp_path)
            exit_code = ba.main(["brief", "handoff", str(artifact)])
        finally:
            os.chdir(old_cwd)
        assert exit_code == ba.EXIT_USAGE or exit_code == ba.EXIT_TRANSPORT_FAIL
        # tmp_path is not itself a git worktree, so resolve_repo_root() may
        # legitimately fail transport here -- the smoke asserts the CLI
        # reaches dispatch and returns SOME defined exit code, not a crash.
        out = capsys.readouterr()
        assert exit_code in (ba.EXIT_OK, ba.EXIT_TRANSPORT_FAIL, ba.EXIT_USAGE)

    def test_no_subcommand_is_usage_error(self, capsys):
        exit_code = ba.main([])
        assert exit_code == ba.EXIT_USAGE
        err = capsys.readouterr().err
        assert "usage" in err

    def test_unknown_subcommand_is_usage_error(self, capsys):
        exit_code = ba.main(["bogus"])
        assert exit_code == ba.EXIT_USAGE

    def test_brief_missing_args_is_usage_error(self, capsys):
        exit_code = ba.main(["brief"])
        assert exit_code == ba.EXIT_USAGE

    def test_apply_subcommand_missing_args_is_usage_error(self, capsys):
        exit_code = ba.main(["apply"])
        assert exit_code == ba_apply.APPLY_EXIT_TRANSPORT_FAIL
        err = capsys.readouterr().err
        assert "usage" in err

    def test_malformed_decisions_json_is_usage_error(self, tmp_path, capsys):
        artifact = _write_artifact(tmp_path / "state" / "handoffs" / "h1.md", ["deliverable_id: DEL-1"])
        exit_code = ba.main(["brief", "handoff", str(artifact), "--decisions", "{not json"])
        assert exit_code == ba.EXIT_USAGE


# ---------------------------------------------------------------------------
# (g) --decisions VALUE-shape validation (twin of pickup_assemble's
# 072ae91c fix -- "Known twin, not fixed here" in that commit's own
# message). Well-formed JSON with the wrong value shape ({"j1": "proceed"}
# instead of {"j1": {"disposition": "proceed"}}) used to be silently
# ignored by baton_assemble too: exit 0/2 with no shape error, the
# judgment point reported unresolved -- indistinguishable from legitimate
# gating. validate_decisions_shape() is duplicated (not imported) from
# pickup_assemble's own copy -- see that function's docstring for why.
# Both CLI parse sites are covered, mirroring 072ae91c exactly: EXIT_USAGE
# for `main()`'s brief dispatch arm, APPLY_EXIT_TRANSPORT_FAIL for
# `main_apply` (its own malformed-JSON path already used that code).
# ---------------------------------------------------------------------------


class TestDecisionsShapeValidation:
    def test_bare_string_decision_value_is_accepted_shorthand_on_brief(self, tmp_path):
        artifact = _write_artifact(tmp_path / "state" / "handoffs" / "h1.md", ["deliverable_id: DEL-1"])
        exit_code = ba.main(["brief", "handoff", str(artifact), "--decisions", '{"j1": "proceed"}'])
        assert exit_code != ba.EXIT_USAGE

    def test_list_decision_value_is_usage_error_on_brief(self, tmp_path, capsys):
        artifact = _write_artifact(tmp_path / "state" / "handoffs" / "h1.md", ["deliverable_id: DEL-1"])
        exit_code = ba.main(["brief", "handoff", str(artifact), "--decisions", '{"j1": ["proceed"]}'])
        assert exit_code == ba.EXIT_USAGE
        err = capsys.readouterr().err
        assert "j1" in err

    def test_null_decision_value_is_usage_error_on_brief(self, tmp_path, capsys):
        artifact = _write_artifact(tmp_path / "state" / "handoffs" / "h1.md", ["deliverable_id: DEL-1"])
        exit_code = ba.main(["brief", "handoff", str(artifact), "--decisions", '{"j1": null}'])
        assert exit_code == ba.EXIT_USAGE
        err = capsys.readouterr().err
        assert "j1" in err

    def test_non_object_decisions_is_usage_error_on_brief(self, tmp_path, capsys):
        artifact = _write_artifact(tmp_path / "state" / "handoffs" / "h1.md", ["deliverable_id: DEL-1"])
        exit_code = ba.main(["brief", "handoff", str(artifact), "--decisions", "[1, 2]"])
        assert exit_code == ba.EXIT_USAGE
        err = capsys.readouterr().err
        assert "must be a JSON object" in err

    def test_valid_shaped_decisions_still_works_on_brief(self, tmp_path, capsys):
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "h1.md",
            ['deliverable_id: DEL-1', "initiative: init-1", 'predecessor: "none"'],
        )
        # ba.main() has no --repo-root flag -- brief()'s `root` comes from
        # resolve_repo_root(), which shells out to `git rev-parse` against
        # the process cwd (see test_brief_subcommand_smoke's own chdir
        # dance above). Without isolating cwd into a real, isolated repo
        # here, `root` resolves to whatever repo the test RUNNER happens to
        # be invoked from -- letting `resolve_claimed_plan_path`'s ambient
        # claim-ledger lookup leak a real claimed plan's deliverable_id into
        # this artifact's isolated predecessor comparison
        # (DivergentDeliverableIdError, spurious). `_init_repo(tmp_path)` +
        # chdir gives resolve_repo_root() a real, claim-free repo instead.
        _init_repo(tmp_path)
        import os

        old_cwd = Path.cwd()
        try:
            os.chdir(tmp_path)
            exit_code = ba.main(
                ["brief", "handoff", str(artifact), "--decisions", '{"jcc": {"disposition": "proceed"}}']
            )
        finally:
            os.chdir(old_cwd)
        assert exit_code == ba.EXIT_OK

    def test_bare_string_decision_value_reaches_apply_as_disposition(self, monkeypatch):
        captured = {}

        def _fake_apply(kind, artifact_path, **kwargs):
            captured["decisions"] = kwargs.get("decisions")
            return ba_apply.APPLY_EXIT_OK, {"landed": []}

        monkeypatch.setattr(ba_apply, "apply", _fake_apply)
        exit_code = ba_apply.main_apply(
            ["handoff", "state/handoffs/h1.md", "--title", "T", "--decisions", '{"j-dirty-tree-case-c": "mine"}']
        )
        assert exit_code == ba_apply.APPLY_EXIT_OK
        assert captured["decisions"] == {"j-dirty-tree-case-c": {"disposition": "mine"}}

    def test_list_decision_value_is_transport_fail_on_apply(self, capsys):
        exit_code = ba_apply.main_apply(
            ["handoff", "state/handoffs/h1.md", "--decisions", '{"j1": ["proceed"]}']
        )
        assert exit_code == ba_apply.APPLY_EXIT_TRANSPORT_FAIL
        err = capsys.readouterr().err
        assert "j1" in err

    def test_null_decision_value_is_transport_fail_on_apply(self, capsys):
        exit_code = ba_apply.main_apply(
            ["handoff", "state/handoffs/h1.md", "--decisions", '{"j1": null}']
        )
        assert exit_code == ba_apply.APPLY_EXIT_TRANSPORT_FAIL
        err = capsys.readouterr().err
        assert "j1" in err

    def test_valid_shaped_decisions_reaches_apply(self, tmp_path, monkeypatch):
        captured = {}

        # Mirrors `ba_apply.apply`'s full keyword-only signature, including
        # `explicit_deliverable_id` (added 2026-08-15 so a spinoff fork can CARRY
        # an id rather than re-mint) — a fake that omits a real parameter does not
        # stand in for the function, it raises TypeError at the call site.
        def _fake_apply(kind, artifact_path, *, session_id=None, repo_root=None,
                        decisions=None, title=None, explicit_deliverable_id=None):
            captured["decisions"] = decisions
            return ba_apply.APPLY_EXIT_OK, {"landed": []}

        monkeypatch.setattr(ba_apply, "apply", _fake_apply)

        exit_code = ba_apply.main_apply(
            ["handoff", "state/handoffs/h1.md", "--decisions", '{"j1": {"disposition": "proceed"}}', "--title", "t"]
        )

        assert exit_code == ba_apply.APPLY_EXIT_OK
        assert captured["decisions"] == {"j1": {"disposition": "proceed"}}


class TestApplyHandoffRequiresATitle:
    """example-stats-repo-em / example-game-repo-em memos 2026-10-05: a title-less `apply
    handoff` committed `<date>-untitled-<id>.md` under a placeholder title."""

    @pytest.mark.parametrize(
        "extra",
        [[], ["--title", "  "], ["--title", "PLACEHOLDER — replace with one-line handoff title"]],
    )
    def test_refuses_before_apply_runs(self, monkeypatch, capsys, extra):
        def _never(*_a, **_k):
            raise AssertionError("apply() reached without a title")

        monkeypatch.setattr(ba_apply, "apply", _never)

        exit_code = ba_apply.main_apply(["handoff", *extra])

        assert exit_code == ba_apply.APPLY_EXIT_TRANSPORT_FAIL
        assert "--title" in capsys.readouterr().err

    def test_a_titled_handoff_reaches_apply(self, monkeypatch):
        captured = {}

        def _fake_apply(kind, artifact_path, *, session_id=None, repo_root=None,
                        decisions=None, title=None, explicit_deliverable_id=None):
            captured["title"] = title
            return ba_apply.APPLY_EXIT_OK, {"landed": []}

        monkeypatch.setattr(ba_apply, "apply", _fake_apply)

        exit_code = ba_apply.main_apply(["handoff", "--title", "Friday likeness demo"])

        assert exit_code == ba_apply.APPLY_EXIT_OK
        assert captured["title"] == "Friday likeness demo"

    def test_a_spinoff_is_not_held_to_it(self, monkeypatch):
        monkeypatch.setattr(
            ba_apply, "apply", lambda *_a, **_k: (ba_apply.APPLY_EXIT_OK, {"landed": []})
        )

        assert ba_apply.main_apply(["spinoff", "some-slug"]) == ba_apply.APPLY_EXIT_OK


# ---------------------------------------------------------------------------
# (h) --decisions "value" key acceptance -- brief's own OUTPUT vocabulary
# names the choice-key "value" (`_build_judgment_points` emits
# `dispositions=[{"value": "proceed", ...}]`); an operator round-tripping
# that straight back into --decisions was rejected for using the engine's
# own word. See the live-failure writeup this closes (cross-repo dispatch,
# 2026-07-29): step 3->4 hand-translated `value` into a payload keyed
# `{"value": "proceed"}` and `apply` rejected it.
# ---------------------------------------------------------------------------


class TestDecisionsValueKeyEquivalence:
    def test_value_keyed_decisions_accepted_on_brief(self, tmp_path):
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "h1.md",
            ['deliverable_id: DEL-1', "initiative: init-1", 'predecessor: "none"'],
        )
        # See test_valid_shaped_decisions_still_works_on_brief's comment
        # (same class of test, same ambient-repo-root leak via ba.main()'s
        # resolve_repo_root() -- isolate cwd into a real, claim-free repo).
        _init_repo(tmp_path)
        import os

        old_cwd = Path.cwd()
        try:
            os.chdir(tmp_path)
            exit_code = ba.main(
                ["brief", "handoff", str(artifact), "--decisions", '{"jcc": {"value": "proceed"}}']
            )
        finally:
            os.chdir(old_cwd)
        assert exit_code == ba.EXIT_OK

    def test_value_keyed_decisions_reaches_apply_normalized_to_disposition(self, monkeypatch):
        captured = {}

        # Mirrors `ba_apply.apply`'s full keyword-only signature, including
        # `explicit_deliverable_id` (added 2026-08-15 so a spinoff fork can CARRY
        # an id rather than re-mint) — a fake that omits a real parameter does not
        # stand in for the function, it raises TypeError at the call site.
        def _fake_apply(kind, artifact_path, *, session_id=None, repo_root=None,
                        decisions=None, title=None, explicit_deliverable_id=None):
            captured["decisions"] = decisions
            return ba_apply.APPLY_EXIT_OK, {"landed": []}

        monkeypatch.setattr(ba_apply, "apply", _fake_apply)

        exit_code = ba_apply.main_apply(
            ["handoff", "state/handoffs/h1.md", "--decisions", '{"j1": {"value": "proceed"}}', "--title", "t"]
        )

        assert exit_code == ba_apply.APPLY_EXIT_OK
        # Normalized in place -- downstream consumers only ever read "disposition".
        assert captured["decisions"] == {"j1": {"disposition": "proceed"}}

    def test_extra_sibling_keys_alongside_value_are_tolerated(self):
        decisions = {"j1": {"value": "proceed", "decision_note": "looks fine"}}
        assert ba.validate_decisions_shape(decisions) is None
        assert decisions == {"j1": {"disposition": "proceed", "decision_note": "looks fine"}}

    def test_disposition_and_value_agreeing_both_present_is_accepted(self):
        decisions = {"j1": {"disposition": "proceed", "value": "proceed"}}
        assert ba.validate_decisions_shape(decisions) is None
        assert decisions == {"j1": {"disposition": "proceed"}}

    def test_disposition_and_value_disagreeing_fails_loud_naming_both(self):
        decisions = {"j1": {"disposition": "proceed", "value": "decline"}}
        error = ba.validate_decisions_shape(decisions)
        assert error is not None
        assert "proceed" in error
        assert "decline" in error

    def test_neither_disposition_nor_value_still_fails_loud(self):
        decisions = {"j1": {"decision_note": "no choice supplied"}}
        error = ba.validate_decisions_shape(decisions)
        assert error is not None
        assert "j1" in error

    def test_bare_string_is_coerced_to_disposition(self):
        decisions = {"j1": "proceed"}
        assert ba.validate_decisions_shape(decisions) is None
        assert decisions == {"j1": {"disposition": "proceed"}}

    def test_empty_bare_string_still_fails_loud(self):
        assert ba.validate_decisions_shape({"j1": ""}) is not None


# ---------------------------------------------------------------------------
# (h2) 2026-08-05 -- `main()`'s `--deliverable-id` CLI flag, the last hop
# threading an EM-supplied id down to `brief()`'s own `explicit_deliverable_id`
# parameter. Only passed through to `brief()` when actually supplied, so an
# invocation that never names the flag calls `brief()` exactly as before
# (no signature churn at that call site for existing callers/fakes).
# ---------------------------------------------------------------------------


class TestMainDeliverableIdFlagThreading:
    def test_flag_supplied_threads_through_to_brief_as_explicit_deliverable_id(
        self, tmp_path, monkeypatch
    ):
        captured = {}

        def _fake_brief(kind, artifact_path, decisions, *, title=None,
                        explicit_deliverable_id=None, session_id=None):
            captured["explicit_deliverable_id"] = explicit_deliverable_id
            return ba.BriefResult({"artifact": {}, "directives": [], "judgment_points": []}, ba.EXIT_OK)

        monkeypatch.setattr(ba, "brief", _fake_brief)

        exit_code = ba.main(
            ["brief", "spinoff", "my-slug", "--deliverable-id", "DEL-EM-SUPPLIED"]
        )

        assert exit_code == ba.EXIT_OK
        assert captured["explicit_deliverable_id"] == "DEL-EM-SUPPLIED"

    def test_flag_absent_calls_brief_with_no_signature_churn(self, tmp_path, monkeypatch):
        # Mirrors TestTrailingPositionalBecomesTitle's fake -- a caller that
        # never learned about `explicit_deliverable_id` must keep working
        # unchanged when the flag is not supplied.
        captured = {}

        def _fake_brief(kind, artifact_path, decisions, *, title=None, session_id=None):
            captured["called"] = True
            return ba.BriefResult({"artifact": {}, "directives": [], "judgment_points": []}, ba.EXIT_OK)

        monkeypatch.setattr(ba, "brief", _fake_brief)

        exit_code = ba.main(["brief", "spinoff", "my-slug"])

        assert exit_code == ba.EXIT_OK
        assert captured["called"] is True

    def test_flag_missing_value_is_usage_error(self):
        exit_code = ba.main(["brief", "spinoff", "my-slug", "--deliverable-id"])
        assert exit_code == ba.EXIT_USAGE


# ---------------------------------------------------------------------------
# (i) trailing-positional-becomes-title + offer-shaped unrecognized-argument
# error (design-as-offers, project CLAUDE.md). Closes the round-trip where
# `baton-assemble brief spinoff <slug> "Some Title"` errored with a bare
# "unrecognized argument" and forced a --help re-read to discover --title.
# ---------------------------------------------------------------------------


class TestTrailingPositionalBecomesTitle:
    def test_trailing_bare_token_after_artifact_path_becomes_title_on_brief(self, tmp_path, monkeypatch):
        captured = {}

        def _fake_brief(kind, artifact_path, decisions, *, title=None, session_id=None):
            captured["title"] = title
            return ba.BriefResult({"artifact": {}, "directives": [], "judgment_points": []}, ba.EXIT_OK)

        monkeypatch.setattr(ba, "brief", _fake_brief)

        exit_code = ba.main(["brief", "spinoff", "my-slug", "Some Title"])

        assert exit_code == ba.EXIT_OK
        assert captured["title"] == "Some Title"

    def test_trailing_bare_token_after_artifact_path_becomes_title_on_apply(self, monkeypatch):
        captured = {}

        # Mirrors `ba_apply.apply`'s full keyword-only signature, including
        # `explicit_deliverable_id` (added 2026-08-15 so a spinoff fork can CARRY
        # an id rather than re-mint) — a fake that omits a real parameter does not
        # stand in for the function, it raises TypeError at the call site.
        def _fake_apply(kind, artifact_path, *, session_id=None, repo_root=None,
                        decisions=None, title=None, explicit_deliverable_id=None):
            captured["title"] = title
            return ba_apply.APPLY_EXIT_OK, {"landed": []}

        monkeypatch.setattr(ba_apply, "apply", _fake_apply)

        exit_code = ba_apply.main_apply(["spinoff", "state/handoffs/h1.md", "Some Title"])

        assert exit_code == ba_apply.APPLY_EXIT_OK
        assert captured["title"] == "Some Title"

    def test_second_bare_token_after_title_already_bound_is_still_an_error(self, tmp_path):
        artifact = _write_artifact(tmp_path / "state" / "handoffs" / "h1.md", ["deliverable_id: DEL-1"])
        exit_code = ba.main(["brief", "spinoff", str(artifact), "Title One", "Title Two"])
        assert exit_code == ba.EXIT_USAGE

    def test_ambiguous_handoff_bare_token_without_artifact_path_offers_title_flag(self, capsys):
        # kind=handoff with no positional consumed as artifact-path -- a
        # bare token here is genuinely ambiguous (could be a mistyped
        # artifact-path), so it stays an error, but the message offers
        # --title as the likely fix rather than a bare scold.
        exit_code = ba.main(["brief", "handoff", "--decisions", "{}", "Some Title"])
        assert exit_code == ba.EXIT_USAGE
        err = capsys.readouterr().err
        assert "--title" in err
        assert "Some Title" in err


class TestValidateDecisionsShapeIsPickupsOwnCopy:
    """Both engines' `validate_decisions_shape` are independent copies of the
    same predicate (module docstrings on both sides), not one shared
    function -- assert they agree on every case rather than trusting the
    docstrings alone to keep them in sync."""

    @pytest.mark.parametrize(
        "decisions",
        [
            {},
            {"j1": {"disposition": "proceed"}},
            {"j1": {"value": "proceed"}},
            {"j1": {"disposition": "proceed", "value": "proceed"}},
            {"j1": {"disposition": "proceed", "value": "decline"}},
            {"j1": {}},
            {"j1": "proceed"},
            {"j1": ["proceed"]},
            {"j1": None},
            [1, 2],
            "not-a-dict",
            None,
        ],
    )
    def test_baton_and_pickup_validators_agree(self, decisions):
        from coordinator_core.pickup_assemble import validate_decisions_shape as pickup_validate

        baton_result = ba.validate_decisions_shape(decisions)
        pickup_result = pickup_validate(decisions)
        assert (baton_result is None) == (pickup_result is None)


# ---------------------------------------------------------------------------
# (e) resolve_operator_config spy -- brief() calls the shared B0 resolver,
# never re-derives its own settings_home/agent_klabauter_root/content_root.
# ---------------------------------------------------------------------------


class TestResolveOperatorConfigSpy:
    def test_brief_calls_resolve_operator_config_exactly_once(self, tmp_path, monkeypatch):
        artifact = _write_artifact(tmp_path / "state" / "handoffs" / "h1.md", ["deliverable_id: DEL-1"])
        calls: list[int] = []

        def _spy():
            calls.append(1)
            return dict(_FAKE_OPERATOR_CONFIG)

        monkeypatch.setattr(ba, "resolve_operator_config", _spy)
        ba.brief("handoff", str(artifact), repo_root=tmp_path)

        assert len(calls) == 1

    def test_brief_never_defines_its_own_settings_home_helper(self):
        # Module-docstring negative-spec: no local `_settings_home()`-shaped
        # symbol exists on this module -- brief() has exactly one resolver
        # seam, the imported `resolve_operator_config`.
        assert not hasattr(ba, "_settings_home")
        assert not hasattr(ba, "_resolve_settings_home")


# ---------------------------------------------------------------------------
# (f) apply_base runner tests -- against baton_assemble.apply's own
# composition (_execute_directives / _CLI_DISPATCH / _resolve_cli), per this
# chunk's instruction to assert "once against the FACTORED runner."
# ---------------------------------------------------------------------------


class TestApplyBaseClosedDispatchRejection:
    def test_unrecognized_cli_raises_before_any_directive_dispatches(self):
        with pytest.raises(ba_apply.UnrecognizedDirective):
            ba_apply._resolve_cli("rm")

    def test_every_real_baton_directive_cli_resolves(self):
        for name in (
            "coordinator-doc-new",
            "lint-frontmatter",
            "session-claim-cli",
            "handoff.stamp_phase",
            "handoff.author_fork",
            "handoff.supersede_predecessor",
            "baton-stamp-carried-ids",
        ):
            assert callable(ba_apply._resolve_cli(name))

    def test_dispatch_table_is_closed_over_exactly_the_real_set(self):
        assert set(ba_apply._CLI_DISPATCH) == {
            "coordinator-doc-new",
            "lint-frontmatter",
            "session-claim-cli",
            "handoff.stamp_phase",
            "handoff.author_fork",
            "handoff.supersede_predecessor",
            "handoff-carry-gate",
            "baton-stamp-carried-ids",
            "baton-stamp-task-list",
        }


class TestEveryEmittedDirectiveActuallyDispatches:
    """Closes the test gap that let ``handoff.stamp_phase`` ship DECLARED
    (op_scopes.py scope entry, ipc.py docs, a directive this module used to
    emit) but never actually REGISTERED on the live dispatch path -- the
    pre-existing tests (``test_every_real_baton_directive_cli_resolves``
    above) only proved a `cli` name is a KEY in `_CLI_DISPATCH`, which
    ``handoff.stamp_phase`` always was; the break was one layer deeper
    (`_invoke_op_in_process`'s `get_op_handler()` call had no import trigger,
    so the op-registry was empty for it in a fresh process) and nothing
    asserted that layer. General over `brief()`'s CURRENT emitted directive
    set for both kinds -- not a special case for the one op that shipped
    broken -- so the next op-invoking directive that forgets its trigger
    import fails a test instead of failing live.
    """

    #: cli name -> the op name it dispatches to via `_invoke_op_in_process`,
    #: or None for a standalone bin/ CLI reached via subprocess (no op
    #: registry involved). Kept as an explicit map (not derived by
    #: introspecting the handler bodies) so this test fails loud, not
    #: silently, if a handler's dispatch shape ever changes underneath it.
    _CLI_OP_NAMES = {
        "coordinator-doc-new": None,
        "lint-frontmatter": None,
        "session-claim-cli": None,
        "handoff.stamp_phase": "handoff.stamp_phase",
        "handoff.author_fork": "handoff.author_fork",
        # `housekeeping.cycle`, not `handoff.archive_transition`: the old key
        # is permanently dead (rewire history: test_housekeeping_is_the_one_
        # job.py :: _PERMITTED_DIRECT_IMPORTERS, canonical site), so this row
        # resolved to a `SUSPENDED_OPS` member and made this test RED at HEAD
        # -- the guard reporting the rewire as a broken directive rather than
        # pinning it.
        "handoff.supersede_predecessor": "housekeeping.cycle",
        "baton-stamp-carried-ids": None,
    }

    def test_every_emitted_directive_cli_is_in_the_dispatch_table(self, tmp_path):
        """General shape: every `cli` name `brief()` emits, for every kind,
        must resolve in `_CLI_DISPATCH` -- the shallow layer the pre-existing
        tests already covered, re-asserted here against brief()'s ACTUAL
        emission (not a hand-maintained literal list) so a future directive
        add/rename can't silently drift from the dispatch table."""
        handoff_artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "h1.md",
            ["deliverable_id: DEL-1", 'predecessor: "none"'],
        )
        spinoff_artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "origin.md",
            ["deliverable_id: DEL-2", "handoff_id: hnd-2-1a2b3d"],
        )
        for kind, artifact in (("handoff", handoff_artifact), ("spinoff", spinoff_artifact)):
            decision = ba.brief(kind, str(artifact), repo_root=tmp_path).decision_object
            for directive in decision["directives"]:
                cli = directive["cli"]
                assert callable(ba_apply._resolve_cli(cli)), (
                    f"kind={kind} directive {directive['id']} names cli {cli!r} "
                    "which does not resolve in _CLI_DISPATCH"
                )

    def test_op_invoking_cli_names_resolve_in_the_op_registry(self):
        """The deep layer the live break actually lived in: for every `cli`
        in the dispatch table that routes to `_invoke_op_in_process` (per
        `_CLI_OP_NAMES` above), the op name it passes must be a REGISTERED
        JSON-RPC op after a full eager import -- not merely a key that
        happens to exist in `_CLI_DISPATCH`.
        """
        import coordinator_core.ops as ops_pkg
        from coordinator_core.ipc import get_op_handler

        ops_pkg._eager_import_all()

        for cli, op_name in self._CLI_OP_NAMES.items():
            if op_name is None:
                continue
            assert get_op_handler(op_name) is not None, (
                f"cli {cli!r} dispatches to op {op_name!r} via "
                "_invoke_op_in_process, but no module registers that op name"
            )


class TestApplyBasePerDirectiveHalt:
    def test_directive_blocked_by_unresolved_judgment_point_halts_and_mutates_nothing(self, tmp_path, monkeypatch):
        called = []
        monkeypatch.setitem(ba_apply._CLI_DISPATCH, "session-claim-cli", lambda a, r: called.append(1))

        directives = [
            {"id": "d1", "cli": "session-claim-cli", "args": [], "depends_on": "j1", "already_satisfied": False}
        ]
        judgment_points = [{"id": "j1", "question": "?", "dispositions": []}]

        exit_code, report = ba_apply._execute_directives(directives, judgment_points, tmp_path)

        assert exit_code == ba_apply.apply_base.APPLY_EXIT_HALTED_AT_JUDGMENT
        assert report["landed"] == []
        assert "j1" in report["unresolved_judgment_points"]
        assert called == []


class TestApplyBaseNoOp:
    def test_empty_directives_and_judgment_points_is_a_clean_no_op(self, tmp_path):
        exit_code, report = ba_apply._execute_directives([], [], tmp_path)
        assert exit_code == ba_apply.APPLY_EXIT_OK
        assert report["landed"] == []


class TestApplyBasePartialMutation:
    def test_a_raising_handler_reports_partial_mutation_and_names_the_failed_directive(self, tmp_path, monkeypatch):
        def _boom(args: list[str], repo_root: Path) -> dict[str, Any]:
            raise RuntimeError("simulated handler failure")

        monkeypatch.setitem(ba_apply._CLI_DISPATCH, "lint-frontmatter", _boom)

        directives = [
            {"id": "d1", "cli": "coordinator-doc-new", "args": [], "depends_on": None, "already_satisfied": True},
            {"id": "d2", "cli": "lint-frontmatter", "args": [], "depends_on": "d1", "already_satisfied": False},
        ]

        exit_code, report = ba_apply._execute_directives(directives, [], tmp_path)

        assert exit_code == ba_apply.apply_base.APPLY_EXIT_PARTIAL_MUTATION
        assert report["landed"] == ["d1"]
        assert report["failed_directive"] == "d2"


# ---------------------------------------------------------------------------
# (g) `_invoke_op_in_process` root-tier conversion -- reproduces and fixes the
# handoff-writes-outside-the-repo defect: `apply()` resolves `repo_root` as
# the WORKTREE root (`resolve_repo_root()` runs `git rev-parse
# --show-toplevel`), but `common_dir`-scoped ops (per
# `coordinator_core.ipc.OP_KEY_SCOPE`, the SAME table `ipc.py`'s own
# `resolve_op_repo_key` consults for the UDS transport path) contractually
# expect `git_common_dir(worktree)`, not the worktree root itself --
# `main_worktree_root()` (`ops/fleet/_common.py`) takes `.parent` of whatever
# it is handed, so an unconverted worktree root lands one directory ABOVE the
# repo. `_invoke_op_in_process` now reuses `OP_KEY_SCOPE` (never a second,
# hand-maintained scope list) to convert per-op before dispatch.
# ---------------------------------------------------------------------------


class TestInvokeOpInProcessRootScopeConversion:
    def test_common_dir_scoped_op_receives_git_common_dir_not_the_worktree_root(self, tmp_path, monkeypatch):
        _init_repo(tmp_path)
        captured: dict[str, Any] = {}

        async def _spy(params: dict[str, Any], repo_root):
            captured["repo_root"] = repo_root
            return {"ok": True}

        import coordinator_core.ipc as ipc_mod

        # handoff.stamp_phase is OP_KEY_SCOPE-classified "common_dir" (op_scopes.py).
        monkeypatch.setattr(ipc_mod, "get_op_handler", lambda name: _spy)

        ba_apply._invoke_op_in_process("handoff.stamp_phase", {}, tmp_path)

        from coordinator_core.lifecycle import git_common_dir

        expected = git_common_dir(tmp_path)
        assert captured["repo_root"] == expected
        assert captured["repo_root"] != tmp_path

    def test_show_top_scoped_op_receives_the_worktree_root_unconverted(self, tmp_path, monkeypatch):
        _init_repo(tmp_path)
        captured: dict[str, Any] = {}

        async def _spy(params: dict[str, Any], repo_root):
            captured["repo_root"] = repo_root
            return {"ok": True}

        import coordinator_core.ipc as ipc_mod

        # coverage.gate is OP_KEY_SCOPE-classified "show_top" (op_scopes.py).
        monkeypatch.setattr(ipc_mod, "get_op_handler", lambda name: _spy)

        ba_apply._invoke_op_in_process("coverage.gate", {}, tmp_path)

        assert captured["repo_root"] == tmp_path

    def test_none_scoped_op_receives_none(self, tmp_path, monkeypatch):
        _init_repo(tmp_path)
        captured: dict[str, Any] = {"called": False}

        async def _spy(params: dict[str, Any], repo_root):
            captured["called"] = True
            captured["repo_root"] = repo_root
            return {"ok": True}

        import coordinator_core.ipc as ipc_mod

        # ping is OP_KEY_SCOPE-classified "none" (op_scopes.py).
        monkeypatch.setattr(ipc_mod, "get_op_handler", lambda name: _spy)

        ba_apply._invoke_op_in_process("ping", {}, tmp_path)

        assert captured["called"] is True
        assert captured["repo_root"] is None

    def test_unclassified_op_defaults_to_none_scope(self, tmp_path, monkeypatch):
        """An op absent from OP_KEY_SCOPE is treated as scope "none" -- the
        documented default (op_scopes.py module docstring) -- never silently
        promoted to a working-tree/common-dir key."""
        _init_repo(tmp_path)
        captured: dict[str, Any] = {}

        async def _spy(params: dict[str, Any], repo_root):
            captured["repo_root"] = repo_root
            return {"ok": True}

        import coordinator_core.ipc as ipc_mod

        assert "totally.unclassified.op" not in ipc_mod.OP_KEY_SCOPE
        monkeypatch.setattr(ipc_mod, "get_op_handler", lambda name: _spy)

        ba_apply._invoke_op_in_process("totally.unclassified.op", {}, tmp_path)

        assert captured["repo_root"] is None


class TestHandoffAuthorForkRegressionLandsInsideTheRepo:
    """Regression pin for the reproduced live bug: `baton-assemble apply
    spinoff ...` was creating `state/handoffs/` one directory ABOVE the repo
    (in the repo's PARENT), because `handoff.author_fork` is `common_dir`-
    scoped but was receiving the unconverted worktree root. Exercises the
    REAL op handler (registered via apply.py's own top-of-module import) end
    to end against a real git repo -- not a mock -- so a regression in either
    `_invoke_op_in_process`'s conversion OR in `main_worktree_root`'s own
    contract fails this test."""

    def test_author_fork_writes_handoffs_dir_inside_the_repo_not_its_parent(self, tmp_path, monkeypatch):
        for key in ("COORDINATOR_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "MUSE_SESSION_ID"):
            monkeypatch.delenv(key, raising=False)

        repo = tmp_path / "repo"
        _init_repo(repo)

        result = ba_apply._invoke_op_in_process(
            "handoff.author_fork", {"title": "regression spinoff"}, repo
        )

        assert result.get("status") != "error", result

        expected_handoffs_dir = repo / "state" / "handoffs"
        wrong_handoffs_dir = repo.parent / "state" / "handoffs"

        assert expected_handoffs_dir.is_dir()
        created = list(expected_handoffs_dir.glob("*.md"))
        assert created, f"expected a new handoff under {expected_handoffs_dir}"
        assert not wrong_handoffs_dir.exists(), (
            f"handoff.author_fork wrote outside the repo at {wrong_handoffs_dir}"
        )


# ---------------------------------------------------------------------------
# (g) apply() must commit/name the NORMALIZED artifact path, not the raw
# `artifact_path` parameter -- regression for a bare-slug invocation
# scaffolding at the normalized path (d1, via brief()) while `apply()`'s own
# basename/`_scoped_commit` pathspec computation still read the un-normalized
# slug. See FIX-C dispatch brief.
# ---------------------------------------------------------------------------


class TestApplyReportAccountsForEveryCommit:
    """`report["commits"]` names every commit the run produced, not only
    `apply()`'s own `_scoped_commit` -- the 2026-07-29 legibility fix.

    d6 (`handoff.supersede_predecessor`) git-mv's the predecessor into
    `archive/handoffs/` and commits that itself, so a report carrying a single
    `commit_sha` after a two-commit run left the operator hand-walking
    `git log` over both paths to find out whether the rename's deletion side
    was stranded (observed live, 2026-07-29).
    """

    @staticmethod
    def _apply_with(monkeypatch, tmp_path, results, *, sha="deadbeefcafe"):
        monkeypatch.setattr(
            ba_apply,
            "_execute_directives",
            lambda *a, **k: (ba_apply.APPLY_EXIT_OK, {"landed": ["d1", "d6"], "results": results}),
        )
        monkeypatch.setattr(ba_apply, "_scoped_commit", lambda *a, **k: sha)
        return ba_apply.apply(
            "handoff", "some-slug", session_id="test-session", repo_root=tmp_path
        )[1]

    @staticmethod
    def _d6_result_row(*, moved: bool) -> dict[str, Any]:
        """Builds the row through the REAL `DirectiveResult.to_report()` rather
        than hand-writing a dict literal.

        These tests originally hand-built the row with a `"directive_id"` key.
        `to_report()` emits `"id"`, so the fixture and the code under test
        shared one wrong assumption and the suite agreed with the bug it was
        meant to catch (`commits[]` reported `None` for the directive it exists
        to name). Sourcing the row from the producing type is what makes that
        class of agreement impossible, so do not inline a literal here again.
        """
        return ba_apply.apply_base.DirectiveResult(
            "d6",
            already_satisfied=False,
            detail={"cli": "handoff.supersede_predecessor", "result": {"moved": moved}},
        ).to_report()

    def test_a_self_committing_directive_is_accounted_for(self, monkeypatch, tmp_path):
        report = self._apply_with(monkeypatch, tmp_path, [self._d6_result_row(moved=True)])

        by_directive = {c["directive_id"]: c for c in report["commits"]}
        # Names the directive, never None -- the regression this row's
        # `to_report()`-sourced fixture exists to pin.
        assert "d6" in by_directive
        assert by_directive["d6"]["committed_by"] == "housekeeping.cycle"
        # The op returns `moved: bool` and no sha -- reported as such, never
        # a fabricated one.
        assert by_directive["d6"]["sha"] is None
        assert by_directive[None]["sha"] == "deadbeefcafe"

    def test_stamp_in_place_supersede_contributes_no_commit_entry(self, monkeypatch, tmp_path):
        """An already-archived predecessor is stamped in place with no git-mv,
        so there is no second commit to account for."""
        report = self._apply_with(monkeypatch, tmp_path, [self._d6_result_row(moved=False)])

        assert [c["directive_id"] for c in report["commits"]] == [None]

    def test_commits_present_as_empty_list_when_nothing_committed(self, monkeypatch, tmp_path):
        """Absent-vs-empty must not be the ambiguity: "committed nothing" and
        "the report does not say" have to read differently."""
        report = self._apply_with(monkeypatch, tmp_path, [], sha=None)

        assert report["commits"] == []


class TestApplyUsesNormalizedArtifactPathForCommitAndBasename:
    def _run_apply(self, tmp_path, monkeypatch, artifact_path, kind="handoff"):
        captured: dict[str, Any] = {}

        # Mirrors `ba_apply._execute_directives`'s full signature, including the
        # `composition_budget` apply() now threads through so the budget's
        # lifetime is the apply run's.
        def _fake_execute_directives(directives, judgment_points, repo_root, *,
                                     decisions=None, composition_budget=None):
            return ba_apply.APPLY_EXIT_OK, {"landed": ["d1"]}

        def _fake_scoped_commit(repo_root, artifact_rel_path, kind_, basename, landed):
            captured["artifact_rel_path"] = artifact_rel_path
            captured["basename"] = basename
            return "deadbeefcafe"

        monkeypatch.setattr(ba_apply, "_execute_directives", _fake_execute_directives)
        monkeypatch.setattr(ba_apply, "_scoped_commit", _fake_scoped_commit)

        exit_code, report = ba_apply.apply(
            kind, artifact_path, session_id="test-session", repo_root=tmp_path
        )
        return exit_code, report, captured

    def test_bare_slug_apply_stages_the_normalized_path_not_the_bare_slug(self, tmp_path, monkeypatch):
        """The actual regression test: made genuinely RED against pre-fix
        `apply()` (which passed the raw `artifact_path` positional straight
        through to `_scoped_commit`) before the fix landed."""
        import datetime

        exit_code, report, captured = self._run_apply(tmp_path, monkeypatch, "my-bare-slug")

        today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        expected_path = f"state/handoffs/{today[:7]}/{today}-my-bare-slug.md"

        assert exit_code == ba_apply.APPLY_EXIT_OK
        assert captured["artifact_rel_path"] == expected_path
        assert captured["artifact_rel_path"] != "my-bare-slug"

    def test_bare_slug_apply_basename_names_the_real_file_not_the_bare_slug(self, tmp_path, monkeypatch):
        """`basename` feeds `_compute_commit_message` -- a bare-slug apply
        must produce a commit message naming the real scaffolded file, not
        the bare slug it was invoked with."""
        import datetime

        exit_code, report, captured = self._run_apply(tmp_path, monkeypatch, "another-slug")

        today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        expected_basename = f"{today}-another-slug.md"

        assert captured["basename"] == expected_basename
        assert captured["basename"] != "another-slug"

    def test_qualified_input_path_apply_commits_the_minted_successor_not_the_input(
        self, tmp_path, monkeypatch
    ):
        """SUPERSEDES `test_already_qualified_path_apply_is_byte_identical_to_
        pre_fix_behaviour` (2026-07-29). That test asserted the pathspec equalled
        the qualified INPUT path -- i.e. it pinned, as a non-regression
        invariant, a defect: `apply()` staged the path it READ instead of the
        path it WROTE. Bare-slug inputs hid it (there `output_path ==
        artifact_path`), which is why it survived.

        Two live consequences, both fixed with the pathspec: the minted
        successor -- the run's ONE load-bearing artifact -- was never committed,
        and `/handoff`'s default shape (qualified predecessor path, supplied by
        `_resolve_held_handoff_for_session`) ended in an uncaught RuntimeError
        because d6 had already `git mv`'d that very path into `archive/handoffs/`
        before `git add -- <it>` ran. See `apply()`'s own comment block.

        The two bare-slug assertions above are unchanged and still pass -- this
        is a correction to the qualified case only, not a re-derivation of the
        normalization fix they pin.

        The referenced file must actually exist on disk: 2026-07-28's
        archive-aware resolution fix makes a qualified path that resolves
        NOWHERE fail loud rather than silently degrading to empty frontmatter."""
        import datetime

        qualified = "docs/plans/2026-01-01-existing-plan.md"
        _write_artifact(tmp_path / qualified, ["deliverable_id: DEL-1"])

        exit_code, report, captured = self._run_apply(tmp_path, monkeypatch, qualified)

        today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        assert captured["artifact_rel_path"] == f"state/handoffs/{today[:7]}/{today}-existing-plan.md"
        assert captured["artifact_rel_path"] != qualified
        assert captured["basename"] == f"{today}-existing-plan.md"

    def test_apply_with_malformed_artifact_key_falls_back_to_raw_artifact_path(self, tmp_path, monkeypatch):
        """Guard for a missing/malformed `artifact` key in the decision
        object -- `apply()` must not crash, and must fall back to the raw
        `artifact_path` parameter rather than raising."""
        captured: dict[str, Any] = {}

        # `session_id` mirrors brief()'s real signature — apply() forwards the id
        # it resolved, since brief()'s handoff self-resolution cannot see the
        # ContextVar binding apply() makes.
        def _fake_brief(kind, artifact_path, *, decisions=None, repo_root=None,
                        title=None, session_id=None):
            class _FakeBriefResult:
                decision_object = {"directives": [], "judgment_points": [], "artifact": "not-a-dict"}

            return _FakeBriefResult()

        # Mirrors `ba_apply._execute_directives`'s full signature, including the
        # `composition_budget` apply() now threads through so the budget's
        # lifetime is the apply run's.
        def _fake_execute_directives(directives, judgment_points, repo_root, *,
                                     decisions=None, composition_budget=None):
            return ba_apply.APPLY_EXIT_OK, {"landed": []}

        def _fake_scoped_commit(repo_root, artifact_rel_path, kind_, basename, landed):
            captured["artifact_rel_path"] = artifact_rel_path
            captured["basename"] = basename
            return None

        monkeypatch.setattr(ba, "brief", _fake_brief)
        monkeypatch.setattr(ba_apply, "_execute_directives", _fake_execute_directives)
        monkeypatch.setattr(ba_apply, "_scoped_commit", _fake_scoped_commit)

        exit_code, report = ba_apply.apply(
            "handoff", "fallback-path.md", session_id="test-session", repo_root=tmp_path
        )

        assert exit_code == ba_apply.APPLY_EXIT_OK
        assert captured["artifact_rel_path"] == "fallback-path.md"
        assert captured["basename"] == "fallback-path.md"


class TestHandoffStampPhaseSiteReceivesArgsVerbatim:
    """Investigation per FIX-C dispatch brief: `_dispatch_handoff_stamp_phase`'s
    `artifact_path = args[0] if args else ""` reads only the directive's OWN
    `args` -- never `apply()`'s raw `artifact_path` parameter directly. Those
    `args` are only ever populated (when/if a directive named
    `"handoff.stamp_phase"` is emitted) by `_build_directives`, which reads
    `lineage["artifact_path"]` -- already normalized by
    `resolve_lineage`/`_normalize_artifact_path` before `_build_directives`
    ever sees it. This site was ALREADY correct; these tests pin that fact
    (now load-bearing) rather than changing anything.

    Separately: `_build_directives` currently emits NO `"handoff.stamp_phase"`
    directive for `kind == "handoff"` at all (removed 2026-07-25, see this
    module's own docstring) -- the dispatch-table entry is dormant, kept only
    for a future/other caller. Both facts are pinned below.
    """

    def test_handler_passes_through_its_own_args_not_apply_s_raw_parameter(self, tmp_path, monkeypatch):
        captured: dict[str, Any] = {}

        def _fake_invoke(op_name, params, repo_root):
            captured["op_name"] = op_name
            captured["params"] = params
            # Mirrors handoff.stamp_phase's real `_ok(...)` reply shape --
            # the handler's fail posture keys on exit_code, so a stub that
            # omits it would be testing against a contract the op never emits.
            return {"exit_code": 0, "applied": True, "message": "stamped"}

        monkeypatch.setattr(ba_apply, "_invoke_op_in_process", _fake_invoke)

        normalized = "state/handoffs/2026-07-27-some-slug.md"
        result = ba_apply._dispatch_handoff_stamp_phase([normalized], tmp_path)

        assert captured["op_name"] == "handoff.stamp_phase"
        assert captured["params"] == {"handoff_path": normalized}
        assert result["args"] == [normalized]

    def test_nonzero_exit_code_raises_rather_than_returning_a_failed_result(self, tmp_path, monkeypatch):
        """The swallow coordinator-content-repo-em reported 2026-07-29: `_invoke_op_in_process`
        returns the op's `_err(...)` dict as an ordinary value, and
        `apply_base.execute_directives` treats only a RAISED exception as
        failure -- so without this raise a failed stamp landed in `landed`
        under a green `APPLY_EXIT_OK`. Same third-generation shape already
        fixed for `_dispatch_handoff_author_fork`."""

        def _fake_invoke(op_name, params, repo_root):
            return {
                "exit_code": 1,
                "applied": False,
                "error": "handoff not found on disk: state/handoffs/gone.md",
            }

        monkeypatch.setattr(ba_apply, "_invoke_op_in_process", _fake_invoke)

        with pytest.raises(RuntimeError, match="handoff.stamp_phase failed to stamp"):
            ba_apply._dispatch_handoff_stamp_phase(["state/handoffs/gone.md"], tmp_path)

    def test_converged_no_op_does_not_raise(self, tmp_path, monkeypatch):
        """`applied:False` at `exit_code:0` is a legitimate already-converged
        no-op (byte-identical rewrite skipped by `locked_rmw`). Keying the
        fail posture on `applied` instead of `exit_code` would fail every
        re-run over an already-stamped handoff -- pinned so a later
        "tighten the predicate" edit cannot silently make that mistake."""

        def _fake_invoke(op_name, params, repo_root):
            return {"exit_code": 0, "applied": False, "message": "already converged"}

        monkeypatch.setattr(ba_apply, "_invoke_op_in_process", _fake_invoke)

        result = ba_apply._dispatch_handoff_stamp_phase(
            ["state/handoffs/2026-07-27-some-slug.md"], tmp_path
        )
        assert result["result"]["applied"] is False

    def test_build_directives_for_kind_handoff_does_not_currently_emit_handoff_stamp_phase(self):
        lineage = {
            "kind": "handoff",
            "artifact_path": "state/handoffs/2026-07-27-x.md",
            "deliverable_id": None,
            "predecessor": None,
            "predecessor_id": None,
        }
        directives = ba._build_directives("handoff", lineage)
        clis = [d["cli"] for d in directives]
        assert "handoff.stamp_phase" not in clis


# ---------------------------------------------------------------------------
# C1 -- the push-side succession writer (d6, "handoff.supersede_predecessor").
# Spec backlink: coordinator-content-repo:pln-push-side-write-discipline-for-05c30d, chunk C1.
#
# Three required assertions:
#   (a) continuation -> predecessor stamped `continued` + `continued_into`
#       AND archived, in the same transaction;
#   (b) fork via author_fork -> origin UNTOUCHED;
#   (c) superseded=False -> the mint FAILS and no successor file is left on
#       disk.
# ---------------------------------------------------------------------------


class TestD6EmissionDiscriminator:
    """The MECHANICAL discriminator per the dispatch brief: `kind ==
    "handoff" and lineage["predecessor"] is not None` -- never the
    `j-continuation-vs-fork` judgment point, never fired for a fork."""

    def test_d6_emitted_for_handoff_with_named_predecessor(self, tmp_path):
        predecessor = _write_artifact(
            tmp_path / "state" / "handoffs" / "predecessor.md",
            ["handoff_id: hnd-1-1a2b3c"],
        )
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "h1.md",
            [
                "deliverable_id: DEL-1",
                f"predecessor: {predecessor.relative_to(tmp_path)}",
            ],
        )
        decision = ba.brief("handoff", str(artifact), repo_root=tmp_path).decision_object
        clis = {d["cli"] for d in decision["directives"]}
        assert "handoff.supersede_predecessor" in clis
        d6 = next(d for d in decision["directives"] if d["cli"] == "handoff.supersede_predecessor")
        d1 = next(d for d in decision["directives"] if d["id"] == "d1")
        d1_out = next(a for a in d1["args"] if a.startswith("--out="))[len("--out="):]
        assert d6["depends_on"] == ["d1"]
        assert d6["args"][0] == str(predecessor.relative_to(tmp_path))
        # continued_into and exclude are the SAME value: this successor's
        # own FRESH output_path (what d1 actually scaffolds it at) -- NOT
        # `decision["artifact"]["path"]`, which is the INPUT `artifact_path`
        # (2026-07-27 follow-up fix; threading the input here silently
        # corrupted `continued_into`, see `_build_directives`'s d6 block).
        assert d6["args"][1] == d6["args"][2] == decision["artifact"]["lineage"]["output_path"]
        assert d6["args"][1] == d1_out
        assert d6["args"][1] != decision["artifact"]["path"]

    def test_d6_successor_path_is_never_the_plan_input_artifact_path(self, tmp_path):
        """2026-07-27 follow-up regression: the reproduced live-incident
        shape from `TestD1OutNeverEqualsInputArtifact` (a PLAN, not a
        handoff, fed as `artifact_path` for kind="handoff" -- the
        plan->execute execution-handoff trigger), but asserting d6's
        threaded successor path specifically. Before the fix, `successor_path
        = lineage.get("artifact_path")` would have stamped the predecessor's
        `continued_into` with the PLAN's own path -- silent-corruption-
        shaped: passes schema validation, rots lineage silently."""
        predecessor = _write_artifact(
            tmp_path / "state" / "handoffs" / "predecessor.md",
            ["handoff_id: hnd-1-1a2b3c"],
        )
        plan = _write_artifact(
            tmp_path / "docs" / "plans" / "2026-07-26-priority-ledger.md",
            [
                "deliverable_id: DEL-1",
                f"predecessor: {predecessor.relative_to(tmp_path)}",
            ],
        )
        decision = ba.brief("handoff", str(plan), repo_root=tmp_path).decision_object
        d6 = next(d for d in decision["directives"] if d["cli"] == "handoff.supersede_predecessor")
        assert d6["args"][1] != str(plan)
        assert d6["args"][1] != "docs/plans/2026-07-26-priority-ledger.md"
        assert d6["args"][1] == decision["artifact"]["lineage"]["output_path"]

    def test_d6_not_emitted_for_handoff_with_predecessor_none(self, tmp_path):
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "h1.md",
            ['deliverable_id: DEL-1', 'predecessor: "none"'],
        )
        decision = ba.brief("handoff", str(artifact), repo_root=tmp_path).decision_object
        clis = {d["cli"] for d in decision["directives"]}
        assert "handoff.supersede_predecessor" not in clis

    def test_d6_not_emitted_for_spinoff_fork_kind(self, tmp_path):
        """(b) fork via author_fork -> origin UNTOUCHED. Since kind=="spinoff"
        never reaches the d6-emitting branch at all, the origin handoff's
        `handoff.author_fork` directive is the ONLY artifact-authoring
        directive spinoff ever gets -- there is no mechanism here that could
        touch the origin's own disposition."""
        origin = _write_artifact(
            tmp_path / "state" / "handoffs" / "origin.md",
            ["deliverable_id: DEL-2", "handoff_id: hnd-2-1a2b3d"],
        )
        decision = ba.brief("spinoff", str(origin), repo_root=tmp_path).decision_object
        clis = {d["cli"] for d in decision["directives"]}
        assert "handoff.supersede_predecessor" not in clis
        assert "handoff.author_fork" in clis


class TestD6IsLastEmittedForSafeStranding:
    """2026-07-29, break-class fix: d6 (`handoff.supersede_predecessor`) is
    the ONLY directive in a continuation-handoff brief that mutates a
    DIFFERENT, pre-existing artifact -- the predecessor. `order_by_depends_on`
    (`coordinator_core/contract/apply_base.py`) is a STABLE topological sort
    that breaks ties on the directives' ORIGINAL LIST ORDER, so emission
    order here dictates execution order. `apply_base.execute_directives` has
    NO rollback: a raised handler exception mid-run returns
    APPLY_EXIT_PARTIAL_MUTATION with whatever already landed. With d6 emitted
    before d5 (the old order), a later directive's failure (e.g. d5) left the
    predecessor already stamped deployment_state:continued +
    continued_into:<successor> pointing at a successor a subsequent failure
    could leave never fully populated -- a corrupted succession graph, not a
    merely-partial mint (observed live, 2026-07-29).

    d6 must be LAST: this asserts it by POSITION, not just membership, and
    is written to fail loudly (not silently mis-order) if someone moves d6
    earlier again -- the position is load-bearing safety, not incidental
    list order."""

    def test_d6_is_the_final_directive_for_a_continuation_handoff(self, tmp_path):
        predecessor = _write_artifact(
            tmp_path / "state" / "handoffs" / "predecessor.md",
            ["handoff_id: hnd-1-1a2b3c"],
        )
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "h1.md",
            [
                "deliverable_id: DEL-1",
                f"predecessor: {predecessor.relative_to(tmp_path)}",
            ],
        )
        decision = ba.brief("handoff", str(artifact), repo_root=tmp_path).decision_object
        directive_ids = [d["id"] for d in decision["directives"]]
        assert directive_ids[-1] == "d6", (
            "d6 (handoff.supersede_predecessor) MUST be the last emitted "
            "directive -- it is the only one that mutates a pre-existing "
            "artifact (the predecessor), and apply_base.execute_directives "
            "has no rollback. Moving d6 earlier re-opens the exact stranding "
            "defect (predecessor stamped continued_into a successor a later "
            "directive's failure could leave incomplete) this ordering was "
            "fixed to close on 2026-07-29 -- see _build_directives's own "
            "'ORDERING' comment before reordering this again."
        )
        # d5 (plan-claim release) must precede d6, not the reverse -- this is
        # the actual reorder under test, not merely "d6 exists somewhere".
        assert directive_ids.index("d5") < directive_ids.index("d6")

    def test_d6_depends_on_d1_unchanged_by_the_reorder(self, tmp_path):
        predecessor = _write_artifact(
            tmp_path / "state" / "handoffs" / "predecessor.md",
            ["handoff_id: hnd-1-1a2b3c"],
        )
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "h1.md",
            [
                "deliverable_id: DEL-1",
                f"predecessor: {predecessor.relative_to(tmp_path)}",
            ],
        )
        decision = ba.brief("handoff", str(artifact), repo_root=tmp_path).decision_object
        d6 = next(d for d in decision["directives"] if d["id"] == "d6")
        assert d6["depends_on"] == ["d1"]

    def test_fork_kind_emits_no_d6_and_the_reorder_is_a_no_op(self, tmp_path):
        origin = _write_artifact(
            tmp_path / "state" / "handoffs" / "origin.md",
            ["deliverable_id: DEL-2", "handoff_id: hnd-2-1a2b3d"],
        )
        decision = ba.brief("spinoff", str(origin), repo_root=tmp_path).decision_object
        ids = {d["id"] for d in decision["directives"]}
        assert "d6" not in ids


class TestDispatchHandoffAuthorFork:
    """Unit-level coverage of `_dispatch_handoff_author_fork` against a
    stubbed `_invoke_op_in_process` -- isolates this handler's OWN
    param-shaping from the real op's stamping behavior (which
    TestHandoffAuthorForkStampEndToEnd below exercises separately).

    2026-07-27 rewrite (Option A): d3 STAMPS d1's already-minted artifact
    instead of authoring a second file. Two previously-silent defects this
    closes: `origin_handoff` no longer gets bound into `title` (the
    from-scratch author path's own field -- irrelevant to stamping); and
    `origin_session` is no longer unpacked into a local and discarded --
    it now reaches `params["origin_session"]`.
    """

    def _capture(self, monkeypatch):
        captured: dict[str, Any] = {}

        def _fake_invoke(op_name, params, repo_root):
            captured["op_name"] = op_name
            captured["params"] = params
            return {"status": "ok"}

        monkeypatch.setattr(ba_apply, "_invoke_op_in_process", _fake_invoke)
        return captured

    def test_builds_stamp_mode_params_with_handoff_path_and_all_five_origin_fields(
        self, tmp_path, monkeypatch
    ):
        captured = self._capture(monkeypatch)

        ba_apply._dispatch_handoff_author_fork(
            [
                "state/handoffs/origin.md",  # origin_handoff
                "hnd-origin-abc123",  # origin_handoff_id
                "sess-origin-1",  # origin_session
                "pln-origin-1",  # origin_plan_id
                "gol-a;gol-b",  # origin_goal_id (joined)
                "state/handoffs/2026-07-27-spun-off.md",  # handoff_path (d1's --out)
            ],
            tmp_path,
        )

        assert captured["op_name"] == "handoff.author_fork"
        assert captured["params"] == {
            "handoff_path": "state/handoffs/2026-07-27-spun-off.md",
            "origin_handoff": "state/handoffs/origin.md",
            "origin_handoff_id": "hnd-origin-abc123",
            "origin_session": "sess-origin-1",
            "origin_plan_id": "pln-origin-1",
            "origin_goal_id": ["gol-a", "gol-b"],
        }

    def test_origin_session_reaches_params_instead_of_being_discarded(self, tmp_path, monkeypatch):
        """Regression: previously `origin_session` was unpacked into a local
        and never placed into `params`, so it was silently dropped."""
        captured = self._capture(monkeypatch)

        ba_apply._dispatch_handoff_author_fork(
            ["", "", "sess-must-survive", "", "", "state/handoffs/x.md"], tmp_path
        )
        assert captured["params"]["origin_session"] == "sess-must-survive"

    def test_empty_args_degrade_to_none_goal_id_and_no_title_field(self, tmp_path, monkeypatch):
        """All-empty args (e.g. an origin artifact with no resolvable
        provenance) -> every origin_* field is None, origin_goal_id is None
        (not `[]`), and `title` is never a key in params (stamp mode has no
        use for it -- the target file already has its own title)."""
        captured = self._capture(monkeypatch)

        ba_apply._dispatch_handoff_author_fork(
            ["", "", "", "", "", "state/handoffs/y.md"], tmp_path
        )
        params = captured["params"]
        assert "title" not in params
        assert params["origin_handoff"] is None
        assert params["origin_handoff_id"] is None
        assert params["origin_session"] is None
        assert params["origin_plan_id"] is None
        assert params["origin_goal_id"] is None
        assert params["handoff_path"] == "state/handoffs/y.md"

    # -------------------------------------------------------------------
    # THIRD-GENERATION regression: a non-"ok" stamp result must raise, not
    # return normally -- see this handler's own docstring "THIRD-GENERATION
    # defect fixed here" paragraph and the author-fork-seam-repair spinoff.
    # Mirrors TestDispatchHandoffSupersedePredecessor's
    # test_superseded_false_raises_and_does_not_key_on_exit_code_zero below,
    # same FAIL POSTURE convention applied to this sibling directive.
    # -------------------------------------------------------------------

    def test_non_ok_stamp_result_raises_instead_of_returning_success(self, tmp_path, monkeypatch):
        """The exact defect this fix closes: `_handle_stamp` returning
        `{"exit_code": 1, "error": ...}` (e.g. `handoff_path not found on
        disk`) used to flow straight back to `apply_base.execute_directives`
        as an ordinary `detail` dict -- which only treats a RAISED exception
        as directive failure -- so the whole `apply()` run reported
        `APPLY_EXIT_OK` with the target's `origin_*` fields never written and
        no signal anywhere. A non-"ok" `status` must now raise."""

        def _fake_invoke(op_name, params, repo_root):
            return {"exit_code": 1, "error": "handoff_path not found on disk: state/handoffs/x.md"}

        monkeypatch.setattr(ba_apply, "_invoke_op_in_process", _fake_invoke)

        with pytest.raises(RuntimeError, match="failed to stamp origin"):
            ba_apply._dispatch_handoff_author_fork(
                ["", "", "sess-x", "", "", "state/handoffs/x.md"], tmp_path
            )

    def test_ok_stamp_result_returns_normally_and_does_not_raise(self, tmp_path, monkeypatch):
        """Negative-control: a genuinely successful stamp (status: ok) must
        NOT raise -- the fix only tightens the failure path, it must not
        turn a correct stamp into a false-positive failure."""

        def _fake_invoke(op_name, params, repo_root):
            return {"status": "ok", "handoff_path": "state/handoffs/x.md"}

        monkeypatch.setattr(ba_apply, "_invoke_op_in_process", _fake_invoke)

        detail = ba_apply._dispatch_handoff_author_fork(
            ["", "", "sess-x", "", "", "state/handoffs/x.md"], tmp_path
        )
        assert detail["result"]["status"] == "ok"
        assert detail["degraded"] is None

    def test_degraded_stamp_is_visible_at_top_level_of_returned_detail(
        self, tmp_path, monkeypatch, capsys
    ):
        """A degrade still reports `status:
        "ok"`, so the RuntimeError branch above never fires for it, and
        prior to this fix `degraded` was nested two levels inside
        `result["result"]` with NO non-test consumer anywhere in the tree
        (confirmed by the reviewer's full-repo grep). A test that only
        checks the file's stamped fields would pass against that bug --
        this asserts the degrade is actually visible to the CALLER: at the
        top level of this directive's own returned dict (the same level
        `cli`/`args`/`result` already live, so `report["results"][i]
        ["detail"]["degraded"]` is a direct read in the printed apply()
        report), AND printed as an operator-visible advisory."""

        def _fake_invoke(op_name, params, repo_root):
            return {
                "status": "ok",
                "handoff_path": "state/handoffs/x.md",
                "degraded": [
                    {
                        "field": "origin_plan_id",
                        "reason": "ambiguous match (2 candidates) -- stamped null",
                        "candidates": [
                            {"plan_id": "pln-a", "title": "A", "score": 1.0},
                            {"plan_id": "pln-b", "title": "B", "score": 1.0},
                        ],
                    }
                ],
            }

        monkeypatch.setattr(ba_apply, "_invoke_op_in_process", _fake_invoke)

        detail = ba_apply._dispatch_handoff_author_fork(
            ["", "", "sess-x", "", "", "state/handoffs/x.md"], tmp_path
        )
        assert detail["degraded"] is not None
        assert detail["degraded"][0]["field"] == "origin_plan_id"
        # Same object the op returned -- not merely re-derived/duplicated.
        assert detail["degraded"] is detail["result"]["degraded"]

        stderr = capsys.readouterr().err
        assert "degraded" in stderr
        assert "origin_plan_id" in stderr

    def test_degraded_stderr_surfaces_engine_reason_not_stale_ambiguous_wording(
        self, tmp_path, monkeypatch, capsys
    ):
        """The printer must carry the ENGINE's own `reason` string (which
        distinguishes `below-threshold` -- nothing scored high enough, no
        judgment call happened -- from `too-close` -- a genuine tie)
        rather than a hardcoded "(ambiguous match, ...)" label that is now
        wrong for both new match_core.ResolutionReason cases."""

        def _fake_invoke(op_name, params, repo_root):
            return {
                "status": "ok",
                "handoff_path": "state/handoffs/x.md",
                "degraded": [
                    {
                        "field": "origin_plan_id",
                        "reason": (
                            "below-threshold: no candidate scored high enough "
                            "to auto-resolve (1 candidate(s) ranked, top score "
                            "below min_score=0.5) -- stamped null"
                        ),
                        "candidates": [
                            {"plan_id": "pln-a", "title": "A", "score": 0.1},
                        ],
                    }
                ],
            }

        monkeypatch.setattr(ba_apply, "_invoke_op_in_process", _fake_invoke)

        ba_apply._dispatch_handoff_author_fork(
            ["", "", "sess-x", "", "", "state/handoffs/x.md"], tmp_path
        )

        stderr = capsys.readouterr().err
        assert "below-threshold" in stderr
        assert "ambiguous match" not in stderr

    def test_failed_stamp_surfaces_as_partial_mutation_through_apply_base(
        self, tmp_path, monkeypatch
    ):
        """Integration-level: the failure must reach the operator through
        the REAL `apply_base.execute_directives` seam, not merely raise in
        isolation -- proving the caller-visible contract (`APPLY_EXIT_
        PARTIAL_MUTATION`, `failed_directive == "d3"`) that would have
        caught all three generations of this bug (see the handler's own
        docstring history)."""

        def _fake_invoke(op_name, params, repo_root):
            if op_name == "handoff.author_fork":
                return {"exit_code": 1, "error": "handoff_path not found on disk"}
            return {"status": "ok"}

        monkeypatch.setattr(ba_apply, "_invoke_op_in_process", _fake_invoke)

        directives = [
            {
                "id": "d3",
                # `op`, not `cli`: `handoff.author_fork` is in
                # `_OP_MIGRATED_VERBS`, and `_execute_directives` refuses an
                # op-migrated verb carried on a `cli` key ("carry a 'cli' key
                # for an op-migrated verb; emit 'op'"), which is a transport
                # refusal BEFORE any handler runs — not the partial-mutation
                # contract this test exists to pin. `_build_directives` still
                # emits `cli` and `apply()` rewrites it via
                # `_migrate_op_named_directives`; a test entering at
                # `_execute_directives` is downstream of that rewrite and must
                # supply the post-migration shape itself.
                "op": "handoff.author_fork",
                "args": ["", "", "sess-x", "", "", "state/handoffs/x.md"],
                "depends_on": None,
                "already_satisfied": False,
            }
        ]
        exit_code, report = ba_apply._execute_directives(directives, [], tmp_path)
        assert exit_code == ba_apply.apply_base.APPLY_EXIT_PARTIAL_MUTATION
        assert report["failed_directive"] == "d3"
        assert "d3" not in report["landed"]

    # -------------------------------------------------------------------
    # Fail-loud args-length guard: the old `(list(args) + [...6 blanks])[:6]`
    # shape silently padded a too-short `args` and silently truncated a
    # too-long one -- the same silent-positional-shape-mismatch class that
    # already bit this handler twice (see the handler's own docstring
    # "Previous defects fixed here"). A future edit to d3's emission that
    # adds/removes a lineage field without updating this unpack in lockstep
    # must now fail loudly instead of a third time silently.
    # -------------------------------------------------------------------

    def test_too_few_args_raises_instead_of_silently_padding(self, tmp_path, monkeypatch):
        captured = self._capture(monkeypatch)

        with pytest.raises(ValueError, match="expects exactly 6"):
            ba_apply._dispatch_handoff_author_fork(
                ["state/handoffs/origin.md", "hnd-origin-abc123"], tmp_path
            )
        assert "params" not in captured

    def test_too_many_args_raises_instead_of_silently_truncating(self, tmp_path, monkeypatch):
        captured = self._capture(monkeypatch)

        with pytest.raises(ValueError, match="expects exactly 6"):
            ba_apply._dispatch_handoff_author_fork(
                ["", "", "sess-x", "", "", "state/handoffs/x.md", "unexpected-seventh"],
                tmp_path,
            )
        assert "params" not in captured


class TestDispatchHandoffSupersedePredecessor:
    """Unit-level coverage of `_dispatch_handoff_supersede_predecessor`
    against a stubbed `_invoke_op_in_process` -- isolates this handler's OWN
    param-shaping and fail-posture logic from the real op's behavior (which
    the end-to-end test below exercises separately)."""

    def test_passes_mode_supersede_and_matching_continued_into_and_exclude(self, tmp_path, monkeypatch):
        captured: dict[str, Any] = {}

        def _fake_invoke(op_name, params, repo_root):
            captured["op_name"] = op_name
            captured["params"] = params
            # The cycle relays the leg's own dict verbatim under
            # `transition`; the handler reads `superseded` off THAT, not off
            # the envelope, so a bare dict here would test a shape the engine
            # never returns.
            return {"exit_code": 0, "transition": {"superseded": True, "moved": True}}

        monkeypatch.setattr(ba_apply, "_invoke_op_in_process", _fake_invoke)
        _seed_claimed_predecessor(tmp_path)
        _seed_filled_successor(tmp_path / "state/handoffs/successor.md")

        result = ba_apply._dispatch_handoff_supersede_predecessor(
            ["state/handoffs/predecessor.md", "state/handoffs/successor.md", "state/handoffs/successor.md"],
            tmp_path,
        )

        # The live door (rewire history: test_housekeeping_is_the_one_job.py
        # :: _PERMITTED_DIRECT_IMPORTERS, canonical site). This asserted
        # `handoff.archive_transition` and the op's bare param shape until
        # 2026-09-02, pinning a call the engine had stopped making --
        # including an `exclude` the handler's own docstring records as no
        # longer reaching the op at all, since the live-children guard it fed
        # was deleted on 2026-08-28.
        assert captured["op_name"] == "housekeeping.cycle"
        assert captured["params"] == {
            # The corpus legs stay OFF: d6 runs inside `apply()`'s
            # transaction and its remit is ONE succession, not a fleet-wide
            # close pass landing on the operator's tree mid-`/handoff`.
            "close": False,
            "cap": 1,
            "transition": {
                "handoff_path": "state/handoffs/predecessor.md",
                "mode": "supersede",
                # `continued_into` stays repo-relative: it is frontmatter,
                # contractually repo-relative, and an absolute value there
                # would author a machine-specific edge.
                "continued_into": "state/handoffs/successor.md",
            },
        }
        assert result["result"]["superseded"] is True

    def test_superseded_false_raises_and_does_not_key_on_exit_code_zero(self, tmp_path, monkeypatch):
        """(c) part 1: a graceful-retain outcome (op returns exit_code:0,
        superseded:False -- e.g. an unrelated live child) must FAIL this
        directive, not silently succeed because rc looked clean."""

        def _fake_invoke(op_name, params, repo_root):
            return {
                "exit_code": 0,
                "transition": {
                    "superseded": False,
                    "retained": True,
                    "retain_reason": "unrelated live child",
                },
            }

        monkeypatch.setattr(ba_apply, "_invoke_op_in_process", _fake_invoke)
        _seed_claimed_predecessor(tmp_path)
        _seed_filled_successor(tmp_path / "state/handoffs/successor.md")

        with pytest.raises(RuntimeError, match="did not supersede"):
            ba_apply._dispatch_handoff_supersede_predecessor(
                ["state/handoffs/predecessor.md", "state/handoffs/successor.md", "state/handoffs/successor.md"],
                tmp_path,
            )

    def test_superseded_false_deletes_the_already_scaffolded_successor_file(self, tmp_path, monkeypatch):
        """(c) part 2: no successor file is left on disk. d1 (scaffold) runs
        BEFORE d6 in dependency order, so by the time this handler fires the
        successor already exists on disk -- a failed supersede must remove
        it rather than leaving a stranded, uncommitted file behind (apply_base
        performs no automatic rollback of its own)."""
        successor_rel = "state/handoffs/2026-07-27-successor.md"
        successor_abs = _render_real_scaffold(tmp_path / successor_rel)
        monkeypatch.setattr(ba_apply, "_successor_unfilled_reasons", lambda root, rel: [])

        def _fake_invoke(op_name, params, repo_root):
            # Wrap in the
            # real `transition` envelope so this exercises the superseded:False
            # scenario the test names, not the missing-key fallthrough.
            return {"exit_code": 0, "transition": {"superseded": False, "retained": True}}

        monkeypatch.setattr(ba_apply, "_invoke_op_in_process", _fake_invoke)
        # REQUIRED, not incidental: without a claimed predecessor this test
        # never reached the `superseded is False` path it names -- it stopped at
        # the DR-242 gate, whose own (then-)cleanup deleted the file and made
        # the assertions below pass for the wrong reason. That gate degrades
        # rather than raising as of 2026-08-03, which is what surfaced the
        # mis-seeded fixture.
        _seed_claimed_predecessor(tmp_path)

        assert successor_abs.exists()
        with pytest.raises(RuntimeError):
            ba_apply._dispatch_handoff_supersede_predecessor(
                ["state/handoffs/predecessor.md", successor_rel, successor_rel], tmp_path
            )
        assert not successor_abs.exists()

    def test_missing_successor_file_degrades_fill_owed_and_never_composes_the_op(
        self, tmp_path, monkeypatch
    ):
        """Fail closed: an absent successor is not filled, so d6 degrades
        before composing anything and does not raise."""
        calls: list[str] = []

        def _fake_invoke(op_name, params, repo_root):
            calls.append(op_name)
            return {"exit_code": 0, "transition": {"superseded": False}}

        monkeypatch.setattr(ba_apply, "_invoke_op_in_process", _fake_invoke)
        predecessor = _seed_claimed_predecessor(tmp_path)
        before = predecessor.read_bytes()

        result = ba_apply._dispatch_handoff_supersede_predecessor(
            ["state/handoffs/predecessor.md", "state/handoffs/nonexistent.md", "state/handoffs/nonexistent.md"],
            tmp_path,
        )

        assert calls == []
        assert result["result"] is None
        assert result["degraded"]["reason"] == "successor-fill-owed"
        assert result["degraded"]["continued_into"] == "state/handoffs/nonexistent.md"
        assert predecessor.read_bytes() == before

    def test_exception_from_invoke_op_still_deletes_scaffolded_successor_and_reraises(
        self, tmp_path, monkeypatch
    ):
        """(2026-07-27 review Finding 2) The cleanup-then-raise contract this
        handler's docstring promises ("Also removes the successor artifact
        ... before raising") must hold when `_invoke_op_in_process` itself
        raises -- not only when it returns a graceful `superseded: False`
        dict. Before this fix, an exception here propagated straight out,
        skipping the successor-cleanup entirely and stranding the
        already-scaffolded successor file on disk."""
        successor_rel = "state/handoffs/2026-07-27-successor-exc.md"
        successor_abs = _render_real_scaffold(tmp_path / successor_rel)
        monkeypatch.setattr(ba_apply, "_successor_unfilled_reasons", lambda root, rel: [])

        def _fake_invoke_raises(op_name, params, repo_root):
            raise RuntimeError("boom")

        monkeypatch.setattr(ba_apply, "_invoke_op_in_process", _fake_invoke_raises)
        _seed_claimed_predecessor(tmp_path)

        assert successor_abs.exists()
        with pytest.raises(RuntimeError, match="boom"):
            ba_apply._dispatch_handoff_supersede_predecessor(
                ["state/handoffs/predecessor.md", successor_rel, successor_rel], tmp_path
            )
        assert not successor_abs.exists()

    def test_refused_before_transition_ran_names_the_error_and_deletes_successor(
        self, tmp_path, monkeypatch
    ):
        # The
        # `exit_code != 0 and not result` refusal branch (reachable from
        # `housekeeping.cycle`'s own `{"exit_code": 1, ..., "transition": None}`
        # shape when the transition leg raises) had no direct test; every
        # other fake in this class returns `exit_code: 0` or a non-empty
        # `transition`.
        successor_rel = "state/handoffs/2026-07-27-successor-refused-precompose.md"
        successor_abs = _render_real_scaffold(tmp_path / successor_rel)
        monkeypatch.setattr(ba_apply, "_successor_unfilled_reasons", lambda root, rel: [])

        def _fake_invoke(op_name, params, repo_root):
            return {"exit_code": 1, "error": "boom", "transition": None}

        monkeypatch.setattr(ba_apply, "_invoke_op_in_process", _fake_invoke)
        _seed_claimed_predecessor(tmp_path)

        assert successor_abs.exists()
        with pytest.raises(RuntimeError, match="refused before the transition ran"):
            ba_apply._dispatch_handoff_supersede_predecessor(
                ["state/handoffs/predecessor.md", successor_rel, successor_rel], tmp_path
            )
        assert not successor_abs.exists()

    def test_never_claimed_predecessor_is_not_prefiltered_the_op_choke_point_owns_dr242(
        self, tmp_path, monkeypatch
    ):
        """The wrapper composes `housekeeping.cycle` for a never-claimed
        predecessor rather than refusing before dispatch: DR-242 is enforced by
        `handoff_archive_transition`'s `mode == "supersede"` choke point, and
        DR-242 Amendment A2 section 7.3 lets that op admit an apply-minted
        successor there. A wrapper-side pre-filter would shut that door.

        The op's own refusal (clause 3 failing) is pinned by
        `test_apply_minted_successor_attestation.py`, and the degrade that
        follows it by `test_apply_degrade_no_compensation.py`."""
        successor_rel = "state/handoffs/2026-07-28-successor-admitted.md"
        successor_abs = _seed_filled_successor(tmp_path / successor_rel)

        _write_artifact(tmp_path / "state/handoffs/predecessor.md", ["title: never claimed"])

        calls: list[tuple[str, dict[str, Any]]] = []

        def _fake_invoke(op_name, params, repo_root):
            calls.append((op_name, params))
            return {"exit_code": 0, "transition": {"superseded": True, "moved": True}}

        monkeypatch.setattr(ba_apply, "_invoke_op_in_process", _fake_invoke)

        result = ba_apply._dispatch_handoff_supersede_predecessor(
            ["state/handoffs/predecessor.md", successor_rel, successor_rel], tmp_path
        )

        assert [name for name, _ in calls] == ["housekeeping.cycle"]
        assert calls[0][1]["transition"] == {
            "handoff_path": "state/handoffs/predecessor.md",
            "mode": "supersede",
            "continued_into": successor_rel,
        }
        assert "degraded" not in result
        assert successor_abs.exists()


#: A predecessor whose FRONTMATTER carries no claim at all -- the exact
#: on-disk shape of the 2026-08-07 incident predecessor, which was claimed on
#: one branch (commit 11fe08d51 stamped `status: claimed`) while the tree sat
#: on another that never received that commit. Deliberately the SAME field set
#: `_PREDECESSOR_FM` carries minus the two claim fields, so a test pairing the
#: two isolates the claim and nothing else.
_UNCLAIMED_PREDECESSOR_FM = [
    "handoff_id: hnd-pred-1a2b4c",
    "status: open",
    "deployment_state: ready_to_fire",
    "title: Predecessor handoff",
    "created: 2026-07-27",
    "branch: work/test/2026-01-01",
    'predecessor: "none"',
    "category: infra",
    "summary: predecessor whose claim lives only in the durable ledger",
    "pickup_ready: true",
]


def _seed_ledger_handoff_claim(
    repo_root: Path,
    basename: str,
    session_id: str = "test-session",
    claimed_at: str = "2026-08-07T10:46:34Z",
) -> Path:
    """Seed the DURABLE handoff-claims ledger entry via the same
    `handoff_claim_dir` convention production writes and reads
    (`ops/fleet/_common`), never a hand-rolled path."""
    from coordinator_core.ops.fleet._common import handoff_claim_dir

    claim_dir = handoff_claim_dir(repo_root / ".git", Path(basename))
    claim_dir.mkdir(parents=True, exist_ok=True)
    (claim_dir / "session_id").write_text(session_id, encoding="utf-8")
    (claim_dir / "claimed_at").write_text(claimed_at, encoding="utf-8")
    return claim_dir


class TestSupersedeReconcilesClaimFromDurableLedger:
    """2026-08-07 break-class fix -- the ledger/frontmatter split brain.

    LIVE INCIDENT. The claim ledger lives under `.git/` (branch-independent,
    shared by every worktree); its frontmatter mirror is a TRACKED file, and
    therefore branch-dependent. A session claimed a baton on branch
    `two-tier-engine-root` (commit 11fe08d51); the tree was later on `main`,
    which never carried that commit. `brief()` resolved the predecessor FROM
    the ledger and armed d6; d6's DR-242 gate read the frontmatter half, found
    no claim, and degraded `predecessor-not-claimed-or-shipped`. The
    fully-worked baton was left advertising `pickup_ready: true`, and the
    manual `handoff-archive-transition supersede` route refused identically,
    leaving hand-editing frontmatter as the only remedy.

    The fix consults the ledger -- a durable, PREDECESSOR-SIDE claim record,
    emphatically not the successor-named-child evidence DR-242 § 2 forbids --
    and re-stamps the claim through the existing single writer before
    superseding. These tests pin BOTH halves: it reconciles when the ledger
    holds a claim, and it refuses exactly as before when it does not."""

    @staticmethod
    def _seed_repo(repo: Path, fm: list) -> Path:
        _init_repo(repo)
        predecessor = _write_artifact(repo / _PRED_REL, list(fm))
        _seed_filled_successor(repo / "state/handoffs/successor.md")
        _git(repo, "add", _PRED_REL, "state/handoffs/successor.md")
        _git(repo, "commit", "-m", "add predecessor and filled successor")
        return predecessor

    def test_ledger_claim_reconciles_frontmatter_and_the_op_is_composed(
        self, tmp_path, monkeypatch
    ):
        """The load-bearing assertion: an unclaimed-on-disk predecessor whose
        claim lives in the durable ledger reaches `handoff.archive_transition`
        (the op is composed, not skipped) AND its frontmatter is re-stamped
        from the ledger record -- session id and instant both, so the restored
        claim carries the real holder's provenance rather than a synthesised
        one."""
        repo = tmp_path / "repo"
        predecessor = self._seed_repo(repo, _UNCLAIMED_PREDECESSOR_FM)
        _seed_ledger_handoff_claim(
            repo, "predecessor.md", session_id="sid-real-holder", claimed_at="2026-08-07T10:46:34Z"
        )

        # Only the ARCHIVE transition is faked -- the claim re-stamp routes to
        # the real `handoff.transition` op, because "was the frontmatter
        # genuinely reconciled?" is precisely what this test asserts.
        calls: list = []
        real_invoke = ba_apply._invoke_op_in_process

        def _routed(op_name, params, repo_root):
            if op_name == "housekeeping.cycle" and params.get("transition"):
                calls.append(params["transition"])
                return {
                    "exit_code": 0,
                    "transition": {"superseded": True, "moved": True},
                }
            return real_invoke(op_name, params, repo_root)

        monkeypatch.setattr(ba_apply, "_invoke_op_in_process", _routed)

        result = ba_apply._dispatch_handoff_supersede_predecessor(
            [_PRED_REL, "state/handoffs/successor.md", "state/handoffs/successor.md"], repo
        )

        assert result.get("degraded") is None
        assert len(calls) == 1, "the supersede op must actually be composed"
        text = predecessor.read_text(encoding="utf-8")
        assert "status: claimed" in text
        assert "claimed_by: sid-real-holder" in text
        assert "2026-08-07T10:46:34Z" in text

    def test_no_ledger_record_leaves_the_dr242_refusal_verbatim(self, tmp_path, monkeypatch):
        """DR-242 is NOT weakened: with no ledger entry there is no independent
        evidence. The wrapper-level pre-filter that used to gate composing the
        op on `reconciled` was itself the coordinator-content-repo defect (see
        `_dispatch_handoff_supersede_predecessor`'s own "reconciled is
        deliberately NOT branched on any more" comment) -- the op IS still
        composed, and it is `handoff.archive_transition`'s own choke point
        (`mode == "supersede"`) that refuses. The predecessor is left
        byte-identical and the degrade reason is unchanged."""
        repo = tmp_path / "repo"
        predecessor = self._seed_repo(repo, _UNCLAIMED_PREDECESSOR_FM)
        before = predecessor.read_text(encoding="utf-8")

        calls: list = []

        def _fake_invoke(op_name, params, repo_root):
            calls.append(op_name)
            return {
                "exit_code": 0,
                "transition": {
                    "superseded": False,
                    "choke_point_refusal": True,
                    "error": (
                        f"mode='supersede' refused: {_PRED_REL} was never "
                        "claimed or shipped (DR-242: a successor-named child "
                        "is not evidence of succession; nothing to supersede)"
                    ),
                },
            }

        monkeypatch.setattr(ba_apply, "_invoke_op_in_process", _fake_invoke)

        result = ba_apply._dispatch_handoff_supersede_predecessor(
            [_PRED_REL, "state/handoffs/successor.md", "state/handoffs/successor.md"], repo
        )

        assert calls == ["housekeeping.cycle"]
        assert result["degraded"]["reason"] == "predecessor-not-claimed-or-shipped"
        assert predecessor.read_text(encoding="utf-8") == before

    def test_ledger_claim_restamp_validation_rejection_is_distinguished(
        self, tmp_path, monkeypatch
    ):
        """C4 (2026-08-13) -- a predecessor WAS claimed (the durable ledger
        holds the record) but the frontmatter re-stamp is refused by schema
        validation. This is NOT the never-claimed case: the degrade reason
        must name the validation rejection and carry the op's own `error`
        text, never the generic `predecessor-not-claimed-or-shipped` (that
        reason is reserved for a genuinely absent ledger record -- see the
        sibling test above and `test_legacy_pid_only_claim_dir_is_not_
        evidence` below, both of which still pin the unchanged value). The
        run itself is unaffected: no raise, still degraded, `exit_code`
        still whatever `apply()`'s own success posture yields for a
        degraded-but-not-partial directive."""
        repo = tmp_path / "repo"
        predecessor = self._seed_repo(repo, _UNCLAIMED_PREDECESSOR_FM)
        _seed_ledger_handoff_claim(
            repo, "predecessor.md", session_id="sid-real-holder", claimed_at="2026-08-07T10:46:34Z"
        )
        before = predecessor.read_text(encoding="utf-8")

        calls: list = []

        def _fake_invoke(op_name, params, repo_root):
            calls.append(op_name)
            return {
                "exit_code": 1,
                "error": "summary exceeds the frontmatter cap",
            }

        monkeypatch.setattr(ba_apply, "_invoke_op_in_process", _fake_invoke)

        result = ba_apply._dispatch_handoff_supersede_predecessor(
            [_PRED_REL, "state/handoffs/successor.md", "state/handoffs/successor.md"], repo
        )

        assert calls == ["handoff.transition"]
        assert (
            result["degraded"]["reason"]
            == "predecessor-claim-restamp-validation-rejected"
        )
        assert result["degraded"]["error"] == "summary exceeds the frontmatter cap"
        assert predecessor.read_text(encoding="utf-8") == before

    def test_legacy_pid_only_claim_dir_is_not_evidence(self, tmp_path, monkeypatch):
        """A claim dir carrying no `session_id` (the legacy pid-only residual)
        names no holder, so `_ledger_claim_record` reports no record and
        `handoff.transition` verb="claim" is never reached. Treated as no
        evidence -- same as the no-ledger-record case above, the op is still
        composed and it is the choke point that refuses; nothing is written."""
        repo = tmp_path / "repo"
        predecessor = self._seed_repo(repo, _UNCLAIMED_PREDECESSOR_FM)
        claim_dir = _seed_ledger_handoff_claim(repo, "predecessor.md")
        (claim_dir / "session_id").unlink()
        before = predecessor.read_text(encoding="utf-8")

        calls: list = []

        def _fake_invoke(op_name, params, repo_root):
            calls.append(op_name)
            return {
                "exit_code": 0,
                "transition": {
                    "superseded": False,
                    "choke_point_refusal": True,
                    "error": (
                        f"mode='supersede' refused: {_PRED_REL} was never "
                        "claimed or shipped (DR-242: a successor-named child "
                        "is not evidence of succession; nothing to supersede)"
                    ),
                },
            }

        monkeypatch.setattr(ba_apply, "_invoke_op_in_process", _fake_invoke)

        result = ba_apply._dispatch_handoff_supersede_predecessor(
            [_PRED_REL, "state/handoffs/successor.md", "state/handoffs/successor.md"], repo
        )

        assert calls == ["housekeeping.cycle"]
        assert result["degraded"]["reason"] == "predecessor-not-claimed-or-shipped"
        assert predecessor.read_text(encoding="utf-8") == before

    def test_apply_end_to_end_leaves_no_pickup_ready_predecessor_behind(
        self, tmp_path, monkeypatch
    ):
        """THE INVARIANT, through the whole `apply()` transaction against the
        REAL `handoff.archive_transition` op: after a successful execution
        handoff over a genuinely-claimed predecessor, that predecessor is
        `continued` + `continued_into: <successor>` and d6 does NOT degrade --
        never left re-advertising itself for a peer session to claim and redo."""
        harness = _ReplayHarness(
            tmp_path, monkeypatch, predecessor_fm=_UNCLAIMED_PREDECESSOR_FM
        )
        _seed_ledger_handoff_claim(harness.repo, "predecessor.md", session_id="sid-real-holder")

        exit_code, report = harness.run()

        assert exit_code == ba_apply.APPLY_EXIT_OK, report
        assert report["degraded"] == [], report["degraded"]
        assert "d6" in report["landed"]
        text = harness.predecessor_text()
        assert "deployment_state: continued" in text
        assert harness.continued_into()
        assert harness.archived_predecessor() is not None

    def test_succession_edge_is_posix_separated_on_every_platform(
        self, tmp_path, monkeypatch
    ):
        """2026-08-07 Windows-first-class fix, found alongside the incident:
        `continued_into` is TRACKED FRONTMATTER read by consumers (and by peer
        platforms in a fleet whose settings home is synced with a Mac) as a
        posix path. `str(Path("state") / "handoffs" / ...)` rendered
        `state\\handoffs\\...` on Windows, authoring a succession edge nothing
        downstream resolves -- a stranded predecessor wearing a different
        disguise. Asserts the whole computed path family, not just the edge."""
        harness = _ReplayHarness(tmp_path, monkeypatch)
        decision = ba.brief("handoff", _PRED_REL, repo_root=harness.repo).decision_object
        output_path = decision["artifact"]["lineage"]["output_path"]
        assert "\\" not in output_path, output_path
        for directive in decision["directives"]:
            for arg in directive["args"]:
                assert "\\" not in arg, (directive["id"], arg)

        exit_code, report = harness.run()
        assert exit_code == ba_apply.APPLY_EXIT_OK, report
        edge = harness.continued_into()
        assert edge and "\\" not in edge, edge


class TestHandoffSupersedePredecessorEndToEnd:
    """(a) + (b), end to end against the REAL `handoff.archive_transition`
    op (registered via apply.py's own top-of-module import) and a real git
    repo -- not a mock. Proves the full transaction: predecessor stamped
    `continued`/`continued_into` AND archived (git mv'd out of
    state/handoffs/), all from ONE `apply()` call minting the successor."""

    def _init_repo(self, repo: Path) -> None:
        _init_repo(repo)

    def test_continuation_supersedes_and_archives_predecessor_in_one_transaction(self, tmp_path, monkeypatch):
        for key in ("COORDINATOR_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "MUSE_SESSION_ID"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setattr(ba, "resolve_operator_config", lambda: dict(_FAKE_OPERATOR_CONFIG))

        repo = tmp_path / "repo"
        self._init_repo(repo)

        predecessor = _write_artifact(
            repo / "state" / "handoffs" / "predecessor.md",
            [
                "handoff_id: hnd-pred-1a2b4c",
                "deployment_state: in_flight",
                "title: Predecessor handoff",
                "created: 2026-07-27",
                "branch: work/test/2026-01-01",
                'predecessor: "none"',
                "category: infra",
                "summary: predecessor handoff for the d6 end-to-end test",
                "claimed_at: 2026-07-27T09:00:00Z",
                "claimed_by: test-session",
            ],
        )
        _git(repo, "add", "state/handoffs/predecessor.md")
        _git(repo, "commit", "-m", "add predecessor")

        successor_rel = "state/handoffs/successor.md"
        successor_abs = repo / successor_rel
        successor_abs.parent.mkdir(parents=True, exist_ok=True)
        successor_abs.write_text("scaffolded-by-d1\n", encoding="utf-8")

        result = ba_apply._dispatch_handoff_supersede_predecessor(
            ["state/handoffs/predecessor.md", successor_rel, successor_rel], repo
        )

        assert result["result"]["superseded"] is True
        assert result["result"]["moved"] is True

        # Archived: no longer in state/handoffs/.
        assert not predecessor.exists()

        # Landed under archive/handoffs/<YYYY-MM>/ with the supersede stamp.
        archive_root = repo / "archive" / "handoffs"
        archived_files = list(archive_root.rglob("predecessor.md"))
        assert archived_files, f"expected predecessor.md archived under {archive_root}"
        archived_text = archived_files[0].read_text(encoding="utf-8")
        assert "deployment_state: continued" in archived_text
        assert "continued_into:" in archived_text
        assert successor_rel in archived_text

    def test_predecessor_already_archived_by_boot_sweep_is_stamped_in_place(
        self, tmp_path, monkeypatch
    ):
        """2026-07-28 d6-archived-predecessor fix: the NORMAL `/handoff` shape
        is that the session boot sweep already archived the predecessor
        BEFORE d6 ever runs -- `predecessor_path` names an archive/handoffs/
        path from the start, not a state/handoffs/ one. Before the fix this
        was a hard usage-error refusal inside `handoff.archive_transition`
        (`handoff_path escapes state/handoffs/`); the fix teaches that op to
        stamp an already-archived target IN PLACE instead. This proves the
        full `_dispatch_handoff_supersede_predecessor` composition against a
        `predecessor_path` that already lives under archive/handoffs/."""
        for key in ("COORDINATOR_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "MUSE_SESSION_ID"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setattr(ba, "resolve_operator_config", lambda: dict(_FAKE_OPERATOR_CONFIG))

        repo = tmp_path / "repo"
        self._init_repo(repo)

        archived_rel = "archive/handoffs/2026-07/predecessor.md"
        predecessor = _write_artifact(
            repo / archived_rel,
            [
                "handoff_id: hnd-pred-archived-1a2b4d",
                # Shipped-but-unmirrored: `deployment_state: shipped` on disk is
                # terminal and refused by the supersede choke point.
                "deployment_state: in_flight",
                "shipped_in: deadbeef",
                "title: Already-archived predecessor",
                "created: 2026-07-20",
                "branch: work/test/2026-01-01",
                'predecessor: "none"',
                "category: infra",
                "summary: predecessor archived by the boot sweep before d6 runs",
                "claimed_at: 2026-07-20T09:00:00Z",
                "claimed_by: test-session",
            ],
        )
        _git(repo, "add", archived_rel)
        _git(repo, "commit", "-m", "boot sweep: archive predecessor")

        successor_rel = "state/handoffs/successor.md"
        successor_abs = repo / successor_rel
        successor_abs.parent.mkdir(parents=True, exist_ok=True)
        successor_abs.write_text("scaffolded-by-d1\n", encoding="utf-8")

        result = ba_apply._dispatch_handoff_supersede_predecessor(
            [archived_rel, successor_rel, successor_rel], repo
        )

        assert result["result"]["superseded"] is True, result
        assert result["result"]["moved"] is False, result

        # Stamped in place -- still at the SAME archive path, never moved.
        assert predecessor.exists()
        archived_text = predecessor.read_text(encoding="utf-8")
        assert "deployment_state: continued" in archived_text
        assert "continued_into:" in archived_text
        assert successor_rel in archived_text
        # The successor scaffold (d1's own work) is untouched by this directive.
        assert successor_abs.read_text(encoding="utf-8") == "scaffolded-by-d1\n"

    def test_fork_path_leaves_origin_completely_untouched(self, tmp_path, monkeypatch):
        """(b): the fork path never calls `_dispatch_handoff_supersede_predecessor`
        at all -- brief()'s own directive emission for kind=="spinoff" never
        includes "handoff.supersede_predecessor" (see
        TestD6EmissionDiscriminator.test_d6_not_emitted_for_spinoff_fork_kind).
        This test pins the disk-level consequence: the origin handoff a
        spinoff forks from is byte-identical before and after `brief()`+the
        directive set is computed for kind="spinoff"."""
        for key in ("COORDINATOR_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "MUSE_SESSION_ID"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setattr(ba, "resolve_operator_config", lambda: dict(_FAKE_OPERATOR_CONFIG))

        repo = tmp_path / "repo"
        self._init_repo(repo)

        origin = _write_artifact(
            repo / "state" / "handoffs" / "origin.md",
            ["deliverable_id: DEL-2", "handoff_id: hnd-2-1a2b3d"],
        )
        _git(repo, "add", "state/handoffs/origin.md")
        _git(repo, "commit", "-m", "add origin")
        before = origin.read_text(encoding="utf-8")

        decision = ba.brief("spinoff", str(origin), repo_root=repo).decision_object
        clis = {d["cli"] for d in decision["directives"]}
        assert "handoff.supersede_predecessor" not in clis

        after = origin.read_text(encoding="utf-8")
        assert before == after



# ---------------------------------------------------------------------------
# 2026-07-29 finding: a partially-applied run (d1 scaffolds, a LATER
# directive fails) used to leave the scaffold on disk still carrying its
# untouched placeholder title/handoff_id while ADVERTISING pickup_ready:
# true. A first fix (`_degrade_placeholder_scaffold_after_partial_failure`,
# retired by this same change) flipped `pickup_ready` to `false` but left
# the empty file behind forever -- one per failed run, since a re-run
# computes a FRESH `_compute_fresh_output_path` path rather than reusing a
# prior failed run's. This suite now covers the compensating-action seam
# (`apply_base.execute_directives`'s optional `compensators` parameter) and
# baton_assemble's own `_compensate_d1_scaffold`, which deletes the orphaned
# scaffold outright rather than merely flagging it.
# ---------------------------------------------------------------------------


def _render_real_scaffold(
    path: Path,
    *,
    doc_type: str = "handoff",
    title: str | None = None,
    predecessor: str | None = None,
    predecessor_id: str | None = None,
    deliverable_id: str | None = None,
    handoff_id: str = "hnd-fixture-000000",
    branch: str = "work/test/2026-01-01",
    body: str | None = None,
) -> Path:
    """Writes a scaffold byte-identically to what `coordinator-doc-new --out`
    would have written, by calling the generator's OWN scaffolder.

    Load-bearing, not fixture polish: `_is_pristine_generator_scaffold` (the
    Chunk B predicate) answers "does this file carry operator content beyond
    what the generator produced" by re-rendering the generator's template and
    comparing bytes. A hand-rolled approximation of a scaffold is, correctly,
    NOT pristine -- so a fixture that approximates one cannot exercise the
    delete branch at all. Passing `body` substitutes operator prose for the
    generator's section skeleton, which is what a preserved (non-pristine)
    scaffold looks like.
    """
    module = ba_apply._load_doc_new_module()
    kwargs: dict[str, Any] = {
        "title": title
        or (
            "PLACEHOLDER — replace with one-line handoff title"
            if doc_type == "handoff"
            else "PLACEHOLDER — replace with one-line spinoff title"
        ),
        "branch": branch,
        "deliverable_id": deliverable_id,
        "initiative": None,
        "handoff_id": handoff_id,
        "predecessor_id": predecessor_id,
        "category": None,
    }
    if doc_type == "handoff":
        kwargs["predecessor"] = predecessor
        content = module._scaffold_handoff(**kwargs)
    else:
        content = module._scaffold_spinoff(**kwargs)
    if body is not None:
        split = content.split("---\n", 2)
        content = f"---\n{split[1]}---\n\n{body}"
    if not content.endswith("\n"):
        content += "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _write_placeholder_scaffold(path: Path) -> None:
    _render_real_scaffold(path)


def _seed_filled_successor(path: Path) -> Path:
    """A successor that passes `_unfilled_scaffold_reasons`: real title,
    summary and body, so d6's fill gate lets the supersede compose."""
    _render_real_scaffold(
        path,
        title="Filled successor title",
        body="## What Was Accomplished\n\nReal operator prose.\n",
    )
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            "PLACEHOLDER — replace with one-line session summary (≤140 chars)",
            "a real one-line session summary",
        ),
        encoding="utf-8",
    )
    assert ba_apply._unfilled_scaffold_reasons(path.parent, path.name) == []
    return path


class TestCompensateD1Scaffold:
    """Unit tests for `_compensate_d1_scaffold` in isolation -- the
    compensator function itself, called directly with a synthetic
    directive dict, mirroring the shape `apply_base.execute_directives`
    would pass it."""

    def _d1_directive(self, out_path: str, doc_type: str = "handoff") -> dict:
        """Mirrors `_build_directives`'s own d1 arg shape: `--type` is what tells
        the compensator WHICH scaffolder to re-render through, so a directive
        without it is not a d1 this compensator can reason about."""
        return {
            "id": "d1",
            "cli": "coordinator-doc-new",
            "args": [f"--type={doc_type}", f"--out={out_path}"],
        }

    def test_deletes_an_untouched_placeholder_scaffold(self, tmp_path):
        rel = "state/handoffs/2026-07-29-fresh.md"
        _write_placeholder_scaffold(tmp_path / rel)

        ba_apply._compensate_d1_scaffold(self._d1_directive(rel), tmp_path, None)

        assert not (tmp_path / rel).exists()

    def test_deletes_a_titled_but_otherwise_untouched_scaffold(self, tmp_path):
        """The Chunk B correction, stated as a test. This case USED to survive:
        the retired predicate keyed on `coordinator-doc-new`'s no-`--title`
        template defaults, so supplying `--title` alone flipped the scaffold to
        "operator-customized" even when the operator had written nothing at all.
        A title is not content."""
        rel = "state/handoffs/2026-07-29-real-title.md"
        target = _render_real_scaffold(tmp_path / rel, title="a real, populated title")

        ba_apply._compensate_d1_scaffold(self._d1_directive(rel), tmp_path, None)

        assert not target.exists()

    def test_leaves_a_scaffold_carrying_operator_body_content_alone(self, tmp_path):
        """The half that must NOT change: anything the generator did not write
        is operator work, and deleting it is the unrecoverable direction."""
        rel = "state/handoffs/2026-07-29-real-body.md"
        target = _render_real_scaffold(
            tmp_path / rel,
            title="a real, populated title",
            body="## What Was Accomplished\n\nReal operator prose.\n",
        )

        ba_apply._compensate_d1_scaffold(self._d1_directive(rel), tmp_path, None)

        assert target.exists()
        assert "Real operator prose." in target.read_text(encoding="utf-8")

    def test_a_single_edited_frontmatter_field_is_enough_to_preserve(self, tmp_path):
        """The predicate is byte-exact against the re-render, not a
        body-only diff: replacing the placeholder `summary` -- a field the
        generator emits from its own constant, not from a parameter -- is
        operator content."""
        rel = "state/handoffs/2026-07-29-edited-summary.md"
        target = _render_real_scaffold(tmp_path / rel)
        target.write_text(
            target.read_text(encoding="utf-8").replace(
                "PLACEHOLDER — replace with one-line session summary (≤140 chars)",
                "a real summary the operator wrote",
            ),
            encoding="utf-8",
        )

        ba_apply._compensate_d1_scaffold(self._d1_directive(rel), tmp_path, None)

        assert target.exists()

    def test_a_spinoff_scaffold_is_re_rendered_through_the_spinoff_scaffolder(
        self, tmp_path
    ):
        """`--type` selects the scaffolder, so kind=spinoff's own template is
        compared against `_scaffold_spinoff`, not the handoff one."""
        rel = "state/handoffs/2026-07-29-fork.md"
        pristine = _render_real_scaffold(tmp_path / rel, doc_type="spinoff")

        ba_apply._compensate_d1_scaffold(
            self._d1_directive(rel, doc_type="spinoff"), tmp_path, None
        )
        assert not pristine.exists()

        edited = _render_real_scaffold(
            tmp_path / rel, doc_type="spinoff", body="## What this covers\n\nMine.\n"
        )
        ba_apply._compensate_d1_scaffold(
            self._d1_directive(rel, doc_type="spinoff"), tmp_path, None
        )
        assert edited.exists()

    def test_an_unreadable_file_declines_to_delete(self, tmp_path, monkeypatch):
        """AC-2: uncertainty fails SAFE. An I/O error reading the candidate is
        not evidence the file is disposable."""
        rel = "state/handoffs/2026-07-29-unreadable.md"
        target = _render_real_scaffold(tmp_path / rel)

        def _boom(*a, **k):
            raise OSError("permission denied")

        monkeypatch.setattr(Path, "read_text", _boom)
        ba_apply._compensate_d1_scaffold(self._d1_directive(rel), tmp_path, None)

        monkeypatch.undo()
        assert target.exists()

    def test_an_unavailable_generator_declines_to_delete(self, tmp_path, monkeypatch):
        """AC-2: the other uncertainty axis -- `agent_klabauter_bin` unresolvable (a
        corrupt settings-home fails `resolve_operator_config()` loud). Without
        the generator there is no re-render to compare against, so there is no
        proof the file is disposable."""
        rel = "state/handoffs/2026-07-29-no-generator.md"
        target = _render_real_scaffold(tmp_path / rel)
        # The loaded-module cache is process-wide, so it has to be emptied for
        # the duration of this test or the resolution below is never consulted.
        monkeypatch.setattr(ba_apply, "_DOC_NEW_MODULE", {})
        monkeypatch.setattr(
            ba_apply, "_resolve_agent_klabauter_bin", lambda: tmp_path / "does-not-exist"
        )

        ba_apply._compensate_d1_scaffold(self._d1_directive(rel), tmp_path, None)

        assert target.exists()

    def test_an_unexpected_predicate_failure_declines_and_emits_advisory(
        self, tmp_path, monkeypatch, capsys
    ):
        """2026-07-30 (review: code-reviewer, Finding 2). A genuine bug in the
        predicate itself -- here simulated as an `AttributeError` out of
        `_render_pristine_scaffold` -- must be indistinguishable from a
        legitimate decline in NEITHER direction it matters: it still declines
        to delete (fail-safe direction unchanged), but unlike an expected
        refusal (`SystemExit`, generator-unavailable) it is no longer silent --
        it is surfaced on stderr so a silently-growing orphan count is
        diagnosable."""
        rel = "state/handoffs/2026-07-29-predicate-bug.md"
        target = _render_real_scaffold(tmp_path / rel)

        def _boom(*a, **k):
            raise AttributeError("simulated signature/field drift")

        monkeypatch.setattr(ba_apply, "_render_pristine_scaffold", _boom)

        ba_apply._compensate_d1_scaffold(self._d1_directive(rel), tmp_path, None)

        assert target.exists()
        stderr = capsys.readouterr().err
        assert "_is_pristine_generator_scaffold declined" in stderr
        assert str(target) in stderr
        assert "AttributeError" in stderr
        assert "simulated signature/field drift" in stderr

    def test_an_unknown_doc_type_declines_to_delete(self, tmp_path):
        """`_GENERATOR_SCAFFOLDERS` is a closed table; a doc_type outside it has
        no re-render path and therefore no deletion warrant."""
        rel = "state/handoffs/2026-07-29-odd-type.md"
        target = _render_real_scaffold(tmp_path / rel)

        ba_apply._compensate_d1_scaffold(
            self._d1_directive(rel, doc_type="recovery"), tmp_path, None
        )

        assert target.exists()

    def test_missing_type_flag_is_a_silent_noop(self, tmp_path):
        rel = "state/handoffs/2026-07-29-no-type.md"
        target = _render_real_scaffold(tmp_path / rel)

        ba_apply._compensate_d1_scaffold(
            {"id": "d1", "cli": "coordinator-doc-new", "args": [f"--out={rel}"]},
            tmp_path,
            None,
        )

        assert target.exists()

    def test_missing_file_is_a_silent_noop(self, tmp_path):
        # Must not raise -- best-effort cleanup over an already-failed run.
        ba_apply._compensate_d1_scaffold(
            self._d1_directive("state/handoffs/does-not-exist.md"), tmp_path, None
        )

    def test_missing_out_flag_is_a_silent_noop(self, tmp_path):
        ba_apply._compensate_d1_scaffold(
            {"id": "d1", "cli": "coordinator-doc-new", "args": []}, tmp_path, None
        )


class TestD1CompensatorEndToEnd:
    """End-to-end: `apply()` composes `_execute_directives`, which wires
    `_D1_COMPENSATORS` into `apply_base.execute_directives`'s `compensators`
    seam. These tests drive real directive dispatch (monkeypatched CLI
    handlers standing in for the actual `coordinator-doc-new`/subprocess
    calls) through `apply()` itself, proving the wiring end-to-end rather
    than the compensator function in isolation."""

    def _fake_brief_with_directives(self, rel: str, directives: list[dict]):
        # `session_id` mirrors brief()'s real signature — apply() forwards the id
        # it resolved, since brief()'s handoff self-resolution cannot see the
        # ContextVar binding apply() makes.
        def _fake_brief(kind, artifact_path, *, decisions=None, repo_root=None,
                        title=None, session_id=None):
            class _FakeBriefResult:
                decision_object = {
                    "directives": directives,
                    "judgment_points": [],
                    "artifact": {"path": rel, "lineage": {"output_path": rel}},
                }

            return _FakeBriefResult()

        return _fake_brief

    def test_partial_mutation_deletes_d1_scaffold_and_reports_compensation(
        self, tmp_path, monkeypatch
    ):
        _init_repo(tmp_path)
        rel = "state/handoffs/2026-07-29-partial.md"

        def _fake_d1(args, repo_root):
            _write_placeholder_scaffold(repo_root / rel)
            return {"cli": "coordinator-doc-new", "args": args}

        def _fake_failing_lint(args, repo_root):
            raise RuntimeError("boom")

        monkeypatch.setitem(ba_apply._CLI_DISPATCH, "coordinator-doc-new", _fake_d1)
        monkeypatch.setitem(ba_apply._CLI_DISPATCH, "lint-frontmatter", _fake_failing_lint)
        monkeypatch.setattr(
            ba,
            "brief",
            self._fake_brief_with_directives(
                rel,
                [
                    {
                        "id": "d1",
                        "cli": "coordinator-doc-new",
                        "args": ["--type=handoff", f"--out={rel}"],
                        "already_satisfied": False,
                    },
                    {
                        "id": "d2",
                        "cli": "lint-frontmatter",
                        "args": [],
                        "already_satisfied": False,
                        "depends_on": ["d1"],
                    },
                ],
            ),
        )

        exit_code, report = ba_apply.apply(
            "handoff", rel, session_id="test-session", repo_root=tmp_path
        )

        assert exit_code == ba_apply.apply_base.APPLY_EXIT_PARTIAL_MUTATION
        assert not (tmp_path / rel).exists()
        assert report["compensation"] == [
            {"directive_id": "d1", "attempted": True, "succeeded": True}
        ]
        # the original failure signal is unchanged/unmasked
        assert report["failed_directive"] == "d2"

    def test_partial_mutation_leaves_customised_scaffold_and_still_reports_compensation(
        self, tmp_path, monkeypatch
    ):
        """The compensator runs (nothing masks the seam firing) but its own
        guard leaves a scaffold carrying real operator content on disk --
        `succeeded` stays True (no exception), the file survives. The scaffold
        here is generator output with an EDITED BODY: `--title` alone no longer
        earns preservation (see
        `TestCompensateD1Scaffold::test_deletes_a_titled_but_otherwise_untouched_scaffold`)."""
        _init_repo(tmp_path)
        rel = "state/handoffs/2026-07-29-customised.md"

        def _fake_d1(args, repo_root):
            _render_real_scaffold(
                repo_root / rel,
                title="a real, populated title",
                body="## What Was Accomplished\n\nReal operator prose.\n",
            )
            return {"cli": "coordinator-doc-new", "args": args}

        def _fake_failing_lint(args, repo_root):
            raise RuntimeError("boom")

        monkeypatch.setitem(ba_apply._CLI_DISPATCH, "coordinator-doc-new", _fake_d1)
        monkeypatch.setitem(ba_apply._CLI_DISPATCH, "lint-frontmatter", _fake_failing_lint)
        monkeypatch.setattr(
            ba,
            "brief",
            self._fake_brief_with_directives(
                rel,
                [
                    {
                        "id": "d1",
                        "cli": "coordinator-doc-new",
                        "args": ["--type=handoff", f"--out={rel}"],
                        "already_satisfied": False,
                    },
                    {
                        "id": "d2",
                        "cli": "lint-frontmatter",
                        "args": [],
                        "already_satisfied": False,
                        "depends_on": ["d1"],
                    },
                ],
            ),
        )

        exit_code, report = ba_apply.apply(
            "handoff", rel, session_id="test-session", repo_root=tmp_path
        )

        assert exit_code == ba_apply.apply_base.APPLY_EXIT_PARTIAL_MUTATION
        assert (tmp_path / rel).exists()
        assert report["compensation"] == [
            {"directive_id": "d1", "attempted": True, "succeeded": True}
        ]

    def test_no_compensation_key_when_d1_never_landed(self, tmp_path, monkeypatch):
        """d1 itself is the directive that failed -- nothing landed, so
        there is nothing to compensate and the compensation pass is a
        no-op list (the key is still present once compensators are
        supplied, but empty)."""
        _init_repo(tmp_path)
        rel = "state/handoffs/x.md"

        def _fake_failing_d1(args, repo_root):
            raise RuntimeError("d1 failed")

        monkeypatch.setitem(ba_apply._CLI_DISPATCH, "coordinator-doc-new", _fake_failing_d1)
        monkeypatch.setattr(
            ba,
            "brief",
            self._fake_brief_with_directives(
                rel,
                [
                    {
                        "id": "d1",
                        "cli": "coordinator-doc-new",
                        "args": ["--type=handoff", f"--out={rel}"],
                        "already_satisfied": False,
                    },
                ],
            ),
        )

        exit_code, report = ba_apply.apply(
            "handoff", rel, session_id="test-session", repo_root=tmp_path
        )

        assert exit_code == ba_apply.apply_base.APPLY_EXIT_PARTIAL_MUTATION
        assert report["compensation"] == []

    def test_no_compensation_key_on_a_clean_run(self, tmp_path, monkeypatch):
        _init_repo(tmp_path)
        rel = "state/handoffs/ok.md"

        def _fake_d1(args, repo_root):
            target = repo_root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("---\ntitle: ok\n---\n\nBody.\n", encoding="utf-8")
            return {"cli": "coordinator-doc-new", "args": args}

        monkeypatch.setitem(ba_apply._CLI_DISPATCH, "coordinator-doc-new", _fake_d1)
        monkeypatch.setattr(
            ba,
            "brief",
            self._fake_brief_with_directives(
                rel,
                [
                    {
                        "id": "d1",
                        "cli": "coordinator-doc-new",
                        "args": ["--type=handoff", f"--out={rel}"],
                        "already_satisfied": False,
                    },
                ],
            ),
        )

        exit_code, report = ba_apply.apply(
            "handoff", rel, session_id="test-session", repo_root=tmp_path
        )

        assert exit_code == ba_apply.apply_base.APPLY_EXIT_OK
        assert "compensation" not in report

    def test_raising_compensator_is_recorded_and_does_not_mask_original_error(
        self, tmp_path, monkeypatch
    ):
        _init_repo(tmp_path)
        rel = "state/handoffs/2026-07-29-compensator-raises.md"

        def _fake_d1(args, repo_root):
            return {"cli": "coordinator-doc-new", "args": args}

        def _fake_failing_lint(args, repo_root):
            raise RuntimeError("d2 boom")

        def _raising_compensator(directive, repo_root, detail):
            raise OSError("compensator boom")

        monkeypatch.setitem(ba_apply._CLI_DISPATCH, "coordinator-doc-new", _fake_d1)
        monkeypatch.setitem(ba_apply._CLI_DISPATCH, "lint-frontmatter", _fake_failing_lint)
        monkeypatch.setitem(ba_apply._D1_COMPENSATORS, "d1", _raising_compensator)
        monkeypatch.setattr(
            ba,
            "brief",
            self._fake_brief_with_directives(
                rel,
                [
                    {
                        "id": "d1",
                        "cli": "coordinator-doc-new",
                        "args": ["--type=handoff", f"--out={rel}"],
                        "already_satisfied": False,
                    },
                    {
                        "id": "d2",
                        "cli": "lint-frontmatter",
                        "args": [],
                        "already_satisfied": False,
                        "depends_on": ["d1"],
                    },
                ],
            ),
        )

        exit_code, report = ba_apply.apply(
            "handoff", rel, session_id="test-session", repo_root=tmp_path
        )

        assert exit_code == ba_apply.apply_base.APPLY_EXIT_PARTIAL_MUTATION
        assert report["error"] == "d2 boom"
        assert report["failed_directive"] == "d2"
        assert report["compensation"] == [
            {"directive_id": "d1", "attempted": True, "succeeded": False, "error": "compensator boom"}
        ]


class TestD1PredecessorThreading:
    """The PULL side of the succession edge: d1 must stamp the resolved
    predecessor ONTO the successor it scaffolds.

    d6 (TestD6EmissionDiscriminator above) covers the push side -- stamping
    `continued_into` onto the predecessor. Until 2026-07-29 only that half
    existed: `resolve_lineage` resolved `predecessor`/`predecessor_id`
    correctly and `_build_directives` dropped both, so every continuation
    baton this engine minted fell through to `coordinator-doc-new`'s
    hardcoded `predecessor: none` and an operator had to hand-supply the id
    the engine had already computed. These tests exist so that regression is
    caught at the directive layer rather than in a live handoff.
    """

    def _d1_predecessor_args(self, decision):
        d1 = next(d for d in decision["directives"] if d["id"] == "d1")
        return [a for a in d1["args"] if a.startswith("--predecessor")]

    def test_continuation_threads_both_predecessor_flags(self, tmp_path):
        """`lineage["predecessor"]` (kind="handoff", own_handoff_id branch)
        carries `artifact_path` VERBATIM -- absolute in this fixture, since
        `_write_artifact` returns an absolute `tmp_path`-rooted `Path` (see
        TestHandoffInputBecomesItsOwnPredecessor above). d1's own
        `--predecessor=` flag must NOT thread that absolute value verbatim,
        though: `_repo_relative_posix` renders it repo-relative first, since
        the `predecessor:` FRONTMATTER field is contractually repo-relative
        (schema_validate.py Rule C2-1b / dag.py's resolve_target) -- an
        absolute value would author an unwalkable, machine-specific edge."""
        predecessor = _write_artifact(
            tmp_path / "state" / "handoffs" / "predecessor.md",
            ["handoff_id: hnd-pred-1a2b4c"],
        )
        decision = ba.brief(
            "handoff", str(predecessor), repo_root=tmp_path
        ).decision_object
        args = self._d1_predecessor_args(decision)
        assert "--predecessor=state/handoffs/predecessor.md" in args
        assert "--predecessor-id=hnd-pred-1a2b4c" in args

    def test_archived_predecessor_threads_the_archive_relative_path(self, tmp_path):
        """The archive-aware resolution fix (`_resolve_qualified_path_or_
        raise`) resolves a swept predecessor and reassigns
        `lineage["artifact_path"]`/`lineage["predecessor"]` to the archive-
        relative path it actually found -- d1 must thread THAT resolved
        value, not the original (now-nonexistent) live-looking input."""
        archived_dir = tmp_path / "archive" / "handoffs" / "2026-07"
        archived_dir.mkdir(parents=True)
        _write_artifact(
            archived_dir / "2026-07-20-earlier-session.md",
            ["deliverable_id: DEL-1", "handoff_id: hnd-archived-1a2b41", 'predecessor: "none"'],
        )
        live_path = tmp_path / "state" / "handoffs" / "2026-07-20-earlier-session.md"

        decision = ba.brief("handoff", str(live_path), repo_root=tmp_path).decision_object
        args = self._d1_predecessor_args(decision)
        assert (
            "--predecessor=archive/handoffs/2026-07/2026-07-20-earlier-session.md" in args
        )
        assert "--predecessor-id=hnd-archived-1a2b41" in args

    def test_predecessor_without_own_handoff_id_still_threads_the_path(self, tmp_path):
        """Mirrors `TestKindParametrizedCascade`'s plan->execute fixture: no
        `predecessor_id` resolves when the predecessor lacks its own
        `handoff_id` -- `--predecessor` still threads (the path IS known),
        `--predecessor-id` is correctly omitted (never sent empty)."""
        predecessor = _write_artifact(
            tmp_path / "state" / "handoffs" / "predecessor.md", ["handoff_id: hnd-1-1a2b3c"]
        )
        plan = _write_artifact(
            tmp_path / "docs" / "plans" / "2026-07-26-some-plan.md",
            [
                "deliverable_id: DEL-1",
                f"predecessor_handoff: {predecessor.relative_to(tmp_path)}",
            ],
        )
        decision = ba.brief("handoff", str(plan), repo_root=tmp_path).decision_object
        args = self._d1_predecessor_args(decision)
        assert any(a.startswith("--predecessor=") for a in args)
        assert "--predecessor-id=hnd-1-1a2b3c" in args

    def test_fork_threads_neither_flag(self, tmp_path):
        """A fork (`predecessor` unresolved) must scaffold byte-identically
        to before this threading existed -- neither flag passed, not even
        an empty one, so `coordinator-doc-new` keeps its `none` default."""
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "h1.md",
            ["deliverable_id: DEL-1", 'predecessor: "none"'],
        )
        decision = ba.brief("handoff", str(artifact), repo_root=tmp_path).decision_object
        assert self._d1_predecessor_args(decision) == []

    def test_spinoff_never_threads_a_predecessor(self, tmp_path):
        """Spinoff kinds are predecessor:none-by-design (schema_validate.py
        Rule A3a-3 `_cf_spinoff_predecessor_none`); threading one would
        author a guaranteed validation failure."""
        origin = _write_artifact(
            tmp_path / "state" / "handoffs" / "origin.md",
            ["handoff_id: hnd-origin-1a2b4a"],
        )
        decision = ba.brief("spinoff", str(origin), repo_root=tmp_path).decision_object
        assert self._d1_predecessor_args(decision) == []

    def test_predecessor_id_is_never_passed_without_its_path(self, tmp_path):
        """`coordinator-doc-new` refuses `--predecessor-id` without
        `--predecessor` (they are the id and path halves of one edge, and
        the referential-integrity checker skips the comparison when the path
        is unset). This engine must never emit that refused combination."""
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "h1.md",
            ["deliverable_id: DEL-1", 'predecessor: "none"'],
        )
        decision = ba.brief("handoff", str(artifact), repo_root=tmp_path).decision_object
        args = self._d1_predecessor_args(decision)
        has_id = any(a.startswith("--predecessor-id=") for a in args)
        has_path = any(
            a.startswith("--predecessor=") for a in args
        )
        assert not (has_id and not has_path)


# ---------------------------------------------------------------------------
# 2026-07-29 break-class fix -- IDEMPOTENT REPLAY.
#
# `apply_base.execute_directives` has no rollback and had no resume: a handler
# that raised mid-run returned APPLY_EXIT_PARTIAL_MUTATION and the operator was
# left hand-running the remaining directives one at a time (observed live,
# 2026-07-29, aborting at d4). The sanctioned resume is RE-RUNNING THE IDENTICAL
# COMMAND, made to converge by deriving `directives[].already_satisfied` from
# disk at brief() time -- no flag, no run-state file.
#
# The wedge these tests exist to pin: `_compute_fresh_output_path` deliberately
# disambiguates AWAY from any existing file, so a re-run used to mint a SECOND
# successor and hand d6 that new path as `continued_into`. `_supersede_continued`
# correctly refuses to overwrite one real succession edge with a different one,
# so d6 raised, the fresh scaffold was deleted, and EVERY subsequent attempt
# failed identically -- a permanent wedge, with the predecessor's
# `continued_into` pointing at the abandoned attempt's successor forever.
# ---------------------------------------------------------------------------

_PREDECESSOR_FM = [
    "handoff_id: hnd-pred-1a2b4c",
    "deployment_state: in_flight",
    "title: Predecessor handoff",
    "created: 2026-07-27",
    "branch: work/test/2026-01-01",
    'predecessor: "none"',
    "category: infra",
    "summary: predecessor handoff for the idempotent-replay suite",
    "claimed_at: 2026-07-27T09:00:00Z",
    "claimed_by: test-session",
]

_PRED_REL = "state/handoffs/predecessor.md"


class _ReplayHarness:
    """One place that knows how to drive a WHOLE `apply()` run for kind=handoff
    against a real git repo and the REAL `handoff.archive_transition` op, with
    only the four subprocess-shaped directives (d1/d2/d4/d5) faked.

    d6 is deliberately never faked -- it is the directive whose replay behaviour
    is under test, and its convergence comes from `_supersede_continued`'s own
    idempotency branch, which a mock would simply assert away.
    """

    def __init__(self, tmp_path: Path, monkeypatch, *, predecessor_fm=None):
        self.repo = tmp_path / "repo"
        _init_repo(self.repo)
        self.monkeypatch = monkeypatch
        for key in ("COORDINATOR_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "MUSE_SESSION_ID"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setattr(ba, "resolve_operator_config", lambda: dict(_FAKE_OPERATOR_CONFIG))

        _write_artifact(
            self.repo / _PRED_REL,
            list(_PREDECESSOR_FM if predecessor_fm is None else predecessor_fm),
        )
        _git(self.repo, "add", _PRED_REL)
        _git(self.repo, "commit", "-m", "add predecessor")

        self.d1_calls: list[str] = []
        self.fail_at: str | None = None
        self.d1_title: str | None = None
        self.d1_body: str | None = None
        # A first-attempt run that no directive fails mints a FINISHED handoff
        # (real title/summary/body): `apply` withholds the commit of a raw
        # scaffold. A run with `fail_at` set keeps the pristine scaffold the
        # compensator tests need. Set False to exercise the withheld path.
        self.fill_scaffold = True
        self._install_fakes()

    def _install_fakes(self) -> None:
        def _fake_d1(args, repo_root):
            """Stands in for the `coordinator-doc-new` SUBPROCESS only -- the
            bytes it writes come from the generator's own scaffolder, threading
            through the very `--title`/`--predecessor`/`--predecessor-id`/
            `--deliverable-id` values `_build_directives` emitted. That
            fidelity is required, not cosmetic: both Chunk B's pristine-render
            predicate and Chunk A's adoption candidate-match read fields this
            engine asked d1 to stamp, so a fake writing approximate frontmatter
            would silently exercise neither."""
            out = next(a[len("--out="):] for a in args if a.startswith("--out="))
            self.d1_calls.append(out)
            if self.fail_at == "d1":
                raise RuntimeError("fake d1 failure")

            def _flag(name: str) -> str | None:
                prefix = f"--{name}="
                return next(
                    (a[len(prefix):] or None for a in args if a.startswith(prefix)), None
                )

            finished = self.fill_scaffold and self.fail_at is None
            _render_real_scaffold(
                repo_root / out,
                doc_type=_flag("type") or "handoff",
                title=_flag("title") or self.d1_title or ("Filled handoff title" if finished else None),
                predecessor=_flag("predecessor"),
                predecessor_id=_flag("predecessor-id"),
                deliverable_id=_flag("deliverable-id"),
                body=(self.d1_body or "## What Was Accomplished\n\nReal operator prose.\n")
                if finished
                else self.d1_body,
            )
            if finished:
                target = repo_root / out
                target.write_text(
                    target.read_text(encoding="utf-8").replace(
                        "PLACEHOLDER — replace with one-line session summary (≤140 chars)",
                        "a real one-line session summary",
                    ),
                    encoding="utf-8",
                )
            return {"cli": "coordinator-doc-new", "args": args}

        def _noop(name):
            def _fake(args, repo_root):
                if self.fail_at == name:
                    raise RuntimeError(f"fake {name} failure")
                return {"cli": name, "args": args}

            return _fake

        self.monkeypatch.setitem(ba_apply._CLI_DISPATCH, "coordinator-doc-new", _fake_d1)
        self.monkeypatch.setitem(ba_apply._CLI_DISPATCH, "lint-frontmatter", _noop("d2"))
        self.monkeypatch.setitem(ba_apply._CLI_DISPATCH, "session-claim-cli", _noop("d5"))

    def run(self) -> tuple[int, dict]:
        """Re-runs the IDENTICAL invocation every time -- that identity is the
        resume contract, so the harness offers no way to vary it."""
        return ba_apply.apply(
            "handoff", _PRED_REL, session_id="test-session", repo_root=self.repo
        )

    # -- disk oracles ----------------------------------------------------
    def live_handoffs(self) -> list[str]:
        live = self.repo / "state" / "handoffs"
        return sorted(p.name for p in live.rglob("*.md")) if live.is_dir() else []

    def archived_predecessor(self) -> Path | None:
        archive_root = self.repo / "archive" / "handoffs"
        if not archive_root.is_dir():
            return None
        found = list(archive_root.rglob("predecessor.md"))
        return found[0] if found else None

    def predecessor_text(self) -> str:
        archived = self.archived_predecessor()
        target = archived if archived is not None else self.repo / _PRED_REL
        return target.read_text(encoding="utf-8")

    def continued_into(self) -> str | None:
        from coordinator_core.frontmatter.primitives import (
            read_fm_field_unquoted,
            split_frontmatter,
        )

        split = split_frontmatter(self.predecessor_text())
        return read_fm_field_unquoted(split.fm_text, "continued_into") if split else None

    def head_shas(self) -> list[str]:
        proc = _git(self.repo, "log", "--format=%H")
        return proc.stdout.split()

    def fill_successor(self, name: str) -> None:
        """What the operator does between a fill-owed run and its re-run."""
        target = next((self.repo / "state" / "handoffs").rglob(name))
        text = target.read_text(encoding="utf-8")
        text = re.sub(r"(?m)^title:.*$", "title: Filled successor title", text)
        text = re.sub(r"(?m)^summary:.*$", "summary: a real one-line session summary", text)
        text = re.sub(r"(?m)^\s*<!--.*?-->\s*$", "Real operator prose.", text)
        target.write_text(text, encoding="utf-8")
        assert ba_apply._unfilled_scaffold_reasons(self.repo, str(target.relative_to(self.repo))) == []


class TestCleanFirstRunIsUnchanged:
    """AC-3 non-regression: a first run over a never-superseded predecessor is
    behaviourally identical to its pre-replay shape -- same directives, same
    order, nothing skipped, one commit for the artifact plus d6's own."""

    def test_clean_run_lands_every_directive_in_order_and_skips_nothing(
        self, tmp_path, monkeypatch
    ):
        harness = _ReplayHarness(tmp_path, monkeypatch)
        exit_code, report = harness.run()

        assert exit_code == ba_apply.APPLY_EXIT_OK, report
        assert report["landed"] == ["d7", "d1", "d1t", "d2", "d5", "d6"]
        assert report["replayed"] == []
        assert all(not r["already_satisfied"] for r in report["results"])
        assert report["commit_sha"]
        assert harness.archived_predecessor() is not None
        assert "deployment_state: continued" in harness.predecessor_text()

    def test_clean_run_directives_carry_no_already_satisfied_reason_key(
        self, tmp_path, monkeypatch
    ):
        """The reason key is emitted ONLY for a satisfied directive, so a clean
        run's directive dicts stay byte-identical to their pre-replay shape."""
        harness = _ReplayHarness(tmp_path, monkeypatch)
        decision = ba.brief("handoff", _PRED_REL, repo_root=harness.repo).decision_object
        for directive in decision["directives"]:
            assert directive["already_satisfied"] is False
            assert "already_satisfied_reason" not in directive
        assert decision["artifact"]["lineage"]["resumed_successor"] is None

    def test_clean_run_narration_carries_no_replay_suffix(self, tmp_path, monkeypatch):
        harness = _ReplayHarness(tmp_path, monkeypatch)
        decision = ba.brief("handoff", _PRED_REL, repo_root=harness.repo).decision_object
        assert "REPLAY" not in decision["narration"]


class TestCleanRunCommitsTheMintedSuccessor:
    """The `_scoped_commit` half of the same 2026-07-29 incident, found by the
    suite above: `apply()` staged the path it READ (`artifact.path`) rather than
    the path it WROTE (`lineage["output_path"]`). In `/handoff`'s default shape
    that path is the predecessor -- which d6 has just `git mv`'d into
    `archive/handoffs/` and committed -- so `git add -- <it>` returned rc=128 and
    `apply()` died on an uncaught RuntimeError with every directive landed and
    the successor sitting uncommitted. That is the "hand-commit the rest
    yourself" residue, and AC-1's "same COMMITTED end-state" is unstatable
    without it."""

    def test_apply_does_not_crash_and_the_successor_is_committed(self, tmp_path, monkeypatch):
        harness = _ReplayHarness(tmp_path, monkeypatch)
        exit_code, report = harness.run()

        assert exit_code == ba_apply.APPLY_EXIT_OK, report
        successor = harness.continued_into()
        assert successor

        # Committed, not merely written: the path has its own git history, and
        # `git status --porcelain` shows nothing outstanding for it.
        log = _git(harness.repo, "log", "--format=%H", "--", successor)
        assert log.stdout.split(), f"{successor} has no commit history"
        status = _git(harness.repo, "status", "--porcelain", "--", successor)
        assert status.stdout.strip() == ""
        assert report["commit_sha"] in log.stdout.split()

    def test_the_report_names_the_successor_not_the_input_as_what_it_committed(
        self, tmp_path, monkeypatch
    ):
        harness = _ReplayHarness(tmp_path, monkeypatch)
        exit_code, report = harness.run()

        successor = harness.continued_into()
        own = [c for c in report["commits"] if c["sha"] == report["commit_sha"]]
        assert len(own) == 1
        assert successor in own[0]["what"]
        assert _PRED_REL not in own[0]["what"]


class TestD6AlreadySupersededWedge:
    """AC-2. The core of the fix. `test_..._wedges_when_resumption_is_disabled`
    is the RED half, pinned permanently rather than merely observed once: it
    neuters `_resume_recorded_successor_path` to reproduce pre-fix behaviour and
    asserts the wedge, so a future change that silently removes resumption fails
    here instead of shipping."""

    def test_rerun_after_a_completed_succession_wedges_when_resumption_is_disabled(
        self, tmp_path, monkeypatch
    ):
        harness = _ReplayHarness(tmp_path, monkeypatch)
        assert harness.run()[0] == ba_apply.APPLY_EXIT_OK
        first_successor = harness.continued_into()

        monkeypatch.setattr(ba, "_resume_recorded_successor_path", lambda *a, **k: None)
        exit_code, report = harness.run()

        assert exit_code == ba_apply.apply_base.APPLY_EXIT_PARTIAL_MUTATION, report
        assert report["failed_directive"] == "d6"
        assert "supersede conflict" in report["error"]
        # The abandoned attempt's successor is still what the predecessor names,
        # and no re-run can ever repoint it -- the wedge.
        assert harness.continued_into() == first_successor
        # The second mint is filled, so it is not a pristine scaffold and d6's
        # inline cleanup leaves it alone.
        assert Path(first_successor).name in harness.live_handoffs()
        assert len(harness.live_handoffs()) == 2

    def test_rerun_after_a_completed_succession_converges(self, tmp_path, monkeypatch):
        harness = _ReplayHarness(tmp_path, monkeypatch)
        assert harness.run()[0] == ba_apply.APPLY_EXIT_OK
        successor = harness.continued_into()
        successor_text = (harness.repo / successor).read_text(encoding="utf-8")
        shas_after_first = harness.head_shas()

        exit_code, report = harness.run()

        assert exit_code == ba_apply.APPLY_EXIT_OK, report
        assert report["landed"] == ["d7", "d1", "d1t", "d2", "d5", "d6"]
        assert [e["directive_id"] for e in report["replayed"]] == ["d1"]
        assert successor in report["replayed"][0]["reason"]
        # No duplicate mutation: one successor, same bytes, same edge.
        assert harness.live_handoffs() == [Path(successor).name]
        assert (harness.repo / successor).read_text(encoding="utf-8") == successor_text
        assert harness.continued_into() == successor
        # No duplicate commit -- nothing changed for either path to commit.
        assert report["commit_sha"] is None
        assert report["commits"] == []
        assert harness.head_shas() == shas_after_first

    def test_third_run_is_still_idempotent_and_does_not_oscillate(
        self, tmp_path, monkeypatch
    ):
        """AC-7."""
        harness = _ReplayHarness(tmp_path, monkeypatch)
        assert harness.run()[0] == ba_apply.APPLY_EXIT_OK
        successor = harness.continued_into()
        shas = harness.head_shas()

        second = harness.run()
        third = harness.run()

        assert second[0] == ba_apply.APPLY_EXIT_OK, second[1]
        assert third[0] == ba_apply.APPLY_EXIT_OK, third[1]
        assert third[1]["landed"] == second[1]["landed"]
        assert third[1]["replayed"] == second[1]["replayed"]
        assert harness.continued_into() == successor
        assert harness.live_handoffs() == [Path(successor).name]
        assert harness.head_shas() == shas
        # d1 dispatched exactly once across all three runs.
        assert len(harness.d1_calls) == 1


class TestReplayAfterPartialAbortBeforeD6:
    """AC-1 for the pre-d6 residue rows of the matrix. d6 is emitted LAST
    precisely so an earlier failure leaves the predecessor untouched; these
    tests pin that the re-run is then a clean run, not a second mint."""

    @pytest.mark.parametrize("fail_at", ["d2", "d5"])
    def test_placeholder_scaffold_is_compensated_and_the_rerun_converges(
        self, tmp_path, monkeypatch, fail_at
    ):
        harness = _ReplayHarness(tmp_path, monkeypatch)
        harness.fail_at = fail_at
        exit_code, report = harness.run()

        assert exit_code == ba_apply.apply_base.APPLY_EXIT_PARTIAL_MUTATION, report
        assert report["failed_directive"] == fail_at
        # d1's compensator removed the untouched placeholder, and d6 never ran,
        # so the predecessor carries no succession edge at all.
        assert harness.live_handoffs() == ["predecessor.md"]
        assert harness.continued_into() is None

        harness.fail_at = None
        exit_code, report = harness.run()

        assert exit_code == ba_apply.APPLY_EXIT_OK, report
        assert report["landed"] == ["d7", "d1", "d1t", "d2", "d5", "d6"]
        # A clean re-run, not a replay -- there was no residue to resume.
        assert report["replayed"] == []
        assert harness.archived_predecessor() is not None
        successor = harness.continued_into()
        assert successor and (harness.repo / successor).is_file()
        assert harness.live_handoffs() == [Path(successor).name]

    def test_preserved_scaffold_is_adopted_on_rerun_and_the_open_edge_is_closed(
        self, tmp_path, monkeypatch
    ):
        """The residue row 76ee96ee left OPEN, now closed -- this test is the
        successor of `test_customised_scaffold_the_compensator_declines_is_the_
        known_open_edge`, which pinned the same scenario as an orphan-minting
        boundary.

        The scaffold here carries real operator body content, so
        `_compensate_d1_scaffold` correctly preserves it (Chunk B's pristine-
        render predicate declines), and an abort before d6 leaves NO
        predecessor-side evidence. Resumption therefore has nothing to read on
        the predecessor -- the ONLY disk fact identifying the survivor as this
        run's own prior attempt is the survivor's own `predecessor:` pointer,
        which DR-242's Amendment A1 carve-out admits for exactly this ONE
        decision: which path d1 writes. The re-run must ADOPT the survivor
        rather than mint beside it and orphan it."""
        harness = _ReplayHarness(tmp_path, monkeypatch)
        harness.d1_body = "## What Was Accomplished\n\nReal operator prose.\n"
        harness.fail_at = "d5"
        assert harness.run()[0] == ba_apply.apply_base.APPLY_EXIT_PARTIAL_MUTATION
        stranded = [n for n in harness.live_handoffs() if n != "predecessor.md"]
        assert len(stranded) == 1
        harness.fill_successor(stranded[0])

        harness.fail_at = None
        exit_code, report = harness.run()

        assert exit_code == ba_apply.APPLY_EXIT_OK, report
        # d1 was skipped: its `--out` is the SURVIVING file, already on disk.
        assert [e["directive_id"] for e in report["replayed"]] == ["d1"]
        successor = harness.continued_into()
        assert successor is not None
        # The adopted file IS the successor -- no orphan beside it.
        assert Path(successor).name == stranded[0]
        assert harness.live_handoffs() == [stranded[0]]
        # The operator's own prose survived the adoption untouched.
        assert "Real operator prose." in (harness.repo / successor).read_text(
            encoding="utf-8"
        )


class TestDr242IsNotReachableViaAlreadySatisfied:
    """AC-5. Two independent teeth: resumption itself refuses a predecessor that
    was never claimed or shipped, and d6 carries no `already_satisfied` at all,
    so the op's DR-242 choke point cannot be skipped past. Reaching it with an
    apply-minted successor is what DR-242 Amendment A2 admits."""

    def test_never_claimed_predecessor_is_admitted_end_to_end_by_the_attested_succession(
        self, tmp_path, monkeypatch
    ):
        never_claimed = [
            line
            for line in _PREDECESSOR_FM
            if not line.startswith(("claimed_at:", "claimed_by:"))
        ]
        harness = _ReplayHarness(tmp_path, monkeypatch, predecessor_fm=never_claimed)
        exit_code, report = harness.run()

        # A never-claimed predecessor is not refused when apply itself minted
        # the successor: d6 attests the succession and the op's choke point
        # admits it (DR-242 Amendment A2 section 7.3). `replayed == []` still
        # holds -- d6 carries no `already_satisfied`, so it ran rather than
        # being skipped. The refusal for a successor that fails the identity
        # check is pinned by `test_apply_minted_successor_attestation.py`.
        assert exit_code == ba_apply.APPLY_EXIT_OK, report
        assert harness.continued_into() is not None
        assert harness.archived_predecessor() is not None
        assert report["degraded"] == []
        assert report["replayed"] == []

    def test_d6_never_carries_already_satisfied_for_any_predecessor_state(
        self, tmp_path, monkeypatch
    ):
        harness = _ReplayHarness(tmp_path, monkeypatch)
        assert harness.run()[0] == ba_apply.APPLY_EXIT_OK

        decision = ba.brief("handoff", _PRED_REL, repo_root=harness.repo).decision_object
        d6 = next(d for d in decision["directives"] if d["id"] == "d6")
        assert d6["already_satisfied"] is False
        assert "already_satisfied_reason" not in d6

    def test_successor_naming_its_predecessor_is_not_resumption_evidence(self, tmp_path):
        """DR-242's negative-spec, at the resumption seam: a predecessor whose
        ONLY evidence is a child pointing back at it resumes nothing."""
        _write_artifact(tmp_path / _PRED_REL, ["handoff_id: hnd-pred-1a2b4c", "deployment_state: in_flight"])
        _write_artifact(
            tmp_path / "state" / "handoffs" / "successor.md",
            ["handoff_id: hnd-succ-1a2b55", "predecessor: state/handoffs/predecessor.md"],
        )
        assert ba._resume_recorded_successor_path(_PRED_REL, tmp_path) is None

    def test_continued_into_on_a_never_claimed_predecessor_resumes_nothing(self, tmp_path):
        """A hand-authored `continued_into` on a record that was never claimed
        and never reached a terminal state is not succession evidence either --
        `claimed_or_shipped_at_path` is the composed gate, and it fails closed."""
        _write_artifact(
            tmp_path / _PRED_REL,
            [
                "handoff_id: hnd-pred-1a2b4c",
                "deployment_state: in_flight",
                "continued_into: state/handoffs/successor.md",
            ],
        )
        assert ba._resume_recorded_successor_path(_PRED_REL, tmp_path) is None


class TestBriefStaysSideEffectFreeOnAReplay:
    """AC-6: the resumption read is a READ. `TestBriefIsReadOnly` already covers
    the first-run case; this covers the branch that actually parses a
    predecessor's succession stamp."""

    def test_replay_brief_writes_nothing_and_mutates_no_input(self, tmp_path, monkeypatch):
        harness = _ReplayHarness(tmp_path, monkeypatch)
        assert harness.run()[0] == ba_apply.APPLY_EXIT_OK

        files_before = {
            p.relative_to(harness.repo): p.read_bytes()
            for p in harness.repo.rglob("*")
            if p.is_file() and ".git" not in p.parts
        }
        decision = ba.brief("handoff", _PRED_REL, repo_root=harness.repo).decision_object
        files_after = {
            p.relative_to(harness.repo): p.read_bytes()
            for p in harness.repo.rglob("*")
            if p.is_file() and ".git" not in p.parts
        }

        assert files_before == files_after
        assert decision["artifact"]["lineage"]["resumed_successor"] is not None
        assert "REPLAY" in decision["narration"]


class TestResumeRecordedSuccessorPathUnit:
    """`_resume_recorded_successor_path` in isolation -- the value-shape
    tolerances and refusals its own negative-spec claims."""

    def _pred(self, root: Path, extra: list[str]) -> None:
        _write_artifact(
            root / _PRED_REL,
            ["handoff_id: hnd-pred-1a2b4c", "claimed_by: test-session", "deployment_state: continued"]
            + extra,
        )

    def test_returns_the_recorded_value_verbatim(self, tmp_path):
        self._pred(tmp_path, ["continued_into: state/handoffs/2026-07-29-succ.md"])
        assert (
            ba._resume_recorded_successor_path(_PRED_REL, tmp_path)
            == "state/handoffs/2026-07-29-succ.md"
        )

    def test_a_backslash_written_value_is_returned_unchanged_not_reserialized(self, tmp_path):
        """Byte-identity with disk is what keeps `_supersede_continued`'s
        string comparison converging across platforms."""
        self._pred(tmp_path, [r"continued_into: state\handoffs\2026-07-29-succ.md"])
        assert (
            ba._resume_recorded_successor_path(_PRED_REL, tmp_path)
            == r"state\handoffs\2026-07-29-succ.md"
        )

    def test_absolute_in_repo_value_is_admitted(self, tmp_path):
        target = tmp_path / "state" / "handoffs" / "abs-succ.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x\n", encoding="utf-8")
        self._pred(tmp_path, [f'continued_into: "{target.as_posix()}"'])
        assert ba._resume_recorded_successor_path(_PRED_REL, tmp_path) == target.as_posix()

    def test_out_of_repo_absolute_value_is_refused(self, tmp_path):
        outside = (tmp_path.parent / "elsewhere" / "succ.md").as_posix()
        self._pred(tmp_path, [f'continued_into: "{outside}"'])
        assert ba._resume_recorded_successor_path(_PRED_REL, tmp_path) is None

    def test_dot_dot_traversal_is_refused(self, tmp_path):
        self._pred(tmp_path, ["continued_into: ../outside/succ.md"])
        assert ba._resume_recorded_successor_path(_PRED_REL, tmp_path) is None

    def test_bare_handoff_id_value_is_refused(self, tmp_path):
        self._pred(tmp_path, ["continued_into: hnd-some-successor-abc123"])
        assert ba._resume_recorded_successor_path(_PRED_REL, tmp_path) is None

    @pytest.mark.parametrize("value", ['"none"', "none", "null", "~", '""'])
    def test_empty_sentinel_values_are_refused(self, tmp_path, value):
        self._pred(tmp_path, [f"continued_into: {value}"])
        assert ba._resume_recorded_successor_path(_PRED_REL, tmp_path) is None

    def test_missing_continued_into_is_refused(self, tmp_path):
        self._pred(tmp_path, [])
        assert ba._resume_recorded_successor_path(_PRED_REL, tmp_path) is None

    def test_non_continued_deployment_state_is_refused(self, tmp_path):
        _write_artifact(
            tmp_path / _PRED_REL,
            [
                "handoff_id: hnd-pred-1a2b4c",
                "claimed_by: test-session",
                "deployment_state: in_flight",
                "continued_into: state/handoffs/succ.md",
            ],
        )
        assert ba._resume_recorded_successor_path(_PRED_REL, tmp_path) is None

    def test_existing_archived_successor_is_admitted(self, tmp_path):
        archived = tmp_path / "archive" / "handoffs" / "2026-07" / "succ.md"
        archived.parent.mkdir(parents=True, exist_ok=True)
        archived.write_text("x\n", encoding="utf-8")
        self._pred(tmp_path, ["continued_into: archive/handoffs/2026-07/succ.md"])
        assert (
            ba._resume_recorded_successor_path(_PRED_REL, tmp_path)
            == "archive/handoffs/2026-07/succ.md"
        )

    def test_missing_archived_successor_is_refused_never_a_scaffold_target(self, tmp_path):
        """d1 must never be pointed at an `archive/` path that does not exist --
        scaffolding into the archive would author a record outside the live
        corpus every reader walks."""
        self._pred(tmp_path, ["continued_into: archive/handoffs/2026-07/gone.md"])
        assert ba._resume_recorded_successor_path(_PRED_REL, tmp_path) is None

    def test_missing_state_handoffs_successor_is_admitted_as_a_remint_target(self, tmp_path):
        """A `continued_into` whose target was deleted is STALE -- re-minting at
        that exact path is what makes it stop being stale, so it is admitted."""
        self._pred(tmp_path, ["continued_into: state/handoffs/2026-07-29-gone.md"])
        assert (
            ba._resume_recorded_successor_path(_PRED_REL, tmp_path)
            == "state/handoffs/2026-07-29-gone.md"
        )

    def test_missing_predecessor_file_is_refused(self, tmp_path):
        assert ba._resume_recorded_successor_path("state/handoffs/nope.md", tmp_path) is None

    def test_empty_predecessor_is_refused(self, tmp_path):
        assert ba._resume_recorded_successor_path("", tmp_path) is None


_THIS_RUN_SESSION = "sid-this-run"


class TestAdoptPriorAttemptScaffoldPathUnit:
    """`_adopt_prior_attempt_scaffold_path` in isolation -- the DR-242
    Amendment A1 carve-out's identification teeth. Every refusal here is a
    case where adopting would be a GUESS; the pre-existing fresh-mint
    behaviour stands instead.

    Every test in this class runs under a fixed, matching `CLAUDE_SESSION_ID`
    (`_THIS_RUN_SESSION`) via the autouse fixture below, and every candidate
    written by `_child` carries a matching `authoring_session` by default --
    so a pre-existing test asserting adoption keeps asserting adoption, and
    each authorship-specific case below overrides ONLY the one field it means
    to test. This mirrors the fix itself: the identification teeth already
    covered here are unchanged, authorship is one more required condition
    alongside them, not a replacement for them.
    """

    @pytest.fixture(autouse=True)
    def _this_run_session(self, monkeypatch):
        monkeypatch.setenv("CLAUDE_SESSION_ID", _THIS_RUN_SESSION)
        monkeypatch.delenv("COORDINATOR_SESSION_ID", raising=False)
        monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)

    def _pred(self, root: Path, extra: list[str] | None = None) -> None:
        _write_artifact(
            root / _PRED_REL,
            [
                "handoff_id: hnd-pred-1a2b4c",
                "claimed_by: test-session",
                "deployment_state: in_flight",
            ]
            + (extra or []),
        )

    def _child(self, root: Path, name: str, extra: list[str]) -> Path:
        """Writes a candidate with a matching `authoring_session` by default
        -- pass `authoring_session: ...` (or omit it) in `extra` explicitly to
        override, since a later duplicate key in the written frontmatter is
        harmless for `_read_frontmatter`'s last-value-wins read but callers
        that need "no authoring_session at all" must instead pass a sentinel
        the authorship-specific tests below use directly (they bypass this
        default via their own literal `extra` list)."""
        if not any(line.startswith("authoring_session:") for line in extra):
            extra = extra + [f"authoring_session: {_THIS_RUN_SESSION}"]
        return _write_artifact(root / "state" / "handoffs" / name, extra)

    def test_the_one_child_naming_this_predecessor_is_adopted(self, tmp_path):
        self._pred(tmp_path)
        self._child(
            tmp_path,
            "2026-07-29-succ.md",
            ["handoff_id: hnd-succ-1a2b55", f"predecessor: {_PRED_REL}", "predecessor_id: hnd-pred-1a2b4c"],
        )
        assert ba._adopt_prior_attempt_scaffold_path(
            _PRED_REL, "hnd-pred-1a2b4c", tmp_path
        ) == (Path("state") / "handoffs" / "2026-07-29-succ.md").as_posix()

    def test_a_child_naming_a_different_predecessor_is_not_adopted(self, tmp_path):
        """AC-4. The whole corpus of live handoffs is in scan range; only a
        child of THIS predecessor is a candidate."""
        self._pred(tmp_path)
        _write_artifact(tmp_path / "state" / "handoffs" / "other-parent.md", ["handoff_id: hnd-other-1a2b4b"])
        self._child(
            tmp_path,
            "2026-07-29-succ.md",
            ["handoff_id: hnd-succ-1a2b55", "predecessor: state/handoffs/other-parent.md"],
        )
        assert ba._adopt_prior_attempt_scaffold_path(_PRED_REL, "hnd-pred-1a2b4c", tmp_path) is None

    def test_a_scaffold_from_an_unrelated_run_is_not_adopted(self, tmp_path):
        """AC-4. `predecessor: none` is the shape of every fork and every
        chain-head baton sitting in the same directory."""
        self._pred(tmp_path)
        self._child(
            tmp_path, "2026-07-29-unrelated.md", ["handoff_id: hnd-unrel-1a2b56", 'predecessor: "none"']
        )
        assert ba._adopt_prior_attempt_scaffold_path(_PRED_REL, "hnd-pred-1a2b4c", tmp_path) is None

    def test_a_child_whose_predecessor_id_contradicts_the_path_is_not_adopted(
        self, tmp_path
    ):
        """AC-4, second tooth: the id and path halves of the edge must agree. A
        child pointing at this path while naming a DIFFERENT parent id is
        internally inconsistent and is not adopted on the path match alone."""
        self._pred(tmp_path)
        self._child(
            tmp_path,
            "2026-07-29-succ.md",
            ["handoff_id: hnd-succ-1a2b55", f"predecessor: {_PRED_REL}", "predecessor_id: hnd-someone-else-1a2b53"],
        )
        assert ba._adopt_prior_attempt_scaffold_path(_PRED_REL, "hnd-pred-1a2b4c", tmp_path) is None

    def test_two_candidates_are_ambiguous_and_refused(self, tmp_path):
        """Adopting either would orphan the other -- the very failure this
        function exists to remove. Ambiguity declines rather than ordering its
        way to an answer."""
        self._pred(tmp_path)
        for name in ("2026-07-29-a.md", "2026-07-29-b.md"):
            self._child(tmp_path, name, [f"predecessor: {_PRED_REL}"])
        assert ba._adopt_prior_attempt_scaffold_path(_PRED_REL, "hnd-pred-1a2b4c", tmp_path) is None

    def test_a_never_claimed_predecessor_adopts_nothing(self, tmp_path):
        """`claimed_or_shipped_at_path` is COMPOSED here, not re-derived -- d6
        refuses a never-claimed predecessor outright, so the carve-out has no
        business reaching one."""
        _write_artifact(
            tmp_path / _PRED_REL, ["handoff_id: hnd-pred-1a2b4c", "deployment_state: in_flight"]
        )
        self._child(tmp_path, "2026-07-29-succ.md", [f"predecessor: {_PRED_REL}"])
        assert ba._adopt_prior_attempt_scaffold_path(_PRED_REL, "hnd-pred-1a2b4c", tmp_path) is None

    def test_predecessor_side_evidence_takes_precedence_and_adopts_nothing(self, tmp_path):
        """A predecessor that already carries a succession edge is
        `_resume_recorded_successor_path`'s case. The two evidence classes must
        never compete for `output_path`."""
        self._pred(
            tmp_path,
            ["continued_into: state/handoffs/2026-07-29-succ.md"],
        )
        self._child(tmp_path, "2026-07-29-succ.md", [f"predecessor: {_PRED_REL}"])
        assert ba._adopt_prior_attempt_scaffold_path(_PRED_REL, "hnd-pred-1a2b4c", tmp_path) is None

    def test_a_child_that_has_itself_been_continued_is_not_a_scaffold(self, tmp_path):
        self._pred(tmp_path)
        self._child(
            tmp_path,
            "2026-07-29-succ.md",
            [
                f"predecessor: {_PRED_REL}",
                "deployment_state: continued",
                "continued_into: state/handoffs/2026-07-29-grandchild.md",
            ],
        )
        assert ba._adopt_prior_attempt_scaffold_path(_PRED_REL, "hnd-pred-1a2b4c", tmp_path) is None

    def test_an_archived_predecessor_adopts_nothing(self, tmp_path):
        """An archived predecessor means d6 already ran -- not a pre-d6 abort."""
        archived = tmp_path / "archive" / "handoffs" / "2026-07" / "predecessor.md"
        _write_artifact(archived, ["handoff_id: hnd-pred-1a2b4c", "claimed_by: s"])
        self._child(
            tmp_path,
            "2026-07-29-succ.md",
            ["predecessor: archive/handoffs/2026-07/predecessor.md"],
        )
        assert (
            ba._adopt_prior_attempt_scaffold_path(
                "archive/handoffs/2026-07/predecessor.md", "hnd-pred-1a2b4c", tmp_path
            )
            is None
        )

    def test_the_predecessor_itself_is_never_its_own_candidate(self, tmp_path):
        self._pred(tmp_path, [f"predecessor: {_PRED_REL}"])
        assert ba._adopt_prior_attempt_scaffold_path(_PRED_REL, "hnd-pred-1a2b4c", tmp_path) is None

    def test_empty_and_missing_predecessor_are_refused(self, tmp_path):
        assert ba._adopt_prior_attempt_scaffold_path("", None, tmp_path) is None
        assert (
            ba._adopt_prior_attempt_scaffold_path("state/handoffs/nope.md", None, tmp_path)
            is None
        )


class TestAdoptPriorAttemptScaffoldPathAuthorship:
    """Cross-authorship adoption gap (closed 2026-07-30) -- `authoring_session`
    identification teeth specifically. Deliberately NOT a subclass of
    `TestAdoptPriorAttemptScaffoldPathUnit`: pytest collects inherited test
    methods too, and this class exists to add four new cases, not silently
    re-run the whole parent suite under a second name. `_pred`/`_child`/the
    matching-session autouse fixture are duplicated from that class rather
    than shared, matching its own already-established per-class-helper
    convention (see `_pred`/`_child` there)."""

    @pytest.fixture(autouse=True)
    def _this_run_session(self, monkeypatch):
        monkeypatch.setenv("CLAUDE_SESSION_ID", _THIS_RUN_SESSION)
        monkeypatch.delenv("COORDINATOR_SESSION_ID", raising=False)
        monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)

    def _pred(self, root: Path, extra: list[str] | None = None) -> None:
        _write_artifact(
            root / _PRED_REL,
            [
                "handoff_id: hnd-pred-1a2b4c",
                "claimed_by: test-session",
                "deployment_state: in_flight",
            ]
            + (extra or []),
        )

    def _child(self, root: Path, name: str, extra: list[str]) -> Path:
        if not any(line.startswith("authoring_session:") for line in extra):
            extra = extra + [f"authoring_session: {_THIS_RUN_SESSION}"]
        return _write_artifact(root / "state" / "handoffs" / name, extra)

    def test_matching_session_adopts(self, tmp_path):
        """The base class's own default (`_child`'s matching
        `authoring_session`) already exercises this on every other test in
        the parent class; asserted once more here, explicitly, as the
        positive case this subclass exists to anchor."""
        self._pred(tmp_path)
        self._child(
            tmp_path,
            "2026-07-29-succ.md",
            [f"predecessor: {_PRED_REL}", "predecessor_id: hnd-pred-1a2b4c"],
        )
        assert ba._adopt_prior_attempt_scaffold_path(
            _PRED_REL, "hnd-pred-1a2b4c", tmp_path
        ) == (Path("state") / "handoffs" / "2026-07-29-succ.md").as_posix()

    def test_mismatched_session_declines(self, tmp_path):
        self._pred(tmp_path)
        self._child(
            tmp_path,
            "2026-07-29-succ.md",
            [
                f"predecessor: {_PRED_REL}",
                "predecessor_id: hnd-pred-1a2b4c",
                "authoring_session: sid-some-other-run",
            ],
        )
        assert ba._adopt_prior_attempt_scaffold_path(_PRED_REL, "hnd-pred-1a2b4c", tmp_path) is None

    def test_absent_authoring_session_on_candidate_declines(self, tmp_path):
        """A handoff scaffolded before this change, or by a scaffolder that
        still emits no such field, is indistinguishable from an unrelated
        session's file -- never adopted."""
        self._pred(tmp_path)
        _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-29-succ.md",
            [f"predecessor: {_PRED_REL}", "predecessor_id: hnd-pred-1a2b4c"],
        )
        assert ba._adopt_prior_attempt_scaffold_path(_PRED_REL, "hnd-pred-1a2b4c", tmp_path) is None

    def test_absent_env_for_this_run_declines(self, tmp_path, monkeypatch):
        """No resolvable session id for THIS run must fail-safe to "no
        match," never coerce into a value that could coincidentally equal a
        candidate's own unset/placeholder field."""
        monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
        monkeypatch.delenv("MUSE_SESSION_ID", raising=False)
        monkeypatch.delenv("COORDINATOR_SESSION_ID", raising=False)
        monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
        self._pred(tmp_path)
        self._child(
            tmp_path,
            "2026-07-29-succ.md",
            [f"predecessor: {_PRED_REL}", "predecessor_id: hnd-pred-1a2b4c"],
        )
        assert ba._adopt_prior_attempt_scaffold_path(_PRED_REL, "hnd-pred-1a2b4c", tmp_path) is None


class TestAdoptionIsNotASuccessionConclusion:
    """DR-242 Amendment A1's anti-loophole teeth, asserted rather than
    asserted-in-prose: the carve-out buys ONE path decision and nothing else."""

    def test_adoption_does_not_flip_any_status_on_the_predecessor(self, tmp_path, monkeypatch):
        """`brief()` is the surface that consumes the carve-out, and it writes
        nothing -- the predecessor is byte-identical after the read."""
        monkeypatch.setenv("CLAUDE_SESSION_ID", _THIS_RUN_SESSION)
        _write_artifact(
            tmp_path / _PRED_REL,
            ["handoff_id: hnd-pred-1a2b4c", "claimed_by: s", "deployment_state: in_flight"],
        )
        _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-29-succ.md",
            [
                f"predecessor: {_PRED_REL}",
                "predecessor_id: hnd-pred-1a2b4c",
                f"authoring_session: {_THIS_RUN_SESSION}",
            ],
        )
        before = {
            p.relative_to(tmp_path): p.read_bytes()
            for p in tmp_path.rglob("*")
            if p.is_file()
        }

        decision = ba.brief("handoff", _PRED_REL, repo_root=tmp_path).decision_object

        assert {
            p.relative_to(tmp_path): p.read_bytes()
            for p in tmp_path.rglob("*")
            if p.is_file()
        } == before
        lineage = decision["artifact"]["lineage"]
        assert lineage["adopted_scaffold"] == (
            Path("state") / "handoffs" / "2026-07-29-succ.md"
        ).as_posix()
        # The carve-out grants no succession conclusion: predecessor-side
        # evidence is still absent, and the field that records it stays None.
        assert lineage["resumed_successor"] is None

    def test_d6_still_carries_no_already_satisfied_under_an_adoption(self, tmp_path, monkeypatch):
        """d6's own DR-242 gate is untouched -- it re-checks the predecessor
        independently and can never be skipped past by an adoption."""
        monkeypatch.setenv("CLAUDE_SESSION_ID", _THIS_RUN_SESSION)
        _write_artifact(
            tmp_path / _PRED_REL,
            ["handoff_id: hnd-pred-1a2b4c", "claimed_by: s", "deployment_state: in_flight"],
        )
        _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-29-succ.md",
            [
                f"predecessor: {_PRED_REL}",
                "predecessor_id: hnd-pred-1a2b4c",
                f"authoring_session: {_THIS_RUN_SESSION}",
            ],
        )

        decision = ba.brief("handoff", _PRED_REL, repo_root=tmp_path).decision_object

        d6 = next(d for d in decision["directives"] if d["id"] == "d6")
        assert d6["already_satisfied"] is False
        assert "already_satisfied_reason" not in d6

    def test_a_never_claimed_predecessor_is_not_adopted_and_the_fresh_mint_is_attested(
        self, tmp_path, monkeypatch
    ):
        """The carve-out cannot launder a DR-242 gate: an adoption for a
        never-claimed predecessor is not even offered, so the re-run mints a
        fresh successor and d6 attests THAT one (DR-242 Amendment A2 section
        7.3), never the stranded file."""
        never_claimed = [
            line
            for line in _PREDECESSOR_FM
            if not line.startswith(("claimed_at:", "claimed_by:"))
        ]
        harness = _ReplayHarness(tmp_path, monkeypatch, predecessor_fm=never_claimed)
        harness.d1_body = "## What Was Accomplished\n\nReal operator prose.\n"
        harness.fail_at = "d5"
        assert harness.run()[0] == ba_apply.apply_base.APPLY_EXIT_PARTIAL_MUTATION
        stranded = [n for n in harness.live_handoffs() if n != "predecessor.md"]
        assert len(stranded) == 1

        harness.fail_at = None
        exit_code, report = harness.run()

        assert exit_code == ba_apply.APPLY_EXIT_OK, report
        assert report["degraded"] == []
        # The succession edge names the fresh mint, not the stranded survivor.
        successor = harness.continued_into()
        assert successor is not None
        assert Path(successor).name != stranded[0]
        assert harness.archived_predecessor() is not None
        # d6's own cleanup destroyed neither the operator's prose (it is
        # pristine-gated, and this file is not pristine) nor this run's mint.
        # KNOWN RESIDUE, asserted rather than hidden: adoption is not offered
        # for a never-claimed predecessor -- this class's whole subject -- so
        # the re-run mints a FRESH successor beside the stranded one and both
        # survive.
        assert stranded[0] in harness.live_handoffs()
        assert sorted(harness.live_handoffs()) == sorted([stranded[0], Path(successor).name])


class TestD6CleanupNeverDeletesOperatorContent:
    """d6's inline `_cleanup_successor` was an unconditional unlink of its
    `--out` target. On a replay -- resumed OR adopted -- that target is a file
    d1 never wrote this run, so an unlink on any d6 failure destroyed operator
    content this run had no claim to."""

    def test_a_pristine_scaffold_is_still_cleaned_up(self, tmp_path, monkeypatch):
        successor_rel = "state/handoffs/2026-07-29-pristine.md"
        successor_abs = _render_real_scaffold(tmp_path / successor_rel)
        monkeypatch.setattr(ba_apply, "_successor_unfilled_reasons", lambda root, rel: [])
        monkeypatch.setattr(
            ba_apply,
            "_invoke_op_in_process",
            # Wrap in the
            # real `transition` envelope so this exercises the superseded:False
            # scenario the test names, not the missing-key fallthrough.
            lambda *a, **k: {"exit_code": 0, "transition": {"superseded": False}},
        )
        _seed_claimed_predecessor(tmp_path)

        with pytest.raises(RuntimeError):
            ba_apply._dispatch_handoff_supersede_predecessor(
                ["state/handoffs/predecessor.md", successor_rel, successor_rel], tmp_path
            )

        assert not successor_abs.exists()

    def test_a_scaffold_with_operator_content_survives_a_d6_failure(
        self, tmp_path, monkeypatch
    ):
        successor_rel = "state/handoffs/2026-07-29-authored.md"
        successor_abs = _render_real_scaffold(
            tmp_path / successor_rel,
            body="## What Was Accomplished\n\nReal operator prose.\n",
        )
        monkeypatch.setattr(ba_apply, "_successor_unfilled_reasons", lambda root, rel: [])
        monkeypatch.setattr(
            ba_apply,
            "_invoke_op_in_process",
            # Wrap in the
            # real `transition` envelope so this exercises the superseded:False
            # scenario the test names, not the missing-key fallthrough.
            lambda *a, **k: {"exit_code": 0, "transition": {"superseded": False}},
        )
        _seed_claimed_predecessor(tmp_path)

        with pytest.raises(RuntimeError):
            ba_apply._dispatch_handoff_supersede_predecessor(
                ["state/handoffs/predecessor.md", successor_rel, successor_rel], tmp_path
            )

        assert successor_abs.exists()
        assert "Real operator prose." in successor_abs.read_text(encoding="utf-8")


class TestSpinoffKindNeverReplays:
    """A fork has no predecessor, so `output_path` is always a genuinely fresh
    path and every spinoff directive stays unsatisfied -- kind=spinoff's
    behaviour is untouched by this fix."""

    def test_spinoff_directives_are_never_already_satisfied(self, tmp_path):
        origin = _write_artifact(
            tmp_path / "state" / "handoffs" / "origin.md",
            ["handoff_id: hnd-origin-1a2b4a", "deliverable_id: DEL-1"],
        )
        decision = ba.brief("spinoff", str(origin), repo_root=tmp_path).decision_object
        assert all(d["already_satisfied"] is False for d in decision["directives"])


# ---------------------------------------------------------------------------
# j-dirty-tree-case-c conditional emission (2026-07-31 fix): computed from
# disk (`_compute_dirty_tree_attribution`) rather than asked unconditionally
# with a single "mine" disposition. Two layers of coverage:
#   (1) `_build_judgment_points`'s pure emission predicate over a caller-
#       built `dirty_tree_attribution` dict (mirrors the sweep provider's own
#       calling convention) -- non-empty/empty `mine`, path-cap truncation,
#       residue-count evidence.
#   (2) `_compute_dirty_tree_attribution`'s real disk/git probe against a
#       real git repo -- each of the three degradation paths, plus the
#       Windows backslash/forward-slash path-normalization case.
# ---------------------------------------------------------------------------


class TestDirtyTreeCaseCConditionalEmission:
    def _jp(self, judgment_points: list[dict[str, Any]]):
        matches = [jp for jp in judgment_points if jp["id"] == "j-dirty-tree-case-c"]
        return matches[0] if matches else None

    def test_emitted_when_intersection_nonempty_with_paths_in_evidence(self):
        attribution = {
            "degraded": False,
            "mine": ["a.txt", "b.txt"],
            "residue_count": 3,
        }
        jp = self._jp(ba._build_judgment_points("handoff", attribution))
        assert jp is not None
        assert jp["dispositions"] == [{"value": "mine", "resolves": ["d1"]}]
        assert "a.txt" in jp["evidence"]
        assert "b.txt" in jp["evidence"]

    def test_not_emitted_when_intersection_empty(self):
        attribution = {"degraded": False, "mine": [], "residue_count": 5}
        judgment_points = ba._build_judgment_points("handoff", attribution)
        assert self._jp(judgment_points) is None
        # d1 has depends_on=None always -- confirmed unaffected by the
        # judgment point's absence -- but the OTHER judgment points (self-
        # honesty/pm-auth) still fire; this is not a wholesale emission bug.
        assert any(jp["id"] == "j-self-honesty" for jp in judgment_points)

    def test_evidence_truncates_at_ten_paths_with_and_n_more_tail(self):
        mine = [f"f{i}.txt" for i in range(15)]
        attribution = {"degraded": False, "mine": mine, "residue_count": 0}
        jp = self._jp(ba._build_judgment_points("handoff", attribution))
        assert jp is not None
        for path in mine[:10]:
            assert path in jp["evidence"]
        for path in mine[10:]:
            assert path not in jp["evidence"]
        assert "and 5 more" in jp["evidence"]

    def test_evidence_states_residue_count(self):
        attribution = {"degraded": False, "mine": ["a.txt"], "residue_count": 7}
        jp = self._jp(ba._build_judgment_points("handoff", attribution))
        assert jp is not None
        assert "7" in jp["evidence"]

    def test_degraded_true_falls_back_to_unconditional_emission(self):
        attribution = {"degraded": True, "evidence": "probe unavailable"}
        jp = self._jp(ba._build_judgment_points("handoff", attribution))
        assert jp is not None
        assert jp["evidence"] == "probe unavailable"

    def test_no_attribution_arg_falls_back_to_unconditional_emission(self):
        """`_build_judgment_points(kind)` with no second arg (the sweep-
        provider-independent default) never silently drops the judgment
        point -- matches the module's own `dirty_tree_attribution=None`
        default-degrade branch."""
        jp = self._jp(ba._build_judgment_points("handoff"))
        assert jp is not None


class TestComputeDirtyTreeAttribution:
    """Real git-repo/disk coverage of `_compute_dirty_tree_attribution` --
    now onto the C3 read seam (`project_live_claims` against
    `touch-record.jsonl`) rather than a direct `touched.txt` parse --
    covering the degradation paths plus the Windows path-normalization
    case."""

    @pytest.fixture(autouse=True)
    def _session_always_live(self, monkeypatch):
        # This probe only ever reads THIS session's own claims -- never a
        # peer's -- so the liveness half of `project_live_claims` is fixed
        # True here exactly as `test_touch_record.py` fixes it for claim-
        # projection-logic-only coverage, per that module's own doc note.
        monkeypatch.setattr(
            "coordinator_core.session.touch_record.session_live",
            lambda sid, cwd=None: True,
        )

    def _clear_session_env(self, monkeypatch):
        monkeypatch.delenv("COORDINATOR_SESSION_ID", raising=False)
        monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
        monkeypatch.delenv("MUSE_SESSION_ID", raising=False)
        monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)

    def _touch_record_path(self, repo: Path, session_id: str) -> Path:
        common_dir = ba.git_common_dir(repo)
        return session_dir_for(common_dir, session_id) / "touch-record.jsonl"

    def _write_touch(self, repo: Path, session_id: str, path: str) -> None:
        sink = self._touch_record_path(repo, session_id)
        append_event(sink, session_id=session_id, agent_id=None, verb="T", path=path)

    def test_no_resolvable_session_id_degrades(self, tmp_path, monkeypatch):
        self._clear_session_env(monkeypatch)
        _init_repo(tmp_path)
        result = ba._compute_dirty_tree_attribution(tmp_path)
        assert result["degraded"] is True
        assert "session id" in result["evidence"]

    def test_missing_touch_record_is_empty_not_degraded(self, tmp_path, monkeypatch):
        """A session with no `touch-record.jsonl` ever written is a
        legitimate "nothing claimed yet" -- never a probe failure -- per
        `project_live_claims`'s own Failure posture (module docstring):
        a missing sink file is not data loss, unlike an unreadable one."""
        self._clear_session_env(monkeypatch)
        monkeypatch.setenv("COORDINATOR_SESSION_ID", "sess-missing-touched")
        _init_repo(tmp_path)
        # No touch-record.jsonl ever written for this session id.
        result = ba._compute_dirty_tree_attribution(tmp_path)
        assert result["degraded"] is False
        assert result["mine"] == []

    def test_git_status_failure_degrades(self, tmp_path, monkeypatch):
        self._clear_session_env(monkeypatch)
        monkeypatch.setenv("COORDINATOR_SESSION_ID", "sess-git-fail")
        _init_repo(tmp_path)
        self._write_touch(tmp_path, "sess-git-fail", "some/file.txt")

        real_run = ba.subprocess.run

        def _fake_run(argv, *args, **kwargs):
            if "status" in argv and "--porcelain" in argv:
                return subprocess.CompletedProcess(argv, returncode=1, stdout="", stderr="boom")
            return real_run(argv, *args, **kwargs)

        monkeypatch.setattr(ba.subprocess, "run", _fake_run)
        result = ba._compute_dirty_tree_attribution(tmp_path)
        assert result["degraded"] is True
        assert "exited" in result["evidence"]

    def test_non_git_root_degrades_via_runtime_error(self, tmp_path, monkeypatch):
        self._clear_session_env(monkeypatch)
        monkeypatch.setenv("COORDINATOR_SESSION_ID", "sess-non-git")
        # tmp_path is a plain directory -- never `git init`'d.
        result = ba._compute_dirty_tree_attribution(tmp_path)
        assert result["degraded"] is True

    def test_intersection_and_residue_computed_from_real_dirty_tree(self, tmp_path, monkeypatch):
        self._clear_session_env(monkeypatch)
        monkeypatch.setenv("COORDINATOR_SESSION_ID", "sess-real")
        _init_repo(tmp_path)
        self._write_touch(tmp_path, "sess-real", "mine.txt")
        (tmp_path / "mine.txt").write_text("this session's own edit\n", encoding="utf-8")
        (tmp_path / "peer.txt").write_text("a sibling session's edit\n", encoding="utf-8")

        result = ba._compute_dirty_tree_attribution(tmp_path)
        assert result["degraded"] is False
        assert result["mine"] == ["mine.txt"]
        assert result["residue_count"] == 1

    def test_windows_backslash_touched_entries_intersect_forward_slash_porcelain(
        self, tmp_path, monkeypatch
    ):
        """Case-teeth for the Windows path-normalization requirement: an
        already-canonicalized touch-record entry (forward-slash, per
        `encode_line`'s own `canonicalize_relative_path` normalization) must
        still intersect against `git status --porcelain`'s forward-slash
        path for the SAME file through `_compute_dirty_tree_attribution`'s
        belt-and-suspenders `_normalize_repo_relative_path` second layer --
        a naive string-set intersection silently produces an EMPTY `mine`
        set here, which is the exact false-negative this change must not
        introduce."""
        self._clear_session_env(monkeypatch)
        monkeypatch.setenv("COORDINATOR_SESSION_ID", "sess-windows")
        _init_repo(tmp_path)
        self._write_touch(tmp_path, "sess-windows", "sub/dir/file.txt")
        (tmp_path / "sub" / "dir").mkdir(parents=True)
        (tmp_path / "sub" / "dir" / "file.txt").write_text("content\n", encoding="utf-8")

        result = ba._compute_dirty_tree_attribution(tmp_path)
        assert result["degraded"] is False
        assert result["mine"] == ["sub/dir/file.txt"]
        assert result["residue_count"] == 0


class TestDirtyTreeCaseCEndToEndViaBrief:
    """`brief()` itself threads `_compute_dirty_tree_attribution` into
    `_build_judgment_points` -- covered end-to-end against a real git repo
    (existing suite's `tmp_path` fixtures are plain directories, so this is
    the only place the real wiring is exercised)."""

    @pytest.fixture(autouse=True)
    def _session_always_live(self, monkeypatch):
        monkeypatch.setattr(
            "coordinator_core.session.touch_record.session_live",
            lambda sid, cwd=None: True,
        )

    def test_brief_emits_case_c_only_when_this_session_owns_dirty_paths(self, tmp_path, monkeypatch):
        monkeypatch.delenv("COORDINATOR_SESSION_ID", raising=False)
        monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
        monkeypatch.delenv("MUSE_SESSION_ID", raising=False)
        monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
        monkeypatch.setenv("COORDINATOR_SESSION_ID", "sess-brief")
        _init_repo(tmp_path)
        touch_record = (
            session_dir_for(ba.git_common_dir(tmp_path), "sess-brief") / "touch-record.jsonl"
        )
        append_event(
            touch_record, session_id="sess-brief", agent_id=None, verb="T", path="state/handoffs/h1.md"
        )

        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "h1.md",
            ['deliverable_id: DEL-1', 'predecessor: "none"'],
        )
        decision = ba.brief("handoff", str(artifact), repo_root=tmp_path).decision_object
        jp_ids = {jp["id"] for jp in decision["judgment_points"]}
        assert "j-dirty-tree-case-c" in jp_ids

    def test_brief_omits_case_c_when_dirty_tree_is_not_this_sessions(self, tmp_path, monkeypatch):
        monkeypatch.delenv("COORDINATOR_SESSION_ID", raising=False)
        monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
        monkeypatch.delenv("MUSE_SESSION_ID", raising=False)
        monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
        monkeypatch.setenv("COORDINATOR_SESSION_ID", "sess-brief-clean")
        _init_repo(tmp_path)
        touch_record = (
            session_dir_for(ba.git_common_dir(tmp_path), "sess-brief-clean")
            / "touch-record.jsonl"
        )
        append_event(
            touch_record,
            session_id="sess-brief-clean",
            agent_id=None,
            verb="T",
            path="some/unrelated/path.txt",
        )

        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "h1.md",
            ['deliverable_id: DEL-1', 'predecessor: "none"'],
        )
        # h1.md itself is untracked/dirty here but NOT in this session's
        # touch record -- this session did not (per its own bookkeeping)
        # author it.
        decision = ba.brief("handoff", str(artifact), repo_root=tmp_path).decision_object
        jp_ids = {jp["id"] for jp in decision["judgment_points"]}
        assert "j-dirty-tree-case-c" not in jp_ids
        assert decision["artifact"]["lineage"]["resumed_successor"] is None


# ---------------------------------------------------------------------------
# C6c -- red-before-green regression tests for C3/C4/C5.
# Spec backlink: pln-roadmap-baton-supersession-haz-b82ac3,
# chunk C6c (depends C3/C4/C5, which are PEER chunks -- NOT implemented by
# this chunk). Every test in this section is expected to FAIL against
# current HEAD; the fixes land in C3 (`_build_directives` gains a
# `roadmap-baton` predecessor discriminator), C4 (`resolve_lineage`'s plan
# tier resolves its supersession target from the durable claim ledger), and
# C5 (a d5 compensator or gate-evaluation hoist closes the plan-claim
# compensator gap). See § Layering / F1-F5 in the plan's own Problem section
# for the hazard these three chunks close.
# ---------------------------------------------------------------------------


class TestC10RoadmapBatonPredecessorArmsD6Unconditionally:
    """RE-POINTED (DR-172, 2026-08-18, plan a-session-always-has-a-baton
    chunk C10) from the retired `TestC3RoadmapBatonPredecessorDeclinesD6`.
    C3's `d6-roadmap-baton-decline` judgment point -- the kind-first refusal
    that used to gate d6 for a `kind: roadmap-baton` predecessor -- is gone:
    DR-172 found `reconcile/gate_eval.py` resolves `blocked_by` by
    `stub_id`, never file path, so the refusal's own rationale (an archival
    move could sever a dependency edge) did not hold. d6 now arms
    unconditionally for a roadmap-baton predecessor exactly like any other,
    AND the successor mints AS a roadmap-baton, inheriting the
    predecessor's `roadmap_id`/`stub_id` (see
    `_resolved_predecessor_roadmap_identity`'s own docstring for what is,
    and is not, carried)."""

    @staticmethod
    def _roadmap_baton_predecessor(tmp_path: Path) -> Path:
        """The artifact IS its own predecessor (own_handoff_id branch --
        mirrors `TestHandoffInputBecomesItsOwnPredecessor`), carrying
        `kind: roadmap-baton` on the SAME frontmatter `_build_directives`
        reads to discriminate -- the shortest fixture that puts a
        roadmap-baton `kind` on the resolved predecessor's own frontmatter."""
        return _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-08-02-roadmap-baton-predecessor.md",
            [
                "deliverable_id: DEL-C3-BATON",
                "handoff_id: hnd-baton-1a2b44",
                "kind: roadmap-baton",
                "roadmap_id: rm-c10-test",
                "stub_id: stub-c10-test",
                'predecessor: "none"',
            ],
        )

    def test_no_decision_needed_d6_arms_unconditionally(self, tmp_path):
        artifact = self._roadmap_baton_predecessor(tmp_path)
        decision = ba.brief("handoff", str(artifact), repo_root=tmp_path).decision_object
        clis = {d["cli"] for d in decision["directives"]}
        assert "handoff.supersede_predecessor" in clis, (
            "C10: d6 must arm unconditionally for a roadmap-baton "
            "predecessor now the kind-first decline is retired"
        )

    def test_no_roadmap_baton_decline_judgment_point_is_emitted(self, tmp_path):
        artifact = self._roadmap_baton_predecessor(tmp_path)
        decision = ba.brief("handoff", str(artifact), repo_root=tmp_path).decision_object
        jp_ids = {jp["id"] for jp in decision["judgment_points"]}
        assert "d6-roadmap-baton-decline" not in jp_ids, (
            "C10: the retired kind-first decline must never be surfaced again"
        )

    def test_successor_mints_as_roadmap_baton_carrying_identity(self, tmp_path):
        artifact = self._roadmap_baton_predecessor(tmp_path)
        decision = ba.brief("handoff", str(artifact), repo_root=tmp_path).decision_object
        d1 = next(d for d in decision["directives"] if d["cli"] == "coordinator-doc-new")
        assert "--type=roadmap-baton" in d1["args"], (
            "C10 Part 2: a roadmap-baton predecessor's successor must mint "
            f"as a roadmap-baton -- got args {d1['args']!r}"
        )
        assert "--roadmap-id=rm-c10-test" in d1["args"]
        assert "--stub-id=stub-c10-test" in d1["args"]

    def test_d6_supersedes_the_named_predecessor(self, tmp_path):
        artifact = self._roadmap_baton_predecessor(tmp_path)
        decision = ba.brief("handoff", str(artifact), repo_root=tmp_path).decision_object
        d6 = next(
            (d for d in decision["directives"] if d["cli"] == "handoff.supersede_predecessor"),
            None,
        )
        assert d6 is not None
        assert d6["args"][0] == str(artifact)


class TestPlanTierSupersessionTargetResolution:
    """Plan-input supersession-target resolution.

    NAMED FOR THE QUESTION, NOT THE ANSWER (renamed from
    `TestC4PlanTierSupersessionTargetFromLedger`, 2026-09-02): "FromLedger"
    was C4/AC5's answer, and C6 retired it -- a declared predecessor that
    resolves wins, and the ledger is a gated FALLBACK. A class named for one
    era's answer reads as a contradiction the moment the answer changes.
    The precedence itself is pinned in
    `baton_assemble/tests/test_plan_input_predecessor.py`; what lives here is
    the surrounding behaviour (multi-claim extras, archived-path resolution,
    the zero-claim judgment point).

    Historical C4 statement of intent, preserved because the two later
    reversals only make sense against it:

    C4: `resolve_lineage`'s `kind == "handoff"` branch currently
    discriminates a plan input only by the ABSENCE of `handoff_id` -- the
    same `else` branch also covers a legacy/hand-authored/corrupted handoff
    record missing `handoff_id`
    (`test_handoff_kind_resolves_predecessor_order_and_predecessor_id_companion`,
    preserved untouched below -- AC5). C4 adds an explicit, EARLIER
    plan-ness discriminator (`_fm_field(fm, "plan_id") is not None`) and,
    when true, resolves the ACTUAL supersession target from the session's
    own durable handoff-claims ledger -- the SAME authoritative source
    `_resolve_held_handoff_for_session` already reads for the empty-
    artifact-path self-resolution case -- rather than from the plan's
    `predecessor_handoff`/`predecessor` fields, which name PROVENANCE (the
    handoff that SPAWNED this plan per DoE's plan.schema.json), not a
    termination target (F3). `predecessor_handoff` must still be carried on
    `lineage` for lineage-carry purposes (assumed key name
    `lineage["predecessor_handoff"]`, mirroring this module's existing
    `predecessor_id`/`predecessor` naming convention -- not itself pinned by
    the plan; flag to the coordinator if C4 lands a different key). When the
    ledger read finds ZERO held claims, a judgment point (PIN-3 id
    `d6-plan-no-ledger-claim`) must be emitted naming the plan and the
    absent claim -- NOT a silent non-arm -- whose message mentions BOTH
    `replay` (a legitimate post-d5-release re-run) and `never` (a genuine
    stranding), so an operator can tell the two apart.

    Every assertion below FAILS against current HEAD: HEAD has no
    `plan_id`-based discriminator at all (a plan always falls to
    `predecessor_handoff or predecessor`), and a zero-claim ledger read is
    never even attempted for a plan input."""

    @staticmethod
    def _seed_handoff_claim(repo_root: Path, session_id: str, basename: str) -> None:
        """Mirrors `TestSelfResolutionFromClaimLedger._seed_handoff_claim` --
        duplicated locally (rather than reaching into a sibling test class)
        so this class's fixtures stay self-contained."""
        claims_dir = hub_for_common(repo_root / ".git") / "handoff-claims" / basename
        claims_dir.mkdir(parents=True, exist_ok=True)
        (claims_dir / "session_id").write_text(session_id, encoding="utf-8")

    def test_plan_input_declared_predecessor_is_carried_on_lineage_and_arms_d6(
        self, tmp_path, monkeypatch
    ):
        """Lineage-carry and d6-arming for a plan input whose declared
        predecessor resolves. NOT the precedence rule -- the name once said
        "wins", and after the trim recorded below it no longer asserts that;
        `test_plan_input_predecessor.py`'s AC1/AC4 own which target wins.

        INVERTED 2026-09-02, and the inversion is the record.

        This asserted C4/AC5's rule -- a plan input's supersession target
        comes from the durable claim ledger, NEVER from
        `predecessor_handoff`/`predecessor`, on the reasoning that those
        fields name PROVENANCE rather than a termination target. C6
        (`baton_assemble/tests/test_plan_input_predecessor.py`) reversed the
        precedence deliberately: a declared predecessor that RESOLVES ON DISK
        is author-asserted descent evidence and wins outright, and an
        unrelated ledger claim is declined rather than guessed at (its AC1
        and AC4). The old rule discarded a real declaration in favour of
        whichever baton the session happened to be holding.

        Left red at that landing rather than reconciled -- the executor's own
        sidecar names these three tests as newly failing -- so this file spent
        the interval asserting the opposite of the shipped contract.

        The two assertions C6 did NOT retire are kept: `predecessor_handoff`
        is still carried on `lineage` for lineage-carry, and d6 still arms
        against whatever `predecessor` resolved to.

        This used to also assert the
        precedence itself (`lineage["predecessor"] == provenance_handoff`,
        `!= claimed_predecessor`), duplicating
        `test_plan_input_predecessor.py`'s AC1 and AC4 and contradicting this
        class's own docstring, which names that file as the sole owner of the
        precedence. Trimmed to a bare non-None precondition; AC1/AC4 remain
        the sole assertions of which target wins.
        """
        _init_repo(tmp_path)
        provenance_handoff = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-20-provenance.md",
            ["handoff_id: hnd-provenance-1a2b4f"],
        )
        claimed_predecessor = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-08-01-claimed-predecessor.md",
            ["handoff_id: hnd-ledger-claimed-1a2b49"],
        )
        plan = _write_artifact(
            tmp_path / "docs" / "plans" / "2026-08-02-c4-plan.md",
            [
                "plan_id: PLAN-C4",
                "deliverable_id: DEL-C4",
                f"predecessor_handoff: {provenance_handoff.relative_to(tmp_path)}",
            ],
        )
        self._seed_handoff_claim(tmp_path, "sid-c4", claimed_predecessor.name)
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-c4")

        decision = ba.brief("handoff", str(plan), repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]

        # Precedence itself (declared wins / unrelated claim declined) is
        # pinned by test_plan_input_predecessor.py's AC1/AC4; only a
        # non-None precondition for the lineage-carry/d6-arming assertions
        # below is needed here.
        assert lineage["predecessor"] is not None
        assert lineage.get("predecessor_handoff") == str(
            provenance_handoff.relative_to(tmp_path)
        ), "predecessor_handoff must still be carried on lineage for lineage-carry"

        d6 = next(
            (d for d in decision["directives"] if d["cli"] == "handoff.supersede_predecessor"),
            None,
        )
        assert d6 is not None
        assert d6["args"][0] == lineage["predecessor"]

    def test_plan_input_multi_claim_ledger_extras_land_on_additional_predecessors(
        self, tmp_path, monkeypatch
    ):
        """sedge-01 regression (EM-clarified 2026-08-11): a plan-input session
        holding MULTIPLE ledger claims must still report every ledger-sourced
        extra on `lineage["additional_predecessors"]` -- the N-rung widening's
        hoisted resolution (`resolved_additional_predecessors`, computed
        BEFORE this branch's own `_resolve_held_handoff_for_session` call)
        must not cause these ledger-discovered legs to silently vanish from
        the field. This is the corner an earlier reading of R2 ("do not
        re-walk") narrowed by mistake -- this test pins the corrected shape."""
        _init_repo(tmp_path)
        # Both claims carry the plan's own `deliverable_id`. That is not
        # fixture decoration: since C6 the ledger fallback is ADMITTED only
        # for a held baton sharing this plan's `governing_plan` or
        # `deliverable_id` (`test_plan_input_predecessor.py` AC2/AC3), and an
        # unrelated claim is declined rather than guessed at (AC4). Without
        # it these two claims are exactly the unrelated shape C6 declines,
        # and this test asserted the pre-C6 unconditional read.
        primary_claimed = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-08-01-primary-claimed.md",
            ["handoff_id: hnd-plan-input-primary-1a2b51", "deliverable_id: DEL-C4-MULTI"],
        )
        extra_claimed = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-08-01-extra-claimed.md",
            ["handoff_id: hnd-plan-input-extra-1a2b52", "deliverable_id: DEL-C4-MULTI"],
        )
        plan = _write_artifact(
            tmp_path / "docs" / "plans" / "2026-08-02-c4-multi-claim-plan.md",
            ["plan_id: PLAN-C4-MULTI", "deliverable_id: DEL-C4-MULTI"],
        )
        self._seed_handoff_claim(tmp_path, "sid-c4-multi", primary_claimed.name)
        self._seed_handoff_claim(tmp_path, "sid-c4-multi", extra_claimed.name)
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-c4-multi")

        decision = ba.brief("handoff", str(plan), repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]

        both_claims = {
            primary_claimed.relative_to(tmp_path).as_posix(),
            extra_claimed.relative_to(tmp_path).as_posix(),
        }
        # No `claimed_at` seeded, so primary-vs-additional is basename-sort
        # order (unrelated to this test, see `sedge-14`) -- assert on the SET
        # union of `predecessor` + `additional_predecessors` rather than
        # which specific claim landed in which slot.
        assert lineage["additional_predecessors"] is not None
        assert len(lineage["additional_predecessors"]) == 1
        assert {lineage["predecessor"]} | set(lineage["additional_predecessors"]) == both_claims

    def test_zero_ledger_claims_emits_judgment_point_naming_plan_replay_and_never(
        self, tmp_path, monkeypatch
    ):
        _init_repo(tmp_path)
        plan = _write_artifact(
            tmp_path / "docs" / "plans" / "2026-08-02-c4-no-claim-plan.md",
            ["plan_id: PLAN-C4-NOCLAIM", "deliverable_id: DEL-C4-NOCLAIM"],
        )
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-c4-no-claim")

        decision = ba.brief("handoff", str(plan), repo_root=tmp_path).decision_object

        clis = {d["cli"] for d in decision["directives"]}
        assert "handoff.supersede_predecessor" not in clis, (
            "C4: a plan input with zero ledger claims must not silently "
            "arm/skip d6 -- it must surface a judgment point"
        )

        jp = next(
            (jp for jp in decision["judgment_points"] if jp["id"] == "d6-plan-no-ledger-claim"),
            None,
        )
        assert jp is not None, (
            "C4/PIN-3: expected a judgment point with id "
            "'d6-plan-no-ledger-claim' naming the plan and the absent claim "
            "-- never a silent non-arm"
        )
        jp_text_raw = " ".join(str(jp.get(field, "")) for field in ("question", "reason", "evidence"))
        jp_text = jp_text_raw.lower()
        assert "replay" in jp_text, (
            "C4: the judgment point's message must mention 'replay' (a "
            "legitimate post-d5-release re-run) -- "
            f"got {jp_text_raw!r}"
        )
        assert "never" in jp_text, (
            "C4: the judgment point's message must mention 'never' (a "
            f"genuine stranding, distinct from a replay) -- got {jp_text_raw!r}"
        )
        assert "PLAN-C4-NOCLAIM" in jp_text_raw or plan.name in jp_text_raw, (
            "C4: the judgment point must name the plan -- "
            f"got {jp_text_raw!r}"
        )

    def test_ledger_claimed_predecessor_already_archived_is_still_recognized_as_roadmap_baton(
        self, tmp_path, monkeypatch
    ):
        """
        The ledger's returned basename may already have moved to
        `archive/handoffs/` (`_resolve_held_handoff_for_session`'s own reason
        for existing) -- that is not exotic, it is the case the ledger is
        FOR. Before the fix, `resolve_lineage`'s `elif is_plan_input:` branch
        read the ledger-resolved predecessor via a hand-rolled
        `_read_frontmatter` that silently returns `""` for a missing path,
        so `predecessor_id` came back `None` and
        `_resolved_predecessor_canonical_kind` reported "not roadmap-baton"
        for a predecessor that genuinely is one.

        RE-POINTED (DR-172, 2026-08-18, C10): what Finding 1 fixed --
        `predecessor_id` resolving correctly through the archived-path
        shape -- is still asserted below unchanged. What it USED to also
        assert -- that this discrepancy defeated the kind-first d6 decline
        -- no longer applies, because that decline is retired. The mint-kind
        carry (C10 Part 2) IS still gated on the same
        `_resolved_predecessor_canonical_kind` resolution Finding 1 fixed,
        so this fixture still exercises real load-bearing behaviour: the
        successor mints as a roadmap-baton even though the predecessor has
        already moved to archive/."""
        _init_repo(tmp_path)
        archived_predecessor = _write_artifact(
            tmp_path / "archive" / "handoffs" / "2026-08-01-archived-baton.md",
            [
                "handoff_id: hnd-archived-baton-1a2b42",
                "kind: roadmap-baton",
                "deployment_state: continued",
                # Shares the plan's `deliverable_id` so C6's ledger-fallback
                # admission gate lets this claim through -- see the sibling
                # multi-claim test for why that is load-bearing rather than
                # decoration. Finding 1's own property (an ARCHIVED
                # ledger-claimed predecessor still resolves its handoff_id)
                # is what this test is here for, and it is unreachable while
                # the claim is declined at the gate.
                "deliverable_id: DEL-C4-ARCHIVED",
            ],
        )
        plan = _write_artifact(
            tmp_path / "docs" / "plans" / "2026-08-02-c4-archived-baton-plan.md",
            ["plan_id: PLAN-C4-ARCHIVED", "deliverable_id: DEL-C4-ARCHIVED"],
        )
        # The ledger claims the predecessor by its LIVE basename -- the
        # basename has since moved to archive/handoffs/, mirroring the boot
        # sweep archiving a claimed handoff out from under a held claim.
        self._seed_handoff_claim(tmp_path, "sid-c4-archived", "2026-08-01-archived-baton.md")
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-c4-archived")

        decision = ba.brief("handoff", str(plan), repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]

        assert lineage["predecessor_id"] == "hnd-archived-baton-1a2b42", (
            "Finding 1: the archived ledger-claimed predecessor's own "
            "handoff_id must still resolve, not silently come back None -- "
            f"got {lineage['predecessor_id']!r}"
        )

        clis = {d["cli"] for d in decision["directives"]}
        assert "handoff.supersede_predecessor" in clis, (
            "C10: d6 arms unconditionally now the kind-first decline is "
            "retired -- an archived roadmap-baton predecessor supersedes "
            "exactly like any other"
        )
        d1 = next(d for d in decision["directives"] if d["cli"] == "coordinator-doc-new")
        assert "--type=roadmap-baton" in d1["args"], (
            "C10 Part 2: the archived-path resolution Finding 1 fixed must "
            "still feed the mint-kind carry -- the successor mints as a "
            f"roadmap-baton -- got args {d1['args']!r}"
        )


class TestC9DiscoveryLabelPlanInput:
    """C9 (docs/plans/2026-08-03-deliverable-id-carry-plan-handoff-agree.md,
    AC7): C4 relabels a plan->execute trigger's `deliverable_id` hit from
    the `_tracking_read_frontmatter_field` vocabulary's `"artifact"` tier to
    a THIRD value, `"plan-input"` -- deliberately distinct from `"plan"`,
    which stays reserved for the CLAIMED-plan tier
    (`TestClaimedPlanDeliverableIdCarry` above). Tests what C4 actually put
    on disk (`coordinator_core/baton_assemble/__init__.py`'s `is_plan_input`
    block, ~line 1406), not the plan prose."""

    def test_plan_as_artifact_path_invocation_reports_plan_input_discovery(
        self, tmp_path, monkeypatch
    ):
        """AC7: `brief("handoff", <plan path>, ...)` -- the plan->execute
        trigger's own invocation shape, no session claimed-plan involved --
        must report `discovery == "plan-input"`, not the borrowed
        `"artifact"` label C4 fixes nor the CLAIMED-plan tier's `"plan"`."""
        _init_repo(tmp_path)
        plan = _write_artifact(
            tmp_path / "docs" / "plans" / "2026-08-02-c9-plan-input.md",
            ["plan_id: PLAN-C9", "deliverable_id: DEL-C9-PLAN-INPUT"],
        )
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-c9-plan-input")

        decision = ba.brief("handoff", str(plan), repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]

        assert lineage["deliverable_id"] == "DEL-C9-PLAN-INPUT"
        assert lineage["discovery"] == "plan-input", (
            "C4/AC7: a plan->execute trigger invocation must report "
            f"discovery == 'plan-input' -- got {lineage['discovery']!r}"
        )

    def test_plan_input_and_claimed_plan_tiers_stay_distinguishable(
        self, tmp_path, monkeypatch
    ):
        """AC7 negative pin: the CLAIMED-plan tier (a session holding a
        plan claim, `artifact_path` a FRESH mint slug, unrelated to the
        claimed plan) still reports `discovery == "plan"` -- proving C4's
        relabel is conditioned on `is_plan_input` and never leaks onto the
        pre-existing tier `_tracking_read_frontmatter_field` already names
        `"plan"`. Companion to
        `TestClaimedPlanDeliverableIdCarry.test_ac7_authored_handoff_carries_claimed_plans_deliverable_id_value`,
        which pins the same tier's id-VALUE carry; this test's job is only
        the label boundary between the two tiers C4 introduced a third
        value alongside."""
        _init_repo(tmp_path)
        plan_slug = "2026-08-02-c9-claimed-plan-not-input"
        _write_artifact(
            tmp_path / "docs" / "plans" / f"{plan_slug}.md",
            ["deliverable_id: DEL-C9-CLAIMED-TIER"],
        )
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-c9-claimed-tier")
        assert session_claims.claim_plan(plan_slug, cwd=str(tmp_path)) is True

        decision = ba.brief(
            "handoff", "fresh-handoff-c9-claimed-tier", repo_root=tmp_path
        ).decision_object
        lineage = decision["artifact"]["lineage"]

        assert lineage["deliverable_id"] == "DEL-C9-CLAIMED-TIER"
        assert lineage["discovery"] == "plan", (
            "C4/AC7: the CLAIMED-plan tier must keep reporting 'plan', "
            f"never 'plan-input' -- got {lineage['discovery']!r}"
        )

    def test_claimed_plan_tier_wins_precedence_even_when_artifact_path_is_plan_shaped(
        self, tmp_path, monkeypatch
    ):
        """The relabel
        guard is `if is_plan_input and lineage["discovery"] == "artifact"`,
        deliberately checking the DISCOVERY VALUE, not just `is_plan_input`.
        This pins the case that guard clause exists for: `artifact_path`
        ITSELF is plan-shaped (`is_plan_input` is True, per the same
        `docs/plans/*.md` + `plan_id`-no-`handoff_id` shape as
        `test_plan_as_artifact_path_invocation_reports_plan_input_discovery`
        above), but the session ALSO holds a claimed plan carrying its own
        `deliverable_id` -- the claimed-plan tier reads first in cascade
        order and wins, so `discovery` must stay `"plan"`, never fall to
        `"plan-input"`. A future edit weakening the guard to
        `if is_plan_input:` (dropping the `== "artifact"` check) would flip
        this to `"plan-input"` and this test would catch it."""
        _init_repo(tmp_path)
        claimed_plan_slug = "2026-08-02-c9-precedence-claimed-plan"
        _write_artifact(
            tmp_path / "docs" / "plans" / f"{claimed_plan_slug}.md",
            ["deliverable_id: DEL-C9-PRECEDENCE-CLAIMED"],
        )
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-c9-precedence")
        assert session_claims.claim_plan(claimed_plan_slug, cwd=str(tmp_path)) is True

        artifact_plan = _write_artifact(
            tmp_path / "docs" / "plans" / "2026-08-02-c9-precedence-artifact-plan.md",
            ["plan_id: PLAN-C9-PRECEDENCE-ARTIFACT"],
        )

        decision = ba.brief(
            "handoff", str(artifact_plan), repo_root=tmp_path
        ).decision_object
        lineage = decision["artifact"]["lineage"]

        assert lineage["deliverable_id"] == "DEL-C9-PRECEDENCE-CLAIMED", (
            "the claimed-plan tier must supply the id, not the plan-shaped "
            f"artifact_path -- got {lineage['deliverable_id']!r}"
        )
        assert lineage["discovery"] == "plan", (
            "C4/AC7 precedence: a plan-shaped artifact_path (is_plan_input="
            "True) must NOT relabel a claimed-plan-tier ('plan') hit to "
            f"'plan-input' -- got {lineage['discovery']!r}"
        )


class TestC5AbortD6LeavesPlanClaimIntact:
    """C5 (AC6's demonstration test): d5 (`session-claim-cli release-artifact
    plan <stem>`) genuinely releases the session's plan claim into the
    UNVERSIONED `.coordinator-local/coordinator-sessions/` store -- `git
    revert` cannot restore it (F5). When a LATER directive (d6, the
    succession write) aborts, the session has already lost its plan claim
    with nothing to show for it -- a dirty abort. C5 closes this gap either
    via a d5 compensator (re-acquiring the claim) or by hoisting the d6
    GATE EVALUATION ahead of d5's execution (never d6's DIRECTIVE POSITION,
    which the plan's own Anti-scope pins last). Either shape must leave the
    session's plan claim HELD after an aborted d6.

    FAILS against current HEAD: `_D1_COMPENSATORS` maps only directive id
    "d1" -- d5's real release is never compensated, so this test's final
    assertion (the plan claim is still held) currently fails."""

    def test_aborted_d6_leaves_the_plan_claim_held(self, tmp_path, monkeypatch):
        _init_repo(tmp_path)
        plan_slug = "2026-08-02-c5-abort-plan"
        plan_path = _write_artifact(
            tmp_path / "docs" / "plans" / f"{plan_slug}.md",
            ["deliverable_id: DEL-C5", 'predecessor: "none"'],
        )
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-c5-abort")
        assert session_claims.claim_plan(plan_slug, cwd=str(tmp_path)) is True

        rel = "state/handoffs/2026-08-02-c5-abort-successor.md"

        def _fake_d1(args, repo_root):
            _write_placeholder_scaffold(repo_root / rel)
            return {"cli": "coordinator-doc-new", "args": args}

        def _fake_noop(args, repo_root):
            return {"cli": "noop", "args": args}

        def _fake_d5(args, repo_root):
            # Performs the REAL release via `session_claims.release_artifact`
            # in-process -- this suite runs under a HOME quarantine
            # (`_quarantine_real_home`, coordinator_core/conftest.py) that
            # makes the real `session-claim-cli` subprocess dispatch's own
            # `resolve_operator_config()` fail loud by design (see this
            # file's module-level `_stub_operator_config` fixture docstring),
            # so d5 is faked at the dispatch-table seam like every other
            # directive here -- but its BODY still genuinely releases the
            # claim, which is the actual hazard (F5) this test exercises.
            assert args[:2] == ["release-artifact", "plan"]
            session_claims.release_artifact("plan", args[2], cwd=str(repo_root))
            return {"cli": "session-claim-cli", "args": args}

        def _fake_failing_d6(args, repo_root):
            raise RuntimeError("d6 aborted (simulated, C5 regression)")

        monkeypatch.setitem(ba_apply._CLI_DISPATCH, "coordinator-doc-new", _fake_d1)
        monkeypatch.setitem(ba_apply._CLI_DISPATCH, "lint-frontmatter", _fake_noop)
        monkeypatch.setitem(ba_apply._CLI_DISPATCH, "session-claim-cli", _fake_d5)
        monkeypatch.setitem(
            ba_apply._CLI_DISPATCH, "handoff.supersede_predecessor", _fake_failing_d6
        )

        directives = [
            {
                "id": "d1",
                "cli": "coordinator-doc-new",
                "args": ["--type=handoff", f"--out={rel}"],
                "depends_on": None,
                "already_satisfied": False,
            },
            {
                "id": "d2",
                "cli": "lint-frontmatter",
                "args": ["--file", str(plan_path)],
                "depends_on": ["d1"],
                "already_satisfied": False,
            },
            {
                "id": "d5",
                "cli": "session-claim-cli",
                "args": ["release-artifact", "plan", plan_slug],
                "depends_on": ["d1"],
                "already_satisfied": False,
            },
            {
                "id": "d6",
                "cli": "handoff.supersede_predecessor",
                "args": ["state/handoffs/predecessor.md", rel, rel],
                "depends_on": ["d1"],
                "already_satisfied": False,
            },
        ]

        # `session_id` mirrors brief()'s real signature — apply() forwards the id
        # it resolved, since brief()'s handoff self-resolution cannot see the
        # ContextVar binding apply() makes.
        def _fake_brief(kind, artifact_path, *, decisions=None, repo_root=None,
                        title=None, session_id=None):
            class _FakeBriefResult:
                decision_object = {
                    "directives": directives,
                    "judgment_points": [],
                    "artifact": {"path": rel, "lineage": {"output_path": rel}},
                }

            return _FakeBriefResult()

        monkeypatch.setattr(ba, "brief", _fake_brief)

        exit_code, report = ba_apply.apply(
            "handoff",
            str(plan_path),
            session_id="sid-c5-abort",
            repo_root=tmp_path,
        )

        assert exit_code == ba_apply.apply_base.APPLY_EXIT_PARTIAL_MUTATION
        assert report["failed_directive"] == "d6"

        held = session_claims.list_claims_by_session("sid-c5-abort", cwd=str(tmp_path))
        assert ("plan-claims", plan_slug) in held, (
            "C5/AC6: aborting d6 must leave the session's plan claim intact -- "
            f"got held claims {held!r} (expected ('plan-claims', {plan_slug!r}) present)"
        )


class TestC6cPinnedTestPassesUntouched:
    """AC5 pin: `test_handoff_kind_resolves_predecessor_order_and_
    predecessor_id_companion` (around line 220 of this file) covers the
    legacy/hand-authored/corrupted handoff record missing `handoff_id` --
    C4's plan-ness discriminator (`plan_id is not None`) must not disturb
    that field-walk path. This is not a NEW test -- it is a marker that the
    pinned test was verified passing at HEAD (and must stay passing after
    C4 lands). See the completion report for the actual pytest invocation
    and its current (HEAD) PASS status."""


class TestStandaloneHandoffApplyEndToEnd:
    """2026-08-04 break-class fix, primary pin: the LIVE reproduced break --
    `baton-assemble apply handoff --title "..."` with no predecessor and no
    plan claim (a standalone handoff) used to abort entirely at d5
    (`session-claim-cli: release-artifact: basename required`, rc=1),
    `apply`'s own d1 compensation then deleting the scaffold it had just
    minted, so the ceremony produced NOTHING. Drives a REAL `apply()` run
    (only the subprocess-shaped directives -- d1/d2 -- faked, matching
    `_ReplayHarness`'s own established pattern) and asserts it now succeeds
    end to end and lands the successor at a slugified, date-prefixed path."""

    def test_standalone_handoff_apply_succeeds_and_lands_slugified_file(
        self, tmp_path, monkeypatch
    ):
        import datetime

        repo = tmp_path / "repo"
        _init_repo(repo)
        for key in ("COORDINATOR_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "MUSE_SESSION_ID"):
            monkeypatch.delenv(key, raising=False)

        d1_calls: list[str] = []

        def _fake_d1(args, repo_root):
            out = next(a[len("--out="):] for a in args if a.startswith("--out="))
            d1_calls.append(out)

            def _flag(name: str) -> str | None:
                prefix = f"--{name}="
                return next(
                    (a[len(prefix):] or None for a in args if a.startswith(prefix)), None
                )

            _render_real_scaffold(
                repo_root / out,
                doc_type="handoff",
                title=_flag("title"),
                predecessor=_flag("predecessor"),
                predecessor_id=_flag("predecessor-id"),
                deliverable_id=_flag("deliverable-id"),
            )
            return {"cli": "coordinator-doc-new", "args": args}

        def _noop(name):
            def _fake(args, repo_root):
                return {"cli": name, "args": args}

            return _fake

        monkeypatch.setitem(ba_apply._CLI_DISPATCH, "coordinator-doc-new", _fake_d1)
        monkeypatch.setitem(ba_apply._CLI_DISPATCH, "lint-frontmatter", _noop("d2"))

        today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        exit_code, report = ba_apply.apply(
            "handoff",
            "",
            session_id="sid-standalone-e2e",
            repo_root=repo,
            title="some title here",
        )

        assert exit_code == ba_apply.APPLY_EXIT_OK, report
        assert report["landed"] == ["d1", "d1t", "d2"]
        assert d1_calls == [f"state/handoffs/{today[:7]}/{today}-some-title-here.md"]
        assert (repo / "state" / "handoffs" / today[:7] / f"{today}-some-title-here.md").is_file()


# ---------------------------------------------------------------------------
# C1 (2026-08-10 plan) -- d7, the carry gate inside apply()'s own transaction.
# Spec backlink: docs/plans/2026-08-10-the-carry-gate-nobody-put-inside-the-
# transaction.md, chunk C1.
# ---------------------------------------------------------------------------


class TestD7EmissionDiscriminator:
    """Mirrors `TestD6EmissionDiscriminator`'s own MECHANICAL discriminator
    convention: `kind == "handoff"` AND a real predecessor, never a
    judgment point."""

    def test_d7_emitted_for_handoff_with_named_predecessor(self, tmp_path):
        predecessor = _write_artifact(
            tmp_path / "state" / "handoffs" / "predecessor.md",
            ["handoff_id: hnd-1-1a2b3c"],
        )
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "h1.md",
            [
                "deliverable_id: DEL-1",
                f"predecessor: {predecessor.relative_to(tmp_path)}",
            ],
        )
        decision = ba.brief("handoff", str(artifact), repo_root=tmp_path).decision_object
        clis = {d["cli"] for d in decision["directives"]}
        assert "handoff-carry-gate" in clis
        d7 = next(d for d in decision["directives"] if d["cli"] == "handoff-carry-gate")
        assert d7["id"] == "d7"
        assert d7["args"] == [str(predecessor.relative_to(tmp_path))]
        assert d7["depends_on"] is None
        assert d7["already_satisfied"] is False

    def test_d7_runs_before_d1_scaffolds_the_successor(self, tmp_path):
        predecessor = _write_artifact(
            tmp_path / "state" / "handoffs" / "predecessor.md",
            ["handoff_id: hnd-1-1a2b3c"],
        )
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "h1.md",
            [
                "deliverable_id: DEL-1",
                f"predecessor: {predecessor.relative_to(tmp_path)}",
            ],
        )
        decision = ba.brief("handoff", str(artifact), repo_root=tmp_path).decision_object
        directive_ids = [d["id"] for d in decision["directives"]]
        assert directive_ids.index("d7") < directive_ids.index("d1")

    def test_d7_not_emitted_for_handoff_with_predecessor_none(self, tmp_path):
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "h1.md",
            ['deliverable_id: DEL-1', 'predecessor: "none"'],
        )
        decision = ba.brief("handoff", str(artifact), repo_root=tmp_path).decision_object
        clis = {d["cli"] for d in decision["directives"]}
        assert "handoff-carry-gate" not in clis

    def test_d7_not_emitted_for_spinoff_fork_kind(self, tmp_path):
        origin = _write_artifact(
            tmp_path / "state" / "handoffs" / "origin.md",
            ["deliverable_id: DEL-2", "handoff_id: hnd-2-1a2b3d"],
        )
        decision = ba.brief("spinoff", str(origin), repo_root=tmp_path).decision_object
        clis = {d["cli"] for d in decision["directives"]}
        assert "handoff-carry-gate" not in clis

    def test_d7_not_emitted_when_predecessor_absent_for_standalone_handoff(self, tmp_path):
        decision = ba.brief(
            "handoff", "", repo_root=tmp_path, title="a standalone handoff"
        ).decision_object
        clis = {d["cli"] for d in decision["directives"]}
        assert "handoff-carry-gate" not in clis


class TestDispatchHandoffCarryGate:
    """Unit-level coverage of `_dispatch_handoff_carry_gate` directly --
    isolates the raise-vs-return-value posture and the two distinct error
    classes (gate refusal vs. an unreadable predecessor) from the emission
    question `TestD7EmissionDiscriminator` covers above."""

    def test_raises_on_undeclared_state_fixture(self, tmp_path):
        """Cheapest undeclared-state shape: a terminal disposition with no
        disposition_detail. Must RAISE -- a returned error value lands in
        `landed` under a green `APPLY_EXIT_OK` (the exact defect
        `_dispatch_handoff_author_fork`/`_dispatch_handoff_stamp_phase` were
        each fixed for; see this module's own docstring)."""
        predecessor = _write_artifact(
            tmp_path / "state" / "handoffs" / "predecessor.md",
            [
                "handoff_id: hnd-pred-1a2b4c",
                "carried_items:",
                '  - carry_id: "carry-1"',
                '    description: "some unresolved item"',
                '    disposition: "closed"',
            ],
        )
        rel = str(predecessor.relative_to(tmp_path))

        # Constrain
        # the per-item violation REASON, not just the carry_id, so a defect
        # that strips the reason (e.g. `f"carry-1 refused"`) fails this test.
        with pytest.raises(
            RuntimeError,
            match=r"carry-1.*requires a non-empty disposition_detail",
        ):
            ba_apply._dispatch_handoff_carry_gate([rel], tmp_path)

    def test_raises_a_distinct_error_class_for_a_missing_predecessor(self, tmp_path):
        """A missing/unreadable predecessor file must raise a DIFFERENT
        error class from a gate refusal -- mirrors the CLI's own measured
        exit contract (1 = refusal, 2 = malformed/unreadable)."""
        with pytest.raises(ba_apply._CarryGatePredecessorUnreadable):
            ba_apply._dispatch_handoff_carry_gate(
                ["state/handoffs/does-not-exist.md"], tmp_path
            )

    def test_gate_refusal_is_never_the_unreadable_error_class(self, tmp_path):
        """The two failure classes must stay genuinely distinct, not just
        differently worded -- a refusal must not (even incidentally) be an
        instance of `_CarryGatePredecessorUnreadable`."""
        predecessor = _write_artifact(
            tmp_path / "state" / "handoffs" / "predecessor.md",
            [
                "handoff_id: hnd-pred-1a2b4c",
                "carried_items:",
                '  - carry_id: "carry-1"',
                '    disposition: "closed"',
            ],
        )
        rel = str(predecessor.relative_to(tmp_path))
        with pytest.raises(RuntimeError) as excinfo:
            ba_apply._dispatch_handoff_carry_gate([rel], tmp_path)
        assert not isinstance(excinfo.value, ba_apply._CarryGatePredecessorUnreadable)

    def test_silent_on_a_clean_predecessor(self, tmp_path):
        predecessor = _write_artifact(
            tmp_path / "state" / "handoffs" / "predecessor.md",
            [
                "handoff_id: hnd-pred-1a2b4c",
                "carried_items:",
                '  - carry_id: "carry-1"',
                '    description: "still open"',
                '    disposition: "carried"',
            ],
        )
        rel = str(predecessor.relative_to(tmp_path))
        result = ba_apply._dispatch_handoff_carry_gate([rel], tmp_path)
        assert result["result"]["ok"] is True

    def test_silent_when_predecessor_has_no_carried_items_at_all(self, tmp_path):
        predecessor = _write_artifact(
            tmp_path / "state" / "handoffs" / "predecessor.md",
            ["handoff_id: hnd-pred-1a2b4c"],
        )
        rel = str(predecessor.relative_to(tmp_path))
        result = ba_apply._dispatch_handoff_carry_gate([rel], tmp_path)
        assert result["result"]["ok"] is True


class TestD7ApplyEndToEnd:
    """Drives a REAL `apply()` run (only the subprocess-shaped directives --
    d1/d2/d4/d5/d6 -- faked, matching `_ReplayHarness`'s own established
    pattern) to prove d7 leaves `apply()`'s exit code and directive report
    byte-identical to their pre-change shape for both a clean predecessor
    and a predecessor carrying no `carried_items` at all (AC4)."""

    def _run(self, tmp_path, monkeypatch, predecessor_fm):
        for key in ("COORDINATOR_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "MUSE_SESSION_ID"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setattr(ba, "resolve_operator_config", lambda: dict(_FAKE_OPERATOR_CONFIG))

        repo = tmp_path / "repo"
        _init_repo(repo)

        pred_rel = "state/handoffs/predecessor.md"
        _write_artifact(repo / pred_rel, predecessor_fm)
        _git(repo, "add", pred_rel)
        _git(repo, "commit", "-m", "add predecessor")

        h1_rel = "state/handoffs/h1.md"
        _write_artifact(
            repo / h1_rel,
            [
                "deliverable_id: DEL-1",
                f"predecessor: {pred_rel}",
                "claimed_at: 2026-07-27T09:00:00Z",
                "claimed_by: test-session",
            ],
        )
        _git(repo, "add", h1_rel)
        _git(repo, "commit", "-m", "add h1")

        def _fake_d1(args, repo_root):
            out = next(a[len("--out="):] for a in args if a.startswith("--out="))

            def _flag(name: str) -> str | None:
                prefix = f"--{name}="
                return next(
                    (a[len(prefix):] or None for a in args if a.startswith(prefix)), None
                )

            _render_real_scaffold(
                repo_root / out,
                doc_type=_flag("type") or "handoff",
                title=_flag("title"),
                predecessor=_flag("predecessor"),
                predecessor_id=_flag("predecessor-id"),
                deliverable_id=_flag("deliverable-id"),
            )
            return {"cli": "coordinator-doc-new", "args": args}

        def _noop(name):
            def _fake(args, repo_root):
                return {"cli": name, "args": args}

            return _fake

        monkeypatch.setitem(ba_apply._CLI_DISPATCH, "coordinator-doc-new", _fake_d1)
        monkeypatch.setitem(ba_apply._CLI_DISPATCH, "lint-frontmatter", _noop("d2"))
        monkeypatch.setitem(ba_apply._CLI_DISPATCH, "session-claim-cli", _noop("d5"))
        monkeypatch.setitem(
            ba_apply._CLI_DISPATCH, "handoff.supersede_predecessor", _noop("d6")
        )

        return ba_apply.apply(
            "handoff", h1_rel, session_id="test-session", repo_root=repo
        )

    def test_clean_predecessor_leaves_apply_unchanged(self, tmp_path, monkeypatch):
        exit_code, report = self._run(
            tmp_path,
            monkeypatch,
            [
                "handoff_id: hnd-pred-1a2b4c",
                'predecessor: "none"',
                "carried_items:",
                '  - carry_id: "carry-1"',
                '    description: "still open"',
                '    disposition: "carried"',
            ],
        )
        assert exit_code == ba_apply.APPLY_EXIT_OK, report
        assert report["landed"] == ["d7", "d1", "d1t", "d2", "d5", "d6"]
        assert report["degraded"] == []

    def test_predecessor_with_no_carried_items_leaves_apply_unchanged(
        self, tmp_path, monkeypatch
    ):
        exit_code, report = self._run(
            tmp_path,
            monkeypatch,
            ["handoff_id: hnd-pred-1a2b4c", 'predecessor: "none"'],
        )
        assert exit_code == ba_apply.APPLY_EXIT_OK, report
        assert report["landed"] == ["d7", "d1", "d1t", "d2", "d5", "d6"]
        assert report["degraded"] == []

    def test_undeclared_state_predecessor_aborts_the_whole_apply(self, tmp_path, monkeypatch):
        exit_code, report = self._run(
            tmp_path,
            monkeypatch,
            [
                "handoff_id: hnd-pred-1a2b4c",
                'predecessor: "none"',
                "carried_items:",
                '  - carry_id: "carry-1"',
                '    disposition: "closed"',
            ],
        )
        assert exit_code == ba_apply.apply_base.APPLY_EXIT_PARTIAL_MUTATION
        assert report["failed_directive"] == "d7"
        assert "d1" not in report.get("landed", [])


class TestSuccessorSideFanInDownEdge:
    """sedge-02 -- d1 writes the successor-side `additional_predecessors`
    down-edge matching the up-edges `d6*` already stamps on every fan-in leg.

    Spec: roadmap stub sedge-02, state/roadmap/sedge-2026-08-06/ §
    "Successor-side back-edge on a fan-in". Before this, a fan-in successor
    carried N up-edges and zero down-edges, so legs 2..N became unreachable
    from the successor the moment they were archived.
    """

    @staticmethod
    def _seed_handoff_claim(repo_root: Path, session_id: str, basename: str, claimed_at: str) -> None:
        claims_dir = hub_for_common(repo_root / ".git") / "handoff-claims" / basename
        claims_dir.mkdir(parents=True, exist_ok=True)
        (claims_dir / "session_id").write_text(session_id, encoding="utf-8")
        (claims_dir / "claimed_at").write_text(claimed_at, encoding="utf-8")

    def _fan_in_decision(self, tmp_path, monkeypatch):
        """Two held claims -> one primary + one additional predecessor."""
        _init_repo(tmp_path)
        primary = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-21-second-alpha.md",
            ["deliverable_id: DEL-1", "handoff_id: hnd-primary-1a2b46"],
        )
        extra = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-20-first-alpha.md",
            ["deliverable_id: DEL-1", "handoff_id: hnd-extra-1a2b50"],
        )
        self._seed_handoff_claim(tmp_path, "sid-fanin", primary.name, "2026-07-20T09:00:00Z")
        self._seed_handoff_claim(tmp_path, "sid-fanin", extra.name, "2026-07-20T10:00:00Z")
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-fanin")
        return ba.brief("handoff", "", repo_root=tmp_path).decision_object, primary, extra

    def test_d1_threads_every_additional_predecessor(self, tmp_path, monkeypatch):
        """AC4 -- the resolved fan-in list reaches d1 as repeated flags."""
        decision, _primary, extra = self._fan_in_decision(tmp_path, monkeypatch)
        d1 = next(d for d in decision["directives"] if d["id"] == "d1")

        assert (
            f"--additional-predecessor={extra.relative_to(tmp_path).as_posix()}" in d1["args"]
        ), d1["args"]

    def test_no_fan_in_emits_no_additional_predecessor_flag(self, tmp_path):
        """AC4 -- a single-predecessor run's d1 args stay byte-identical to
        their pre-sedge-02 shape: the flag appears only on an actual fan-in."""
        predecessor = _write_artifact(
            tmp_path / "state" / "handoffs" / "predecessor.md",
            ["handoff_id: hnd-pred-1a2b4c"],
        )
        decision = ba.brief("handoff", str(predecessor), repo_root=tmp_path).decision_object
        d1 = next(d for d in decision["directives"] if d["id"] == "d1")

        assert not any(a.startswith("--additional-predecessor=") for a in d1["args"]), d1["args"]

    def test_down_edge_lands_at_d1_strictly_before_every_d6(self, tmp_path, monkeypatch):
        """AC4 -- ordering discipline. `apply_base.execute_directives` has no
        rollback and the `d6*` predecessor mutations are deliberately emitted
        last, so the down-edge must ride d1 and no new post-d6 directive may
        exist to carry it.
        """
        decision, _primary, _extra = self._fan_in_decision(tmp_path, monkeypatch)
        ids = [d["id"] for d in decision["directives"]]
        d6_positions = [i for i, d in enumerate(decision["directives"])
                        if d["cli"] == "handoff.supersede_predecessor"]

        assert ids.index("d1") < min(d6_positions), ids
        # No directive after the last d6 writes the down-edge.
        for directive in decision["directives"][max(d6_positions) + 1:]:
            assert not any(
                str(a).startswith("--additional-predecessor=") for a in directive["args"]
            ), f"post-d6 directive {directive['id']} carries the down-edge"

    def test_every_entry_is_rendered_repo_relative(self, tmp_path, monkeypatch):
        """AC2 -- normalization is load-bearing, not cosmetic: the schema's
        duplicate-of-primary rule is exact-string, so an absolute entry would
        evade the very check the normalized primary is subject to."""
        decision, _primary, _extra = self._fan_in_decision(tmp_path, monkeypatch)
        d1 = next(d for d in decision["directives"] if d["id"] == "d1")
        emitted = [
            a.split("=", 1)[1] for a in d1["args"]
            if a.startswith("--additional-predecessor=")
        ]

        assert emitted
        for value in emitted:
            assert not Path(value).is_absolute(), value
            assert "\\" not in value, value

    def test_replay_skipping_d1_names_the_unwritten_down_edge(self, tmp_path, monkeypatch):
        """AC7 -- the replay hazard, asserted as DOCUMENTED behaviour rather
        than silent field loss.

        d1 is `already_satisfied` when its `--out` already exists, and the
        down-edge is written by d1 and only by d1. On a resumed run the write
        therefore does not happen. That is acceptable only because it is
        announced: this asserts the reason string names the specific legs, so
        `report["replayed"]` tells the operator exactly what to add by hand.
        """
        _init_repo(tmp_path)
        # A prior attempt of this same run scaffolded the successor (in its
        # month shard) and aborted before d6. The predecessor-side
        # `continued_into` route is not used here: the predecessor resolver
        # follows `continued_into` to the live leaf, so a recorded successor
        # becomes the predecessor itself. The scaffold's own `predecessor:`
        # pointer plus this session's `authoring_session` is what makes d1
        # `already_satisfied` (`_adopt_prior_attempt_scaffold_path`).
        recorded_successor = "state/handoffs/2026-07/2026-07-22-prior-attempt-successor.md"
        primary = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-21-second-alpha.md",
            [
                "deliverable_id: DEL-1",
                "handoff_id: hnd-primary-1a2b46",
                "claimed_at: 2026-07-20T10:00:00Z",
                "claimed_by: sid-fanin",
            ],
        )
        extra = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-20-first-alpha.md",
            ["deliverable_id: DEL-1", "handoff_id: hnd-extra-1a2b50"],
        )
        _write_artifact(
            tmp_path / recorded_successor,
            [
                "kind: session-handoff",
                "predecessor: state/handoffs/2026-07-21-second-alpha.md",
                "authoring_session: sid-fanin",
            ],
        )
        self._seed_handoff_claim(tmp_path, "sid-fanin", primary.name, "2026-07-20T09:00:00Z")
        self._seed_handoff_claim(tmp_path, "sid-fanin", extra.name, "2026-07-20T10:00:00Z")
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-fanin")

        replayed = ba.brief("handoff", "", repo_root=tmp_path).decision_object
        d1_replayed = next(d for d in replayed["directives"] if d["id"] == "d1")

        assert d1_replayed["already_satisfied"] is True
        reason = d1_replayed["already_satisfied_reason"]
        assert "additional predecessor" in reason, reason
        assert extra.relative_to(tmp_path).as_posix() in reason, reason

    def test_clean_run_reason_key_absent_even_on_a_fan_in(self, tmp_path, monkeypatch):
        """AC7 -- the replay note rides `already_satisfied_reason`, which a
        clean run must not carry at all (pins the existing invariant that a
        clean run's directive dicts keep their pre-replay shape)."""
        decision, _primary, _extra = self._fan_in_decision(tmp_path, monkeypatch)
        d1 = next(d for d in decision["directives"] if d["id"] == "d1")

        assert d1["already_satisfied"] is False
        assert "already_satisfied_reason" not in d1

    def test_tied_claimed_at_still_writes_the_down_edge_unconditionally(self, tmp_path, monkeypatch):
        """AC6 -- the unconditional-vs-gated decision, exercised on exactly the
        case that motivated the question.

        `_resolve_held_handoff_for_session` documents its own tie-break as
        ARBITRARY (alphabetical basename `sorted()`, not temporal) when
        `claimed_at` ties. sedge-02 decided the write stays UNCONDITIONAL
        anyway: the arbitrariness determines which leg is PRIMARY -- an
        ordering question owned by sedge-14 -- while the fan-in SET recorded
        here is order-independent. Whichever leg wins the coin-flip, the other
        must still be recorded, because `d6*` stamps its up-edge either way and
        a gate here would restore the N-up/zero-down asymmetry.
        """
        _init_repo(tmp_path)
        alpha = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-20-alpha.md",
            ["deliverable_id: DEL-1", "handoff_id: hnd-alpha-1a2b46"],
        )
        beta = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-20-beta.md",
            ["deliverable_id: DEL-1", "handoff_id: hnd-beta-1a2b50"],
        )
        tied = "2026-07-20T09:00:00Z"
        self._seed_handoff_claim(tmp_path, "sid-tied", alpha.name, tied)
        self._seed_handoff_claim(tmp_path, "sid-tied", beta.name, tied)
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-tied")

        decision = ba.brief("handoff", "", repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]
        d1 = next(d for d in decision["directives"] if d["id"] == "d1")
        emitted = {
            a.split("=", 1)[1] for a in d1["args"]
            if a.startswith("--additional-predecessor=")
        }

        both = {
            alpha.relative_to(tmp_path).as_posix(),
            beta.relative_to(tmp_path).as_posix(),
        }
        primary = lineage["predecessor"]
        # No judgment point gates the write -- it is not deferred to an operator.
        assert not any(
            "additional_predecessor" in f"{jp.get('id', '')} {jp.get('question', '')}".lower()
            for jp in decision.get("judgment_points") or []
        ), decision.get("judgment_points")
        # Exactly the non-primary leg is recorded, whichever way the tie fell.
        assert emitted == both - {primary}, (emitted, primary)
        assert len(emitted) == 1

        # And every leg gets its up-edge, so the down-edge count matches N-1.
        d6s = [d for d in decision["directives"] if d["cli"] == "handoff.supersede_predecessor"]
        assert len(d6s) == len(emitted) + 1

    def test_three_leg_fan_in_threads_every_additional_predecessor(self, tmp_path, monkeypatch):
        """Every other test in
        this class exercises exactly one additional predecessor, so the
        per-entry `--additional-predecessor=` loop at d1 is only ever proven
        at N=1; a regression that emitted just the first leg, or that
        collapsed the list into a single flag, would still pass the whole
        suite. This seeds THREE held claims (one primary, two additional) and
        asserts both additional legs individually reach d1's args, each
        normalized repo-relative, in the earliest-claimed-first order
        `_resolve_held_handoff_for_session` documents.
        """
        _init_repo(tmp_path)
        primary = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-21-third-alpha.md",
            ["deliverable_id: DEL-1", "handoff_id: hnd-primary-1a2b47"],
        )
        extra_first = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-19-first-extra.md",
            ["deliverable_id: DEL-1", "handoff_id: hnd-extra-1a2b51"],
        )
        extra_second = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-20-second-extra.md",
            ["deliverable_id: DEL-1", "handoff_id: hnd-extra-1a2b52"],
        )
        self._seed_handoff_claim(tmp_path, "sid-threeway", primary.name, "2026-07-20T09:00:00Z")
        self._seed_handoff_claim(tmp_path, "sid-threeway", extra_first.name, "2026-07-20T10:00:00Z")
        self._seed_handoff_claim(tmp_path, "sid-threeway", extra_second.name, "2026-07-20T11:00:00Z")
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-threeway")

        decision = ba.brief("handoff", "", repo_root=tmp_path).decision_object
        d1 = next(d for d in decision["directives"] if d["id"] == "d1")
        additional_flags = [
            a.split("=", 1)[1] for a in d1["args"]
            if a.startswith("--additional-predecessor=")
        ]

        expected_first = extra_first.relative_to(tmp_path).as_posix()
        expected_second = extra_second.relative_to(tmp_path).as_posix()

        # Both legs present -- neither dropped nor collapsed into one flag.
        assert additional_flags.count(expected_first) == 1
        assert additional_flags.count(expected_second) == 1
        assert len(additional_flags) == 2

        # Stable, earliest-claimed-first order -- not incidental list order.
        assert additional_flags == [expected_first, expected_second]

        # Every leg's up-edge is stamped too -- N=3 keeps the up/down parity.
        d6s = [d for d in decision["directives"] if d["cli"] == "handoff.supersede_predecessor"]
        assert len(d6s) == len(additional_flags) + 1


# ---------------------------------------------------------------------------
# C1/C3 -- a closed predecessor is terminal and is EXEMPT from supersede.
# Spec backlink: docs/plans/2026-08-13-closed-baton-is-terminal-d6-declines-
# per-predecessor.md, chunk C1 (`_build_directives` re-keyed twin of the
# roadmap-baton decline, on `deployment_state` instead of `kind`, moved
# PER-PREDECESSOR inside the `all_predecessors` loop rather than hoisted
# outside it). Mirrors `TestC3RoadmapBatonPredecessorDeclinesD6`'s and
# `TestSelfResolutionFromClaimLedger`'s fixture shapes.
# ---------------------------------------------------------------------------


class TestClosedPredecessorDeclinesD6PerPredecessor:
    """A predecessor whose own frontmatter carries `deployment_state: closed`
    + `closed_reason: <reason>` is terminal -- superseding it would flip
    `deployment_state` to `continued` and strand `closed_reason` against the
    bidirectional schema rule (`_cf_closed_reason_required`). Unlike the
    roadmap-baton gate (primary-only, hoisted outside the loop), this decline
    is keyed PER-PREDECESSOR inside the loop: a closed predecessor's own
    d6/d6-N is skipped, every other predecessor's directive still arms, and
    the mint completes."""

    def _seed_handoff_claim(
        self,
        repo_root: Path,
        session_id: str,
        basename: str,
        claimed_at: str | None = None,
    ) -> None:
        claims_dir = hub_for_common(repo_root / ".git") / "handoff-claims" / basename
        claims_dir.mkdir(parents=True, exist_ok=True)
        (claims_dir / "session_id").write_text(session_id, encoding="utf-8")
        if claimed_at is not None:
            (claims_dir / "claimed_at").write_text(claimed_at, encoding="utf-8")

    def _two_predecessor_fan_in(self, tmp_path: Path, monkeypatch):
        """Predecessor 1 open, predecessor 2 closed with
        `closed_reason: displaced` -- the filed bug's exact regression
        shape (fan-in whose predecessor set includes a deliberately-closed
        baton)."""
        _init_repo(tmp_path)
        predecessor_1 = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-08-10-open-predecessor.md",
            ["deliverable_id: DEL-1", "handoff_id: hnd-open-1a2b60"],
        )
        predecessor_2 = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-08-11-closed-predecessor.md",
            [
                "deliverable_id: DEL-2",
                "handoff_id: hnd-closed-1a2b61",
                "deployment_state: closed",
                "closed_reason: displaced",
            ],
        )
        self._seed_handoff_claim(
            tmp_path, "sid-closed-fan-in", predecessor_1.name, claimed_at="2026-08-10T09:00:00Z"
        )
        self._seed_handoff_claim(
            tmp_path, "sid-closed-fan-in", predecessor_2.name, claimed_at="2026-08-10T10:00:00Z"
        )
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-closed-fan-in")
        return predecessor_1, predecessor_2

    def test_d6_arms_for_open_predecessor_and_declines_for_closed_one(self, tmp_path, monkeypatch):
        predecessor_1, predecessor_2 = self._two_predecessor_fan_in(tmp_path, monkeypatch)
        decision = ba.brief("handoff", "", repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]
        assert lineage["predecessor"] == predecessor_1.relative_to(tmp_path).as_posix()
        assert lineage["additional_predecessors"] == [
            predecessor_2.relative_to(tmp_path).as_posix()
        ]

        d6s = {
            d["id"]: d for d in decision["directives"] if d["cli"] == "handoff.supersede_predecessor"
        }
        assert "d6" in d6s, "AC1/AC3: open predecessor 1 must still arm d6"
        assert "d6-2" not in d6s, "AC1/AC3: closed predecessor 2 must NOT arm d6-2"

    def test_d6_declines_when_the_primary_predecessor_itself_is_closed(self, tmp_path, monkeypatch):
        """Review coverage gap (2026-08-13): AC3's own language is 'keyed
        per-predecessor' -- the existing fixtures only exercise an
        ADDITIONAL (predecessor 2) closure. Cover the mirror case: the
        PRIMARY predecessor (index 0, id 'd6') is closed and the additional
        predecessor is open. `d6` must be skipped, `d6-2` must still arm for
        the open sibling, and the mint completes (does not abort)."""
        _init_repo(tmp_path)
        predecessor_1 = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-08-10-closed-primary.md",
            [
                "deliverable_id: DEL-1",
                "handoff_id: hnd-closed-primary-1a2b66",
                "deployment_state: closed",
                "closed_reason: cancelled",
            ],
        )
        predecessor_2 = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-08-11-open-additional.md",
            ["deliverable_id: DEL-2", "handoff_id: hnd-open-additional-1a2b67"],
        )
        self._seed_handoff_claim(
            tmp_path, "sid-closed-primary", predecessor_1.name, claimed_at="2026-08-10T09:00:00Z"
        )
        self._seed_handoff_claim(
            tmp_path, "sid-closed-primary", predecessor_2.name, claimed_at="2026-08-10T10:00:00Z"
        )
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-closed-primary")

        decision = ba.brief("handoff", "", repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]
        assert lineage["predecessor"] == predecessor_1.relative_to(tmp_path).as_posix()
        assert lineage["additional_predecessors"] == [
            predecessor_2.relative_to(tmp_path).as_posix()
        ]

        d6s = {
            d["id"]: d for d in decision["directives"] if d["cli"] == "handoff.supersede_predecessor"
        }
        assert "d6" not in d6s, "AC1/AC3: closed PRIMARY predecessor must NOT arm d6"
        assert "d6-2" in d6s, "AC1/AC3: open additional predecessor 2 must still arm d6-2"

        jp_ids = {jp["id"] for jp in decision["judgment_points"]}
        assert "d6-closed-predecessor-decline" in jp_ids, (
            "AC2: the primary's own decline point (id 'd6-closed-predecessor-"
            f"decline') must be surfaced -- got jp ids {jp_ids!r}"
        )

    def test_brief_carries_closed_predecessor_decline_point_naming_reason(self, tmp_path, monkeypatch):
        _predecessor_1, predecessor_2 = self._two_predecessor_fan_in(tmp_path, monkeypatch)
        decision = ba.brief("handoff", "", repo_root=tmp_path).decision_object
        jp = next(
            (
                jp
                for jp in decision["judgment_points"]
                if jp["id"] == "d6-2-closed-predecessor-decline"
            ),
            None,
        )
        assert jp is not None, (
            "AC2: expected a 'd6-2-closed-predecessor-decline' judgment "
            "point naming predecessor 2's own d6 id -- got ids "
            f"{[j['id'] for j in decision['judgment_points']]!r}"
        )
        jp_text = " ".join(str(jp.get(field, "")) for field in ("question", "reason", "evidence"))
        assert predecessor_2.relative_to(tmp_path).as_posix() in jp_text
        assert "displaced" in jp_text

        values = {d["value"] for d in jp["dispositions"]}
        assert values == {"leave-closed", "force-supersede"}

    def test_force_supersede_rearms_only_that_predecessors_d6_id(self, tmp_path, monkeypatch):
        """Review coverage gap (2026-08-13): the two-predecessor fixture
        (open primary + one closed additional) cannot observe isolation --
        the open primary's d6 arms regardless because it was never gated,
        so a defect that resolved `force-supersede` globally across every
        `*-closed-predecessor-decline` id would pass identically. Add a
        SECOND closed additional predecessor, name only the first in
        force-supersede, and assert the second's own edge stays declined
        and its own decline point still surfaces."""
        _predecessor_1, _predecessor_2 = self._two_predecessor_fan_in(tmp_path, monkeypatch)
        predecessor_3 = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-08-11-closed-predecessor-2.md",
            [
                "deliverable_id: DEL-3",
                "handoff_id: hnd-closed2-1a2b78",
                "deployment_state: closed",
                "closed_reason: displaced",
            ],
        )
        self._seed_handoff_claim(
            tmp_path, "sid-closed-fan-in", predecessor_3.name, claimed_at="2026-08-10T11:00:00Z"
        )
        decision = ba.brief(
            "handoff",
            "",
            decisions={
                "d6-2-closed-predecessor-decline": {"disposition": "force-supersede"},
            },
            repo_root=tmp_path,
        ).decision_object

        d6_ids = {
            d["id"] for d in decision["directives"] if d["cli"] == "handoff.supersede_predecessor"
        }
        assert d6_ids == {"d6", "d6-2"}, (
            "AC2: force-supersede must re-arm ONLY the named predecessor's "
            f"d6 id -- 'd6-3' (the other, un-named closed predecessor) must "
            f"stay declined -- got {d6_ids!r}"
        )

        jp_ids = {jp["id"] for jp in decision["judgment_points"]}
        assert "d6-3-closed-predecessor-decline" in jp_ids, (
            "the other closed predecessor's own decline point must still "
            f"be surfaced (undecided) -- got jp ids {jp_ids!r}"
        )

    def test_roadmap_baton_primary_with_closed_additional_surfaces_only_the_closed_decline(
        self, tmp_path, monkeypatch
    ):
        """RE-POINTED (DR-172, 2026-08-18, C10) from
        `test_roadmap_baton_primary_with_closed_additional_surfaces_both_
        declines`: the roadmap-baton primary's own `d6-roadmap-baton-
        decline` is retired -- it no longer fires regardless of the
        additional predecessor's state. Only the closed additional
        predecessor's own `d6-2-closed-predecessor-decline` remains, and d6
        (the now-unconditional roadmap-baton edge) arms while d6-2 (the
        closed edge) stays declined."""
        _init_repo(tmp_path)
        predecessor_1 = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-08-10-roadmap-baton-primary.md",
            [
                "deliverable_id: DEL-1",
                "handoff_id: hnd-baton-primary-1a2b64",
                "kind: roadmap-baton",
                'predecessor: "none"',
            ],
        )
        predecessor_2 = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-08-11-closed-additional.md",
            [
                "deliverable_id: DEL-2",
                "handoff_id: hnd-closed-additional-1a2b65",
                "deployment_state: closed",
                "closed_reason: displaced",
            ],
        )
        self._seed_handoff_claim(
            tmp_path,
            "sid-baton-primary-closed-additional",
            predecessor_1.name,
            claimed_at="2026-08-10T09:00:00Z",
        )
        self._seed_handoff_claim(
            tmp_path,
            "sid-baton-primary-closed-additional",
            predecessor_2.name,
            claimed_at="2026-08-10T10:00:00Z",
        )
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-baton-primary-closed-additional")

        decision = ba.brief("handoff", "", repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]
        assert lineage["additional_predecessors"] == [
            predecessor_2.relative_to(tmp_path).as_posix()
        ], "fixture must exercise a genuine fan-in for this scenario to be meaningful"

        jp_ids = {jp["id"] for jp in decision["judgment_points"]}
        assert "d6-2-closed-predecessor-decline" in jp_ids, (
            "the closed additional predecessor's own decline must still "
            f"surface -- got jp ids {jp_ids!r}"
        )
        assert "d6-roadmap-baton-decline" not in jp_ids, (
            "C10: the retired kind-first decline must never be surfaced"
        )

        d6_ids = {
            d["id"] for d in decision["directives"] if d["cli"] == "handoff.supersede_predecessor"
        }
        assert d6_ids == {"d6"}, (
            "the roadmap-baton primary arms unconditionally; only the "
            f"closed additional (d6-2) stays declined -- got {d6_ids!r}"
        )

    def test_all_open_fan_in_brief_is_unchanged(self, tmp_path, monkeypatch):
        """No-regression guard on the common path: an all-open fan-in never
        surfaces a closed-predecessor decline point and both d6/d6-2 arm,
        exactly as before this change."""
        _init_repo(tmp_path)
        predecessor_1 = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-08-10-open-a.md",
            ["deliverable_id: DEL-1", "handoff_id: hnd-open-a-1a2b62"],
        )
        predecessor_2 = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-08-11-open-b.md",
            ["deliverable_id: DEL-2", "handoff_id: hnd-open-b-1a2b63"],
        )
        self._seed_handoff_claim(
            tmp_path, "sid-all-open", predecessor_1.name, claimed_at="2026-08-10T09:00:00Z"
        )
        self._seed_handoff_claim(
            tmp_path, "sid-all-open", predecessor_2.name, claimed_at="2026-08-10T10:00:00Z"
        )
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-all-open")

        decision = ba.brief("handoff", "", repo_root=tmp_path).decision_object
        d6_ids = {
            d["id"] for d in decision["directives"] if d["cli"] == "handoff.supersede_predecessor"
        }
        assert d6_ids == {"d6", "d6-2"}
        jp_ids = {jp["id"] for jp in decision["judgment_points"]}
        assert not any(jp_id.endswith("-closed-predecessor-decline") for jp_id in jp_ids)

    def test_predecessor_both_roadmap_baton_and_closed_surfaces_only_the_closed_decline(
        self, tmp_path, monkeypatch
    ):
        """RE-POINTED (DR-172, 2026-08-18, C10) from
        `test_predecessor_both_roadmap_baton_and_closed_surfaces_only_
        roadmap_baton_decline`: the roadmap-baton-first precedence this test
        used to pin (Review coordinatorcode-reviewer-e58adcaa Finding P2) no
        longer applies -- the roadmap-baton decline it was ordered ahead of
        is retired entirely, so for a predecessor that is simultaneously
        `kind: roadmap-baton` AND `deployment_state: closed`, the
        closed-baton gate is now the ONLY decline reachable, and it
        surfaces immediately -- no longer gated behind resolving a
        roadmap-baton decision first."""
        _init_repo(tmp_path)
        predecessor = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-08-10-baton-and-closed.md",
            [
                "deliverable_id: DEL-1",
                "handoff_id: hnd-baton-and-closed-1a2b68",
                "kind: roadmap-baton",
                "deployment_state: closed",
                "closed_reason: displaced",
                'predecessor: "none"',
            ],
        )
        self._seed_handoff_claim(
            tmp_path, "sid-baton-and-closed", predecessor.name, claimed_at="2026-08-10T09:00:00Z"
        )
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-baton-and-closed")

        decision = ba.brief("handoff", "", repo_root=tmp_path).decision_object
        jp_ids = {jp["id"] for jp in decision["judgment_points"]}
        assert "d6-roadmap-baton-decline" not in jp_ids, (
            "C10: the retired kind-first decline must never be surfaced"
        )
        assert "d6-closed-predecessor-decline" in jp_ids, (
            f"the closed-baton gate must surface immediately -- got {jp_ids!r}"
        )
        d6_ids = {
            d["id"] for d in decision["directives"] if d["cli"] == "handoff.supersede_predecessor"
        }
        assert d6_ids == set(), f"the closed predecessor must not arm d6 -- got {d6_ids!r}"

        # Force-superseding the closed decline arms d6 directly now -- no
        # roadmap-baton decision is in the way any more.
        rearmed = ba.brief(
            "handoff",
            "",
            decisions={"d6-closed-predecessor-decline": {"disposition": "force-supersede"}},
            repo_root=tmp_path,
        ).decision_object
        rearmed_d6_ids = {
            d["id"] for d in rearmed["directives"] if d["cli"] == "handoff.supersede_predecessor"
        }
        assert rearmed_d6_ids == {"d6"}, (
            "force-superseding the closed decline arms d6 -- got "
            f"{rearmed_d6_ids!r}"
        )


# ---------------------------------------------------------------------------
# Bug fix (2026-08-13): "the roadmap-baton supersede gate reads only the
# primary predecessor, so a fan-in leaks both ways"
# (state/bug-backlog/2026-08-13-the-roadmap-baton-supersede-gate-reads-o-
# 8a52f62d5380.yaml) -- HISTORICAL. The per-predecessor roadmap-baton gate
# this bug fix scoped is RETIRED (DR-172, 2026-08-18, plan
# a-session-always-has-a-baton chunk C10): a roadmap-baton predecessor now
# supersedes exactly like any other, so there is no fan-in leak class left
# for this gate to have (neither leak's failure mode -- a stray refusal, or
# a stray blanket decline -- is reachable when nothing declines on `kind`
# any more). `TestRoadmapBatonDeclinesD6PerPredecessor`'s four tests below
# are RE-POINTED to assert the new unconditional-arming behaviour across
# the same fan-in shapes, rather than deleted -- per this chunk's own
# re-point-don't-delete instruction.
# ---------------------------------------------------------------------------


class TestRoadmapBatonDeclinesD6PerPredecessor:
    """RE-POINTED (DR-172, C10): a roadmap-baton predecessor's own d6/d6-N
    now arms exactly like any other predecessor's, regardless of whether it
    is the primary or an additional predecessor in a fan-in -- there is no
    more decline to skip."""

    def _seed_handoff_claim(
        self,
        repo_root: Path,
        session_id: str,
        basename: str,
        claimed_at: str | None = None,
    ) -> None:
        claims_dir = hub_for_common(repo_root / ".git") / "handoff-claims" / basename
        claims_dir.mkdir(parents=True, exist_ok=True)
        (claims_dir / "session_id").write_text(session_id, encoding="utf-8")
        if claimed_at is not None:
            (claims_dir / "claimed_at").write_text(claimed_at, encoding="utf-8")

    def test_ordinary_primary_and_roadmap_baton_additional_both_arm(
        self, tmp_path, monkeypatch
    ):
        """RE-POINTED from `test_leak_1_...`: an ordinary primary + a
        roadmap-baton additional predecessor both arm their own d6/d6-N now
        -- the kind-first decline that used to skip the baton edge is
        retired."""
        _init_repo(tmp_path)
        predecessor_1 = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-08-13-ordinary-primary.md",
            ["deliverable_id: DEL-1", "handoff_id: hnd-ordinary-primary-1a2b70"],
        )
        predecessor_2 = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-08-13-roadmap-baton-additional.md",
            [
                "deliverable_id: DEL-2",
                "handoff_id: hnd-baton-additional-1a2b71",
                "kind: roadmap-baton",
                'predecessor: "none"',
            ],
        )
        self._seed_handoff_claim(
            tmp_path, "sid-leak1", predecessor_1.name, claimed_at="2026-08-13T09:00:00Z"
        )
        self._seed_handoff_claim(
            tmp_path, "sid-leak1", predecessor_2.name, claimed_at="2026-08-13T10:00:00Z"
        )
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-leak1")

        decision = ba.brief("handoff", "", repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]
        assert lineage["predecessor"] == predecessor_1.relative_to(tmp_path).as_posix()
        assert lineage["additional_predecessors"] == [
            predecessor_2.relative_to(tmp_path).as_posix()
        ]

        d6_ids = {
            d["id"] for d in decision["directives"] if d["cli"] == "handoff.supersede_predecessor"
        }
        assert d6_ids == {"d6", "d6-2"}, (
            f"C10: both edges must arm unconditionally -- got {d6_ids!r}"
        )

        jp_ids = {jp["id"] for jp in decision["judgment_points"]}
        assert not any(jp_id.endswith("-roadmap-baton-decline") for jp_id in jp_ids), (
            f"C10: no roadmap-baton decline may be surfaced -- got jp ids {jp_ids!r}"
        )

    def test_roadmap_baton_primary_and_ordinary_additional_both_arm(
        self, tmp_path, monkeypatch
    ):
        """RE-POINTED from `test_leak_2_...`: a roadmap-baton primary and an
        ordinary additional predecessor both arm their own d6/d6-N now."""
        _init_repo(tmp_path)
        predecessor_1 = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-08-13-roadmap-baton-primary.md",
            [
                "deliverable_id: DEL-1",
                "handoff_id: hnd-baton-primary-1a2b72",
                "kind: roadmap-baton",
                'predecessor: "none"',
            ],
        )
        predecessor_2 = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-08-13-ordinary-additional.md",
            ["deliverable_id: DEL-2", "handoff_id: hnd-ordinary-additional-1a2b73"],
        )
        self._seed_handoff_claim(
            tmp_path, "sid-leak2", predecessor_1.name, claimed_at="2026-08-13T09:00:00Z"
        )
        self._seed_handoff_claim(
            tmp_path, "sid-leak2", predecessor_2.name, claimed_at="2026-08-13T10:00:00Z"
        )
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-leak2")

        decision = ba.brief("handoff", "", repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]
        assert lineage["predecessor"] == predecessor_1.relative_to(tmp_path).as_posix()
        assert lineage["additional_predecessors"] == [
            predecessor_2.relative_to(tmp_path).as_posix()
        ]

        d6_ids = {
            d["id"] for d in decision["directives"] if d["cli"] == "handoff.supersede_predecessor"
        }
        assert d6_ids == {"d6", "d6-2"}, (
            f"C10: both edges must arm unconditionally -- got {d6_ids!r}"
        )

        jp_ids = {jp["id"] for jp in decision["judgment_points"]}
        assert not any(jp_id.endswith("-roadmap-baton-decline") for jp_id in jp_ids), (
            f"C10: no roadmap-baton decline may be surfaced -- got jp ids {jp_ids!r}"
        )

        d1 = next(d for d in decision["directives"] if d["cli"] == "coordinator-doc-new")
        assert "--type=roadmap-baton" in d1["args"], (
            "C10 Part 2: the primary is kind: roadmap-baton -- the "
            f"successor must mint as one -- got args {d1['args']!r}"
        )

    def test_two_roadmap_baton_predecessors_both_arm(self, tmp_path, monkeypatch):
        """RE-POINTED from
        `test_force_supersede_rearms_only_the_named_roadmap_baton_edge`
        (which pinned per-edge isolation of a now-retired decision key):
        with no decline left to resolve, every predecessor's own d6/d6-N
        arms regardless of how many of them are roadmap-batons."""
        _init_repo(tmp_path)
        predecessor_1 = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-08-13-ordinary-primary-fs.md",
            ["deliverable_id: DEL-1", "handoff_id: hnd-ordinary-primary-fs-1a2b74"],
        )
        predecessor_2 = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-08-13-roadmap-baton-additional-fs.md",
            [
                "deliverable_id: DEL-2",
                "handoff_id: hnd-baton-additional-fs-1a2b75",
                "kind: roadmap-baton",
                'predecessor: "none"',
            ],
        )
        predecessor_3 = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-08-13-roadmap-baton-additional2-fs.md",
            [
                "deliverable_id: DEL-3",
                "handoff_id: hnd-baton-additional2-fs-1a2b77",
                "kind: roadmap-baton",
                'predecessor: "none"',
            ],
        )
        self._seed_handoff_claim(
            tmp_path, "sid-fs", predecessor_1.name, claimed_at="2026-08-13T09:00:00Z"
        )
        self._seed_handoff_claim(
            tmp_path, "sid-fs", predecessor_2.name, claimed_at="2026-08-13T10:00:00Z"
        )
        self._seed_handoff_claim(
            tmp_path, "sid-fs", predecessor_3.name, claimed_at="2026-08-13T11:00:00Z"
        )
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-fs")

        decision = ba.brief("handoff", "", repo_root=tmp_path).decision_object

        d6_ids = {
            d["id"] for d in decision["directives"] if d["cli"] == "handoff.supersede_predecessor"
        }
        assert d6_ids == {"d6", "d6-2", "d6-3"}, (
            f"C10: every edge arms unconditionally -- got {d6_ids!r}"
        )

        jp_ids = {jp["id"] for jp in decision["judgment_points"]}
        assert not any(jp_id.endswith("-roadmap-baton-decline") for jp_id in jp_ids), (
            f"C10: no roadmap-baton decline may be surfaced -- got jp ids {jp_ids!r}"
        )

    def test_single_predecessor_roadmap_baton_brief_arms_and_mints_as_roadmap_baton(
        self, tmp_path
    ):
        """RE-POINTED from
        `test_single_predecessor_roadmap_baton_brief_is_byte_identical`
        (which pinned the retired bare `d6-roadmap-baton-decline` id): a
        single-predecessor roadmap-baton brief now arms d6 and mints its
        successor as a roadmap-baton, with no decline point at all."""
        artifact = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-08-13-solo-roadmap-baton-predecessor.md",
            [
                "deliverable_id: DEL-SOLO-BATON",
                "handoff_id: hnd-solo-baton-1a2b76",
                "kind: roadmap-baton",
                'predecessor: "none"',
            ],
        )
        decision = ba.brief("handoff", str(artifact), repo_root=tmp_path).decision_object
        clis = {d["cli"] for d in decision["directives"]}
        assert "handoff.supersede_predecessor" in clis

        jp_ids = {jp["id"] for jp in decision["judgment_points"]}
        assert not any(jp_id.endswith("-roadmap-baton-decline") for jp_id in jp_ids), (
            f"C10: no roadmap-baton decline may be surfaced -- got jp ids {jp_ids!r}"
        )


class TestFanInCarriedItemsBlockedVisibility:
    """Pins `lineage["carried_items"]`: `blocked` rows survive the fan-in
    carry union; `closed`/`spun_off` do not."""

    def test_blocked_row_carries_and_closed_and_spun_off_do_not(self, tmp_path, monkeypatch):
        _init_repo(tmp_path)
        primary = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-20-fanin-carry-primary.md",
            [
                "deliverable_id: DEL-CARRY-1",
                "handoff_id: hnd-fanin-carry-pri-1c3d01",
                "carried_items:",
                '  - carry_id: "cf-still-open-aa0001"',
                '    description: "row cf-still-open-aa0001"',
                '    disposition: "carried"',
                '  - carry_id: "cf-needs-a-windows-box-aa0002"',
                '    description: "row cf-needs-a-windows-box-aa0002"',
                '    disposition: "blocked"',
                '    disposition_detail: "no Windows host in CI"',
                '  - carry_id: "cf-done-here-aa0003"',
                '    description: "row cf-done-here-aa0003"',
                '    disposition: "closed"',
                '    disposition_detail: "fixed in 088bfe0121"',
            ],
        )
        extra = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-20-fanin-carry-extra.md",
            [
                "deliverable_id: DEL-CARRY-2",
                "handoff_id: hnd-fanin-carry-ext-1c3d02",
                "carried_items:",
                '  - carry_id: "cf-forked-off-aa0004"',
                '    description: "row cf-forked-off-aa0004"',
                '    disposition: "spun_off"',
                '    disposition_detail: "state/handoffs/2026-08-02-spun.md"',
                '  - carry_id: "cf-peer-repo-landing-aa0005"',
                '    description: "row cf-peer-repo-landing-aa0005"',
                '    disposition: "blocked"',
                '    disposition_detail: "waits on coordinator-content-repo re-vendor"',
            ],
        )
        _seed_handoff_claim(
            tmp_path, "sid-fanin-carry", primary.name, claimed_at="2026-07-20T09:00:00Z"
        )
        _seed_handoff_claim(
            tmp_path, "sid-fanin-carry", extra.name, claimed_at="2026-07-20T10:00:00Z"
        )
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-fanin-carry")

        decision = ba.brief("handoff", "", repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]

        assert lineage["predecessor"] == primary.relative_to(tmp_path).as_posix()
        assert lineage["additional_predecessors"] == [extra.relative_to(tmp_path).as_posix()]

        carried = lineage.get("carried_items") or []
        by_id = {row["carry_id"]: row for row in carried}

        assert "cf-still-open-aa0001" in by_id
        assert "cf-needs-a-windows-box-aa0002" in by_id, (
            "a `blocked` row on the primary predecessor must stay visible on the "
            "successor -- archiving the prior is exactly when the external "
            "dependency would otherwise vanish"
        )
        assert "cf-peer-repo-landing-aa0005" in by_id, (
            "a `blocked` row reached through a fan-in leg must carry too"
        )
        assert "cf-done-here-aa0003" not in by_id
        assert "cf-forked-off-aa0004" not in by_id

        assert by_id["cf-needs-a-windows-box-aa0002"]["disposition"] == "blocked", (
            "injection is visibility, never a re-open: the disposition and its "
            "detail carry through unchanged"
        )
        assert (
            by_id["cf-needs-a-windows-box-aa0002"]["disposition_detail"]
            == "no Windows host in CI"
        )

    def test_leg_blocked_upgrades_primary_carried_row_in_place(self, tmp_path, monkeypatch):
        """review-integrator ruling (2026-08-30, this slice): a `carry_id`
        colliding as `carried` on the primary and `blocked` on a fan-in leg
        must resolve to the `blocked` row (with its own `disposition_detail`)
        WITHOUT moving its first-seen position in `carried_items`."""
        _init_repo(tmp_path)
        primary = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-21-collision-primary.md",
            [
                "deliverable_id: DEL-COLLIDE-1",
                "handoff_id: hnd-collide-pri-1c3d01",
                "carried_items:",
                '  - carry_id: "cf-first-row-bb0001"',
                '    description: "row cf-first-row-bb0001"',
                '    disposition: "carried"',
                '  - carry_id: "cf-collides-bb0002"',
                '    description: "row cf-collides-bb0002 (primary)"',
                '    disposition: "carried"',
                '  - carry_id: "cf-last-row-bb0003"',
                '    description: "row cf-last-row-bb0003"',
                '    disposition: "carried"',
            ],
        )
        extra = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-21-collision-extra.md",
            [
                "deliverable_id: DEL-COLLIDE-2",
                "handoff_id: hnd-collide-ext-1c3d02",
                "carried_items:",
                '  - carry_id: "cf-collides-bb0002"',
                '    description: "row cf-collides-bb0002 (leg)"',
                '    disposition: "blocked"',
                '    disposition_detail: "waits on peer repo re-vendor"',
            ],
        )
        _seed_handoff_claim(
            tmp_path, "sid-collide-carry", primary.name, claimed_at="2026-07-21T09:00:00Z"
        )
        _seed_handoff_claim(
            tmp_path, "sid-collide-carry", extra.name, claimed_at="2026-07-21T10:00:00Z"
        )
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-collide-carry")

        decision = ba.brief("handoff", "", repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]

        carried = lineage.get("carried_items") or []
        ids_in_order = [row["carry_id"] for row in carried]
        assert ids_in_order == [
            "cf-first-row-bb0001",
            "cf-collides-bb0002",
            "cf-last-row-bb0003",
        ], "the winning row must replace in place, never move to the end"

        winner = carried[1]
        assert winner["disposition"] == "blocked"
        assert winner["description"] == "row cf-collides-bb0002 (leg)"
        assert winner["disposition_detail"] == "waits on peer repo re-vendor"

    def test_primary_blocked_row_is_never_downgraded_by_leg_carried(
        self, tmp_path, monkeypatch
    ):
        """Asymmetric direction: a retained `blocked` row on the primary is
        NEVER downgraded by a later-seen `carried` row for the same id."""
        _init_repo(tmp_path)
        primary = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-22-collision-primary.md",
            [
                "deliverable_id: DEL-COLLIDE-3",
                "handoff_id: hnd-collide-pri-1c3d03",
                "carried_items:",
                '  - carry_id: "cf-collides-bb0004"',
                '    description: "row cf-collides-bb0004 (primary)"',
                '    disposition: "blocked"',
                '    disposition_detail: "no Windows host in CI"',
                '  - carry_id: "cf-last-row-bb0005"',
                '    description: "row cf-last-row-bb0005"',
                '    disposition: "carried"',
            ],
        )
        extra = _write_artifact(
            tmp_path / "state" / "handoffs" / "2026-07-22-collision-extra.md",
            [
                "deliverable_id: DEL-COLLIDE-4",
                "handoff_id: hnd-collide-ext-1c3d04",
                "carried_items:",
                '  - carry_id: "cf-collides-bb0004"',
                '    description: "row cf-collides-bb0004 (leg)"',
                '    disposition: "carried"',
            ],
        )
        _seed_handoff_claim(
            tmp_path, "sid-collide-carry-2", primary.name, claimed_at="2026-07-22T09:00:00Z"
        )
        _seed_handoff_claim(
            tmp_path, "sid-collide-carry-2", extra.name, claimed_at="2026-07-22T10:00:00Z"
        )
        monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-collide-carry-2")

        decision = ba.brief("handoff", "", repo_root=tmp_path).decision_object
        lineage = decision["artifact"]["lineage"]

        carried = lineage.get("carried_items") or []
        ids_in_order = [row["carry_id"] for row in carried]
        assert ids_in_order == ["cf-collides-bb0004", "cf-last-row-bb0005"], (
            "the retained row must stay in its first-seen position"
        )

        retained = carried[0]
        assert retained["disposition"] == "blocked"
        assert retained["description"] == "row cf-collides-bb0004 (primary)"
        assert retained["disposition_detail"] == "no Windows host in CI"


# ---------------------------------------------------------------------------
# handoff_phase_stamp restamp-quartet carry (docs/plans/2026-09-23-exec-
# authorized-restamp-shape.md, C3). These fixtures build their plan through
# the REAL restamp_execution_authorization/stamp_execution_authorization
# verbs (C1) rather than hand-writing the quartet, per that plan's C3 row
# ("the convergence and removal tests exercise the real restamp/quartet-
# removal verb").
# ---------------------------------------------------------------------------


def _init_stamp_repo(repo: Path) -> None:
    subprocess.run(
        ["git", "init", "-b", "work/test/2026-01-01", str(repo)],
        capture_output=True,
        text=True,
        timeout=15,
        stdin=subprocess.DEVNULL,
        **no_console_creationflags(),
    )
    for args in (
        ["config", "commit.gpgsign", "false"],
        ["config", "user.email", "test@example.com"],
        ["config", "user.name", "Test"],
    ):
        subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            timeout=15,
            stdin=subprocess.DEVNULL,
            **no_console_creationflags(),
        )
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repo), "add", "README.md"],
        capture_output=True,
        text=True,
        timeout=15,
        stdin=subprocess.DEVNULL,
        **no_console_creationflags(),
    )
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "init"],
        capture_output=True,
        text=True,
        timeout=15,
        stdin=subprocess.DEVNULL,
        **no_console_creationflags(),
    )


_STAMP_PLAN_TEXT = """---
title: "restamp fixture plan"
status: draft
---

# Restamp fixture plan

Some body content.
"""

_STAMP_HANDOFF_TEXT = """---
title: "restamp fixture handoff"
created: 2026-09-23
branch: work/test/2026-01-01
status: open
predecessor: none
kind: session-handoff
category: infra
summary: "restamp-quartet carry fixture"
---

# Restamp fixture handoff
"""


class TestHandoffPhaseStampCarriesRestampQuartet:
    """Real-git spawn is load-bearing here too (see module header): the plan
    fixtures below are minted through the real exec_auth_stamp verbs, not
    hand-assembled, per the C3 dependency on C1's output."""

    pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

    def _mint_plan(self, tmp_path: Path) -> Path:
        _init_stamp_repo(tmp_path)
        plan_dir = tmp_path / "docs" / "plans"
        plan_dir.mkdir(parents=True)
        plan_path = plan_dir / "2026-09-23-restamp-fixture.md"
        plan_path.write_text(_STAMP_PLAN_TEXT, encoding="utf-8")

        from coordinator_core.review_assemble.exec_auth_stamp import (
            stamp_execution_authorization,
        )

        exit_code, result = stamp_execution_authorization(
            str(plan_path), "PM", "make it so", at="2026-09-23", repo_root=tmp_path
        )
        assert exit_code == 0 and result["applied"] is True
        return plan_path

    def _restamp_plan(self, tmp_path: Path, plan_path: Path) -> None:
        from coordinator_core.review_assemble.exec_auth_stamp import (
            restamp_execution_authorization,
        )

        # Change the body so the restamp verb has something to rebind.
        text = plan_path.read_text(encoding="utf-8")
        plan_path.write_text(text.replace("Some body content.", "Changed body content."), encoding="utf-8")

        exit_code, result = restamp_execution_authorization(
            str(plan_path), "EM Alice", "amended after review", at="2026-09-24", repo_root=tmp_path
        )
        assert exit_code == 0 and result["applied"] is True

    def _mint_handoff(self, tmp_path: Path, *, with_stale_restamp: bool = False) -> Path:
        handoff_dir = tmp_path / "state" / "handoffs"
        handoff_dir.mkdir(parents=True)
        handoff_path = handoff_dir / "2026-09-23-restamp-fixture.md"
        text = _STAMP_HANDOFF_TEXT
        if with_stale_restamp:
            text = text.replace(
                "kind: session-handoff\n",
                "kind: session-handoff\n"
                "execution_authorized_by: PM\n"
                "execution_authorized_at: '2026-09-23'\n"
                "execution_authorized_sha: deadbeef\n"
                'execution_authorized_note: "make it so"\n'
                "execution_restamped_by: EM Bob\n"
                "execution_restamped_at: '2026-09-20'\n"
                "execution_restamped_from_sha: stalefeed\n"
                'execution_restamped_note: "a stale prior restamp"\n',
            )
        handoff_path.write_text(text, encoding="utf-8")
        return handoff_path

    def _stamp(self, tmp_path: Path, handoff_path: Path, plan_path: Path) -> dict:
        import asyncio

        from coordinator_core.ops.handoff_phase_stamp import _handler

        return asyncio.run(
            _handler(
                {
                    "handoff_path": str(handoff_path),
                    "phase": "execution",
                    "plan_path": str(plan_path),
                },
                repo_root=tmp_path,
            )
        )

    def test_restamp_quartet_is_copied_onto_the_handoff(self, tmp_path: Path) -> None:
        plan_path = self._mint_plan(tmp_path)
        self._restamp_plan(tmp_path, plan_path)
        handoff_path = self._mint_handoff(tmp_path)

        result = self._stamp(tmp_path, handoff_path, plan_path)
        assert result["exit_code"] == 0
        assert result["applied"] is True

        plan_fm = plan_path.read_text(encoding="utf-8")
        handoff_fm = handoff_path.read_text(encoding="utf-8")
        for field in (
            "execution_restamped_by",
            "execution_restamped_at",
            "execution_restamped_from_sha",
            "execution_restamped_note",
        ):
            plan_line = [ln for ln in plan_fm.splitlines() if ln.startswith(f"{field}:")][0]
            handoff_lines = [ln for ln in handoff_fm.splitlines() if ln.startswith(f"{field}:")]
            assert handoff_lines, f"{field} missing from handoff"
            assert handoff_lines[0] == plan_line

    def test_restamp_quartet_copy_is_idempotent(self, tmp_path: Path) -> None:
        plan_path = self._mint_plan(tmp_path)
        self._restamp_plan(tmp_path, plan_path)
        handoff_path = self._mint_handoff(tmp_path)

        first = self._stamp(tmp_path, handoff_path, plan_path)
        assert first["applied"] is True

        second = self._stamp(tmp_path, handoff_path, plan_path)
        assert second["exit_code"] == 0
        assert second["applied"] is False

    def test_stale_quartet_is_removed_when_plan_carries_none(self, tmp_path: Path) -> None:
        plan_path = self._mint_plan(tmp_path)  # no restamp on the plan
        handoff_path = self._mint_handoff(tmp_path, with_stale_restamp=True)

        result = self._stamp(tmp_path, handoff_path, plan_path)
        assert result["exit_code"] == 0
        assert result["applied"] is True

        handoff_fm = handoff_path.read_text(encoding="utf-8")
        for field in (
            "execution_restamped_by",
            "execution_restamped_at",
            "execution_restamped_from_sha",
            "execution_restamped_note",
        ):
            assert f"{field}:" not in handoff_fm

    def test_no_restamp_on_plan_and_none_on_handoff_stays_a_plain_stamp(self, tmp_path: Path) -> None:
        """A plan without a restamp quartet stamps exactly as today (C3 body:
        'the quartet stays optional')."""
        plan_path = self._mint_plan(tmp_path)
        handoff_path = self._mint_handoff(tmp_path)

        result = self._stamp(tmp_path, handoff_path, plan_path)
        assert result["applied"] is True
        handoff_fm = handoff_path.read_text(encoding="utf-8")
        assert "execution_authorized_by: PM" in handoff_fm
        for field in (
            "execution_restamped_by",
            "execution_restamped_at",
            "execution_restamped_from_sha",
            "execution_restamped_note",
        ):
            assert f"{field}:" not in handoff_fm


class TestApplyWithholdsTheCommitOfAnUnfilledScaffold:
    """`apply handoff` mints a scaffold and then commits it; a scaffold that
    still carries the placeholder summary or the HTML-comment section prompts
    must never land in history -- the operator fills it, then commits it."""

    def test_raw_scaffold_is_written_but_not_committed(self, tmp_path, monkeypatch):
        harness = _ReplayHarness(tmp_path, monkeypatch)
        harness.fill_scaffold = False
        exit_code, report = harness.run()

        assert exit_code == ba_apply.APPLY_EXIT_OK, report
        assert report["commit_sha"] is None
        withheld = report["commit_withheld"]
        assert any("summary" in r for r in withheld["reasons"])
        assert any("HTML-comment" in r for r in withheld["reasons"])
        assert "coordinator-safe-commit" in withheld["next"]
        successor = withheld["path"]
        assert all(c["directive_id"] is not None for c in report["commits"])
        # Present on disk, untracked: never committed with placeholder text.
        status = _git(harness.repo, "status", "--porcelain", "--", successor)
        assert status.stdout.startswith("??")
        log = _git(harness.repo, "log", "--format=%H", "--", successor)
        assert log.stdout.strip() == ""
        # d6 left the predecessor edge unwritten: the fill is owed first.
        assert harness.continued_into() is None
        assert harness.archived_predecessor() is None


class TestSupersedeWaitsForAFilledSuccessor:
    """The predecessor edge is written only after a durable filled successor."""

    def test_unfilled_successor_leaves_the_predecessor_untouched_and_reports_the_fill_owed(
        self, tmp_path, monkeypatch
    ):
        harness = _ReplayHarness(tmp_path, monkeypatch)
        harness.fill_scaffold = False
        before = (harness.repo / _PRED_REL).read_bytes()
        log_before = _git(harness.repo, "log", "--format=%H", "--", _PRED_REL).stdout

        exit_code, report = harness.run()

        assert exit_code == ba_apply.APPLY_EXIT_OK, report
        assert (harness.repo / _PRED_REL).read_bytes() == before
        assert _git(harness.repo, "log", "--format=%H", "--", _PRED_REL).stdout == log_before
        owed = [d for d in report["degraded"] if d["reason"] == "successor-fill-owed"]
        assert len(owed) == 1, report["degraded"]
        assert owed[0]["directive_id"] == "d6"
        assert owed[0]["continued_into"] == report["commit_withheld"]["path"]
        assert owed[0]["unfilled"]
        assert "re-run baton-assemble apply" in owed[0]["next"]
        assert (harness.repo / owed[0]["continued_into"]).is_file()

    def test_filled_successor_is_committed_at_or_before_the_predecessor_edge(
        self, tmp_path, monkeypatch
    ):
        harness = _ReplayHarness(tmp_path, monkeypatch)
        exit_code, report = harness.run()

        assert exit_code == ba_apply.APPLY_EXIT_OK, report
        assert report["degraded"] == []
        successor = harness.continued_into()
        assert successor
        successor_commit = _git(
            harness.repo, "log", "--format=%H", "--diff-filter=A", "-1", "--", successor
        ).stdout.strip()
        assert successor_commit
        archived = harness.archived_predecessor()
        edge_commit = _git(
            harness.repo, "log", "--format=%H", "-1", "--", str(archived.relative_to(harness.repo))
        ).stdout.strip()
        assert edge_commit
        ancestor = _git(
            harness.repo, "merge-base", "--is-ancestor", successor_commit, edge_commit
        )
        assert ancestor.returncode == 0, "the successor commit must be an ancestor of the edge commit"
        assert report["commit_sha"] == successor_commit
        assert _git(harness.repo, "status", "--porcelain", "--", successor).stdout == ""

    def test_fill_then_rerun_resumes_at_d6_and_writes_the_edge_after_the_successor(
        self, tmp_path, monkeypatch
    ):
        harness = _ReplayHarness(tmp_path, monkeypatch)
        harness.fill_scaffold = False
        assert harness.run()[0] == ba_apply.APPLY_EXIT_OK
        (successor,) = [n for n in harness.live_handoffs() if n != "predecessor.md"]
        harness.fill_successor(successor)

        exit_code, report = harness.run()

        assert exit_code == ba_apply.APPLY_EXIT_OK, report
        assert report["degraded"] == []
        successor_rel = harness.continued_into()
        assert successor_rel and Path(successor_rel).name == successor
        assert harness.live_handoffs() == [successor]
        successor_commit = _git(
            harness.repo, "log", "--format=%H", "-1", "--", successor_rel
        ).stdout.strip()
        edge_commit = _git(
            harness.repo,
            "log",
            "--format=%H",
            "-1",
            "--",
            str(harness.archived_predecessor().relative_to(harness.repo)),
        ).stdout.strip()
        assert (
            _git(harness.repo, "merge-base", "--is-ancestor", successor_commit, edge_commit).returncode
            == 0
        )

    def test_a_filled_handoff_still_commits(self, tmp_path, monkeypatch):
        harness = _ReplayHarness(tmp_path, monkeypatch)
        exit_code, report = harness.run()

        assert exit_code == ba_apply.APPLY_EXIT_OK, report
        assert report["commit_sha"]
        assert "commit_withheld" not in report

    def test_reasons_helper_reads_each_placeholder_kind_and_passes_a_filled_file(
        self, tmp_path
    ):
        raw = tmp_path / "raw.md"
        _render_real_scaffold(raw)
        reasons = ba_apply._unfilled_scaffold_reasons(tmp_path, "raw.md")
        assert any(r.startswith("title") for r in reasons)
        assert any(r.startswith("summary") for r in reasons)
        assert any("HTML-comment" in r for r in reasons)

        done = tmp_path / "done.md"
        _render_real_scaffold(
            done, title="Real title", body="## What Was Accomplished\n\nProse.\n"
        )
        done.write_text(
            done.read_text(encoding="utf-8").replace(
                "PLACEHOLDER — replace with one-line session summary (≤140 chars)",
                "a real summary",
            ),
            encoding="utf-8",
        )
        assert ba_apply._unfilled_scaffold_reasons(tmp_path, "done.md") == []
        assert ba_apply._unfilled_scaffold_reasons(tmp_path, "missing.md") == []


class TestBriefHandoffNamesTemplateAndApplyLine:
    """The `brief handoff` CLI door tells the operator where the decisions
    file goes and what to run next -- on stderr, so the stdout JSON envelope
    stays byte-stable."""

    @staticmethod
    def _fake_brief(monkeypatch, judgment_points):
        class _Result:
            decision_object = {"judgment_points": judgment_points, "directives": []}
            exit_code = 0

        monkeypatch.setattr(ba, "brief", lambda *a, **k: _Result())

    @pytest.fixture(autouse=True)
    def _tmp_settings_home(self, tmp_path, monkeypatch):
        home = tmp_path / "settings-home"
        monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
        return home

    def test_apply_line_command_word_is_the_absolute_settings_home_launcher(
        self, tmp_path, monkeypatch, capsys, _tmp_settings_home
    ):
        self._fake_brief(monkeypatch, ba._build_judgment_points("handoff"))
        monkeypatch.setattr(ba, "resolve_repo_root", lambda *a, **k: tmp_path)
        monkeypatch.setattr(ba, "_resolve_current_session_id", lambda: "sid-1")

        ba.main(["brief", "handoff"])

        line = [l for l in capsys.readouterr().err.splitlines() if "apply with:" in l][0]
        launcher = str(_tmp_settings_home / "bin" / ("baton-assemble.exe" if os.name == "nt" else "baton-assemble"))
        assert launcher in line
        assert "apply with: baton-assemble " not in line and 'apply with: & "baton-assemble"' not in line

    @pytest.mark.parametrize("host,suffix", [("nt", "baton-assemble.exe"), ("posix", "baton-assemble")])
    def test_launcher_follows_host_and_lives_under_settings_home(self, host, suffix, _tmp_settings_home):
        launcher = ba._baton_assemble_launcher(host)
        assert launcher == str(_tmp_settings_home / "bin" / suffix)
        rendered = ba._render_command_line([launcher, "apply", "handoff"], host)
        if host == "nt":
            assert rendered == f'& "{launcher}" apply handoff'
        else:
            assert rendered.split()[0] == launcher

    def test_advice_data_carries_template_and_apply_command(self, tmp_path, _tmp_settings_home):
        points = ba._build_judgment_points("handoff")
        advice = ba.handoff_apply_advice(
            {"judgment_points": points}, "state/handoffs/x.md", "T", root=tmp_path, session_id="sid-1"
        )
        template = tmp_path / ".coordinator-local" / "subagent-share" / "sid-1" / "handoff-decisions.json"
        assert advice["decisions_template"] == str(template)
        assert advice["decisions_template_written"] is True
        assert str(_tmp_settings_home / "bin") in advice["apply_command"]
        assert str(template) in advice["apply_command"]

    def test_main_brief_handoff_prints_template_path_and_apply_line(
        self, tmp_path, monkeypatch, capsys
    ):
        points = ba._build_judgment_points("handoff")
        self._fake_brief(monkeypatch, points)
        monkeypatch.setattr(ba, "resolve_repo_root", lambda *a, **k: tmp_path)
        monkeypatch.setattr(ba, "_resolve_current_session_id", lambda: "sid-1")

        rc = ba.main(["brief", "handoff", "--title", "Ship the thing"])

        err = capsys.readouterr().err
        template = tmp_path / ".coordinator-local" / "subagent-share" / "sid-1" / "handoff-decisions.json"
        assert rc == 0
        assert str(template) in err
        assert "baton-assemble" in err and "apply" in err and "--decisions-file" in err
        assert "--session-id" in err and "sid-1" in err
        assert "Ship the thing" in err
        import json as _json

        written = _json.loads(template.read_text(encoding="utf-8"))
        assert set(written) == {p["id"] for p in points}
        assert all(v["disposition"].startswith("<") for v in written.values())

    def test_an_existing_decisions_file_is_never_overwritten(self, tmp_path, monkeypatch, capsys):
        template = tmp_path / ".coordinator-local" / "subagent-share" / "sid-1" / "handoff-decisions.json"
        template.parent.mkdir(parents=True)
        template.write_text('{"mine": {"disposition": "x"}}', encoding="utf-8")
        self._fake_brief(monkeypatch, ba._build_judgment_points("handoff"))
        monkeypatch.setattr(ba, "resolve_repo_root", lambda *a, **k: tmp_path)
        monkeypatch.setattr(ba, "_resolve_current_session_id", lambda: "sid-1")

        ba.main(["brief", "handoff"])

        assert template.read_text(encoding="utf-8") == '{"mine": {"disposition": "x"}}'

    def test_unresolved_sid_never_advertises_a_shared_stale_template(
        self, tmp_path, monkeypatch, capsys
    ):
        stale = tmp_path / ".coordinator-local" / "handoff-decisions.json"
        stale.parent.mkdir(parents=True)
        stale.write_text('{"old": {"disposition": "x"}}', encoding="utf-8")
        self._fake_brief(monkeypatch, ba._build_judgment_points("handoff"))
        monkeypatch.setattr(ba, "resolve_repo_root", lambda *a, **k: tmp_path)
        monkeypatch.setattr(ba, "_resolve_current_session_id", lambda: None)

        ba.main(["brief", "handoff"])

        err = capsys.readouterr().err
        assert str(stale) not in err
        assert stale.read_text(encoding="utf-8") == '{"old": {"disposition": "x"}}'
        assert len(list(stale.parent.glob("handoff-decisions-*.json"))) == 1

    def test_spinoff_brief_prints_no_handoff_apply_advice(self, tmp_path, monkeypatch, capsys):
        self._fake_brief(monkeypatch, [])
        monkeypatch.setattr(ba, "resolve_repo_root", lambda *a, **k: tmp_path)

        ba.main(["brief", "spinoff", "some-slug"])

        assert "apply with" not in capsys.readouterr().err

    def test_command_line_rendering_is_host_correct(self):
        argv = ["baton-assemble", "apply", "handoff", "--title", "a b"]
        assert ba._render_command_line(argv, "nt") == '& "baton-assemble" apply handoff --title "a b"'
        assert ba._render_command_line(argv, "posix") == "baton-assemble apply handoff --title 'a b'"
