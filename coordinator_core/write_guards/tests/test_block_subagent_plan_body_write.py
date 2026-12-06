"""Behavioral tests for coordinator_core.write_guards.block_subagent_plan_body_write
-- the executor plan-body/problem-set immutability guard (see the module's
own docstring for the reference-hook port this is a faithful engine-ification
of).

Covers the 2026-07-24 widening (memo
cross-repo/inbox/2026-07-24-coordinator-content-repo-em-executor-spec-surface-widening.md,
actioning C9(c) of DoE's agent-citizenship provisioning plan): the fast-exit
``_PLAN_BODY_RE`` now also matches ``docs/problems/**/*.md`` in addition to
``docs/plans/**/*.md``, while ``docs/wiki/**`` and ``docs/decisions/**``
remain deliberately excluded (executor authoring targets). The downstream
subagent_type gate (executor / AMBIGUOUS only) is unchanged and re-verified
here rather than assumed.

Also covers the 2026-08-06 C16 narrowing
(docs/plans/2026-08-06-apply-guard-class-census.md § C16): a resolved
coordinator:executor now hard-denies ONLY the plan/problem-set body its
own session sidecar(s) declare (``plan:`` frontmatter field, under
``state/subagent-share/<session_id>/``) as the plan currently being
executed; any OTHER plan/problem-set write from that same executor is
advisory-only (``additionalContext``, no ``permissionDecision``). The
AMBIGUOUS collision-sentinel branch is unaffected by this narrowing and is
re-verified as such below. ``TestExecutorRegexWidening`` and
``TestKindResolutionFailureIsMeasuredNotConfined`` were written against
the PRE-C16 uniform-deny shape and are updated in place here to seed a
matching sidecar where the test's intent is "the executing body still
denies", and to assert advisory (not deny) where the test's intent was
merely "some plan/problem-set path reaches the executor branch".

The back-pointer subagent_type lookup (``_read_backpointer_subagent_type``)
is monkeypatched directly rather than exercised via real
session-hub fixtures -- these tests are about the regex
widening and the fast-exit/gate interaction, not the identity-resolution
chain (already covered by the module's own reference-hook port history).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.hooks.track_dispatched_agents import PLACEHOLDER_TYPE
from coordinator_core.write_guards import block_subagent_plan_body_write as guard


def _payload(
    repo_root: Path,
    rel_file_path: str,
    agent_id: str = "aexecutor-teammate-1234567890abcdef",
    session_id: str = "sess-12345678",
    tool_name: str = "Edit",
) -> dict:
    return {
        "tool_name": tool_name,
        "tool_input": {"file_path": rel_file_path, "old_string": "x", "new_string": "y"},
        "cwd": str(repo_root),
        "agent_id": agent_id,
        "session_id": session_id,
    }


def _seed_executing_sidecar(repo_root: Path, session_id: str, plan_rel_path: str) -> None:
    sidecar_dir = repo_root / "state" / "subagent-share" / session_id
    sidecar_dir.mkdir(parents=True, exist_ok=True)
    (sidecar_dir / "C1.md").write_text(
        f"---\nplan: {plan_rel_path}\nchunk: C1\nstatus: in_flight\n---\nbody\n",
        encoding="utf-8",
    )


@pytest.fixture(autouse=True)
def _clear_override_env(monkeypatch):
    monkeypatch.delenv("COORDINATOR_OVERRIDE_SUBAGENT_PLAN_BODY", raising=False)


def _stub_git_root(repo_root: Path):
    def _fake(cwd):
        return str(repo_root)

    return _fake


def _stub_subagent_type(subagent_type: str):
    def _fake(git_root, agent_id):
        return subagent_type

    return _fake


class TestExecutorRegexWidening:

    def test_executor_write_to_problems_blocked(self, tmp_path, monkeypatch):
        monkeypatch.setattr(guard, "_resolve_git_root", _stub_git_root(tmp_path))
        monkeypatch.setattr(
            guard, "_read_backpointer_subagent_type", _stub_subagent_type("coordinator:executor")
        )
        monkeypatch.setattr(guard, "_write_block_log", lambda *a, **kw: None)
        _seed_executing_sidecar(tmp_path, "sess-12345678", "docs/problems/2026-07-24-x.md")

        payload = _payload(tmp_path, "docs/problems/2026-07-24-x.md")
        result = guard.check(payload)

        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
        reason = result["hookSpecificOutput"]["permissionDecisionReason"]
        assert "docs/problems/2026-07-24-x.md" in reason

    def test_executor_write_to_problems_blocked_backslash_path(self, tmp_path, monkeypatch):
        monkeypatch.setattr(guard, "_resolve_git_root", _stub_git_root(tmp_path))
        monkeypatch.setattr(
            guard, "_read_backpointer_subagent_type", _stub_subagent_type("coordinator:executor")
        )
        monkeypatch.setattr(guard, "_write_block_log", lambda *a, **kw: None)
        _seed_executing_sidecar(tmp_path, "sess-12345678", "docs/problems/2026-07-24-x.md")

        payload = _payload(tmp_path, "docs\\problems\\2026-07-24-x.md")
        result = guard.check(payload)

        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_executor_write_to_problems_not_executing_advises(self, tmp_path, monkeypatch):
        monkeypatch.setattr(guard, "_resolve_git_root", _stub_git_root(tmp_path))
        monkeypatch.setattr(
            guard, "_read_backpointer_subagent_type", _stub_subagent_type("coordinator:executor")
        )
        _seed_executing_sidecar(tmp_path, "sess-12345678", "docs/plans/some-other-plan.md")

        payload = _payload(tmp_path, "docs/problems/2026-07-24-x.md")
        result = guard.check(payload)

        assert result is not None
        hso = result["hookSpecificOutput"]
        assert "permissionDecision" not in hso
        assert "docs/problems/2026-07-24-x.md" in hso["additionalContext"]
        assert "docs/plans/some-other-plan.md" in hso["additionalContext"]

    def test_executor_write_to_wiki_allowed(self, tmp_path, monkeypatch):
        monkeypatch.setattr(guard, "_resolve_git_root", _stub_git_root(tmp_path))
        monkeypatch.setattr(
            guard, "_read_backpointer_subagent_type", _stub_subagent_type("coordinator:executor")
        )

        payload = _payload(tmp_path, "docs/wiki/x.md")
        assert guard.check(payload) is None

    def test_executor_write_to_decisions_allowed(self, tmp_path, monkeypatch):
        monkeypatch.setattr(guard, "_resolve_git_root", _stub_git_root(tmp_path))
        monkeypatch.setattr(
            guard, "_read_backpointer_subagent_type", _stub_subagent_type("coordinator:executor")
        )

        payload = _payload(tmp_path, "docs/decisions/x.md")
        assert guard.check(payload) is None

    def test_executor_write_to_fixture_plan_allowed(self, tmp_path, monkeypatch):
        """A parity fixture under tests/fixtures/ is test data, not a plan body.

        ``_PLAN_BODY_RE`` matches ``docs/plans/`` at any depth, so the static
        emit-parity fixture denied here until 2026-08-04 -- an executor
        migrating a wire value across a fixture and its golden slice could not
        touch the fixture half, splitting a lockstep pair.
        """
        monkeypatch.setattr(guard, "_resolve_git_root", _stub_git_root(tmp_path))
        monkeypatch.setattr(
            guard, "_read_backpointer_subagent_type", _stub_subagent_type("coordinator:executor")
        )

        payload = _payload(
            tmp_path,
            "coordinator_core/ops/emit/tests/fixtures/root/docs/plans/2026-07-02-fixture-plan-beta.md",
        )
        assert guard.check(payload) is None

    def test_executor_write_to_plans_under_bare_tests_still_blocked(self, tmp_path, monkeypatch):
        monkeypatch.setattr(guard, "_resolve_git_root", _stub_git_root(tmp_path))
        monkeypatch.setattr(
            guard, "_read_backpointer_subagent_type", _stub_subagent_type("coordinator:executor")
        )
        monkeypatch.setattr(guard, "_write_block_log", lambda *a, **kw: None)
        _seed_executing_sidecar(tmp_path, "sess-12345678", "docs/plans/2026-07-24-x.md")

        payload = _payload(tmp_path, "pkg/tests/docs/plans/2026-07-24-x.md")
        result = guard.check(payload)
        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_executor_write_to_plans_still_blocked(self, tmp_path, monkeypatch):
        monkeypatch.setattr(guard, "_resolve_git_root", _stub_git_root(tmp_path))
        monkeypatch.setattr(
            guard, "_read_backpointer_subagent_type", _stub_subagent_type("coordinator:executor")
        )
        monkeypatch.setattr(guard, "_write_block_log", lambda *a, **kw: None)
        _seed_executing_sidecar(tmp_path, "sess-12345678", "docs/plans/2026-07-24-x.md")

        payload = _payload(tmp_path, "docs/plans/2026-07-24-x.md")
        result = guard.check(payload)

        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_executor_write_to_different_plan_advises_not_denies(self, tmp_path, monkeypatch):
        """C16 pin, negative direction -- a DIFFERENT plan body than the one
        this session's sidecar names as executing advises, it does not deny.
        """
        monkeypatch.setattr(guard, "_resolve_git_root", _stub_git_root(tmp_path))
        monkeypatch.setattr(
            guard, "_read_backpointer_subagent_type", _stub_subagent_type("coordinator:executor")
        )
        _seed_executing_sidecar(tmp_path, "sess-12345678", "docs/plans/2026-07-24-x.md")

        payload = _payload(tmp_path, "docs/plans/some-unrelated-plan.md")
        result = guard.check(payload)

        assert result is not None
        hso = result["hookSpecificOutput"]
        assert "permissionDecision" not in hso
        assert "some-unrelated-plan.md" in hso["additionalContext"]

    def test_executor_no_sidecar_at_all_advises(self, tmp_path, monkeypatch):
        monkeypatch.setattr(guard, "_resolve_git_root", _stub_git_root(tmp_path))
        monkeypatch.setattr(
            guard, "_read_backpointer_subagent_type", _stub_subagent_type("coordinator:executor")
        )

        payload = _payload(tmp_path, "docs/plans/2026-07-24-x.md")
        result = guard.check(payload)

        assert result is not None
        hso = result["hookSpecificOutput"]
        assert "permissionDecision" not in hso
        assert "none" in hso["additionalContext"]


class TestNonExecutorPassThrough:

    def test_general_purpose_write_to_problems_allowed(self, tmp_path, monkeypatch):
        monkeypatch.setattr(guard, "_resolve_git_root", _stub_git_root(tmp_path))
        monkeypatch.setattr(
            guard, "_read_backpointer_subagent_type", _stub_subagent_type("general-purpose")
        )

        payload = _payload(tmp_path, "docs/problems/2026-07-24-x.md")
        assert guard.check(payload) is None

    def test_general_purpose_write_to_plans_allowed(self, tmp_path, monkeypatch):
        monkeypatch.setattr(guard, "_resolve_git_root", _stub_git_root(tmp_path))
        monkeypatch.setattr(
            guard, "_read_backpointer_subagent_type", _stub_subagent_type("general-purpose")
        )

        payload = _payload(tmp_path, "docs/plans/2026-07-24-x.md")
        assert guard.check(payload) is None


class TestKindResolutionFailureIsMeasuredNotConfined:
    """2026-07-30: an EARLIER dispatch confined an unresolvable kind here
    exactly like block_subagent_commit/block_subagent_destructive_action do
    -- REVERTED same day. This guard is per-kind policy, not uniform-deny:
    coordinator:enricher is a legitimate plan-body editor by design, so an
    unresolvable kind cannot be assumed to be executor without reproducing
    the exact harm the 2026-06-09 PM ruling ("don't punish legitimate
    enricher work on infra noise") was written to prevent. The VERDICT is
    reverted to that ruling's
    original lookup-fail-is-allow default; the measurement-only stderr
    signal is kept so a future, properly-scoped PM conversation about that
    ruling has real frequency data.
    """

    def test_unresolvable_kind_still_allows(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(guard, "_resolve_git_root", _stub_git_root(tmp_path))
        monkeypatch.setattr(guard, "_read_backpointer_subagent_type", _stub_subagent_type(""))

        payload = _payload(tmp_path, "docs/plans/2026-07-30-x.md")
        assert guard.check(payload) is None
        assert "kind-resolution-failed" in capsys.readouterr().err

    def test_em_caller_no_agent_id_allowed_and_silent(self, tmp_path, monkeypatch, capsys):
        """The EM main-loop (no agent_id in the payload at all) is not a
        subagent at all -- allowed, and the instrumentation signal (which is
        about SUBAGENT kind-resolution failures specifically) must not fire.
        """
        monkeypatch.setattr(guard, "_resolve_git_root", _stub_git_root(tmp_path))
        monkeypatch.setattr(guard, "_read_backpointer_subagent_type", _stub_subagent_type(""))

        payload = {
            "tool_name": "Edit",
            "tool_input": {
                "file_path": "docs/plans/2026-07-30-x.md",
                "old_string": "x",
                "new_string": "y",
            },
            "cwd": str(tmp_path),
        }
        assert guard.check(payload) is None
        assert capsys.readouterr().err == ""

    def test_resolvable_non_executor_kind_allowed_and_silent(self, tmp_path, monkeypatch, capsys):
        """A resolvable kind that isn't coordinator:executor allows exactly
        as before, and does not trip the kind-UNRESOLVED instrumentation
        (its kind resolved fine -- it just isn't executor).
        """
        monkeypatch.setattr(guard, "_resolve_git_root", _stub_git_root(tmp_path))
        monkeypatch.setattr(
            guard, "_read_backpointer_subagent_type", _stub_subagent_type("coordinator:enricher")
        )

        payload = _payload(tmp_path, "docs/plans/2026-07-30-x.md")
        assert guard.check(payload) is None
        assert capsys.readouterr().err == ""

    def test_resolvable_executor_kind_still_denied_and_silent(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(guard, "_resolve_git_root", _stub_git_root(tmp_path))
        monkeypatch.setattr(
            guard, "_read_backpointer_subagent_type", _stub_subagent_type("coordinator:executor")
        )
        monkeypatch.setattr(guard, "_write_block_log", lambda *a, **kw: None)
        _seed_executing_sidecar(tmp_path, "sess-12345678", "docs/plans/2026-07-30-x.md")

        payload = _payload(tmp_path, "docs/plans/2026-07-30-x.md")
        result = guard.check(payload)

        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert capsys.readouterr().err == ""


class TestUnenumeratedTypeNarrowing:

    def test_unenumerated_type_falls_through_and_denies_executing_body(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(guard, "_resolve_git_root", _stub_git_root(tmp_path))
        monkeypatch.setattr(
            guard, "_read_backpointer_subagent_type", _stub_subagent_type("hookprobe-named")
        )
        monkeypatch.setattr(
            guard, "resolve_roster", lambda: (frozenset({"coordinator:enricher"}), None)
        )
        monkeypatch.setattr(guard, "_write_block_log", lambda *a, **kw: None)
        _seed_executing_sidecar(tmp_path, "sess-12345678", "docs/plans/2026-08-10-x.md")

        payload = _payload(tmp_path, "docs/plans/2026-08-10-x.md")
        result = guard.check(payload)

        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_enumerated_non_executor_type_still_allows(self, tmp_path, monkeypatch):
        monkeypatch.setattr(guard, "_resolve_git_root", _stub_git_root(tmp_path))
        monkeypatch.setattr(
            guard, "_read_backpointer_subagent_type", _stub_subagent_type("coordinator:enricher")
        )
        monkeypatch.setattr(
            guard, "resolve_roster", lambda: (frozenset({"coordinator:enricher"}), None)
        )

        payload = _payload(tmp_path, "docs/plans/2026-08-10-x.md")
        assert guard.check(payload) is None

    def test_roster_load_error_falls_back_to_allow(self, tmp_path, monkeypatch):
        monkeypatch.setattr(guard, "_resolve_git_root", _stub_git_root(tmp_path))
        monkeypatch.setattr(
            guard, "_read_backpointer_subagent_type", _stub_subagent_type("hookprobe-named")
        )
        monkeypatch.setattr(guard, "resolve_roster", lambda: (None, "roster unresolved"))

        payload = _payload(tmp_path, "docs/plans/2026-08-10-x.md")
        assert guard.check(payload) is None


class TestInventedKindDenyReachableWithoutSidecar:
    """C3 (docs/plans/2026-08-18-agent-klabauter-fires-the-workflows-it-emits.md):
    the invented-kind deny leg must be reachable for a genuinely invented
    kind WITHOUT any sidecar declaring a "currently executing plan" --
    prior to C3 this leg was routed through the SAME ``executing_keys``
    check C16 wrote for a legitimate coordinator:executor, which made it
    structurally unreachable for anything else (no sidecar -> advisory,
    never deny). ``PLACEHOLDER_TYPE`` ("unknown") is the opposite pole --
    it must ALLOW, not deny, because it is an unresolved identity, not an
    invented kind.
    """

    def test_invented_kind_denies_with_no_sidecar_at_all(self, tmp_path, monkeypatch):
        monkeypatch.setattr(guard, "_resolve_git_root", _stub_git_root(tmp_path))
        monkeypatch.setattr(
            guard, "_read_backpointer_subagent_type", _stub_subagent_type("hookprobe-named")
        )
        monkeypatch.setattr(
            guard, "resolve_roster", lambda: (frozenset({"coordinator:enricher"}), None)
        )
        monkeypatch.setattr(guard, "_write_block_log", lambda *a, **kw: None)

        payload = _payload(tmp_path, "docs/plans/2026-08-18-x.md")
        result = guard.check(payload)

        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_invented_kind_denies_on_a_wholly_unrelated_plan_body(self, tmp_path, monkeypatch):
        monkeypatch.setattr(guard, "_resolve_git_root", _stub_git_root(tmp_path))
        monkeypatch.setattr(
            guard, "_read_backpointer_subagent_type", _stub_subagent_type("hookprobe-named")
        )
        monkeypatch.setattr(
            guard, "resolve_roster", lambda: (frozenset({"coordinator:enricher"}), None)
        )
        monkeypatch.setattr(guard, "_write_block_log", lambda *a, **kw: None)
        _seed_executing_sidecar(tmp_path, "sess-12345678", "docs/plans/some-other-plan.md")

        payload = _payload(tmp_path, "docs/plans/wholly-unrelated.md")
        result = guard.check(payload)

        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_placeholder_type_allows_not_denies(self, tmp_path, monkeypatch, capsys):
        """PLACEHOLDER_TYPE ("unknown") is the manufactured-absent-field
        identity track_dispatched_agents._handler writes -- the SAME
        unresolved-identity event as "", not an invented kind. Must allow,
        and must still trip the kind-resolution-failure instrumentation
        signal (same measurement path as an empty-string lookup miss).
        """
        monkeypatch.setattr(guard, "_resolve_git_root", _stub_git_root(tmp_path))
        monkeypatch.setattr(
            guard, "_read_backpointer_subagent_type", _stub_subagent_type("unknown")
        )

        payload = _payload(tmp_path, "docs/plans/2026-08-18-placeholder.md")
        result = guard.check(payload)

        assert result is None
        assert "kind-resolution-failed" in capsys.readouterr().err

    def test_placeholder_type_allows_even_with_no_sidecar(self, tmp_path, monkeypatch):
        monkeypatch.setattr(guard, "_resolve_git_root", _stub_git_root(tmp_path))
        monkeypatch.setattr(
            guard, "_read_backpointer_subagent_type", _stub_subagent_type("unknown")
        )

        payload = _payload(tmp_path, "docs/problems/2026-08-18-placeholder.md")
        assert guard.check(payload) is None

    def test_executor_kind_still_scoped_to_executing_plan_after_c3(self, tmp_path, monkeypatch):
        """Regression pin -- coordinator:executor's C16 scoping is
        unchanged by the invented-kind split: a DIFFERENT plan than the
        sidecar-declared executing body still advises, not denies.
        """
        monkeypatch.setattr(guard, "_resolve_git_root", _stub_git_root(tmp_path))
        monkeypatch.setattr(
            guard, "_read_backpointer_subagent_type", _stub_subagent_type("coordinator:executor")
        )
        _seed_executing_sidecar(tmp_path, "sess-12345678", "docs/plans/2026-08-18-x.md")

        payload = _payload(tmp_path, "docs/plans/some-other-plan.md")
        result = guard.check(payload)

        assert result is not None
        assert "permissionDecision" not in result["hookSpecificOutput"]


class TestPlaceholderTypeMirrorsCanonicalConstant:
    """Review finding (coordinatorcode-reviewer-s2guards, F1, P2):
    ``guard._PLACEHOLDER_TYPE`` is a local literal deliberately mirroring
    ``track_dispatched_agents.PLACEHOLDER_TYPE`` rather than importing it
    (hot-path import-budget rationale -- see the guard module's docstring).
    Nothing previously asserted the two stay equal; if the canonical
    constant is ever renamed, this guard's copy would silently stop
    recognizing the placeholder and hard-deny the exact enrich-fire-miss
    case its docstring says it allows.
    """

    def test_local_placeholder_literal_matches_canonical_constant(self):
        assert guard._PLACEHOLDER_TYPE == PLACEHOLDER_TYPE


class TestAmbiguousBranchMessageNamesIdentifyingDetail:
    """Review finding (coordinatorcode-reviewer-54284751, Finding 2, P1):
    the AMBIGUOUS collision-sentinel deny branch is this guard's
    unconditional fail-closed path, and the compressed message must still
    name BOTH the blocked file_path and the colliding agent_id -- an
    operator/EM acting on "ask the EM to re-dispatch cleanly" has nothing
    else in the message to identify the collision by. Pins the dropped
    detail so a future compression pass cannot silently re-drop it (nothing
    pinned this before -- see the review's exit interview).
    """

    def test_ambiguous_branch_names_file_path_and_agent_id(self, tmp_path, monkeypatch):
        monkeypatch.setattr(guard, "_resolve_git_root", _stub_git_root(tmp_path))
        monkeypatch.setattr(
            guard, "_read_backpointer_subagent_type", _stub_subagent_type("AMBIGUOUS")
        )
        monkeypatch.setattr(guard, "_write_block_log", lambda *a, **kw: None)

        payload = _payload(
            tmp_path,
            "docs/plans/2026-08-03-x.md",
            agent_id="aprobe2-teammate-64cd7f42c270a899",
            session_id="3819c0e9-edc6-449d-a6f5-1bb3ae2c3ca0",
        )
        result = guard.check(payload)

        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
        reason = result["hookSpecificOutput"]["permissionDecisionReason"]
        assert "docs/plans/2026-08-03-x.md" in reason
        assert "probe2-teammate@session-3819c0e9" in reason
        assert "ambiguous agent identity" in reason



@pytest.mark.parametrize(
    "path,is_body",
    [
        ("docs/plans/evidence/2026-09-11-sidecar.md", False),
        ("/abs/repo/docs/problems/evidence/x.md", False),
        ("docs/plans/2026-09-11-plan.md", True),
        ("docs/plans/archive/2026-09-11-plan.md", True),
        ("docs/plans/sub/evidence/x.md", True),
    ],
)
def test_plan_body_regex_carves_out_only_the_evidence_segment(path, is_body):
    assert bool(guard._PLAN_BODY_RE.search(path)) is is_body
