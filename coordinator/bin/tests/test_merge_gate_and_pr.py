"""test_merge_gate_and_pr — pytest tests for merge-gate-and-pr.py.

Spec backlink: docs/plans/2026-07-21-doe-skill-bash-to-agent-klabauter-python-port.md [DEAD-CITATION: plan file never committed to this repo]
  (M3 chunk MTM-2). Source: coordinator-content-repo
  coordinator/skills/merging-to-main/SKILL.md §§ Step 1.5, Step 1.65, Step 4.

K-001 (state/kill-ledger.md): the `coverage-gate` subcommand this file used
to test was removed — its sole job was relaying `review-coverage-gate.py`'s
VERDICT line, and the verdict computation it wrapped is dead (WARN on 40 of
40 closes, zero effect). See merge-gate-and-pr.py's own docstring.

  pr-body:
    - renders the fleet PR template's sections in order, commit log after.
    - an absent optional section renders the template's guidance comment;
      an absent demo path drops the section.
    - the composer's heading/guidance constants match the template file.
  active-branch-guard:
    - --force always exits 0 without calling gh.
    - commit younger than 5 minutes halts (exit 1).
    - commit older than 5 minutes passes (exit 0).
    - gh failure (non-zero / empty output) halts (exit 1).
  merge-pinned:
    - a merge or an already-merged head prints MERGE_SHA/PR/MERGED_NOW and exits 0.
    - a refusal prints the reason first and exits 1; a usage error exits 2.
"""
from __future__ import annotations

import datetime
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest
from coordinator_core.testing import git_setup

pytestmark = pytest.mark.complete

_BIN_DIR = Path(__file__).parent.parent


def _load_module():
    spec = importlib.util.spec_from_file_location(
        "merge_gate_and_pr",
        _BIN_DIR / "merge-gate-and-pr.py",
    )
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    assert spec.loader is not None
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


_mod = _load_module()


# ---------------------------------------------------------------------------
# pr-body
# ---------------------------------------------------------------------------

_TEMPLATE_HEADINGS = [
    "Summary", "Release notes", "Verification", "Risk and rollback", "Demo path", "Links",
]


def _h2_headings(text: str) -> list[str]:
    return [line[3:].strip() for line in text.splitlines() if line.startswith("## ")]


def test_pr_body_all_sections_in_template_order(monkeypatch, capsys):
    monkeypatch.setattr(_mod, "_commit_log", lambda commit_range: "abc123 first commit")
    rc = _mod.main([
        "pr-body",
        "--ship-verdict", "**Ship verdict:** ship — all green",
        "--summary", "- changed a thing",
        "--release-notes", "### Fixed\n- thing",
        "--verification", "pytest: 12 passed",
        "--risk", "Low — docs only",
        "--demo-path", "run the CLI",
        "--links", "Closes #7",
    ])
    assert rc == 0
    out = capsys.readouterr().out
    assert out.startswith("**Ship verdict:** ship — all green\n")
    assert _h2_headings(out) == _TEMPLATE_HEADINGS
    for text in ("- changed a thing", "### Fixed", "pytest: 12 passed", "Low — docs only",
                 "run the CLI", "Closes #7"):
        assert text in out
    assert "<!--" not in out
    assert out.index("## Links") < out.index("<summary>Commit log</summary>")
    assert "abc123 first commit" in out


@pytest.mark.parametrize("flag,heading", [("verification", "Verification"), ("risk", "Risk and rollback")])
def test_pr_body_multiline_section_travels_as_a_file(monkeypatch, capsys, tmp_path, flag, heading):
    monkeypatch.setattr(_mod, "_commit_log", lambda commit_range: "abc123 first commit")
    f = tmp_path / f"{flag}.md"
    f.write_text("- line one\n- line two\n", encoding="utf-8")
    rc = _mod.main([
        "pr-body",
        "--ship-verdict", "Ship",
        "--release-notes", "Notes.",
        f"--{flag}-file", str(f),
    ])
    assert rc == 0
    out = capsys.readouterr().out
    assert f"## {heading}\n\n- line one\n- line two\n\n##" in out


@pytest.mark.parametrize("flag", ["verification", "risk"])
def test_pr_body_inline_newline_is_refused_and_inline_plus_file_conflicts(monkeypatch, tmp_path, flag):
    monkeypatch.setattr(_mod, "_commit_log", lambda commit_range: "")
    f = tmp_path / "x.md"
    f.write_text("body", encoding="utf-8")
    base = ["pr-body", "--ship-verdict", "Ship", "--release-notes", "Notes."]
    with pytest.raises(SystemExit):
        _mod.main(base + [f"--{flag}", "a\nb"])
    with pytest.raises(SystemExit):
        _mod.main(base + [f"--{flag}", "a", f"--{flag}-file", str(f)])


def test_pr_body_absent_sections_render_guidance_and_drop_demo_path(monkeypatch, capsys):
    monkeypatch.setattr(_mod, "_commit_log", lambda commit_range: "abc123 first commit")
    rc = _mod.main([
        "pr-body",
        "--ship-verdict", "Ship — every hard gate reported.",
        "--release-notes", "Release v1.0.0.",
    ])
    assert rc == 0
    out = capsys.readouterr().out
    assert out.startswith("**Ship verdict:** Ship — every hard gate reported.\n")
    assert _h2_headings(out) == [h for h in _TEMPLATE_HEADINGS if h != "Demo path"]
    assert "Release v1.0.0." in out
    assert "_Replace with one to three bullets on what changed and why._" in out
    assert "Closes #N" in out


def test_pr_body_sections_match_fleet_template():
    """The composer's headings and guidance comments are constants; this pins
    them to the fleet template file they transcribe. Skips only where no
    coordinator-content-repo checkout resolves (the template's source repo)."""
    import pytest

    from coordinator_core.testing.content_root import content_root_and_present

    root, present = content_root_and_present()
    template = Path(root) / "coordinator" / "templates" / "github-pull-request-template.md"
    if not present or not template.is_file():
        pytest.skip("fleet PR template not resolvable (no coordinator-content-repo checkout)")
    text = template.read_text(encoding="utf-8")
    assert _h2_headings(text) == [h for h, _, _ in _mod._PR_BODY_SECTIONS]
    assert _mod._SHIP_VERDICT_PREFIX in text
    for heading, _, guidance in _mod._PR_BODY_SECTIONS:
        if guidance is not None:
            assert f"## {heading}\n\n{guidance}\n" in text, heading


# ---------------------------------------------------------------------------
# active-branch-guard
# ---------------------------------------------------------------------------

def test_active_branch_guard_force_skips_gh(monkeypatch):
    def _fail(*args, **kwargs):
        raise AssertionError("gh should not be called when --force is set")

    monkeypatch.setattr(_mod, "_gh_pr_view_json", _fail)
    rc = _mod.main(["active-branch-guard", "--pr", "123", "--force"])
    assert rc == 0


def test_active_branch_guard_recent_commit_halts(monkeypatch, capsys):
    now = datetime.datetime.now(tz=datetime.timezone.utc)
    recent_iso = (now - datetime.timedelta(seconds=60)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _fake_gh(pr, jq_field):
        if jq_field == "commits[-1].committedDate":
            return 0, recent_iso
        return 0, "work/machine/2026-07-23"

    monkeypatch.setattr(_mod, "_gh_pr_view_json", _fake_gh)
    rc = _mod.main(["active-branch-guard", "--pr", "123"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "younger than 5 minutes" in err
    assert "work/machine/2026-07-23" in err


def test_active_branch_guard_settled_commit_passes(monkeypatch):
    now = datetime.datetime.now(tz=datetime.timezone.utc)
    old_iso = (now - datetime.timedelta(seconds=600)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _fake_gh(pr, jq_field):
        if jq_field == "commits[-1].committedDate":
            return 0, old_iso
        return 0, "work/machine/2026-07-23"

    monkeypatch.setattr(_mod, "_gh_pr_view_json", _fake_gh)
    rc = _mod.main(["active-branch-guard", "--pr", "123"])
    assert rc == 0


def test_gh_pr_view_json_names_the_bare_field_for_an_indexed_query(monkeypatch):
    """example-stats-repo EM report 2026-10-05: `--json commits[-1]` is not a field
    gh knows, so the guard read no timestamp on any PR."""
    seen = []

    def _fake_run(argv, **_kw):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="2026-10-05T10:00:00Z\n", stderr="")

    monkeypatch.setattr(_mod.subprocess, "run", _fake_run)

    rc, out = _mod._gh_pr_view_json("62", "commits[-1].committedDate")

    assert (rc, out) == (0, "2026-10-05T10:00:00Z")
    argv = seen[0]
    assert argv[argv.index("--json") + 1] == "commits"
    assert argv[argv.index("-q") + 1] == ".commits[-1].committedDate"


def test_active_branch_guard_gh_failure_falls_back_to_git_log(monkeypatch):
    old_iso = (
        datetime.datetime.now(tz=datetime.timezone.utc) - datetime.timedelta(seconds=900)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    monkeypatch.setattr(_mod, "_gh_pr_view_json", lambda pr, f: (1, ""))
    monkeypatch.setattr(_mod, "_git_log_last_commit_iso", lambda pr: old_iso)
    assert _mod.main(["active-branch-guard", "--pr", "123"]) == 0


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_active_branch_guard_git_log_fallback_reads_real_repo(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {**os.environ, "GIT_COMMITTER_DATE": "2020-01-01T00:00:00Z",
           "GIT_AUTHOR_DATE": "2020-01-01T00:00:00Z"}
    for args in (["init", "-q"], ["config", "user.email", "t@x.invalid"],
                 ["config", "user.name", "t"], ["config", "commit.gpgsign", "false"],
                 ["commit", "-q", "--allow-empty", "-m", "c"],
                 ["update-ref", "refs/pull/123/head", "HEAD"]):
        git_setup.run(["git", *args], cwd=repo, check=True, env=env, capture_output=True)
    monkeypatch.setattr(_mod, "_gh_pr_view_json", lambda pr, f: (1, ""))
    token = _mod._REPO_ROOT.set(str(repo))
    assert _mod._git_log_last_commit_iso("999") == ""
    try:
        assert _mod._git_log_last_commit_iso("123").startswith("2020-01-01")
        assert _mod.main(["active-branch-guard", "--pr", "123", "--repo-root", str(repo)]) == 0
    finally:
        _mod._REPO_ROOT.reset(token)


def test_active_branch_guard_indeterminate_when_gh_and_git_fail(monkeypatch, capsys):
    monkeypatch.setattr(_mod, "_gh_pr_view_json", lambda pr, f: (1, ""))
    monkeypatch.setattr(_mod, "_git_log_last_commit_iso", lambda pr: "")
    rc = _mod.main(["active-branch-guard", "--pr", "123"])
    assert rc == 1
    assert "verdict=indeterminate" in capsys.readouterr().err


def _old_iso() -> str:
    return (
        datetime.datetime.now(tz=datetime.timezone.utc) - datetime.timedelta(seconds=900)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")


def _narrow_path_with_standard_dir(monkeypatch, tmp_path, standard_dirs):
    from coordinator_core import ambient_tool_path

    narrow = tmp_path / "narrow"
    narrow.mkdir()
    monkeypatch.setenv("PATH", str(narrow))
    monkeypatch.setattr(ambient_tool_path, "standard_tool_dirs", lambda *a, **k: standard_dirs)


@pytest.mark.skipif(sys.platform == "win32", reason="posix executable script")
def test_active_branch_guard_finds_gh_in_a_standard_dir_the_process_path_lacks(
    monkeypatch, tmp_path
):
    standard = tmp_path / "standard"
    standard.mkdir()
    gh = standard / "gh"
    gh.write_text(f"#!/bin/sh\necho {_old_iso()}\n", encoding="utf-8")
    gh.chmod(0o755)
    _narrow_path_with_standard_dir(monkeypatch, tmp_path, [str(standard)])
    monkeypatch.setattr(_mod, "_git_log_last_commit_iso", lambda pr: "")

    assert _mod.main(["active-branch-guard", "--pr", "123"]) == 0


@pytest.mark.skipif(sys.platform == "win32", reason="posix executable script")
def test_active_branch_guard_without_the_standard_dir_does_not_find_gh(
    monkeypatch, tmp_path, capsys
):
    _narrow_path_with_standard_dir(monkeypatch, tmp_path, [])
    monkeypatch.setattr(_mod, "_git_log_last_commit_iso", lambda pr: "")

    assert _mod.main(["active-branch-guard", "--pr", "123"]) == 1
    assert "verdict=indeterminate" in capsys.readouterr().err


@pytest.mark.skipif(sys.platform == "win32", reason="posix executable script")
def test_active_branch_guard_gh_absent_and_no_git_answer_names_gh_remedy_and_path(
    monkeypatch, tmp_path, capsys
):
    _narrow_path_with_standard_dir(monkeypatch, tmp_path, [])
    monkeypatch.setattr(_mod, "_git_log_last_commit_iso", lambda pr: "")

    assert _mod.main(["active-branch-guard", "--pr", "123"]) == 1
    err = capsys.readouterr().err
    assert "gh was not found" in err
    assert "install gh or add its directory to PATH" in err
    assert str(tmp_path / "narrow") in err


@pytest.mark.skipif(sys.platform == "win32", reason="posix executable script")
def test_active_branch_guard_gh_present_but_failing_does_not_say_gh_is_missing(
    monkeypatch, tmp_path, capsys
):
    standard = tmp_path / "standard"
    standard.mkdir()
    gh = standard / "gh"
    gh.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    gh.chmod(0o755)
    _narrow_path_with_standard_dir(monkeypatch, tmp_path, [str(standard)])
    monkeypatch.setattr(_mod, "_git_log_last_commit_iso", lambda pr: "")

    assert _mod.main(["active-branch-guard", "--pr", "123"]) == 1
    err = capsys.readouterr().err
    assert "verdict=indeterminate" in err
    assert "gh was not found" not in err


@pytest.mark.skipif(sys.platform == "win32", reason="posix exec search of the child PATH")
def test_active_branch_guard_with_gh_absent_everywhere_uses_git_log_and_never_raises(
    monkeypatch, tmp_path
):
    _narrow_path_with_standard_dir(monkeypatch, tmp_path, [])
    monkeypatch.setattr(_mod, "_git_log_last_commit_iso", lambda pr: _old_iso())

    assert _mod._gh_pr_view_json("123", "commits[-1].committedDate") == (127, "")
    assert _mod.main(["active-branch-guard", "--pr", "123"]) == 0


def test_active_branch_guard_git_log_child_gets_the_augmented_path(monkeypatch, tmp_path):
    seen = {}

    def _fake_run(argv, **kw):
        seen["env"] = kw.get("env")
        return subprocess.CompletedProcess(argv, 0, stdout=_old_iso() + "\n", stderr="")

    standard = tmp_path / "standard"
    standard.mkdir()
    _narrow_path_with_standard_dir(monkeypatch, tmp_path, [str(standard)])
    monkeypatch.setattr(_mod.subprocess, "run", _fake_run)

    assert _mod._git_log_last_commit_iso("123")
    assert str(standard) in seen["env"]["PATH"].split(os.pathsep)


# ---------------------------------------------------------------------------
# coverage-gate
# ---------------------------------------------------------------------------
#
# The relay this subcommand restores per docs/plans/2026-08-27-the-merge-gate-
# is-pointed-back-at-the-coverage-engine.md § C1: it calls
# gate.validate_invocable's "review" dimension (gate_dimension_review.py) and
# refuses on FAIL. `_run_gate_validate_invocable` is the isolation seam so
# these tests never touch the real engine, git, or the review-trail corpus.


def test_coverage_gate_no_changed_files_refuses(monkeypatch, capsys):
    """C4/AC1: an empty changed-file set is indistinguishable from a `git
    diff` failure (`_changed_files` folds the rc into empty stdout), so it
    now exits 1 rather than the old fail-open 0."""
    monkeypatch.setattr(_mod, "_changed_files", lambda commit_range: [])

    def _fail(*args, **kwargs):
        raise AssertionError("gate.validate_invocable should not be called for an empty diff")

    monkeypatch.setattr(_mod, "_run_gate_validate_invocable", _fail)
    rc = _mod.main(["coverage-gate"])
    assert rc == 1
    assert "no changed files" in capsys.readouterr().err


def test_coverage_gate_covered_passes(monkeypatch, capsys):
    monkeypatch.setattr(_mod, "_changed_files", lambda commit_range: ["a.py"])
    monkeypatch.setattr(
        _mod,
        "_run_gate_validate_invocable",
        lambda changed_files, diff_base, repo_root: {
            "dimensions": [
                {
                    "dimension": "review",
                    "verdict": "PASS",
                    "detail": "covered: all 1 commit(s) touching changed_files are review-trail stamped",
                }
            ]
        },
    )
    rc = _mod.main(["coverage-gate"])
    assert rc == 0
    assert "covered" in capsys.readouterr().out


def test_coverage_gate_uncovered_refuses(monkeypatch, capsys):
    monkeypatch.setattr(_mod, "_changed_files", lambda commit_range: ["a.py"])
    monkeypatch.setattr(
        _mod,
        "_run_gate_validate_invocable",
        lambda changed_files, diff_base, repo_root: {
            "dimensions": [
                {
                    "dimension": "review",
                    "verdict": "FAIL",
                    "detail": "uncovered: 1/2 commit(s) touching changed_files have no review-trail stamp (e.g. deadbeef1234)",
                }
            ]
        },
    )
    rc = _mod.main(["coverage-gate"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "deadbeef1234" in err
    # C4 flipped this note when the ruleset went up and flipped it BACK when the
    # ruleset was withdrawn the same day. The note tracks what is actually
    # enforced on the remote, so it is only true while a ruleset exists -- do
    # not re-word it to the server-side claim without checking
    # `GET /repos/dbc-example-operator/agent-klabauter/rulesets` is non-empty first.
    assert "not enforced at the git-push layer" in err
    assert "review coverage is checked at merge, not at session close" in err


def test_coverage_gate_dimension_unavailable_refuses(monkeypatch, capsys):
    """C4/AC1: UNAVAILABLE is not the review-dimension whitelist's PASS, so
    it now exits 1 rather than the old fail-open 0."""
    monkeypatch.setattr(_mod, "_changed_files", lambda commit_range: ["a.py"])
    monkeypatch.setattr(
        _mod,
        "_run_gate_validate_invocable",
        lambda changed_files, diff_base, repo_root: {
            "dimensions": [
                {
                    "dimension": "review",
                    "verdict": "UNAVAILABLE",
                    "detail": "review-trail corpus unavailable: boom",
                }
            ]
        },
    )
    rc = _mod.main(["coverage-gate"])
    assert rc == 1
    assert "unavailable" in capsys.readouterr().err


def test_coverage_gate_dimension_absent_refuses(monkeypatch, capsys):
    """C4/AC1: an absent review dimension now exits 1, not the old 0."""
    monkeypatch.setattr(_mod, "_changed_files", lambda commit_range: ["a.py"])
    monkeypatch.setattr(
        _mod,
        "_run_gate_validate_invocable",
        lambda changed_files, diff_base, repo_root: {"dimensions": []},
    )
    rc = _mod.main(["coverage-gate"])
    assert rc == 1
    assert "review dimension absent" in capsys.readouterr().err


def test_coverage_gate_names_live_and_ended_sessions(monkeypatch, capsys):
    """C4/AC7: a session named in the FAIL detail's by-session grouping is
    marked live (naming the reviewer dispatch as the alternative) or ended
    (stating plainly that no remediation route exists yet), per
    `session_live`."""
    live_sid = "11112222-3333-4444-5555-666677778888"
    ended_sid = "99998888-7777-6666-5555-444433332222"
    detail = (
        "uncovered: 2/2 commit(s) touching changed_files carry neither a "
        "review-trail stamp nor a reviewer sidecar receipt (e.g. "
        "aaaaaaaaaaaa) -- 2 code commit(s), 0 bookkeeping-only commit(s) not "
        "in population\n"
        "uncovered by session:\n"
        f"  {live_sid}: aaaaaaaaaaaa\n"
        f"  {ended_sid}: bbbbbbbbbbbb\n"
    )
    monkeypatch.setattr(_mod, "_changed_files", lambda commit_range: ["a.py"])
    monkeypatch.setattr(
        _mod,
        "_run_gate_validate_invocable",
        lambda changed_files, diff_base, repo_root: {
            "dimensions": [{"dimension": "review", "verdict": "FAIL", "detail": detail}]
        },
    )

    def _fake_session_live(sid, cwd=None):
        return sid == live_sid

    import coordinator_core.session.liveness as liveness

    monkeypatch.setattr(liveness, "session_live", _fake_session_live)

    rc = _mod.main(["coverage-gate"])
    assert rc == 1
    err = capsys.readouterr().err
    assert f"session {live_sid} is live" in err
    assert "dispatch a reviewer from it" in err
    assert f"session {ended_sid} has ended" in err
    assert "no remediation route exists yet" in err


# ---------------------------------------------------------------------------
# coverage-gate --post-status (C5)
# ---------------------------------------------------------------------------


class _FakePostResult:
    def __init__(self, posted, state, reason):
        self.posted = posted
        self.state = state
        self.reason = reason

    def to_json(self):
        return {"posted": self.posted, "state": self.state, "reason": self.reason}


def test_coverage_gate_post_status_success_exits_0(monkeypatch, capsys):
    from coordinator_core.ops import post_coverage_status

    def _fake_post(owner, repo, sha, commit_range, repo_root=None):
        assert (owner, repo, sha) == ("acme", "widgets", "deadbeef")
        return _FakePostResult(True, "success", "posted")

    monkeypatch.setattr(post_coverage_status, "post_coverage_status", _fake_post)
    rc = _mod.main([
        "coverage-gate", "--post-status", "--sha", "deadbeef",
        "--owner", "acme", "--repo", "widgets",
    ])
    assert rc == 0
    out = capsys.readouterr().out
    assert '"posted": true' in out
    assert '"state": "success"' in out


def test_coverage_gate_post_status_posted_failure_exits_1(monkeypatch, capsys):
    from coordinator_core.ops import post_coverage_status

    def _fake_post(owner, repo, sha, commit_range, repo_root=None):
        return _FakePostResult(True, "failure", "coverage-gate: verdict 'FAIL'")

    monkeypatch.setattr(post_coverage_status, "post_coverage_status", _fake_post)
    rc = _mod.main([
        "coverage-gate", "--post-status", "--sha", "deadbeef",
        "--owner", "acme", "--repo", "widgets",
    ])
    assert rc == 1
    assert '"state": "failure"' in capsys.readouterr().out


def test_coverage_gate_post_status_unpostable_exits_1(monkeypatch, capsys):
    from coordinator_core.ops import post_coverage_status

    def _fake_post(owner, repo, sha, commit_range, repo_root=None):
        return _FakePostResult(
            False, None,
            "unpostable: no GitHub token resolved (GITHUB_TOKEN/GH_TOKEN env, gh hosts.yml)",
        )

    monkeypatch.setattr(post_coverage_status, "post_coverage_status", _fake_post)
    rc = _mod.main([
        "coverage-gate", "--post-status", "--sha", "deadbeef",
        "--owner", "acme", "--repo", "widgets",
    ])
    assert rc == 1
    out = capsys.readouterr().out
    assert "GITHUB_TOKEN" in out
    assert "GH_TOKEN" in out


def test_coverage_gate_post_status_without_sha_is_argparse_error(capsys):
    import pytest

    with pytest.raises(SystemExit) as exc_info:
        _mod.main(["coverage-gate", "--post-status"])
    assert exc_info.value.code == 2
    assert "--sha" in capsys.readouterr().err


def test_coverage_gate_post_status_owner_repo_resolved_from_remote(monkeypatch, capsys):
    from coordinator_core.ops import post_coverage_status
    from coordinator_core.ops.ceremony import push

    monkeypatch.setattr(push, "_resolve_github_owner_repo", lambda root: ("acme", "widgets"))

    seen = {}

    def _fake_post(owner, repo, sha, commit_range, repo_root=None):
        seen["owner_repo"] = (owner, repo)
        return _FakePostResult(True, "success", "posted")

    monkeypatch.setattr(post_coverage_status, "post_coverage_status", _fake_post)
    rc = _mod.main(["coverage-gate", "--post-status", "--sha", "deadbeef"])
    assert rc == 0
    assert seen["owner_repo"] == ("acme", "widgets")


def test_coverage_gate_post_status_no_resolvable_remote_exits_1_posts_nothing(monkeypatch, capsys):
    from coordinator_core.ops import post_coverage_status
    from coordinator_core.ops.ceremony import push

    monkeypatch.setattr(push, "_resolve_github_owner_repo", lambda root: None)

    def _fail(*args, **kwargs):
        raise AssertionError("post_coverage_status must not be called with no resolvable owner/repo")

    monkeypatch.setattr(post_coverage_status, "post_coverage_status", _fail)
    rc = _mod.main(["coverage-gate", "--post-status", "--sha", "deadbeef"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "--owner" in err and "--repo" in err


def test_sessions_named_in_detail_skips_no_session_id_label(monkeypatch) -> None:
    from coordinator_core.ops import gate_dimension_review

    detail = (
        "uncovered by session:\n"
        "  11112222-3333-4444-5555-666677778888: aaaaaaaaaaaa\n"
        f"  {gate_dimension_review._NO_SESSION_ID_LABEL}: bbbbbbbbbbbb\n"
        "  (+3 more session(s))\n"
    )
    assert _mod._sessions_named_in_detail(detail) == [
        "11112222-3333-4444-5555-666677778888"
    ]


# ---------------------------------------------------------------------------
# --repo-root: the repo a subcommand operates on, with the process cwd elsewhere
# ---------------------------------------------------------------------------


def _record_subprocess_cwds(monkeypatch) -> list:
    calls: list = []

    def _fake_run(cmd, **kwargs):
        calls.append((list(cmd), kwargs.get("cwd")))
        return subprocess.CompletedProcess(cmd, 0, stdout="abc123 fixture commit\n", stderr="")

    monkeypatch.setattr(_mod.subprocess, "run", _fake_run)
    return calls


def test_pr_body_runs_git_log_in_the_named_repo_root_not_the_process_cwd(
    tmp_path, monkeypatch, capsys
):
    fixture_repo = tmp_path / "fixture-repo"
    unrelated = tmp_path / "unrelated"
    fixture_repo.mkdir()
    unrelated.mkdir()
    monkeypatch.chdir(unrelated)
    calls = _record_subprocess_cwds(monkeypatch)

    rc = _mod.main(
        ["pr-body", "--ship-verdict", "ok", "--release-notes", "n", "--repo-root", str(fixture_repo)]
    )

    assert rc == 0
    assert "abc123 fixture commit" in capsys.readouterr().out
    assert [cwd for cmd, cwd in calls if cmd[:2] == ["git", "log"]] == [str(fixture_repo)]
    assert os.getcwd() == str(unrelated.resolve())
    assert _mod._REPO_ROOT.get() is None


def test_active_branch_guard_runs_gh_in_the_named_repo_root(tmp_path, monkeypatch):
    fixture_repo = tmp_path / "fixture-repo"
    unrelated = tmp_path / "unrelated"
    fixture_repo.mkdir()
    unrelated.mkdir()
    monkeypatch.chdir(unrelated)
    calls: list = []

    def _fake_run(cmd, **kwargs):
        calls.append((list(cmd), kwargs.get("cwd")))
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

    monkeypatch.setattr(_mod.subprocess, "run", _fake_run)

    rc = _mod.main(["active-branch-guard", "--pr", "7", "--repo-root", str(fixture_repo)])

    assert rc == 1
    assert [cwd for cmd, cwd in calls if Path(cmd[0]).stem == "gh"] == [str(fixture_repo)]


def test_coverage_gate_diffs_and_validates_the_named_repo_root(tmp_path, monkeypatch, capsys):
    fixture_repo = tmp_path / "fixture-repo"
    unrelated = tmp_path / "unrelated"
    fixture_repo.mkdir()
    unrelated.mkdir()
    monkeypatch.chdir(unrelated)
    calls: list = []

    def _fake_run(cmd, **kwargs):
        calls.append((list(cmd), kwargs.get("cwd")))
        return subprocess.CompletedProcess(cmd, 0, stdout="a.py\n", stderr="")

    monkeypatch.setattr(_mod.subprocess, "run", _fake_run)
    validated_roots: list = []

    def _fake_validate(changed_files, diff_base, repo_root):
        validated_roots.append(repo_root)
        return {"dimensions": [{"dimension": "review", "verdict": "PASS", "detail": "covered"}]}

    monkeypatch.setattr(_mod, "_run_gate_validate_invocable", _fake_validate)

    rc = _mod.main(["coverage-gate", "--repo-root", str(fixture_repo)])

    assert rc == 0
    assert [cwd for cmd, cwd in calls if cmd[:2] == ["git", "diff"]] == [str(fixture_repo)]
    assert validated_roots == [str(fixture_repo)]
    assert os.getcwd() == str(unrelated.resolve())
    assert _mod._REPO_ROOT.get() is None


def _stub_merge_pinned(monkeypatch, *, result=None, refusal=None):
    from coordinator_core.workweek_complete.release import merge

    seen: dict = {}

    def _fake(repo_root, **kwargs):
        seen.update(kwargs, repo_root=repo_root)
        if refusal:
            raise merge.MergeRefused(refusal, "gh said no")
        return result

    monkeypatch.setattr(merge, "merge_pinned", _fake)
    return seen


def _merge_argv(tmp_path):
    body = tmp_path / "body.md"
    body.write_text("the body", encoding="utf-8")
    return ["merge-pinned", "--sha", "abc", "--branch", "rel/x", "--title", "T",
            "--body-file", str(body), "--repo-root", str(tmp_path)]


@pytest.mark.parametrize("merged_now", [True, False])
def test_merge_pinned_prints_three_lines_and_exits_zero(monkeypatch, capsys, tmp_path, merged_now):
    from coordinator_core.workweek_complete.release.contract import MergeResult

    seen = _stub_merge_pinned(monkeypatch, result=MergeResult("f" * 40, 9, merged_now))
    assert _mod.main(_merge_argv(tmp_path)) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"MERGE_SHA={'f' * 40}", "PR=9", f"MERGED_NOW={'true' if merged_now else 'false'}",
    ]
    assert seen["candidate"] == "abc" and seen["body"] == "the body"


def test_merge_pinned_refusal_prints_reason_first_and_exits_one(monkeypatch, capsys, tmp_path):
    _stub_merge_pinned(monkeypatch, refusal="push-rejected")
    assert _mod.main(_merge_argv(tmp_path)) == 1
    assert capsys.readouterr().out.splitlines()[0] == "push-rejected"


def test_merge_pinned_usage_error_exits_two(tmp_path):
    with pytest.raises(SystemExit) as exc:
        _mod.main(["merge-pinned", "--sha", "abc"])
    assert exc.value.code == 2
    argv = _merge_argv(tmp_path)
    argv[argv.index("--body-file") + 1] = str(tmp_path / "missing.md")
    assert _mod.main(argv) == 2
