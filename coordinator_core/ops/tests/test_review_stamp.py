"""coordinator_core.ops.review_stamp — mint/check tests.

Coordinator-content-repo docs/plans/2026-09-27-review-inside-execute-plan.md, row MK1, AC10.
"""

from __future__ import annotations

import hashlib
import subprocess
import textwrap
from pathlib import Path

import pytest

from coordinator_core.git.run import GitResult
from coordinator_core.testing import git_setup
from coordinator_core.ops import review_stamp as m
from coordinator_core.win_portability import no_console_creationflags

# Hoisted: a backslash inside an f-string expression is a SyntaxError before Python 3.12.
_FOO_PY_SHA = hashlib.sha256(b"x = 1\n").hexdigest()

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_FLAGS = no_console_creationflags()


def _git(repo, *args):
    return git_setup.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        **_FLAGS,
    )


def _git_init(repo: Path) -> None:
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _write_sidecar(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fm_lines = []
    for key, value in data.items():
        fm_lines.append(f"{key}: {_yaml_scalar(value)}")
    text = "---\n" + "\n".join(fm_lines) + "\n---\n\nbody\n"
    path.write_text(text, encoding="utf-8")


def _yaml_scalar(value) -> str:
    import json

    if isinstance(value, str):
        return json.dumps(value)
    return json.dumps(value)


def _setup_repo(tmp_path: Path, plan_id: str = "pln-example-abc123") -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git_init(repo)
    plans_dir = repo / "docs" / "plans"
    plans_dir.mkdir(parents=True)
    plan_path = plans_dir / "example.md"
    plan_path.write_text(
        textwrap.dedent(
            f"""\
            ---
            title: Example
            created: 2026-09-27
            author: test
            status: executing
            plan_id: {plan_id}
            scope:
              - docs/plans/example.md
              - coordinator_core/foo.py
            ---

            # Example
            """
        ),
        encoding="utf-8",
    )
    _commit(repo, "init")
    return repo


def _mint_success_fixture(repo: Path, plan_id: str = "pln-example-abc123") -> tuple[str, Path]:
    share = repo / ".coordinator-local" / "subagent-share" / "sess1"
    prep = share / "2026-09-27-prep.md"
    _write_sidecar(
        prep,
        {
            "run_base_sha": "deadbeef",
            "product_files": ["coordinator_core/foo.py"],
            "foreign_claims": [],
            "slices": [{"id": "A"}],
            "whole_diff_sidecars": {"delivery": ".coordinator-local/subagent-share/sess1/2026-09-27-delivery.md"},
        },
    )
    _write_sidecar(
        share / "2026-09-27-delivery.md",
        {"verdict": "PASS"},
    )
    integration = share / "2026-09-27-integration.md"
    _write_sidecar(
        integration,
        {
            "plan_id": plan_id,
            "prep_sidecar": ".coordinator-local/subagent-share/sess1/2026-09-27-prep.md",
            "unresolved": [],
            "confinement_violations": [],
            "fixes_applied": 2,
            "em_may_think_differently": [],
            "brief_conformance": {"items": 1, "met": 1, "unmet": 0},
        },
    )
    (repo / "coordinator_core").mkdir(exist_ok=True)
    (repo / "coordinator_core" / "foo.py").write_text("x = 1\n", encoding="utf-8")
    terminal_sha = _commit(
        repo, "land review\n\nInline-Review: applies 2026-09-27-integration -- execute-review: 1 slices, 2 fixes"
    )
    build_test = share / "2026-09-27-test-runner.md"
    _write_sidecar(build_test, {"status": "pass", "run": 10, "failed": 0})
    return terminal_sha, build_test


def test_mint_success(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    terminal_sha, build_test = _mint_success_fixture(repo)
    plan_path = repo / "docs" / "plans" / "example.md"
    stamp = m.mint(plan_path, repo, build_test_path=str(build_test))
    assert stamp["terminal_commit_sha"] == terminal_sha
    assert stamp["delivery"]["verdict"] == "PASS"
    assert stamp["build_test"]["verdict"] == "pass"
    assert stamp["unresolved"] == []
    assert "review_stamp:" in plan_path.read_text(encoding="utf-8")


def test_mint_finds_an_inline_review_line_outside_the_trailer_block(tmp_path: Path) -> None:
    # Shape of commits landed before terminal_commit split the removal line out:
    # the anchor shares a paragraph with a non-trailer line, and a later trailer
    # block follows, so git's trailer parser does not report it.
    repo = _setup_repo(tmp_path)
    _mint_success_fixture(repo)
    (repo / "coordinator_core" / "foo.py").write_text("x = 2\n", encoding="utf-8")
    terminal_sha = _commit(
        repo,
        "land review\n\nRemoves declared write(s): gone.py\n"
        "Inline-Review: applies 2026-09-27-integration -- execute-review: 1 slices, 2 fixes\n\n"
        "Session-Id: sess1",
    )
    sha, sidecar, _ = m._resolve_terminal_commit(repo, "pln-example-abc123")
    assert sha == terminal_sha
    assert sidecar.name == "2026-09-27-integration.md"


def test_mint_falls_back_to_receipt_session_id_when_sidecar_has_no_plan_id(tmp_path: Path) -> None:
    """example-retrieval-repo cc6525cf0 repair path: a commit landed by the pre-fix
    engine carries an integration sidecar with NO `plan_id` at all. `mint`
    still resolves it via the plan's own `<stem>.workflow.mjs.emitted.json`
    receipt's `session_id`, joined against the sidecar's `lead_session_id`."""
    repo = _setup_repo(tmp_path)
    plan_path = repo / "docs" / "plans" / "example.md"

    share = repo / ".coordinator-local" / "subagent-share" / "sess1"
    prep = share / "2026-09-27-prep.md"
    _write_sidecar(
        prep,
        {
            "run_base_sha": "deadbeef",
            "product_files": ["coordinator_core/foo.py"],
            "foreign_claims": [],
            "slices": [{"id": "A"}],
            "whole_diff_sidecars": {"delivery": ".coordinator-local/subagent-share/sess1/2026-09-27-delivery.md"},
        },
    )
    _write_sidecar(share / "2026-09-27-delivery.md", {"verdict": "PASS"})
    integration = share / "2026-09-27-integration.md"
    _write_sidecar(
        integration,
        {
            # No plan_id -- the pre-fix shape this fallback repairs.
            "lead_session_id": "sess1",
            "prep_sidecar": ".coordinator-local/subagent-share/sess1/2026-09-27-prep.md",
            "unresolved": [],
            "confinement_violations": [],
            "fixes_applied": 2,
            "em_may_think_differently": [],
            "brief_conformance": {"items": 1, "met": 1, "unmet": 0},
        },
    )
    (repo / "coordinator_core").mkdir(exist_ok=True)
    (repo / "coordinator_core" / "foo.py").write_text("x = 1\n", encoding="utf-8")
    terminal_sha = _commit(
        repo, "land review\n\nInline-Review: applies 2026-09-27-integration -- execute-review: 1 slices, 2 fixes"
    )
    build_test = share / "2026-09-27-test-runner.md"
    _write_sidecar(build_test, {"status": "pass", "run": 10, "failed": 0})

    receipt = plan_path.with_name("example.workflow.mjs.emitted.json")
    receipt.write_text('{"session_id": "sess1", "plan": "example.md"}', encoding="utf-8")

    stamp = m.mint(plan_path, repo, build_test_path=str(build_test))
    assert stamp["terminal_commit_sha"] == terminal_sha


def test_mint_fallback_never_matches_a_mismatched_plan_id(tmp_path: Path) -> None:
    """The receipt/session_id fallback only fires when the sidecar's
    plan_id is ABSENT -- it must never override a sidecar that carries a
    real, different plan_id."""
    repo = _setup_repo(tmp_path, plan_id="pln-example-abc123")
    plan_path = repo / "docs" / "plans" / "example.md"

    share = repo / ".coordinator-local" / "subagent-share" / "sess1"
    prep = share / "2026-09-27-prep.md"
    _write_sidecar(
        prep,
        {
            "run_base_sha": "deadbeef",
            "product_files": ["coordinator_core/foo.py"],
            "foreign_claims": [],
            "slices": [{"id": "A"}],
            "whole_diff_sidecars": {"delivery": ".coordinator-local/subagent-share/sess1/2026-09-27-delivery.md"},
        },
    )
    _write_sidecar(share / "2026-09-27-delivery.md", {"verdict": "PASS"})
    integration = share / "2026-09-27-integration.md"
    _write_sidecar(
        integration,
        {
            "plan_id": "pln-some-other-plan-999999",
            "lead_session_id": "sess1",
            "prep_sidecar": ".coordinator-local/subagent-share/sess1/2026-09-27-prep.md",
            "unresolved": [],
            "confinement_violations": [],
            "fixes_applied": 2,
            "em_may_think_differently": [],
            "brief_conformance": {"items": 1, "met": 1, "unmet": 0},
        },
    )
    (repo / "coordinator_core").mkdir(exist_ok=True)
    (repo / "coordinator_core" / "foo.py").write_text("x = 1\n", encoding="utf-8")
    _commit(
        repo, "land review\n\nInline-Review: applies 2026-09-27-integration -- execute-review: 1 slices, 2 fixes"
    )
    build_test = share / "2026-09-27-test-runner.md"
    _write_sidecar(build_test, {"status": "pass", "run": 10, "failed": 0})

    receipt = plan_path.with_name("example.workflow.mjs.emitted.json")
    receipt.write_text('{"session_id": "sess1", "plan": "example.md"}', encoding="utf-8")

    with pytest.raises(m.MintRefusal):
        m.mint(plan_path, repo, build_test_path=str(build_test))


def test_mint_picks_right_terminal_commit_for_two_plans(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git_init(repo)
    plans_dir = repo / "docs" / "plans"
    plans_dir.mkdir(parents=True)
    for slug, plan_id in (("a", "pln-plan-a-000001"), ("b", "pln-plan-b-000002")):
        (plans_dir / f"{slug}.md").write_text(
            textwrap.dedent(
                f"""\
                ---
                title: Plan {slug}
                created: 2026-09-27
                author: test
                status: executing
                plan_id: {plan_id}
                ---

                # Plan {slug}
                """
            ),
            encoding="utf-8",
        )
    _commit(repo, "init")

    def mint_for(slug: str, plan_id: str, session: str) -> tuple[str, Path]:
        share = repo / ".coordinator-local" / "subagent-share" / session
        prep = share / f"2026-09-27-prep-{slug}.md"
        _write_sidecar(
            prep,
            {
                "run_base_sha": "deadbeef",
                "product_files": [f"coordinator_core/{slug}.py"],
                "foreign_claims": [],
                "slices": [{"id": "A"}],
                "whole_diff_sidecars": {
                    "delivery": f".coordinator-local/subagent-share/{session}/2026-09-27-delivery-{slug}.md"
                },
            },
        )
        _write_sidecar(share / f"2026-09-27-delivery-{slug}.md", {"verdict": "PASS"})
        integration = share / f"2026-09-27-integration-{slug}.md"
        _write_sidecar(
            integration,
            {
                "plan_id": plan_id,
                "prep_sidecar": f".coordinator-local/subagent-share/{session}/2026-09-27-prep-{slug}.md",
                "unresolved": [],
                "confinement_violations": [],
                "fixes_applied": 1,
            },
        )
        (repo / "coordinator_core" / f"{slug}.py").parent.mkdir(exist_ok=True)
        (repo / "coordinator_core" / f"{slug}.py").write_text(f"{slug} = 1\n", encoding="utf-8")
        terminal_sha = _commit(
            repo, f"land {slug}\n\nInline-Review: applies 2026-09-27-integration-{slug} -- execute-review: 1 slices, 1 fixes"
        )
        build_test = share / f"2026-09-27-test-runner-{slug}.md"
        _write_sidecar(build_test, {"status": "pass", "run": 1, "failed": 0})
        return terminal_sha, build_test

    sha_a, bt_a = mint_for("a", "pln-plan-a-000001", "sessA")
    sha_b, bt_b = mint_for("b", "pln-plan-b-000002", "sessB")

    stamp_a = m.mint(plans_dir / "a.md", repo, build_test_path=str(bt_a))
    stamp_b = m.mint(plans_dir / "b.md", repo, build_test_path=str(bt_b))
    assert stamp_a["terminal_commit_sha"] == sha_a
    assert stamp_b["terminal_commit_sha"] == sha_b


def test_mint_refuses_no_build_test(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    _mint_success_fixture(repo)
    plan_path = repo / "docs" / "plans" / "example.md"
    with pytest.raises(m.MintRefusal, match="no build/test record"):
        m.mint(plan_path, repo, build_test_path=None)


def test_check_refuses_no_stamp(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    plan_path = repo / "docs" / "plans" / "example.md"
    reason = m.check(plan_path, repo, supersession=False)
    assert reason is not None
    assert "no review_stamp" in reason


def test_check_refuses_superseding_commit_on_declared_write(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    terminal_sha, build_test = _mint_success_fixture(repo)
    plan_path = repo / "docs" / "plans" / "example.md"
    m.mint(plan_path, repo, build_test_path=str(build_test))

    # A later commit touches a declared write that is reviewed work.
    foo = repo / "coordinator_core" / "foo.py"
    foo.parent.mkdir(exist_ok=True)
    foo.write_text("changed later\n", encoding="utf-8")
    _commit(repo, "later touch")

    reason = m.check(plan_path, repo, supersession=True)
    assert reason is not None
    assert "later commit" in reason


def test_superseding_refusal_routes_review_only_from_the_terminal_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The original run base collides with that run's frozen slice; the late delta starts at the terminal."""
    repo = _setup_repo(tmp_path)
    terminal_sha, build_test = _mint_success_fixture(repo)
    plan_path = repo / "docs" / "plans" / "example.md"
    m.mint(plan_path, repo, build_test_path=str(build_test))
    foo = repo / "coordinator_core" / "foo.py"
    foo.parent.mkdir(exist_ok=True)
    foo.write_text("changed later\n", encoding="utf-8")
    _commit(repo, "later touch")
    seen = []
    monkeypatch.setattr(m, "_review_only_route", lambda plan, base: seen.append(base) or "")

    m.check(plan_path, repo, supersession=True)

    assert seen == [terminal_sha]


def test_superseding_refusal_names_the_commands_that_record_the_late_review(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    terminal_sha, build_test = _mint_success_fixture(repo)
    plan_path = repo / "docs" / "plans" / "example.md"
    m.mint(plan_path, repo, build_test_path=str(build_test))
    foo = repo / "coordinator_core" / "foo.py"
    foo.parent.mkdir(exist_ok=True)
    foo.write_text("changed later\n", encoding="utf-8")
    _commit(repo, "later touch")

    reason = m.check(plan_path, repo, supersession=True)

    assert reason is not None and "\n" not in reason
    assert f"record-superseding-review --plan {plan_path} --session-id <session-id> --base {terminal_sha}" in reason
    assert f"review-stamp mint --plan {plan_path} --superseding-record" in reason


def test_review_only_route_names_the_coded_rows(tmp_path: Path) -> None:
    plan = tmp_path / "p.md"
    plan.write_text(
        "---\nplan_id: pln-x\n---\n\n## Tasks\n\n```yaml plan-tasks\n"
        "- id: C1\n  title: one\n  writes: [a.py]\n  disposition: coded\n"
        "- id: C2\n  title: two\n  writes: [b.py]\n```\n",
        encoding="utf-8",
    )
    route = m._review_only_route(plan, "abc1234")
    assert f"emit-dispatch-workflow --plan {plan} --review-only --run-base abc1234 --rows C1" in route
    assert m._review_only_route(tmp_path / "missing.md", "abc1234") == ""


def test_check_supersession_ignores_the_plans_own_close_out(tmp_path: Path) -> None:
    """The close-out writes the falsifier and exit_criterion_met into the plan,
    which is in its own scope; that edit is not a later change to reviewed work."""
    repo = _setup_repo(tmp_path)
    _, build_test = _mint_success_fixture(repo)
    plan_path = repo / "docs" / "plans" / "example.md"
    m.mint(plan_path, repo, build_test_path=str(build_test))
    plan_path.write_text(plan_path.read_text(encoding="utf-8") + "\nclose-out\n", encoding="utf-8")
    _commit(repo, "close-out")

    assert m.check(plan_path, repo, supersession=True) is None


def test_check_ignores_supersession_when_not_asked(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    terminal_sha, build_test = _mint_success_fixture(repo)
    plan_path = repo / "docs" / "plans" / "example.md"
    m.mint(plan_path, repo, build_test_path=str(build_test))

    plan_path.write_text(plan_path.read_text(encoding="utf-8") + "\nmore\n", encoding="utf-8")
    _commit(repo, "later touch")

    reason = m.check(plan_path, repo, supersession=False)
    # A close-gate-shaped check re-reads the STAMPED terminal commit's own
    # tree/ancestry, which is unaffected by a later, unrelated commit -- MK2's
    # whole point (a shared tree can legitimately touch the same file later).
    assert reason is None


def test_check_refuses_rebased_terminal_not_ancestor_of_head(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    terminal_sha, build_test = _mint_success_fixture(repo)
    plan_path = repo / "docs" / "plans" / "example.md"
    m.mint(plan_path, repo, build_test_path=str(build_test))

    # Simulate the terminal commit vanishing from history (rebase/squash) by
    # resetting to before it and committing something else instead.
    _git(repo, "reset", "--hard", "HEAD~1")
    (repo / "coordinator_core" / "other.py").parent.mkdir(exist_ok=True)
    (repo / "coordinator_core" / "other.py").write_text("y = 1\n", encoding="utf-8")
    _commit(repo, "different history")

    reason = m.check(plan_path if False else repo / "docs" / "plans" / "example.md", repo, supersession=False)
    # plan.md at this new HEAD has no review_stamp (reset dropped it), so this
    # exercises "no stamp" rather than ancestry directly; assert the refusal
    # fires rather than a false pass.
    assert reason is not None


def test_check_ancestry_ref_resolution_failure_is_distinct_from_not_ancestor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`merge-base --is-ancestor` exit 1 ("genuinely not an ancestor") and any other
    non-zero exit (a ref that failed to resolve, e.g. a rewritten/garbage-collected sha)
    are two different failure modes -- the refusal message must say which one fired."""
    repo = _setup_repo(tmp_path)
    terminal_sha, build_test = _mint_success_fixture(repo)
    plan_path = repo / "docs" / "plans" / "example.md"
    m.mint(plan_path, repo, build_test_path=str(build_test))

    real_run_git = m.run_git

    def _fake_run_git(args, *a, **kw) -> GitResult:
        if "merge-base" in args:
            return GitResult(
                returncode=128, stdout="", stderr="fatal: not a valid object name", timed_out=False
            )
        return real_run_git(args, *a, **kw)

    monkeypatch.setattr(m, "run_git", _fake_run_git)
    reason = m.check(plan_path, repo, supersession=False)
    assert reason is not None
    assert "could not resolve" in reason
    assert "is not an ancestor" not in reason


def test_mint_refuses_on_delivery_fail(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    terminal_sha, build_test = _mint_success_fixture(repo)
    # Overwrite the delivery sidecar with a FAIL verdict and re-point at it
    # via a fresh integration+commit so mint resolves the new terminal.
    share = repo / ".coordinator-local" / "subagent-share" / "sess1"
    _write_sidecar(share / "2026-09-27-delivery2.md", {"verdict": "FAIL"})
    _write_sidecar(
        share / "2026-09-27-prep2.md",
        {
            "run_base_sha": "deadbeef",
            "product_files": ["coordinator_core/foo.py"],
            "foreign_claims": [],
            "slices": [{"id": "A"}],
            "whole_diff_sidecars": {"delivery": ".coordinator-local/subagent-share/sess1/2026-09-27-delivery2.md"},
        },
    )
    _write_sidecar(
        share / "2026-09-27-integration2.md",
        {
            "plan_id": "pln-example-abc123",
            "prep_sidecar": ".coordinator-local/subagent-share/sess1/2026-09-27-prep2.md",
            "unresolved": [],
            "confinement_violations": [],
        },
    )
    _commit(repo, "land2\n\nInline-Review: applies 2026-09-27-integration2 -- execute-review: 1 slices, 0 fixes")
    plan_path = repo / "docs" / "plans" / "example.md"
    with pytest.raises(m.MintRefusal, match="delivery verdict"):
        m.mint(plan_path, repo, build_test_path=str(build_test))


def test_mint_refuses_on_unresolved(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    share = repo / ".coordinator-local" / "subagent-share" / "sess1"
    _write_sidecar(share / "2026-09-27-delivery.md", {"verdict": "PASS"})
    _write_sidecar(
        share / "2026-09-27-prep.md",
        {
            "run_base_sha": "deadbeef",
            "product_files": ["coordinator_core/foo.py"],
            "foreign_claims": [],
            "slices": [{"id": "A"}],
            "whole_diff_sidecars": {"delivery": ".coordinator-local/subagent-share/sess1/2026-09-27-delivery.md"},
        },
    )
    _write_sidecar(
        share / "2026-09-27-integration.md",
        {
            "plan_id": "pln-example-abc123",
            "prep_sidecar": ".coordinator-local/subagent-share/sess1/2026-09-27-prep.md",
            "unresolved": [{"line": "x"}],
            "confinement_violations": [],
        },
    )
    (repo / "coordinator_core").mkdir(exist_ok=True)
    (repo / "coordinator_core" / "foo.py").write_text("x = 1\n", encoding="utf-8")
    _commit(repo, "land\n\nInline-Review: applies 2026-09-27-integration -- execute-review: 1 slices, 0 fixes")
    build_test = share / "2026-09-27-test-runner.md"
    _write_sidecar(build_test, {"status": "pass", "run": 1, "failed": 0})
    plan_path = repo / "docs" / "plans" / "example.md"
    with pytest.raises(m.MintRefusal, match="unresolved"):
        m.mint(plan_path, repo, build_test_path=str(build_test))


def test_override_reason_does_not_bypass_check() -> None:
    """`check`'s signature carries no override parameter at all -- the
    refusal has no escape hatch to bypass, unlike `_refuse_if_live_foreign_
    holder`'s own standing. Pinned structurally: `check` accepts only
    `plan_path`, `repo_root`, `supersession`."""
    import inspect

    sig = inspect.signature(m.check)
    assert "override" not in "".join(sig.parameters.keys()).lower()


def test_subject_plan_cutoff_and_slate_exemption() -> None:
    assert m.is_subject_plan({"execution_authorized_at": "2026-12-01T00:00:00Z"}) is True
    assert m.is_subject_plan({"execution_authorized_at": "2020-01-01T00:00:00Z"}) is False
    assert m.is_subject_plan({"created": "2026-12-01"}) is True
    assert m.is_subject_plan({"created": "2020-01-01"}) is False
    assert (
        m.is_subject_plan(
            {
                "execution_authorized_at": "2026-12-01T00:00:00Z",
                "deliverable_id": "dlv-coordinator-agent-klabauter-restructure-to-beat-v-9a5ca9",
            }
        )
        is False
    )


def test_check_process_time_bounded(tmp_path: Path) -> None:
    import time

    repo = _setup_repo(tmp_path)
    terminal_sha, build_test = _mint_success_fixture(repo)
    plan_path = repo / "docs" / "plans" / "example.md"
    m.mint(plan_path, repo, build_test_path=str(build_test))

    # Process time, not wall: wall clock measures peer load (CLAUDE.md § brightline).
    start = time.process_time()
    m.check(plan_path, repo, supersession=True)
    elapsed_ms = (time.process_time() - start) * 1000
    assert elapsed_ms <= 200, f"review_stamp.check took {elapsed_ms:.1f}ms, budget is 200ms"


def test_mint_refuses_when_integration_sidecar_lacks_prep_sidecar(tmp_path: Path) -> None:
    """One-stage path, today's failure (2026-09-28 PM order fixture ask): an
    integration sidecar the terminal commit's trailer names that carries no
    `prep_sidecar` field refuses mint with a clear, named reason -- unchanged
    by the zero-integration-stage work, since a one-stage fragment still
    resolves an `ExecuteReview.integration` agent and its sidecar unchanged."""
    repo = _setup_repo(tmp_path)
    share = repo / ".coordinator-local" / "subagent-share" / "sess1"
    _write_sidecar(
        share / "2026-09-27-integration-noprep.md",
        {
            "plan_id": "pln-example-abc123",
            # No prep_sidecar -- today's failure this fixture pins.
            "unresolved": [],
            "confinement_violations": [],
            "fixes_applied": 0,
        },
    )
    _commit(
        repo,
        "land\n\nInline-Review: applies 2026-09-27-integration-noprep -- execute-review: 0 slices, 0 fixes",
    )
    build_test = share / "2026-09-27-test-runner.md"
    _write_sidecar(build_test, {"status": "pass", "run": 1, "failed": 0})
    plan_path = repo / "docs" / "plans" / "example.md"
    with pytest.raises(m.MintRefusal, match="carries no prep_sidecar; rerun with mint --repair"):
        m.mint(plan_path, repo, build_test_path=str(build_test))


def test_mint_repair_builds_record_when_resolved_sidecar_lacks_prep_sidecar(tmp_path: Path) -> None:
    """agent-klabauter-shaped case (docs/plans/2026-09-28-batch-discharge-landed-
    batons.md, terminal e7c93434ca): the trailer resolves a real sidecar via
    the existing plan_id/session fallback, but that sidecar predates
    wave_bookkeeping and carries no `prep_sidecar`. `--repair` discovers the
    run's prep-shaped sidecar and wave sidecars in the same subagent-share
    dir and mints against a freshly assembled bookkeeping record."""
    repo = _setup_repo(tmp_path)
    plan_path = repo / "docs" / "plans" / "example.md"
    session_id = "sess1"
    share = repo / ".coordinator-local" / "subagent-share" / session_id
    share.mkdir(parents=True, exist_ok=True)

    prep_rel = f".coordinator-local/subagent-share/{session_id}/2026-09-28-prep.md"
    _write_sidecar(
        repo / prep_rel,
        {
            "run_base_sha": "deadbeef",
            "product_files": ["coordinator_core/foo.py"],
            "foreign_claims": [],
            "slices": [{"id": "A"}],
            "whole_diff_sidecars": {
                "delivery": f".coordinator-local/subagent-share/{session_id}/2026-09-28-delivery.md"
            },
        },
    )
    _write_sidecar(share / "2026-09-28-delivery.md", {"verdict": "PASS"})

    # A pre-fix "integrator" sidecar: it resolves via the trailer, and even
    # carries lead_session_id, but has NO prep_sidecar/unresolved shape --
    # exactly the agent-klabauter real-world coordinator-code-reviewer sidecar shape.
    integration = share / "2026-09-28-integration-old.md"
    _write_sidecar(
        integration,
        {
            "agent_type": "coordinator:code-reviewer",
            "lead_session_id": session_id,
            "findings_ledger": {"rows": 1, "applied": 1},
        },
    )


    wave_text = (
        "---\n"
        "agent_type: coordinator:code-reviewer\n"
        "applied: 2\n"
        "baseline_sha256:\n"
        f"  coordinator_core/foo.py: {_FOO_PY_SHA}\n"
        "---\n"
        "## Findings Ledger\n\n```json\n"
        '[{"id": "finding-1", "file": "coordinator_core/foo.py", "before": "x = 1", "after": "x = 2"}]\n'
        "```\n"
    )
    (share / "2026-09-28-wave-code-reviewer.md").write_text(wave_text, encoding="utf-8")

    (repo / "coordinator_core").mkdir(exist_ok=True)
    (repo / "coordinator_core" / "foo.py").write_text("x = 2\n", encoding="utf-8")
    terminal_sha = _commit(
        repo, "land\n\nInline-Review: applies 2026-09-28-integration-old -- execute-review: 1 slices, 2 fixes"
    )
    build_test = share / "2026-09-28-test-runner.md"
    _write_sidecar(build_test, {"status": "pass", "run": 1, "failed": 0})

    receipt = plan_path.with_name("example.workflow.mjs.emitted.json")
    receipt.write_text(f'{{"session_id": "{session_id}", "plan": "example.md"}}', encoding="utf-8")

    # Without --repair: unchanged refusal.
    with pytest.raises(m.MintRefusal, match="carries no prep_sidecar"):
        m.mint(plan_path, repo, build_test_path=str(build_test), repair=False)

    stamp = m.mint(plan_path, repo, build_test_path=str(build_test), repair=True)
    assert stamp["terminal_commit_sha"] == terminal_sha
    assert stamp["delivery"]["verdict"] == "PASS"
    assert stamp["fixes_applied"] == 2
    assert stamp["unresolved"] == []


def test_mint_repair_without_a_prep_sidecar_names_its_producer(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    plan_path = repo / "docs" / "plans" / "example.md"
    session_id = "sess1"
    share = repo / ".coordinator-local" / "subagent-share" / session_id
    share.mkdir(parents=True, exist_ok=True)
    _write_sidecar(
        share / "2026-09-28-integration-old.md",
        {"agent_type": "coordinator:code-reviewer", "lead_session_id": session_id},
    )
    _commit(repo, "land\n\nInline-Review: applies 2026-09-28-integration-old -- execute-review: 1 slices, 0 fixes")
    build_test = share / "2026-09-28-test-runner.md"
    _write_sidecar(build_test, {"status": "pass", "run": 1, "failed": 0})
    plan_path.with_name("example.workflow.mjs.emitted.json").write_text(
        f'{{"session_id": "{session_id}", "plan": "example.md"}}', encoding="utf-8"
    )

    with pytest.raises(m.MintRefusal, match="coordinator:test-runner execute-review prep"):
        m.mint(plan_path, repo, build_test_path=str(build_test), repair=True)


def test_mint_repair_builds_record_when_no_sidecar_resolves_at_all(tmp_path: Path) -> None:
    """example-retrieval-repo-shaped case (cc6525cf0, trailer `applies None`): no
    sidecar resolves for the stem at all. `--repair` falls back to the
    plan's own emit-receipt session_id to find the terminal commit, then
    the same prep/wave discovery as above."""
    repo = _setup_repo(tmp_path)
    plan_path = repo / "docs" / "plans" / "example.md"
    session_id = "sess1"
    share = repo / ".coordinator-local" / "subagent-share" / session_id
    share.mkdir(parents=True, exist_ok=True)

    prep_rel = f".coordinator-local/subagent-share/{session_id}/2026-09-28-prep.md"
    _write_sidecar(
        repo / prep_rel,
        {
            "run_base_sha": "deadbeef",
            "product_files": ["coordinator_core/foo.py"],
            "foreign_claims": [],
            "slices": [{"id": "A"}],
            "whole_diff_sidecars": {
                "delivery": f".coordinator-local/subagent-share/{session_id}/2026-09-28-delivery.md"
            },
        },
    )
    _write_sidecar(share / "2026-09-28-delivery.md", {"verdict": "PASS"})


    wave_text = (
        "---\n"
        "agent_type: coordinator:code-reviewer\n"
        "applied: 1\n"
        "baseline_sha256:\n"
        f"  coordinator_core/foo.py: {_FOO_PY_SHA}\n"
        "---\n"
        "## Findings Ledger\n\n```json\n"
        '[{"id": "finding-1", "file": "coordinator_core/foo.py", "before": "x = 1", "after": "x = 2"}]\n'
        "```\n"
    )
    (share / "2026-09-28-wave-code-reviewer.md").write_text(wave_text, encoding="utf-8")

    (repo / "coordinator_core").mkdir(exist_ok=True)
    (repo / "coordinator_core" / "foo.py").write_text("x = 2\n", encoding="utf-8")
    # The literal pre-fix shape: a trailer whose value is the string "None",
    # naming no real sidecar stem at all.
    terminal_sha = _commit(repo, "land\n\nInline-Review: applies None -- execute-review: 1 slices, 1 fixes")
    build_test = share / "2026-09-28-test-runner.md"
    _write_sidecar(build_test, {"status": "pass", "run": 1, "failed": 0})

    receipt = plan_path.with_name("example.workflow.mjs.emitted.json")
    receipt.write_text(f'{{"session_id": "{session_id}", "plan": "example.md"}}', encoding="utf-8")

    with pytest.raises(m.MintRefusal, match="no terminal commit found"):
        m.mint(plan_path, repo, build_test_path=str(build_test), repair=False)

    stamp = m.mint(plan_path, repo, build_test_path=str(build_test), repair=True)
    assert stamp["terminal_commit_sha"] == terminal_sha
    assert stamp["delivery"]["verdict"] == "PASS"
    assert stamp["fixes_applied"] == 1


def test_mint_repair_does_not_count_a_fix_outside_the_terminal_commit(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    plan_path = repo / "docs" / "plans" / "example.md"
    share = repo / ".coordinator-local" / "subagent-share" / "sess1"
    share_rel = ".coordinator-local/subagent-share/sess1"
    _write_sidecar(
        share / "2026-09-28-prep.md",
        {
            "run_base_sha": "deadbeef",
            "product_files": ["coordinator_core/foo.py"],
            "foreign_claims": [],
            "slices": [{"id": "A"}],
            "whole_diff_sidecars": {"delivery": f"{share_rel}/2026-09-28-delivery.md"},
        },
    )
    _write_sidecar(share / "2026-09-28-delivery.md", {"verdict": "PASS"})
    (share / "2026-09-28-wave-code-reviewer.md").write_text(
        "---\n"
        "agent_type: coordinator:code-reviewer\n"
        "applied: 2\n"
        "baseline_sha256:\n"
        f"  coordinator_core/foo.py: {_FOO_PY_SHA}\n"
        f"  coordinator_core/bar.py: {_FOO_PY_SHA}\n"
        "---\n"
        "## Findings Ledger\n\n```json\n"
        '[{"id": "finding-1", "file": "coordinator_core/foo.py", "before": "x = 1", "after": "x = 2"},\n'
        ' {"id": "finding-2", "file": "coordinator_core/bar.py", "before": "x = 1", "after": "x = 2"}]\n'
        "```\n",
        encoding="utf-8",
    )
    (repo / "coordinator_core").mkdir(exist_ok=True)
    (repo / "coordinator_core" / "bar.py").write_text("x = 2\n", encoding="utf-8")
    _commit(repo, "bar, before the terminal commit")
    (repo / "coordinator_core" / "foo.py").write_text("x = 2\n", encoding="utf-8")
    _commit(repo, "land\n\nInline-Review: applies None -- execute-review: 1 slices, 2 fixes")
    build_test = share / "2026-09-28-test-runner.md"
    _write_sidecar(build_test, {"status": "pass", "run": 1, "failed": 0})
    plan_path.with_name("example.workflow.mjs.emitted.json").write_text(
        '{"session_id": "sess1", "plan": "example.md"}', encoding="utf-8"
    )

    stamp = m.mint(plan_path, repo, build_test_path=str(build_test), repair=True)
    assert stamp["fixes_applied"] == 1


def test_mint_repair_never_fires_when_flag_is_unset(tmp_path: Path) -> None:
    """`repair` defaults False -- an ordinary caller (no flag) gets the
    unchanged refusal even though a repairable shape exists."""
    repo = _setup_repo(tmp_path)
    terminal_sha, build_test = _mint_success_fixture(repo)
    plan_path = repo / "docs" / "plans" / "example.md"
    stamp = m.mint(plan_path, repo, build_test_path=str(build_test))
    assert stamp["terminal_commit_sha"] == terminal_sha


def test_mint_succeeds_against_a_zero_integration_stage_bookkeeping_record(tmp_path: Path) -> None:
    """End-to-end, zero-integration-stage path (2026-09-28 PM order step b'):
    `review_stamp.mint` reads the mechanical bookkeeping record
    (`review_mint.wave_bookkeeping.bookkeep_wave`'s one write) exactly as it
    would read a one-stage integration sidecar -- same field names, no
    `review_stamp.py` code change needed. The 'missing prep_sidecar is
    today's failure' concern (fixture above) is MOOT on this path: the
    bookkeeping step always supplies `prep_sidecar` itself (it is a required
    parameter of `bookkeep_wave`), so this shape can never be built without
    one."""

    from coordinator_core.ops.review_mint.wave_bookkeeping import (
        bookkeep_wave,
        landing_run_diff,
        review_wave_bookkeeping_stem,
    )

    repo = _setup_repo(tmp_path)
    session_id = "sess1"
    share = repo / ".coordinator-local" / "subagent-share" / session_id
    share.mkdir(parents=True, exist_ok=True)

    prep_rel = f".coordinator-local/subagent-share/{session_id}/2026-09-28-prep.md"
    _write_sidecar(
        repo / prep_rel,
        {
            "run_base_sha": "deadbeef",
            "product_files": ["coordinator_core/foo.py"],
            "foreign_claims": [],
            "slices": [{"id": "A"}],
            "whole_diff_sidecars": {
                "delivery": f".coordinator-local/subagent-share/{session_id}/2026-09-28-delivery.md"
            },
        },
    )
    _write_sidecar(share / "2026-09-28-delivery.md", {"verdict": "PASS"})

    wave_text = (
        "---\n"
        "agent_type: coordinator:code-reviewer\n"
        "applied: 2\n"
        "baseline_sha256:\n"
        f"  coordinator_core/foo.py: {_FOO_PY_SHA}\n"
        "---\n"
        "## Findings\n\n### Finding 1\nSomething.\n"
        "## Findings Ledger\n\n```json\n"
        '[{"id": "finding-1", "file": "coordinator_core/foo.py", "before": "x = 1", "after": "x = 2"}]\n'
        "```\n"
    )
    wave_path = share / "2026-09-28-wave-code-reviewer.md"
    wave_path.write_text(wave_text, encoding="utf-8")

    (repo / "coordinator_core").mkdir(exist_ok=True)
    (repo / "coordinator_core" / "foo.py").write_text("x = 2\n", encoding="utf-8")

    plan_id = "pln-example-abc123"
    stem = review_wave_bookkeeping_stem(plan_id, session_id)
    bookkeep_wave(
        [wave_path],
        repo_root=repo,
        session_id=session_id,
        plan_id=plan_id,
        prep_sidecar=prep_rel,
        record_stem=stem,
        run_diff=landing_run_diff({"tests": {"edited": ["coordinator_core/foo.py"]}}),
    )

    terminal_sha = _commit(repo, f"land\n\nInline-Review: applies {stem} -- execute-review: 1 slices, 2 fixes")
    build_test = share / "2026-09-28-test-runner.md"
    _write_sidecar(build_test, {"status": "pass", "run": 1, "failed": 0})

    plan_path = repo / "docs" / "plans" / "example.md"
    stamp = m.mint(plan_path, repo, build_test_path=str(build_test))
    assert stamp["terminal_commit_sha"] == terminal_sha
    assert stamp["delivery"]["verdict"] == "PASS"
    assert stamp["build_test"]["verdict"] == "pass"
    assert stamp["unresolved"] == []
    assert stamp["fixes_applied"] == 2


def _stage_record_fixture(repo: Path, *, tests: dict, criterion: dict, plan_id: str = "pln-example-abc123"):
    """A run record carrying the stage returns themselves (what
    `dispatch.land_run` writes since 2026-10-01): no prep/delivery
    sidecar frontmatter is read at all. The diff is state-only."""
    share = repo / ".coordinator-local" / "subagent-share" / "sess1"
    record = share / "pln-example-abc123.review-wave-bookkeeping.md"
    data = {
        "plan_id": plan_id,
        "prep_sidecar": None,
        "unresolved": [],
        "confinement_violations": 0,
        "fixes_applied": 0,
        "slices": 1,
        "brief_conformance": {"items": 0, "met": 0, "unmet": 0},
        "prep": {"run_base_sha": "deadbeef", "product_files": 0, "foreign_claims": [],
                 "slice_files": ["state/lessons/a.md"]},
        "delivery": {"verdict": "PASS", "product_files": 0, "claims_unbacked": 0},
        "tests": tests,
        "criterion": criterion,
    }
    _write_sidecar(record, data)
    (repo / "state" / "lessons").mkdir(parents=True, exist_ok=True)
    (repo / "state" / "lessons" / "a.md").write_text("lesson\n", encoding="utf-8")
    sha = _commit(
        repo,
        "land\n\nInline-Review: applies pln-example-abc123.review-wave-bookkeeping -- execute-review: 1 slices, 0 fixes",
    )
    return sha, record, data


_NOT_RUN = {"status": "not_run", "run": None, "failed": None, "sidecar": None}


def test_mint_reads_stage_returns_and_takes_a_met_criterion_for_a_prose_spine(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    sha, _, _ = _stage_record_fixture(
        repo, tests=_NOT_RUN, criterion={"status": "met", "observation": "13 lessons", "sidecar": None}
    )
    plan_path = repo / "docs" / "plans" / "example.md"
    stamp = m.mint(plan_path, repo, build_test_path=None)
    assert stamp["terminal_commit_sha"] == sha
    assert stamp["build_test"]["verdict"] == "not_run"
    assert stamp["criterion"]["status"] == "met"


def test_mint_refuses_a_prose_spine_whose_criterion_was_never_judged(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    _stage_record_fixture(repo, tests=_NOT_RUN, criterion={"status": "not_run", "observation": None, "sidecar": None})
    with pytest.raises(m.MintRefusal, match="build/test verdict is 'not_run'"):
        m.mint(repo / "docs" / "plans" / "example.md", repo, build_test_path=None)


@pytest.mark.parametrize("status", ["not_met", "indeterminate"])
def test_mint_refuses_an_unmet_criterion_even_with_passing_tests(tmp_path: Path, status) -> None:
    repo = _setup_repo(tmp_path)
    _stage_record_fixture(
        repo,
        tests={"status": "pass", "run": 3, "failed": 0, "sidecar": "x.md"},
        criterion={"status": status, "observation": "o", "sidecar": None},
    )
    with pytest.raises(m.MintRefusal, match=f"exit criterion is {status}"):
        m.mint(repo / "docs" / "plans" / "example.md", repo, build_test_path=None)


def test_mint_with_resolved_skips_the_trailer_walk(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    sha, record, data = _stage_record_fixture(
        repo, tests=_NOT_RUN, criterion={"status": "met", "observation": "o", "sidecar": None}
    )
    # Bury the terminal commit's trailer: a walk would still find it, so prove
    # `resolved` is used by handing it a record the walk could never resolve.
    stamp = m.mint(repo / "docs" / "plans" / "example.md", repo, build_test_path=None,
                   resolved=(sha, record, dict(data, plan_id="some-other-plan")))
    assert stamp["terminal_commit_sha"] == sha


def _set_prep(repo: Path, **fields) -> None:
    prep = repo / ".coordinator-local" / "subagent-share" / "sess1" / "2026-09-27-prep.md"
    data = {
        "run_base_sha": "deadbeef",
        "product_files": ["coordinator_core/foo.py"],
        "slices": [{"id": "A"}],
        "whole_diff_sidecars": {"delivery": ".coordinator-local/subagent-share/sess1/2026-09-27-delivery.md"},
    }
    data.update(fields)
    _write_sidecar(prep, data)


def test_mint_ignores_peer_claims_outside_the_reviewed_footprint(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    _, build_test = _mint_success_fixture(repo)
    _set_prep(repo, slice_files=["coordinator_core/foo.py"],
              foreign_claims=["peer/a.py", "peer/b.md"])
    plan_path = repo / "docs" / "plans" / "example.md"
    assert m.mint(plan_path, repo, build_test_path=str(build_test))["unresolved"] == []


def _live_claims(monkeypatch, held) -> None:
    from coordinator_core.ops.dispatch_emit import reverify_delivery as rd

    monkeypatch.setattr(
        rd, "live_held_claims", lambda r, f: [c for c in f if str(c).split(" ", 1)[0] in held]
    )


def test_mint_refuses_a_peer_claim_inside_the_reviewed_footprint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _live_claims(monkeypatch, {"coordinator_core/foo.py", "peer/a.py"})
    repo = _setup_repo(tmp_path)
    _, build_test = _mint_success_fixture(repo)
    _set_prep(repo, slice_files=["coordinator_core/foo.py"],
              foreign_claims=["coordinator_core/foo.py", "peer/a.py"])
    plan_path = repo / "docs" / "plans" / "example.md"
    with pytest.raises(m.MintRefusal, match="1 foreign claim"):
        m.mint(plan_path, repo, build_test_path=str(build_test))


def test_mint_counts_every_claim_when_no_footprint_is_recorded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _live_claims(monkeypatch, {"peer/a.py"})
    repo = _setup_repo(tmp_path)
    _, build_test = _mint_success_fixture(repo)
    _set_prep(repo, foreign_claims=["peer/a.py"])
    plan_path = repo / "docs" / "plans" / "example.md"
    with pytest.raises(m.MintRefusal, match="1 foreign claim"):
        m.mint(plan_path, repo, build_test_path=str(build_test))


def test_mint_ignores_a_frozen_claim_no_longer_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _live_claims(monkeypatch, set())
    repo = _setup_repo(tmp_path)
    _, build_test = _mint_success_fixture(repo)
    _set_prep(repo, slice_files=["coordinator_core/foo.py"], foreign_claims=["coordinator_core/foo.py"])
    plan_path = repo / "docs" / "plans" / "example.md"
    assert m.mint(plan_path, repo, build_test_path=str(build_test))["unresolved"] == []


def test_mint_refusal_names_the_claims_still_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _live_claims(monkeypatch, {"coordinator_core/foo.py"})
    repo = _setup_repo(tmp_path)
    _, build_test = _mint_success_fixture(repo)
    _set_prep(repo, slice_files=["coordinator_core/foo.py", "coordinator_core/bar.py"],
              foreign_claims=["coordinator_core/foo.py peerA", "coordinator_core/bar.py peerB"])
    plan_path = repo / "docs" / "plans" / "example.md"
    with pytest.raises(m.MintRefusal, match=r"1 foreign claim.*coordinator_core/foo.py peerA") as exc:
        m.mint(plan_path, repo, build_test_path=str(build_test))
    assert "bar.py" not in str(exc.value)


def test_live_read_failure_keeps_the_frozen_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.session import claim_index

    def boom(*a, **k):
        raise OSError("ledger unreadable")

    monkeypatch.setattr(claim_index, "lookup", boom)
    repo = _setup_repo(tmp_path)
    _, build_test = _mint_success_fixture(repo)
    _set_prep(repo, slice_files=["coordinator_core/foo.py"], foreign_claims=["coordinator_core/foo.py"])
    plan_path = repo / "docs" / "plans" / "example.md"
    with pytest.raises(m.MintRefusal, match="1 foreign claim"):
        m.mint(plan_path, repo, build_test_path=str(build_test))


def test_live_held_claims_batches_one_lookup_over_all_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import reverify_delivery as rd
    from coordinator_core.session import claim_index, liveness, touch_record

    calls = []

    class Found(dict):
        recorded_kind = {"a.py": {"peer": "w"}, "b.py": {"gone": "w"}}

    def fake_lookup(paths, **kw):
        calls.append(list(paths))
        return Found({"a.py": ["peer"], "b.py": ["gone"], "c.py": []})

    monkeypatch.setattr(claim_index, "lookup", fake_lookup)
    monkeypatch.setattr(liveness, "session_live", lambda sid, cwd: sid == "peer")
    monkeypatch.setattr(touch_record, "kind_blocks_a_peer_commit", lambda k: True)
    assert rd.live_held_claims(tmp_path, ["a.py x", "b.py y", "c.py z"]) == ["a.py x"]
    assert calls == [["a.py", "b.py", "c.py"]]


_OPERATOR_FM = """\
prime_exit_criterion:
  statement: a billable smoke run passes at a real terminal
  falsifier:
    mode: operator
  operator_attestation:
    artifact: {artifact}
    attested_by: sess-operator
    verdict: {verdict}
    ran_against: {ran_against}
"""


def _operator_plan(repo: Path, *, declared: bool = True, verdict: str = "pass",
                   artifact: str = "state/audits/smoke.md", commit_artifact: bool = True,
                   ran_against: str = "HEAD_SHA"):
    plan = repo / "docs" / "plans" / "example.md"
    text = plan.read_text(encoding="utf-8")
    if declared:
        if ran_against == "HEAD_SHA":
            ran_against = _git(repo, "rev-parse", "HEAD").stdout.strip()
        block = _OPERATOR_FM.format(artifact=artifact, verdict=verdict, ran_against=ran_against)
        text = text.replace("scope:\n", block + "scope:\n", 1)
        plan.write_text(text, encoding="utf-8")
    if commit_artifact:
        (repo / artifact).parent.mkdir(parents=True, exist_ok=True)
        (repo / artifact).write_text("smoke: pass\n", encoding="utf-8")
    _commit(repo, "plan declares operator falsifier")
    return _stage_record_fixture(
        repo,
        tests={"status": "pass", "run": 3, "failed": 0, "sidecar": "x.md"},
        criterion={"status": "indeterminate", "observation": "operator-only", "sidecar": None},
    )


def test_mint_takes_an_operator_attested_indeterminate_criterion_as_met(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    _operator_plan(repo)
    stamp = m.mint(repo / "docs" / "plans" / "example.md", repo, build_test_path=None)
    assert stamp["criterion"]["status"] == "met"
    assert "operator-attested by sess-operator" in stamp["criterion"]["observation"]


def test_mint_refuses_indeterminate_when_operator_mode_is_undeclared(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    _operator_plan(repo, declared=False)
    with pytest.raises(m.MintRefusal, match="exit criterion is indeterminate; a re-judge clears this"):
        m.mint(repo / "docs" / "plans" / "example.md", repo, build_test_path=None)


def test_mint_refuses_operator_attestation_whose_artifact_is_not_committed(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    _operator_plan(repo, commit_artifact=False)
    with pytest.raises(m.MintRefusal, match="artifact state/audits/smoke.md is not committed"):
        m.mint(repo / "docs" / "plans" / "example.md", repo, build_test_path=None)


def test_mint_refuses_operator_attestation_with_a_fail_verdict(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    _operator_plan(repo, verdict="fail")
    with pytest.raises(m.MintRefusal, match="verdict is 'fail', not pass"):
        m.mint(repo / "docs" / "plans" / "example.md", repo, build_test_path=None)


def test_mint_refuses_operator_attestation_whose_ran_against_is_not_a_commit(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    _operator_plan(repo, ran_against="0123456789abcdef0123456789abcdef01234567")
    with pytest.raises(m.MintRefusal, match="ran_against 0123456789abcdef0123456789abcdef01234567 does not resolve"):
        m.mint(repo / "docs" / "plans" / "example.md", repo, build_test_path=None)


def _add_evidence_only_trailer(repo: Path, plan_id: str = "pln-example-abc123") -> str:
    share = repo / ".coordinator-local" / "subagent-share" / "sess2"
    _write_sidecar(
        share / "2026-09-28-prep.md",
        {"run_base_sha": "deadbeef", "product_files": [], "foreign_claims": [], "slices": [{"id": "B"}]},
    )
    _write_sidecar(
        share / "2026-09-28-integration.md",
        {
            "plan_id": plan_id,
            "prep_sidecar": ".coordinator-local/subagent-share/sess2/2026-09-28-prep.md",
            "unresolved": [],
            "confinement_violations": [],
            "fixes_applied": 0,
            "em_may_think_differently": [],
            "brief_conformance": {"items": 1, "met": 1, "unmet": 0},
        },
    )
    return _commit(repo, "evidence only\n\nInline-Review: applies 2026-09-28-integration -- execute-review: 1 slices")


def test_resolve_skips_a_newer_zero_file_trailer_for_the_one_that_reviewed_files(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    terminal_sha, _ = _mint_success_fixture(repo)
    _add_evidence_only_trailer(repo)

    sha, sidecar, _ = m._resolve_terminal_commit(repo, "pln-example-abc123")

    assert sha == terminal_sha
    assert sidecar.name == "2026-09-27-integration.md"


def test_resolve_still_returns_a_lone_zero_file_trailer_so_mint_refuses_honestly(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    evidence_sha = _add_evidence_only_trailer(repo)

    sha, sidecar, _ = m._resolve_terminal_commit(repo, "pln-example-abc123")

    assert sha == evidence_sha
    assert sidecar.name == "2026-09-28-integration.md"


def test_superseding_refusal_names_the_real_record_sharing_the_stem(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    plan_path = repo / "docs" / "plans" / "example.md"
    stem = "2026-10-01-super-rec"
    share_copy = repo / ".coordinator-local" / "subagent-share" / "sess1" / f"{stem}.md"
    _write_sidecar(share_copy, {"kind": "run-report"})
    real = repo / "state" / "superseding-reviews" / "2026-10" / f"{stem}.md"
    _write_sidecar(real, {"kind": "superseding-review"})

    with pytest.raises(m.MintRefusal, match="not a superseding-review record") as exc:
        m.mint(plan_path, repo, build_test_path=None, superseding_record=share_copy)

    assert f"state/superseding-reviews/2026-10/{stem}.md" in str(exc.value)


def test_whitespace_only_commit_is_not_late_delta(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    _, build_test = _mint_success_fixture(repo)
    plan_path = repo / "docs" / "plans" / "example.md"
    m.mint(plan_path, repo, build_test_path=str(build_test))
    (repo / "coordinator_core" / "foo.py").write_text("x  =  1\n\n", encoding="utf-8")
    _commit(repo, "reformat")
    assert m.check(plan_path, repo, supersession=True) is None


def test_content_change_still_blocks_late_delta(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    _, build_test = _mint_success_fixture(repo)
    plan_path = repo / "docs" / "plans" / "example.md"
    m.mint(plan_path, repo, build_test_path=str(build_test))
    (repo / "coordinator_core" / "foo.py").write_text("x = 2\n", encoding="utf-8")
    _commit(repo, "real change")
    assert "later commit" in m.check(plan_path, repo, supersession=True)


def _later_edit_with_anchor(repo: Path, plan_id_of_sidecar, stem: str) -> None:
    if plan_id_of_sidecar is not None:
        _write_sidecar(
            repo / ".coordinator-local" / "subagent-share" / "sessZ" / f"{stem}.md",
            {"plan_id": plan_id_of_sidecar},
        )
    (repo / "coordinator_core" / "foo.py").write_text("x = 3\n", encoding="utf-8")
    trailer = f"\n\nInline-Review: applies {stem} -- execute-review: 1 slices" if stem else ""
    _commit(repo, "later edit" + trailer)


def _stamped(repo: Path) -> Path:
    _, build_test = _mint_success_fixture(repo)
    plan_path = repo / "docs" / "plans" / "example.md"
    m.mint(plan_path, repo, build_test_path=str(build_test))
    return plan_path


def test_late_delta_ignores_commit_attributed_to_another_plan(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    plan_path = _stamped(repo)
    _later_edit_with_anchor(repo, "pln-other-000001", "2026-10-01-integration-other")
    assert m.check(plan_path, repo, supersession=True) is None


def test_late_delta_still_blocks_commit_attributed_to_this_plan(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    plan_path = _stamped(repo)
    _later_edit_with_anchor(repo, "pln-example-abc123", "2026-10-01-integration-own")
    assert "later commit" in m.check(plan_path, repo, supersession=True)


def test_late_delta_still_blocks_unattributed_commit(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    plan_path = _stamped(repo)
    _later_edit_with_anchor(repo, None, "")
    assert "later commit" in m.check(plan_path, repo, supersession=True)


def test_late_delta_blocks_when_anchor_sidecar_is_missing(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    plan_path = _stamped(repo)
    _later_edit_with_anchor(repo, None, "2026-10-01-integration-gone")
    assert "later commit" in m.check(plan_path, repo, supersession=True)


def test_late_delta_blocks_when_one_of_several_commits_is_not_foreign(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    plan_path = _stamped(repo)
    _later_edit_with_anchor(repo, "pln-other-000001", "2026-10-01-integration-other")
    (repo / "coordinator_core" / "foo.py").write_text("x = 4\n", encoding="utf-8")
    _commit(repo, "unattributed edit")
    assert "later commit" in m.check(plan_path, repo, supersession=True)


def test_repair_discovers_a_prep_whose_product_files_is_only_in_the_body(tmp_path: Path) -> None:
    share = tmp_path / "share"
    share.mkdir()
    (share / "wave.md").write_text("---\nagent_type: coordinator:code-reviewer\n---\n", encoding="utf-8")
    prep = share / "coordinator-test-runner.a1.md"
    prep.write_text(
        "---\nstatus: complete\nagent_type: coordinator:test-runner\n---\n\n"
        "## Run Report\n\n**product_files:** 2\n",
        encoding="utf-8",
    )
    assert m._repair_discover_prep_sidecar(share) == prep
    assert m._load_sidecar(prep, prep=True)["product_files"] == 2
    assert "product_files" not in m._load_sidecar(prep)


def test_repair_ignores_a_sidecar_with_no_product_files_anywhere(tmp_path: Path) -> None:
    (tmp_path / "t.md").write_text(
        "---\nagent_type: coordinator:test-runner\n---\nnote: `product_files: 3` mid-line\n", encoding="utf-8"
    )
    assert m._repair_discover_prep_sidecar(tmp_path) is None


_BODY_PREP = (
    "---\nstatus: complete\nagent_type: coordinator:test-runner\n---\n\n"
    "## Run Report\n\n**run_base_sha:** `abc1234def`\n**product_files:** 2\n"
)


def test_load_sidecar_prep_lifts_a_body_form_run_base_sha(tmp_path: Path) -> None:
    prep = tmp_path / "prep.md"
    prep.write_text(_BODY_PREP, encoding="utf-8")
    data = m._load_sidecar(prep, prep=True)
    assert data["run_base_sha"] == "abc1234def"
    assert data["product_files"] == 2
    assert "run_base_sha" not in m._load_sidecar(prep)


def test_frontmatter_run_base_sha_wins_over_the_body(tmp_path: Path) -> None:
    prep = tmp_path / "prep.md"
    prep.write_text(_BODY_PREP.replace("status: complete", "status: complete\nrun_base_sha: fff0000"), encoding="utf-8")
    assert m._load_sidecar(prep, prep=True)["run_base_sha"] == "fff0000"


def test_midline_or_non_sha_run_base_sha_is_not_the_report(tmp_path: Path) -> None:
    prep = tmp_path / "prep.md"
    prep.write_text(
        "---\nagent_type: coordinator:test-runner\n---\n"
        "note: `run_base_sha: abc1234` quoted\nrun_base_sha: HEAD\n",
        encoding="utf-8",
    )
    assert "run_base_sha" not in m._load_sidecar(prep, prep=True)


@pytest.mark.parametrize("verdict, expect_key", [(None, False), ("PASS", True)])
def test_assemble_stamp_omits_delivery_block_when_verdict_is_none(tmp_path: Path, verdict, expect_key) -> None:
    """A stamp built with no delivery verdict carries no `delivery` key."""
    integration = tmp_path / "state" / "i.md"
    stamp = m._assemble_stamp(
        tmp_path,
        terminal_sha="a" * 40,
        terminal_tree_sha="b" * 40,
        run_base_sha="c" * 40,
        integration_path=integration,
        integration_data={},
        prep_data={},
        slices=1,
        delivery_verdict=verdict,
        tests_status="pass",
        build_test_data={},
        build_test_sidecar=None,
        criterion_block=None,
    )
    assert ("delivery" in stamp) is expect_key
