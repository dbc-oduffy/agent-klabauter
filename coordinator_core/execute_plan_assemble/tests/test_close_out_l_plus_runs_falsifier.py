"""L+ close-out runs the plan's own prime-exit-criterion falsifier (the XL r34 replay).

A recorded `falsifier_verdict: pass` over a failing command must not close
`implemented` at L, XL or XXL; below L the recorded-verdict path is unchanged.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Optional

import pytest

import coordinator_core.execute_plan_assemble.close_out_and_stamp as coas
from coordinator_core.ops.dispatch_emit import falsifier_job
from coordinator_core.execute_plan_assemble.tests.test_close_out_goal_refusal import (
    _asserted_pass_block,
    _asserted_true_verdict_fail_block,
    _init_repo,
    _land_the_shipping_chunk,
    _prime_exit_criterion_block,
    _run_close_out,
    _run_git,
    _seed_goal_plan,
)

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_SIZING_REL = "state/sizings/2026-10-25-fixture-l-sizing.yaml"
_FAILING = "Run `python -c \"import sys; sys.exit(1)\"`"
_PASSING = "Run `python -c \"import sys; sys.exit(0)\"`"
_UNPARSEABLE = "Run the thing by hand and look"


def _seed(
    root: Path,
    *,
    how: str,
    exit_criterion_met: str,
    tshirt: Optional[str] = "L",
    sizing_text: Optional[str] = None,
    sizing_ref: Optional[str] = _SIZING_REL,
):
    _init_repo(root)
    shipping_sha = _land_the_shipping_chunk(root)
    if sizing_ref is not None and (tshirt is not None or sizing_text is not None):
        sizing = root / _SIZING_REL
        sizing.parent.mkdir(parents=True, exist_ok=True)
        sizing.write_text(
            sizing_text if sizing_text is not None else f"estimate:\n  tshirt: {tshirt}\n",
            encoding="utf-8",
        )
        _run_git(["add", _SIZING_REL], root)
    block = _prime_exit_criterion_block(
        baseline_ref=shipping_sha, exit_criterion_met=exit_criterion_met
    ).replace("    how: read the fixture surface", f"    how: '{how}'")
    goal_fm = block + (f"sizing_object: {sizing_ref}\n" if sizing_ref is not None else "")
    _seed_goal_plan(root, goal_frontmatter=goal_fm, shipping_sha=shipping_sha)
    return root


@pytest.fixture
def jobs(monkeypatch):
    """Job launches held back, so a test runs each one after the call that started it."""
    launched: list = []

    def hold(root, job_dir, token):
        launched.append((root, job_dir, token))
        return True

    monkeypatch.setattr(falsifier_job, "_launch", hold)
    return launched


def _run_job(launch, *, then: bool) -> None:
    root, job_dir, token = launch
    if not then:
        falsifier_job.amend(job_dir, token, {"then": None})
    assert falsifier_job.main([str(job_dir), "--root", str(root), "--token", token]) == 0
    assert "then_error" not in falsifier_job.read(job_dir)


def _close_settled(monkeypatch, root, jobs):
    """Close, run the started job without its `then` step, close again."""
    _, first = _run_close_out(monkeypatch, root, "plan.md")
    assert first["falsifier_gate"]["pending"] is True
    assert first["status_target"] is None and first["partial_evaluation_stamped"] is False
    _run_job(jobs[-1], then=False)
    return _run_close_out(monkeypatch, root, "plan.md")


def _plan_text(root: Path) -> str:
    return (root / "plan.md").read_text(encoding="utf-8")


def _declare_write(root: Path, rel: str) -> None:
    (root / rel).write_text("one\n", encoding="utf-8")
    text = _plan_text(root).replace("  disposition: coded\n", f"  writes:\n  - {rel}\n  disposition: coded\n")
    (root / "plan.md").write_text(text, encoding="utf-8")
    _run_git(["add", "plan.md", rel], root)
    _run_git(["commit", "-q", "-m", "declare a write"], root)


class TestTheFalsifierRunsOutsideTheCall:
    def test_the_then_step_stamps_implemented_on_a_pass(self, tmp_path, monkeypatch, jobs):
        _seed(tmp_path, how=_PASSING, exit_criterion_met=_asserted_pass_block())
        _, first = _run_close_out(monkeypatch, tmp_path, "plan.md")
        assert first["falsifier_gate"]["pending"] is True and first["stamped"] is False
        assert "running" in first["message"] and "did not pass" not in first["message"]
        assert "close_out_last_partial:" not in _plan_text(tmp_path)

        _run_job(jobs[0], then=True)

        assert "status: implemented" in _plan_text(tmp_path)
        assert len(jobs) == 1

    @pytest.mark.parametrize("how", [_FAILING, _UNPARSEABLE])
    def test_the_then_step_never_stamps_a_fail_or_an_indeterminate(self, tmp_path, monkeypatch, jobs, how):
        _seed(tmp_path, how=how, exit_criterion_met=_asserted_pass_block())
        _run_close_out(monkeypatch, tmp_path, "plan.md")

        _run_job(jobs[0], then=True)

        assert "status: executing" in _plan_text(tmp_path)
        assert "falsifier did not pass" in _plan_text(tmp_path)
        assert len(jobs) == 1

    def test_an_indeterminate_result_is_run_again_by_a_later_close(self, tmp_path, monkeypatch, jobs):
        _seed(tmp_path, how=_UNPARSEABLE, exit_criterion_met=_asserted_pass_block())
        _, settled = _close_settled(monkeypatch, tmp_path, jobs)

        assert settled["falsifier_gate"]["pending"] is True
        assert len(jobs) == 2

    def test_a_second_call_joins_the_live_job(self, tmp_path, monkeypatch, jobs):
        _seed(tmp_path, how=_PASSING, exit_criterion_met=_asserted_pass_block())
        _run_close_out(monkeypatch, tmp_path, "plan.md")
        _, second = _run_close_out(monkeypatch, tmp_path, "plan.md")

        assert second["falsifier_gate"]["pending"] is True
        assert len(jobs) == 1

    def test_a_changed_declared_path_makes_the_pass_stale(self, tmp_path, monkeypatch, jobs):
        _seed(tmp_path, how=_PASSING, exit_criterion_met=_asserted_pass_block())
        _declare_write(tmp_path, "fixture.py")
        _run_close_out(monkeypatch, tmp_path, "plan.md")
        _run_job(jobs[0], then=False)
        _, current = _run_close_out(monkeypatch, tmp_path, "plan.md", dry_run=True)
        assert current["falsifier_gate"]["passed"] is True
        assert list(current["falsifier_gate"]["blobs"]) == ["fixture.py"]

        (tmp_path / "fixture.py").write_text("two\n", encoding="utf-8")
        _, after = _run_close_out(monkeypatch, tmp_path, "plan.md")

        assert after["falsifier_gate"]["pending"] is True and after["stamped"] is False
        assert len(jobs) == 2

    def test_a_dry_run_starts_nothing(self, tmp_path, monkeypatch, jobs):
        _seed(tmp_path, how=_PASSING, exit_criterion_met=_asserted_pass_block())
        _, result = _run_close_out(monkeypatch, tmp_path, "plan.md", dry_run=True)

        assert result["falsifier_gate"]["pending"] is True
        assert result["falsifier_gate"]["detail"].endswith("not started: dry run")
        assert jobs == [] and not (tmp_path / ".coordinator-local" / "falsifier-runs").exists()

    def test_a_falsifier_that_outlasts_the_call_still_decides_the_stamp(self, tmp_path, monkeypatch):
        how = 'Run `python -c "import time; time.sleep(3)"`'
        _seed(tmp_path, how=how, exit_criterion_met=_asserted_pass_block())

        _, first = _run_close_out(monkeypatch, tmp_path, "plan.md")

        assert first["falsifier_gate"]["pending"] is True and first["stamped"] is False
        job_dir = tmp_path / ".coordinator-local" / "falsifier-runs" / "pln-fixture-goal-gate-000001"
        assert falsifier_job.read(job_dir)["state"] == "running"
        deadline = time.monotonic() + 60
        while "status: implemented" not in _plan_text(tmp_path) and time.monotonic() < deadline:
            time.sleep(0.2)
        job = falsifier_job.read(job_dir)
        assert "status: implemented" in _plan_text(tmp_path), job
        assert job["exit_code"] == 0 and job["elapsed_secs"] >= 3


class TestLPlusRunsTheFalsifier:
    def test_failing_command_with_recorded_pass_does_not_close_implemented(
        self, tmp_path, monkeypatch, jobs
    ):
        _seed(tmp_path, how=_FAILING, exit_criterion_met=_asserted_pass_block())

        code, result = _close_settled(monkeypatch, tmp_path, jobs)

        assert code == coas.EXIT_OK, result
        assert result["status_target"] != "implemented"
        assert result["status_target"] is None
        assert result["stamped"] is False
        assert result["falsifier_gate"]["passed"] is False
        assert result["falsifier_gate"]["exit_code"] == 1
        assert result["partial_evaluation_stamped"] is True
        plan_text = (tmp_path / "plan.md").read_text(encoding="utf-8")
        assert "close_out_last_partial:" in plan_text
        assert "falsifier did not pass" in plan_text
        assert "status: executing" in plan_text

    @pytest.mark.parametrize("tshirt", ["L", "XL", "XXL"])
    def test_passing_command_with_recorded_pass_closes_implemented(
        self, tmp_path, monkeypatch, jobs, tshirt
    ):
        _seed(tmp_path, how=_PASSING, exit_criterion_met=_asserted_pass_block(), tshirt=tshirt)

        code, result = _close_settled(monkeypatch, tmp_path, jobs)

        assert code == coas.EXIT_OK, result
        assert result["status_target"] == "implemented"
        assert result["stamped"] is True
        assert result["falsifier_gate"]["passed"] is True

    def test_recorded_fail_is_still_refused(self, tmp_path, monkeypatch):
        _seed(
            tmp_path,
            how=_PASSING,
            exit_criterion_met=_asserted_true_verdict_fail_block(),
        )

        code, result = _run_close_out(monkeypatch, tmp_path, "plan.md", dry_run=True)

        assert code == coas.EXIT_OK, result
        assert result["status_target"] is None
        assert "falsifier_gate" not in result

    def test_m_plan_keeps_the_recorded_verdict_path(self, tmp_path, monkeypatch):
        _seed(tmp_path, how=_FAILING, exit_criterion_met=_asserted_pass_block(), tshirt="M")

        code, result = _run_close_out(monkeypatch, tmp_path, "plan.md")

        assert code == coas.EXIT_OK, result
        assert result["status_target"] == "implemented"
        assert "falsifier_gate" not in result

    @pytest.mark.parametrize(("tshirt", "starts"), [("L", 1), ("M", 0)])
    def test_the_falsifier_is_started_once_at_l_and_never_at_m(
        self, tmp_path, monkeypatch, jobs, tshirt, starts
    ):
        _seed(tmp_path, how=_PASSING, exit_criterion_met=_asserted_pass_block(), tshirt=tshirt)

        code, result = _run_close_out(monkeypatch, tmp_path, "plan.md")
        if jobs:
            _run_job(jobs[0], then=False)
            code, result = _run_close_out(monkeypatch, tmp_path, "plan.md")

        assert code == coas.EXIT_OK and result["status_target"] == "implemented", result
        assert len(jobs) == starts

    def test_plan_without_sizing_object_keeps_the_recorded_verdict_path(
        self, tmp_path, monkeypatch
    ):
        _seed(
            tmp_path,
            how=_FAILING,
            exit_criterion_met=_asserted_pass_block(),
            tshirt=None,
            sizing_ref=None,
        )

        code, result = _run_close_out(monkeypatch, tmp_path, "plan.md", dry_run=True)

        assert result["status_target"] == "implemented"
        assert "falsifier_gate" not in result

    def test_unparseable_how_is_indeterminate_not_implemented(self, tmp_path, monkeypatch):
        _seed(tmp_path, how=_UNPARSEABLE, exit_criterion_met=_asserted_pass_block())

        code, result = _run_close_out(monkeypatch, tmp_path, "plan.md", dry_run=True)

        assert code == coas.EXIT_OK, result
        assert result["status_target"] is None
        assert result["falsifier_gate"]["ran"] is False
        assert result["falsifier_gate"]["passed"] is False

    @pytest.mark.parametrize(
        "kind", ["missing-file", "malformed-yaml", "no-tshirt"]
    )
    def test_unreadable_sizing_still_runs_the_falsifier(self, tmp_path, monkeypatch, kind):
        if kind == "missing-file":
            _seed(
                tmp_path,
                how=_FAILING,
                exit_criterion_met=_asserted_pass_block(),
                tshirt=None,
            )
        else:
            text = "estimate: [unclosed\n" if kind == "malformed-yaml" else "estimate:\n  note: x\n"
            _seed(
                tmp_path,
                how=_FAILING,
                exit_criterion_met=_asserted_pass_block(),
                tshirt=None,
                sizing_text=text,
            )

        code, result = _run_close_out(monkeypatch, tmp_path, "plan.md", dry_run=True)

        assert code == coas.EXIT_OK, result
        assert result["status_target"] is None
        assert result["falsifier_gate"]["passed"] is False

    def test_dry_run_gives_the_same_status_target_as_the_live_path(self, tmp_path, monkeypatch, jobs):
        _seed(tmp_path, how=_FAILING, exit_criterion_met=_asserted_pass_block())
        _run_close_out(monkeypatch, tmp_path, "plan.md")
        _run_job(jobs[0], then=False)
        _, dry = _run_close_out(monkeypatch, tmp_path, "plan.md", dry_run=True)
        plan_after_dry = (tmp_path / "plan.md").read_text(encoding="utf-8")
        _, live = _run_close_out(monkeypatch, tmp_path, "plan.md")

        assert dry["status_target"] == live["status_target"] is None
        assert dry["falsifier_gate"]["passed"] is live["falsifier_gate"]["passed"] is False
        assert "close_out_last_partial:" not in plan_after_dry


class TestSizeReader:
    @pytest.mark.parametrize(
        ("tshirt", "expected"),
        [("XS", False), ("S", False), ("M", False), ("L", True), ("xl", True), ("XXL", True)],
    )
    def test_tshirt_floor_is_l(self, tmp_path, tshirt, expected):
        sizing = tmp_path / "s.yaml"
        sizing.write_text(f"estimate:\n  tshirt: {tshirt}\n", encoding="utf-8")
        assert coas._plan_is_l_plus_fail_closed({"sizing_object": "s.yaml"}, tmp_path) is expected

    def test_absent_or_null_sizing_object_is_below_l(self, tmp_path):
        assert coas._plan_is_l_plus_fail_closed({}, tmp_path) is False
        assert coas._plan_is_l_plus_fail_closed({"sizing_object": None}, tmp_path) is False
