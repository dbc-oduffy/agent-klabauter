"""Tests for review_mint.supersede in a scratch git repo."""

from __future__ import annotations

import subprocess

import pytest
import yaml

from coordinator_core.ops.review_mint import supersede
from coordinator_core.ops.review_mint.supersede import (
    SupersedeRefused,
    record_superseding_review,
)
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags
from pathlib import Path


pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _git(root, *args):
    return git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=root, capture_output=True, text=True, check=True, **no_console_creationflags(),
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path):
    _git(tmp_path, "init", "-q")
    shas = []
    for i, trailer in enumerate(["", "\nSession-Id: other-session", ""]):
        (tmp_path / f"f{i}.txt").write_text(str(i))
        _git(tmp_path, "add", ".")
        _git(tmp_path, "commit", "-q", "-m", f"c{i}\n\nDeliverable-Id: dlv-sup-1{trailer}")
        shas.append(_git(tmp_path, "rev-parse", "HEAD"))
    _write_plan(tmp_path)
    return tmp_path, shas


def _write_plan(root: Path, extra: str = "") -> Path:
    path = root / "docs" / "plans" / "x.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nplan_id: pln-x-123456\n{extra}---\nbody\n", encoding="utf-8")
    return path


def _call(root, base, head, **kw):
    return record_superseding_review(
        repo_root=root, plan="pln-x-123456",
        commit_range={"base": base, "head": head},
        wave_sidecar_paths=[], prep_sidecar=None, stage_returns=None,
        session_id="sess-1", **kw,
    )


def test_record_written_with_pinned_keys(repo) -> None:
    root, s = repo
    res = _call(root, s[0], s[2], supersedes=s[1])
    fm = yaml.safe_load((root / res["record_path"]).read_text().split("---\n")[1])
    assert fm["kind"] == "superseding-review"
    assert fm["plan_id"] == "pln-x-123456"
    assert fm["commit_range"] == {"base": s[0], "head": s[2]}
    assert fm["supersedes"] == s[1]
    assert "integrated_from" in fm and "fixes_applied" in fm


def test_second_write_refused(repo) -> None:
    root, s = repo
    _call(root, s[0], s[2])
    with pytest.raises(SupersedeRefused):
        _call(root, s[0], s[2])


def test_non_ancestor_head_refused(repo) -> None:
    root, s = repo
    _git(root, "checkout", "-q", "-b", "side", s[0])
    (root / "side.txt").write_text("x")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "side")
    side = _git(root, "rev-parse", "HEAD")
    _git(root, "checkout", "-q", "-")
    with pytest.raises(SupersedeRefused):
        _call(root, s[0], side)


def test_base_equals_head_and_reversed_refused(repo) -> None:
    root, s = repo
    with pytest.raises(SupersedeRefused):
        _call(root, s[1], s[1])
    with pytest.raises(SupersedeRefused):
        _call(root, s[2], s[0])


def test_foreign_session_trailer_in_range_accepted(repo) -> None:
    root, s = repo
    assert "Session-Id: other-session" in _git(root, "log", "-1", "--format=%B", s[1])
    assert _call(root, s[0], s[2])["record_path"].endswith(".superseding.md")


def test_spawn_count_at_most_two(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    root, s = repo
    calls = []
    real = subprocess.Popen

    class counting(real):
        def __init__(self, *a, **k) -> None:
            calls.append(a)
            super().__init__(*a, **k)

    monkeypatch.setattr(subprocess, "Popen", counting)
    _call(root, s[0], s[2])
    assert len(calls) <= 2


def test_plan_path_resolves_to_frontmatter_plan_id(repo) -> None:
    root, s = repo
    plan = root / "docs" / "plans" / "p.md"
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text("---\nplan_id: pln-from-fm-abcdef\n---\nbody\n", encoding="utf-8")
    res = record_superseding_review(
        repo_root=root, plan="docs/plans/p.md",
        commit_range={"base": s[0], "head": s[2]},
        wave_sidecar_paths=[], prep_sidecar=None, stage_returns=None,
        session_id="sess-1",
    )
    assert res["record"]["plan_id"] == "pln-from-fm-abcdef"
    assert "docs/plans" not in res["record_path"]


def test_plan_path_without_plan_id_refused(repo) -> None:
    root, s = repo
    (root / "p.md").write_text("---\ntitle: x\n---\n", encoding="utf-8")
    with pytest.raises(SupersedeRefused):
        record_superseding_review(
            repo_root=root, plan="p.md",
            commit_range={"base": s[0], "head": s[2]},
            wave_sidecar_paths=[], prep_sidecar=None, stage_returns=None,
            session_id="sess-1",
        )


PLAN = "pln-x-123456"


def _sc(share, name, **fm):
    share.mkdir(parents=True, exist_ok=True)
    body = "---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\nobserved: the criterion holds\n"
    (share / name).write_text(body, encoding="utf-8")
    return share / name


def _full_share(root, plan=PLAN, suffix: str = ""):
    share = root / ".coordinator-local" / "subagent-share" / "sess-1"
    _sc(share, f"coordinator-code-reviewer.a1{suffix}.md", agent_type="coordinator:code-reviewer", target_plan=plan)
    _sc(share, f"coordinator-test-runner.p1{suffix}.md", agent_type="coordinator:test-runner",
        target_plan=plan, status="open", run_base_sha="abc1234", product_files=2,
        whole_diff_sidecars={"kira": "k", "personas": [], "delivery": "d"})
    _sc(share, f"coordinator-test-runner.t1{suffix}.md", agent_type="coordinator:test-runner",
        target_plan=plan, status="pass", run=4, failed=0)
    _sc(share, f"coordinator-delivery-verifier.d1{suffix}.md", agent_type="coordinator:delivery-verifier",
        plan=plan, verdict="PASS")
    _sc(share, f"coordinator-exit-criterion-judge.j1{suffix}.md", agent_type="coordinator:exit-criterion-judge",
        plan=plan, status="met")
    return share


def _share_call(root, s, **kw):
    return record_superseding_review(
        repo_root=root, plan=PLAN, commit_range={"base": s[0], "head": s[2]},
        wave_sidecar_paths=[], prep_sidecar=None, stage_returns=None,
        session_id="sess-1", from_share=True, **{"deliverable_id": "dlv-sup-1", **kw},
    )


def test_from_share_full_set_assembles_and_records(repo) -> None:
    root, s = repo
    _full_share(root)
    res = _share_call(root, s)
    fm = yaml.safe_load((root / res["record_path"]).read_text().split("---\n")[1])
    assert fm["criterion"]["status"] == "met"
    assert fm["criterion"]["observation"] == "observed: the criterion holds"
    assert fm["delivery"]["verdict"] == "PASS"
    assert fm["tests"] == {"status": "pass", "sidecar": ".coordinator-local/subagent-share/sess-1/coordinator-test-runner.t1.md", "run": 4, "failed": 0}
    assert fm["prep_sidecar"].endswith("coordinator-test-runner.p1.md")
    assert res["used"]["criterion"] == [".coordinator-local/subagent-share/sess-1/coordinator-exit-criterion-judge.j1.md"]
    assert res["used"]["reviewer"] == [".coordinator-local/subagent-share/sess-1/coordinator-code-reviewer.a1.md"]


def test_from_share_missing_judge_refuses_and_names_it(repo) -> None:
    root, s = repo
    share = _full_share(root)
    (share / "coordinator-exit-criterion-judge.j1.md").unlink()
    with pytest.raises(SupersedeRefused, match=r"no criterion sidecar.*coordinator:exit-criterion-judge"):
        _share_call(root, s)
    assert not (root / "state" / "superseding-reviews").exists()


def test_from_share_judge_older_than_fix_commit_refuses(repo) -> None:
    import os
    root, s = repo
    share = _full_share(root)
    os.utime(share / "coordinator-exit-criterion-judge.j1.md", (1, 1))
    with pytest.raises(SupersedeRefused, match="predates HEAD commit"):
        _share_call(root, s)


def test_from_share_ignores_other_plans_sidecars(repo) -> None:
    root, s = repo
    share = _full_share(root)
    (share / "coordinator-exit-criterion-judge.j1.md").unlink()
    _sc(share, "coordinator-exit-criterion-judge.jother.md",
        agent_type="coordinator:exit-criterion-judge", plan="pln-other-654321", status="met")
    _sc(share, "coordinator-code-reviewer.aother.md",
        agent_type="coordinator:code-reviewer", target_plan="pln-other-654321")
    with pytest.raises(SupersedeRefused, match="no criterion sidecar"):
        _share_call(root, s)
    _sc(share, "coordinator-exit-criterion-judge.j1.md",
        agent_type="coordinator:exit-criterion-judge", plan=PLAN, status="met")
    res = _share_call(root, s)
    assert all("other" not in p for ps in res["used"].values() for p in ps)


def test_from_share_not_met_judge_refuses(repo) -> None:
    root, s = repo
    share = _full_share(root)
    _sc(share, "coordinator-exit-criterion-judge.j1.md",
        agent_type="coordinator:exit-criterion-judge", plan=PLAN, status="not_met")
    with pytest.raises(SupersedeRefused, match="not_met"):
        _share_call(root, s)


def test_from_share_takes_the_judge_verdict_from_its_returned_json(repo) -> None:
    """The judge is provisioned no sidecar (DoE 2026-10-02); its returned
    terminal-judge-result, with `sidecar_path: ""`, is the criterion stage."""
    root, s = repo
    share = _full_share(root)
    (share / "coordinator-exit-criterion-judge.j1.md").unlink()
    res = _share_call(
        root, s, judge_result={"status": "met", "observation": "suite green at head", "sidecar_path": ""}
    )
    fm = yaml.safe_load((root / res["record_path"]).read_text().split("---\n")[1])
    assert fm["criterion"]["status"] == "met" and fm["criterion"]["observation"] == "suite green at head"
    assert res["used"]["criterion"] == ["(judge result JSON)"]
    with pytest.raises(SupersedeRefused, match="not met"):
        _share_call(root, s, judge_result={"status": "not_met", "observation": "x", "sidecar_path": ""})


def test_from_share_without_a_prep_stage_writes_the_range_prep(repo) -> None:
    """An ad-hoc post-run review has no emitted prep stage: the share holds only
    reviewer, test-runner and delivery sidecars plus the judge's returned JSON."""
    root, s = repo
    share = root / ".coordinator-local" / "subagent-share" / "sess-1"
    _sc(share, "coordinator-code-reviewer.a1.md", agent_type="coordinator:code-reviewer", target_plan=PLAN)
    _sc(share, "coordinator-test-runner.t1.md", agent_type="coordinator:test-runner",
        target_plan=PLAN, status="pass", run=4, failed=0)
    _sc(share, "coordinator-delivery-verifier.d1.md", agent_type="coordinator:delivery-verifier",
        plan=PLAN, verdict="PASS")
    res = _share_call(root, s, judge_result={"status": "met", "observation": "green at head", "sidecar_path": ""})
    prep = res["used"]["prep"][0]
    assert prep.endswith(".range-prep.md")
    fm = yaml.safe_load((root / prep).read_text().split("---\n")[1])
    assert fm["run_base_sha"] == s[0] and fm["head_sha"] == s[2]
    assert fm["product_files"] == 2
    record = yaml.safe_load((root / res["record_path"]).read_text().split("---\n")[1])
    assert record["prep_sidecar"] == prep


def _reverify_share(root, s, *, verdict: str = "PASS", head_sha=None, criterion: bool = True) -> None:
    """A share with reviewer + prep only; the delivery/criterion/tests live in a delivery-verdicts record."""
    share = root / ".coordinator-local" / "subagent-share" / "sess-1"
    _sc(share, "coordinator-code-reviewer.a1.md", agent_type="coordinator:code-reviewer", target_plan=PLAN)
    _sc(share, f"{PLAN}.review-wave-bookkeeping.md", plan_id=PLAN, delivery={"verdict": "FAIL"},
        recorded_at="2026-10-06T00:00:00Z")
    rec = {
        "kind": "delivery-verdict",
        "supersedes": f".coordinator-local/subagent-share/sess-1/{PLAN}.review-wave-bookkeeping.md",
        "plan_id": PLAN, "head_sha": head_sha or s[2], "recorded_at": "2026-10-06T01:00:00Z",
        "delivery": {"verdict": verdict, "unbacked": []},
        "tests": {"status": "pass", "run": 3, "failed": 0, "sidecar": None},
    }
    if criterion:
        rec["criterion"] = {"status": "met", "observation": "holds at head", "sidecar": None}
    out = root / "state" / "delivery-verdicts" / "2026-10" / f"{PLAN}.review-wave-bookkeeping.t.md"
    out.parent.mkdir(parents=True)
    out.write_text("---\n" + yaml.safe_dump(rec, sort_keys=False) + "---\n", encoding="utf-8")


def test_from_share_falls_back_to_the_delivery_verdicts_record(repo) -> None:
    root, s = repo
    _reverify_share(root, s)
    res = _share_call(root, s)
    fm = yaml.safe_load((root / res["record_path"]).read_text().split("---\n")[1])
    assert fm["delivery"]["verdict"] == "PASS"
    assert fm["criterion"]["observation"] == "holds at head"
    assert fm["tests"]["status"] == "pass"


def test_from_share_fallback_fail_verdict_still_flows_through(repo) -> None:
    root, s = repo
    _reverify_share(root, s, verdict="FAIL")
    res = _share_call(root, s)
    fm = yaml.safe_load((root / res["record_path"]).read_text().split("---\n")[1])
    assert fm["delivery"]["verdict"] == "FAIL"


def test_from_share_ignores_a_verdict_record_not_an_ancestor_of_head(repo) -> None:
    root, s = repo
    _reverify_share(root, s, head_sha="f" * 40)
    with pytest.raises(SupersedeRefused, match="no criterion sidecar|no delivery sidecar"):
        _share_call(root, s)
    _reverify_share_old = root / "state" / "delivery-verdicts"
    assert _reverify_share_old.exists()


def test_from_share_binds_the_run_bookkeeping_delivery_when_the_delivery_file_has_no_frontmatter(repo) -> None:
    root, s = repo
    share = _full_share(root)
    (share / "coordinator-delivery-verifier.d1.md").unlink()
    (share / "x-123456-abc1234-prep.delivery.md").write_text("# Delivery verdict: PASS\n", encoding="utf-8")
    _sc(share, f"{PLAN}.review-wave-bookkeeping.md", plan_id=PLAN, delivery={"verdict": "PASS", "unbacked": []})
    _sc(share, "pln-other-654321.review-wave-bookkeeping.md", plan_id="pln-other-654321", delivery={"verdict": "FAIL"})
    res = _share_call(root, s)
    fm = yaml.safe_load((root / res["record_path"]).read_text().split("---\n")[1])
    assert fm["delivery"]["verdict"] == "PASS"
    assert res["used"]["delivery"] == [f".coordinator-local/subagent-share/sess-1/{PLAN}.review-wave-bookkeeping.md"]


def test_from_share_ignores_another_plans_bookkeeping_delivery(repo, monkeypatch) -> None:
    from coordinator_core.ops.review_mint import share_stages

    # The refusal is roster-gated; pin the roster so the test does not read the box's live one.
    monkeypatch.setattr(share_stages, "_delivery_verifier_rostered", lambda _root: True)
    root, s = repo
    share = _full_share(root)
    (share / "coordinator-delivery-verifier.d1.md").unlink()
    _sc(share, "pln-other-654321.review-wave-bookkeeping.md", plan_id="pln-other-654321", delivery={"verdict": "PASS"})
    with pytest.raises(SupersedeRefused, match="no delivery sidecar"):
        _share_call(root, s)


@pytest.mark.parametrize("fields", [{}, {"product_files": 0}, {"product_files": []}])
def test_hand_supplied_prep_with_no_product_files_is_refused(repo, fields) -> None:
    root, s = repo
    prep = root / "prep.md"
    prep.write_text("---\n" + yaml.safe_dump({"run_base_sha": s[0], **fields}) + "---\n", encoding="utf-8")
    with pytest.raises(SupersedeRefused, match=r"prep\.md records no product_files"):
        record_superseding_review(
            repo_root=root, plan=PLAN, commit_range={"base": s[0], "head": s[2]},
            wave_sidecar_paths=[], prep_sidecar="prep.md", stage_returns=None, session_id="sess-1",
        )
    assert not (root / "state" / "superseding-reviews").exists()


def test_hand_supplied_prep_with_product_files_is_accepted(repo) -> None:
    root, s = repo
    (root / "prep.md").write_text("---\nproduct_files: 2\n---\n", encoding="utf-8")
    res = record_superseding_review(
        repo_root=root, plan=PLAN, commit_range={"base": s[0], "head": s[2]},
        wave_sidecar_paths=[], prep_sidecar="prep.md", stage_returns=None, session_id="sess-1",
    )
    assert res["record_path"]


#: Shape of the real coordinator-test-runner prep sidecar: no product_files or
#: whole_diff_sidecars in frontmatter; the count sits in the prose body.
REAL_PREP = """---
status: complete
test_verdict: not_run
agent_type: coordinator:test-runner
lead_session_id: sess-1
---

## Observations

- Freeze: launcher stderr: `product_files: 24`, `freeze written but not committed`.

## Run Report

**Verdict:** review.partition_slices = PARTITION-MANDATORY
**product_files:** {count}
**foreign_claims:** []
"""


def _prep_call(root, s, text):
    (root / "prep.md").write_text(text, encoding="utf-8")
    return record_superseding_review(
        repo_root=root, plan=PLAN, commit_range={"base": s[0], "head": s[2]},
        wave_sidecar_paths=[], prep_sidecar="prep.md", stage_returns=None, session_id="sess-1",
    )


def test_prep_with_product_files_only_in_the_body_is_accepted(repo) -> None:
    root, s = repo
    assert _prep_call(root, s, REAL_PREP.format(count=2))["record_path"]


def test_body_form_product_files_zero_is_refused(repo) -> None:
    root, s = repo
    with pytest.raises(SupersedeRefused, match=r"prep\.md records no product_files"):
        _prep_call(root, s, REAL_PREP.format(count=0))


#: The run-report form DoE's test-runner actually wrote (coordinator-content-repo 2026-10-13
#: shape-defers-to-the-lobby prep): the count is mid-sentence in the verdict line, with a
#: trailing period, and the only other mention is a backticked launcher quote.
VERDICT_LINE_PREP = """---
status: complete
agent_type: coordinator:test-runner
---

## Observations

- Frozen diff: `d.diff`; freeze stderr `product_files: 7`.

## Run Report

Verdict: single-reviewer-ok. whole_diff_path: `d.diff`. product_files: {count}. foreign_claims: [].

## Exit interview
"""


def test_verdict_line_form_in_the_run_report_is_accepted(repo) -> None:
    root, s = repo
    assert _prep_call(root, s, VERDICT_LINE_PREP.format(count=2))["record_path"]


def test_launcher_quote_outside_the_run_report_is_not_the_count(repo) -> None:
    root, s = repo
    text = VERDICT_LINE_PREP.format(count=2).replace("product_files: 2.", "no count.")
    with pytest.raises(SupersedeRefused, match=r"prep\.md records no product_files"):
        _prep_call(root, s, text)


def test_frontmatter_product_files_wins_over_the_body(repo) -> None:
    root, s = repo
    text = REAL_PREP.format(count=5).replace("status: complete", "status: complete\nproduct_files: 0")
    with pytest.raises(SupersedeRefused, match=r"prep\.md records no product_files"):
        _prep_call(root, s, text)


def _cli(root, base, head, *extra, plan: str = "docs/plans/x.md", session: str = "sess-1") -> int:
    return supersede.main([
        "--plan", plan, "--session-id", session, "--base", base, "--head", head,
        "--repo-root", str(root), *extra,
    ])


def _fm(root, record_path):
    return yaml.safe_load((root / record_path).read_text(encoding="utf-8").split("---\n")[1])


@pytest.mark.parametrize("form", ["symbolic", "abbreviated", "full"])
def test_range_is_stored_as_full_ids(repo, form) -> None:
    root, s = repo
    base, head = {"symbolic": ("HEAD~2", "HEAD"), "abbreviated": (s[0][:8], s[2][:8]), "full": (s[0], s[2])}[form]
    res = _call(root, base, head)
    assert res["record"]["commit_range"] == {"base": s[0], "head": s[2]}


def test_unresolvable_ref_is_refused_with_git_stderr(repo) -> None:
    root, s = repo
    with pytest.raises(SupersedeRefused, match="no-such-ref.*fatal"):
        _call(root, "no-such-ref", "HEAD")
    assert not (root / "state").exists()


def test_two_refs_naming_one_commit_are_an_empty_range(repo) -> None:
    root, s = repo
    with pytest.raises(SupersedeRefused, match="empty range"):
        _call(root, "HEAD", s[2])


def test_replacement_names_the_newest_record_and_chains(repo, capsys) -> None:
    root, s = repo
    assert _cli(root, "HEAD~1", "HEAD") == 0
    first = capsys.readouterr().out.strip()
    assert _fm(root, first)["commit_range"] == {"base": s[1], "head": s[2]}
    before = (root / first).read_bytes()

    assert _cli(root, "HEAD~1", "HEAD") == 1
    assert f"--supersedes {first}" in capsys.readouterr().err

    assert _cli(root, "HEAD~1", "HEAD", "--supersedes", first) == 0
    second = capsys.readouterr().out.strip()
    assert second.endswith(".superseding.2.md") and _fm(root, second)["supersedes"] == first
    assert (root / first).read_bytes() == before

    for wrong in (first, s[1]):
        assert _cli(root, "HEAD~1", "HEAD", "--supersedes", wrong) == 1
        assert f"--supersedes {second}" in capsys.readouterr().err

    assert _cli(root, "HEAD~1", "HEAD", "--supersedes", str(root / second), session="sess-2") == 0
    third = capsys.readouterr().out.strip()
    assert third.endswith(".superseding.3.md") and _fm(root, third)["supersedes"] == second


def test_numbering_continues_across_month_directories(repo) -> None:
    root, s = repo
    first = _call(root, s[0], s[2])["record_path"]
    old = root / "state" / "superseding-reviews" / "2000-01" / Path(first).name
    old.parent.mkdir(parents=True)
    (root / first).rename(old)
    moved = old.relative_to(root).as_posix()
    with pytest.raises(SupersedeRefused, match=moved):
        _call(root, s[0], s[2])
    assert _call(root, s[0], s[2], supersedes=moved)["record_path"].endswith(".superseding.2.md")


@pytest.mark.parametrize("content,message", [
    (None, "missing record"),
    ("---\nkind: delivery-verdict\nplan_id: pln-x-123456\n---\n", "is not a superseding-review"),
    ("---\nkind: superseding-review\nplan_id: pln-other-654321\n---\n", "belongs to plan"),
])
def test_a_record_path_that_is_not_this_plans_record_is_refused(repo, content, message) -> None:
    root, s = repo
    if content is not None:
        (root / "rec.md").write_text(content, encoding="utf-8")
    with pytest.raises(SupersedeRefused, match=message):
        _call(root, s[0], s[2], supersedes="rec.md")


def _undeclared_scope_plan(root: Path) -> None:
    (root / "sizing.yaml").write_text("estimate:\n  tshirt: M\n", encoding="utf-8")
    _write_plan(root, (
        "sizing_object: sizing.yaml\nprime_exit_criterion:\n  statement: s\n  falsifier:\n"
        "    how: python3 -m pytest -q t.py\n    expected_when_true: exit 0\n"
    ))


@pytest.mark.parametrize("plan", ["docs/plans/x.md", "pln-x-123456"])
def test_a_met_over_an_undeclared_scope_is_recorded_not_met(repo, capsys, plan) -> None:
    root, s = repo
    _undeclared_scope_plan(root)
    returns = '{"criterion": {"status": "met", "observation": "green"}}'
    assert _cli(root, s[0], s[2], "--stage-returns-json", returns, plan=plan) == 0
    out = capsys.readouterr()
    criterion = _fm(root, out.out.strip())["criterion"]
    assert criterion["status"] == "not_met" and criterion["judge_status"] == "met"
    assert "falsifier.requirement_scope" in criterion["observation"]
    assert "falsifier.requirement_scope" in out.err


def test_from_share_applies_the_same_rule(repo) -> None:
    root, s = repo
    _undeclared_scope_plan(root)
    _full_share(root)
    record = _share_call(root, s)["record"]
    assert record["criterion"]["status"] == "not_met" and record["criterion"]["judge_status"] == "met"


def test_from_share_binds_a_target_plan_path_when_given_the_plan_id(repo) -> None:
    root, s = repo
    _full_share(root, plan="docs/plans/x.md")
    assert _share_call(root, s)["record"]["criterion"]["status"] == "met"


def test_a_met_with_no_locatable_plan_is_refused(repo) -> None:
    root, s = repo
    (root / "docs" / "plans" / "x.md").unlink()
    with pytest.raises(SupersedeRefused, match="pass --plan <plan file path>"):
        record_superseding_review(
            repo_root=root, plan=PLAN, commit_range={"base": s[0], "head": s[2]},
            wave_sidecar_paths=[], prep_sidecar=None, session_id="sess-1",
            stage_returns={"criterion": {"status": "met", "observation": "green"}},
        )
    assert not (root / "state").exists()
