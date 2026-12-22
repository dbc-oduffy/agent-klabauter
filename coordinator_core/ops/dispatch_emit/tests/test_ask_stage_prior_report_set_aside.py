"""ask_stage sets a prior run's row report aside so a refired row re-executes."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import reply_sidecar, row_returns, set_aside_reports
from coordinator_core.ops.dispatch_emit.ask_compose import (
    _STAGE_PLAN_PARAMS_DECL,
    _STAGE_RECOVER_PARAMS_JS,
    _review_only_stage_params,
)
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.ask_stage import _handler, stage
from coordinator_core.ops.dispatch_emit.emit import _dispatch_report_path
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage import PLAN_REL, repo  # noqa: F401


def _report(repo, row):  # noqa: F811
    path = repo / _dispatch_report_path(PLAN_REL, row)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def test_a_prior_report_moves_to_prior_md_and_the_brief_names_it(repo):  # noqa: F811
    c1 = _report(repo, "C1")
    c1.write_text("PARTIAL old", encoding="utf-8")
    m = stage(repo, run_id="r1", plan_rel=PLAN_REL)
    prior = c1.with_name("C1.prior.md")
    assert not c1.exists()
    assert prior.read_text(encoding="utf-8") == "PARTIAL old"
    brief = (repo / next(r for r in m.rows if r.id == "C1").brief_path).read_text(encoding="utf-8")
    assert prior.relative_to(repo).as_posix() in brief
    assert "never this run's answer" in brief


def test_an_older_prior_is_replaced(repo):  # noqa: F811
    c1 = _report(repo, "C1")
    c1.with_name("C1.prior.md").write_text("ancient", encoding="utf-8")
    c1.write_text("newer", encoding="utf-8")
    stage(repo, run_id="r1", plan_rel=PLAN_REL)
    assert c1.with_name("C1.prior.md").read_text(encoding="utf-8") == "newer"


def test_no_prior_report_changes_nothing(repo):  # noqa: F811
    m = stage(repo, run_id="r1", plan_rel=PLAN_REL)
    for r in m.rows:
        assert not (repo / _dispatch_report_path(PLAN_REL, r.id)).with_name(f"{r.id}.prior.md").exists()
        assert "set aside" not in (repo / r.brief_path).read_text(encoding="utf-8")


def test_a_non_staged_rows_report_is_untouched(repo):  # noqa: F811
    other = _report(repo, "ZZ9")
    other.write_text("keep", encoding="utf-8")
    stage(repo, run_id="r1", plan_rel=PLAN_REL)
    assert other.read_text(encoding="utf-8") == "keep"
    assert not other.with_name("ZZ9.prior.md").exists()


def test_a_review_only_stage_moves_no_report_and_a_build_stage_does(repo):  # noqa: F811
    c1 = _report(repo, "C1")
    c1.write_text("DONE: C1", encoding="utf-8")
    stage(repo, run_id="r1", plan_rel=PLAN_REL, review_only=True)
    assert c1.is_file() and not c1.with_name("C1.prior.md").exists()
    stage(repo, run_id="r2", plan_rel=PLAN_REL)
    assert not c1.exists() and c1.with_name("C1.prior.md").is_file()


def test_an_already_staged_reply_restores_only_a_not_run_rows_report(repo):  # noqa: F811
    (repo / ".git").mkdir(exist_ok=True)
    c1 = _report(repo, "C1")
    c1.write_text("DONE: C1", encoding="utf-8")
    params = {"run_id": "r1", "plan_path": PLAN_REL}
    assert "error" not in _handler(params, repo_root=repo)
    assert _handler(params, repo_root=repo)["already_staged"] is True
    assert not c1.exists()
    set_aside_reports.mark_not_run(record_dir(repo, "r1"), ["C1"])
    row_returns.write(record_dir(repo, "r1"), {"C1": "DONE: C1"})
    assert _handler(params, repo_root=repo)["already_staged"] is True
    assert c1.read_text(encoding="utf-8") == "DONE: C1"
    c1.unlink()
    c1.with_name("C1.prior.md").write_text("DONE: edited", encoding="utf-8")
    again = _handler(params, repo_root=repo)
    assert [(e["row"], e["verdict"]) for e in again["set_aside_reports"]] == [("C1", "changed")]
    assert not c1.exists()


def test_every_stage_params_object_of_a_review_only_script_says_so():
    for params in ("{ run_id: _runId, plan_path: _planRel }", '{"run_id": "r", "sizing_path": "s"}'):
        assert "review_only" in _review_only_stage_params(params, True)
        assert _review_only_stage_params(params, False) == params
    for params in (_STAGE_RECOVER_PARAMS_JS, _STAGE_PLAN_PARAMS_DECL):
        out = _review_only_stage_params(params, True)
        assert out.count("review_only: true") == out.count("run_id: _runId")


def test_a_failed_stage_puts_the_reports_and_the_not_run_rows_back(repo, monkeypatch):  # noqa: F811
    c1 = _report(repo, "C1")
    c1.write_text("DONE: C1", encoding="utf-8")
    set_aside_reports.mark_not_run(record_dir(repo, "r1"), ["C2"])

    def _fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(reply_sidecar, "write_reply", _fail)
    with pytest.raises(OSError, match="disk full"):
        stage(repo, run_id="r1", plan_rel=PLAN_REL)
    assert c1.read_text(encoding="utf-8") == "DONE: C1"
    assert set_aside_reports.not_run(record_dir(repo, "r1")) == {"C2"}
