"""Every judgment point of `brief()` carries a recommendation or a stated missing-evidence reason,
derived on real git repos from the commits' raw tree diffs and one tip-versus-HEAD `diff-tree`."""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

import pytest

from coordinator_core import consolidate_assemble as ca
from coordinator_core.testing import git_setup
from coordinator_core.consolidate_assemble import recommend as rec
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

ME = "t@local"
CLOUD = "noreply@anthropic.com"
OLD = 1e12


def git(root: Path, *args: str, email: str = ME, input: Optional[str] = None) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": email,
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": email,
    }
    return git_setup.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=str(root), env=env, input=input, capture_output=True, text=True, check=True,
        **no_console_creationflags(),
    ).stdout.strip()


def commit(root: Path, files: dict[str, Optional[str]], message: str, email: str = ME) -> str:
    for rel, text in files.items():
        if text is None:
            (root / rel).unlink()
        else:
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text(text, encoding="utf-8", newline="\n")
        git(root, "add", "-A", "--", rel)
    git(root, "commit", "-q", "-m", message, email=email)
    return git(root, "rev-parse", "HEAD")


def branch_with(root: Path, name: str, files: dict[str, Optional[str]], message: str = "branch work") -> None:
    git(root, "checkout", "-q", "-b", name)
    commit(root, files, message)
    git(root, "checkout", "-q", "main")


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    commit(root, {"a.txt": "v0\n", "c.txt": "c0\n", "keep.txt": "k\n"}, "seed")
    return root


def brief(root: Path, **kwargs: Any) -> dict[str, Any]:
    kwargs.setdefault("now", OLD)
    return ca.brief(repo_root=root, my_email=ME, **kwargs)


def point(do: dict[str, Any], point_id: str) -> dict[str, Any]:
    return next(p for p in do["judgment_points"] if p["id"] == point_id)


def assert_answered(do: dict[str, Any]) -> None:
    assert do["judgment_points"]
    for p in do["judgment_points"]:
        if p["recommendation"] is not None:
            assert p["recommendation"]["disposition"] in {d["value"] for d in p["dispositions"]}, p["id"]
            assert p["recommendation"]["rationale"].strip(), p["id"]
            assert p["reason"] == "recommended-from-evidence"
        else:
            assert p["evidence"]["missing_evidence"].strip(), p["id"]
            assert p["reason"] == "insufficient-evidence"


def test_branch_with_a_change_head_lacks_is_absorbed_naming_paths_subjects_and_conflicts(repo):
    git(repo, "checkout", "-q", "-b", "stale")
    commit(repo, {"a.txt": "v1\n"}, "edit a")
    commit(repo, {"c.txt": "c-branch\n"}, "edit c")
    git(repo, "checkout", "-q", "main")
    commit(repo, {"c.txt": "c-main\n"}, "main edits c")
    do = brief(repo)
    jp = point(do, "j-absorb-stale")
    assert jp["recommendation"]["disposition"] == "absorb"
    text = jp["recommendation"]["rationale"]
    assert "a.txt" in text and "edit a" in text
    assert "HEAD also changed c.txt" in text
    assert jp["evidence"]["changed_paths"] == ["c.txt", "a.txt"]
    assert jp["reason"] == "recommended-from-evidence"
    assert_answered(do)


def test_a_deleted_path_head_still_has_is_absorbed(repo):
    branch_with(repo, "stale", {"keep.txt": None}, "drop keep")
    jp = point(brief(repo), "j-absorb-stale")
    assert jp["recommendation"]["disposition"] == "absorb"
    assert "keep.txt" in jp["recommendation"]["rationale"]


def test_a_path_added_on_the_branch_and_absent_at_head_is_absorbed(repo):
    branch_with(repo, "stale", {"new.txt": "n\n"}, "add new")
    assert point(brief(repo), "j-absorb-stale")["recommendation"]["disposition"] == "absorb"


def test_an_accepted_superseded_sha_is_recommended_and_cited(repo):
    branch_with(repo, "stale", {"a.txt": "v1\n"})
    head = git(repo, "rev-parse", "HEAD")
    jp = point(brief(repo, superseded={"stale": head}), "j-absorb-stale")
    assert jp["recommendation"]["disposition"] == "superseded"
    assert head in jp["recommendation"]["rationale"]


def test_a_refused_superseded_sha_leaves_the_content_rule_to_decide(repo):
    branch_with(repo, "stale", {"a.txt": "v1\n"})
    other = git(repo, "rev-parse", "stale")
    do = brief(repo, superseded={"stale": other})
    assert do["gates"]["superseded_refused"]
    assert point(do, "j-absorb-stale")["recommendation"]["disposition"] == "absorb"


def test_head_already_holding_the_tip_content_is_absorbed_as_reachability_only(repo):
    git(repo, "checkout", "-q", "-b", "stale")
    commit(repo, {"a.txt": "v1\n"}, "edit a")
    git(repo, "checkout", "-q", "main")
    commit(repo, {"a.txt": "v1\n"}, "main lands the same edit")
    jp = point(brief(repo), "j-absorb-stale")
    assert jp["recommendation"]["disposition"] == "absorb"
    assert "already has the tip's content" in jp["recommendation"]["rationale"]


def test_paths_changed_on_both_sides_are_missing_evidence_naming_the_diff(repo):
    git(repo, "checkout", "-q", "-b", "stale")
    commit(repo, {"a.txt": "branch\n"}, "branch edit")
    git(repo, "checkout", "-q", "main")
    commit(repo, {"a.txt": "main\n"}, "main edit")
    jp = point(brief(repo), "j-absorb-stale")
    assert jp["recommendation"] is None
    assert "git diff HEAD...stale -- a.txt" in jp["evidence"]["missing_evidence"]
    assert_answered(brief(repo))


def test_unread_commits_with_nothing_lacking_are_missing_evidence_naming_full_evidence(repo, monkeypatch):
    monkeypatch.setattr(ca, "INSPECTED_COMMITS_PER_BRANCH", 1)
    git(repo, "checkout", "-q", "-b", "stale")
    commit(repo, {"a.txt": "v1\n"}, "first")
    commit(repo, {"a.txt": "v2\n"}, "second")
    git(repo, "checkout", "-q", "main")
    commit(repo, {"a.txt": "v2\n"}, "main lands v2")
    jp = point(brief(repo), "j-absorb-stale")
    assert jp["recommendation"] is None
    assert "1 of 2 unique commit(s) not read" in jp["evidence"]["missing_evidence"]
    assert "--full-evidence" in jp["evidence"]["missing_evidence"]
    full = point(brief(repo, full_evidence=True), "j-absorb-stale")
    assert full["recommendation"]["disposition"] == "absorb"


def test_unread_commits_do_not_withhold_a_path_head_lacks(repo, monkeypatch):
    monkeypatch.setattr(ca, "INSPECTED_COMMITS_PER_BRANCH", 1)
    git(repo, "checkout", "-q", "-b", "stale")
    commit(repo, {"c.txt": "c1\n"}, "older")
    commit(repo, {"a.txt": "v1\n"}, "newer")
    git(repo, "checkout", "-q", "main")
    jp = point(brief(repo), "j-absorb-stale")
    assert jp["recommendation"]["disposition"] == "absorb"
    assert "1 unique commit(s) unread" in jp["recommendation"]["rationale"]


def test_shas_without_file_data_are_missing_evidence(repo):
    branch_with(repo, "stale", {"a.txt": "v1\n"})

    def run_git(args, cwd, input=None):
        if args[0] == "log" and "--stdin" in args:
            return SimpleNamespace(returncode=1, stdout="", stderr="boom")
        return ca.default_run_git(args, cwd, input=input)

    jp = point(brief(repo, run_git=run_git), "j-absorb-stale")
    assert jp["recommendation"] is None
    assert "no file data for" in jp["evidence"]["missing_evidence"]


def test_a_failed_comparison_is_missing_evidence_never_a_guess(repo):
    branch_with(repo, "stale", {"a.txt": "v1\n"})

    def run_git(args, cwd, input=None):
        if "diff-tree" in args:
            return SimpleNamespace(returncode=1, stdout="", stderr="boom")
        return ca.default_run_git(args, cwd, input=input)

    jp = point(brief(repo, run_git=run_git), "j-absorb-stale")
    assert jp["recommendation"] is None
    assert "comparison failed for a.txt" in jp["evidence"]["missing_evidence"]


def test_a_missing_tip_header_is_missing_evidence_never_a_guess(repo):
    branch_with(repo, "stale", {"a.txt": "v1\n"})

    def run_git(args, cwd, input=None):
        if "diff-tree" in args:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return ca.default_run_git(args, cwd, input=input)

    jp = point(brief(repo, run_git=run_git), "j-absorb-stale")
    assert jp["recommendation"] is None
    assert "comparison failed for a.txt" in jp["evidence"]["missing_evidence"]


def test_a_touched_path_with_no_row_is_identical_and_rows_of_other_paths_are_ignored(repo):
    tip, head = "t" * 40, "h" * 40
    out = f"{tip}\n:100644 100644 {'1' * 40} {'2' * 40} M\tother.txt\n"

    def run_git(args, cwd, input=None):
        return SimpleNamespace(returncode=0, stdout=out, stderr="")

    assert ca.compare_tips_with_head(run_git, repo, head, {tip: ["a.txt"]}) == {tip: {}}
    assert ca.compare_tips_with_head(run_git, repo, head, {tip: ["other.txt"]}) == {tip: {"other.txt": ("1" * 40, "2" * 40)}}
    assert ca.compare_tips_with_head(run_git, repo, head, {"x" * 40: ["a.txt"]}) == {"x" * 40: None}
    assert ca.compare_tips_with_head(run_git, repo, head, {}) == {}


def test_two_refs_sharing_a_tip_are_compared_once_and_both_judged(repo):
    branch_with(repo, "stale-a", {"a.txt": "v1\n"})
    git(repo, "branch", "stale-b", "stale-a")
    calls: list[tuple[list[str], Optional[str]]] = []

    def run_git(args, cwd, input=None):
        calls.append((list(args), input))
        return ca.default_run_git(args, cwd, input=input)

    do = brief(repo, run_git=run_git)
    trees = [(a, i) for a, i in calls if "diff-tree" in a]
    assert len(trees) == 1 and len((trees[0][1] or "").splitlines()) == 1
    assert point(do, "j-absorb-stale-a")["recommendation"]["disposition"] == "absorb"
    assert point(do, "j-absorb-stale-b")["recommendation"]["disposition"] == "absorb"


def test_detached_head_costs_one_rev_parse_and_still_compares(repo):
    branch_with(repo, "stale", {"a.txt": "v1\n"})
    git(repo, "checkout", "-q", "--detach")
    calls: list[list[str]] = []

    def run_git(args, cwd, input=None):
        calls.append(list(args))
        return ca.default_run_git(args, cwd, input=input)

    do = brief(repo, run_git=run_git)
    assert sum(1 for a in calls if a == ["rev-parse", "HEAD"]) == 1
    assert sum(1 for a in calls if "diff-tree" in a) == 1
    assert point(do, "j-absorb-stale")["recommendation"]["disposition"] == "absorb"


def test_branches_past_the_pathspec_budget_are_missing_evidence_naming_the_diff(repo, monkeypatch):
    monkeypatch.setattr(ca, "PATHSPEC_ARG_BUDGET", 12)
    branch_with(repo, "small", {"a.txt": "v1\n"})
    branch_with(repo, "big", {"x1.txt": "1\n", "x2.txt": "2\n"})
    do = brief(repo)
    assert point(do, "j-absorb-small")["recommendation"]["disposition"] == "absorb"
    big = point(do, "j-absorb-big")
    assert big["recommendation"] is None
    assert "2 paths" in big["evidence"]["missing_evidence"]
    assert "git diff HEAD...big" in big["evidence"]["missing_evidence"]


def test_admission_takes_fewest_paths_first_and_counts_shared_paths_once():
    paths = {"t1": ["aaaa", "bbbb", "cccc"], "t2": ["aaaa"], "t3": ["dddd"]}
    assert ca.admit_for_comparison(paths) == ["t2", "t3", "t1"]
    ca.PATHSPEC_ARG_BUDGET, saved = 10, ca.PATHSPEC_ARG_BUDGET
    try:
        assert ca.admit_for_comparison(paths) == ["t2", "t3"]
    finally:
        ca.PATHSPEC_ARG_BUDGET = saved


def test_covered_by_is_appended_to_the_rationale_and_decides_nothing(repo):
    branch_with(repo, "stale-a", {"a.txt": "v1\n"})
    git(repo, "branch", "stale-b", "stale-a")
    text = point(brief(repo), "j-absorb-stale-a")["recommendation"]["rationale"]
    assert text.endswith("Also contained in stale-b.")


def test_quoted_paths_and_gitlinks_are_missing_evidence_not_guesses():
    quoted = rec.Change('"caf\\303\\251.txt"', "1" * 40, "2" * 40, False)
    facts = rec.AbsorbFacts("stale", 1, [("abc", "s", [quoted])], {})
    out = rec.recommend_absorb(facts)
    assert out.recommendation is None
    assert "cannot be compared" in (out.missing_evidence or "")


def test_recent_tip_without_unique_commits_is_kept(repo):
    git(repo, "branch", "fresh")
    jp = point(brief(repo, now=time.time()), "j-delete-fresh")
    assert jp["recommendation"]["disposition"] == "keep"
    assert "24h" in jp["recommendation"]["rationale"]
    assert_answered(brief(repo, now=time.time()))


def test_old_cloud_session_branch_without_commits_is_missing_pr_evidence(tmp_path):
    root = tmp_path / "cloud"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    commit(root, {"a.txt": "v0\n"}, "cloud seed", email=CLOUD)
    git(root, "branch", "claude/x")
    commit(root, {"a.txt": "v1\n"}, "mine")
    jp = point(brief(root), "j-delete-claude/x")
    assert jp["recommendation"] is None
    assert "gh pr list --head claude/x" in jp["evidence"]["missing_evidence"]
    assert_answered(brief(root))


def test_dirty_worktree_is_preserved(repo, tmp_path):
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", "-b", "wt-branch", str(wt))
    (wt / "scratch.txt").write_text("wip\n", encoding="utf-8")

    def run_git(args, cwd, input=None):
        if args[:2] == ["branch", "--merged"]:
            return SimpleNamespace(returncode=0, stdout="  main\n  wt-branch\n", stderr="")
        return ca.default_run_git(args, cwd, input=input)

    do = brief(repo, run_git=run_git)
    jp = next(p for p in do["judgment_points"] if p["id"].startswith("j-worktree-dirty-"))
    assert jp["recommendation"]["disposition"] == "preserve"
    assert "uncommitted" in jp["recommendation"]["rationale"]
    assert_answered(do)


def test_degraded_dirty_probe_is_quoted_in_the_preserve_rationale():
    out = rec.recommend_worktree("/wt", True, "git status exited 128")
    assert out.recommendation["disposition"] == "preserve"
    assert "git status exited 128" in out.recommendation["rationale"]


def test_behind_main_recommends_merging_main_and_stays_asked(repo):
    git(repo, "checkout", "-q", "-b", "work")
    git(repo, "checkout", "-q", "main")
    commit(repo, {"c.txt": "c1\n"}, "main moves")
    git(repo, "checkout", "-q", "work")
    git(repo, "branch", "fresh", "main~1")
    do = brief(repo)
    jp = point(do, "j-behind-main")
    assert jp["recommendation"]["disposition"] == "merge-main-first"
    assert jp["reportable"] is False
    assert_answered(do)


def test_merge_ready_recommends_stopping_with_the_counts(repo):
    branch_with(repo, "stale", {"a.txt": "v1\n"})
    do = brief(repo)
    jp = point(do, "j-merge-ready")
    assert jp["recommendation"]["disposition"] == "stop-here"
    assert jp["reportable"] is False
    open_points = len(do["judgment_points"]) - 1
    assert f"{len(do['directives'])} directive(s)" in jp["recommendation"]["rationale"]
    assert f"{open_points} judgment point(s) are open" in jp["recommendation"]["rationale"]
    assert "d-test-gate" in jp["recommendation"]["rationale"]


def test_spawn_count_is_the_same_for_one_and_five_stale_branches(tmp_path):
    counts = []
    for n in (1, 5):
        root = tmp_path / f"repo{n}"
        root.mkdir()
        git(root, "init", "-q", "-b", "main")
        commit(root, {"a.txt": "v0\n"}, "seed")
        for i in range(n):
            branch_with(root, f"stale-{i}", {f"f{i}.txt": "x\n", "a.txt": f"v{i + 1}\n"})
        calls: list[list[str]] = []

        def run_git(args, cwd, input=None, calls=calls):
            calls.append(list(args))
            return ca.default_run_git(args, cwd, input=input)

        do = brief(root, run_git=run_git)
        assert {point(do, f"j-absorb-stale-{i}")["recommendation"]["disposition"] for i in range(n)} == {"absorb"}
        assert sum(1 for a in calls if "diff-tree" in a) == 1
        assert not any("cat-file" in a for a in calls)
        assert not any(a[:2] == ["rev-parse", "--verify"] for a in calls)
        counts.append(len(calls))
    assert counts[0] == counts[1]


def _facts(n_paths: int, over: int) -> rec.AbsorbFacts:
    paths = [f"f{i}" for i in range(n_paths)]
    changes = [rec.Change(p, "a" * 40, "b" * 40, True) for p in paths]
    return rec.AbsorbFacts(
        ref="x", unique_count=1, inspected=[("s" * 40, "subj", changes)],
        diff=None if over else {p: ("a" * 40, "b" * 40) for p in paths},
        paths_over_cap=over,
    )


def test_path_count_over_the_cap_is_missing_evidence_and_at_the_cap_is_judged() -> None:
    over = rec.recommend_absorb(_facts(rec.COMPARE_PATH_CAP + 1, rec.COMPARE_PATH_CAP + 1))
    assert over.recommendation is None and "comparison cap" in (over.missing_evidence or "")
    at = rec.recommend_absorb(_facts(rec.COMPARE_PATH_CAP, 0))
    assert at.recommendation is not None and at.recommendation["disposition"] == "absorb"
