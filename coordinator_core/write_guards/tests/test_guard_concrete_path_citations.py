from __future__ import annotations

import subprocess
import tempfile
import uuid
from pathlib import Path

import pytest

from coordinator_core.write_guards.guard_concrete_path_citations import CLASS, check
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_passthrough_kwargs

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]


def _sid() -> str:
    return f"test-session-{uuid.uuid4().hex}"


def _write_payload(target: str, content: str, session_id: str | None = None) -> dict:
    return {
        "tool_name": "Write",
        "tool_input": {"file_path": target, "content": content},
        "session_id": session_id or _sid(),
    }


def _edit_payload(target: str, old_string: str, new_string: str, session_id: str | None = None) -> dict:
    return {
        "tool_name": "Edit",
        "tool_input": {
            "file_path": target,
            "old_string": old_string,
            "new_string": new_string,
        },
        "session_id": session_id or _sid(),
    }


@pytest.fixture()
def tmp_target():
    with tempfile.TemporaryDirectory() as d:
        yield str(Path(d) / "doc.md")


@pytest.fixture()
def repo_root():
    with tempfile.TemporaryDirectory() as d:
        git_setup.run(["git", "init", "-q", d], check=True, **no_console_passthrough_kwargs())
        yield Path(d)


def test_loud_tier_new_write_introducing_a_concrete_path_is_advisory(repo_root: Path) -> None:
    target = repo_root / "coordinator" / "skills" / "doc.md"
    target.parent.mkdir(parents=True)
    offending = "the repo lives at " + "X:" + r"\example-game-workbench-repo"
    out = check(_write_payload(str(target), offending))
    assert out is not None
    assert "permissionDecision" not in out["hookSpecificOutput"]
    context = out["hookSpecificOutput"]["additionalContext"]
    assert context
    assert "concrete-path-citation guard" in context
    assert "fix-concrete-path-citations" in context
    assert "coordinator/bin/" not in context


def test_loud_tier_fires_every_time_no_session_memoization(repo_root: Path) -> None:
    target = repo_root / "coordinator" / "agents" / "one.md"
    target.parent.mkdir(parents=True)
    offending = "the repo lives at " + "X:" + r"\example-game-workbench-repo"
    first = check(_write_payload(str(target), offending, session_id="same-session"))
    second = check(_write_payload(str(target), offending, session_id="same-session"))
    assert first is not None and "additionalContext" in first["hookSpecificOutput"]
    assert second is not None and "additionalContext" in second["hookSpecificOutput"]
    assert "permissionDecision" not in first["hookSpecificOutput"]
    assert "permissionDecision" not in second["hookSpecificOutput"]


def test_loud_tier_by_extension_outside_the_named_directories(repo_root: Path) -> None:
    target = repo_root / "some" / "random" / "script.py"
    target.parent.mkdir(parents=True)
    offending = "PATH = '" + "X:" + r"\example-game-workbench-repo" + "'"
    first = check(_write_payload(str(target), offending, session_id="ext-session"))
    second = check(_write_payload(str(target), offending, session_id="ext-session"))
    assert first is not None and "permissionDecision" not in first["hookSpecificOutput"]
    assert second is not None and "permissionDecision" not in second["hookSpecificOutput"]


def test_root_claude_md_is_loud_tier(repo_root: Path) -> None:
    target = repo_root / "CLAUDE.md"
    offending = "see " + "X:" + r"\example-game-workbench-repo" + " for details"
    first = check(_write_payload(str(target), offending, session_id="claude-md-session"))
    second = check(_write_payload(str(target), offending, session_id="claude-md-session"))
    assert first is not None and "permissionDecision" not in first["hookSpecificOutput"]
    assert second is not None and "permissionDecision" not in second["hookSpecificOutput"]


def test_exact_doctrine_files_are_loud_nested_and_suffixed_are_not_listed() -> None:
    from coordinator_core.write_guards import guard_concrete_path_citations as g

    assert {"CLAUDE.md", "AGENTS.md"} <= g._LOUD_EXACT_FILES
    assert "sub/AGENTS.md" not in g._LOUD_EXACT_FILES
    assert "MY-AGENTS.md" not in g._LOUD_EXACT_FILES
    assert g._classify_tier("AGENTS.md") == "loud"


def test_root_agents_md_is_loud_tier(repo_root: Path) -> None:
    target = repo_root / "AGENTS.md"
    offending = "see " + "X:" + r"\example-game-workbench-repo" + " for details"
    first = check(_write_payload(str(target), offending, session_id="agents-md-session"))
    second = check(_write_payload(str(target), offending, session_id="agents-md-session"))
    assert first is not None and "permissionDecision" not in first["hookSpecificOutput"]
    assert second is not None and "permissionDecision" not in second["hookSpecificOutput"]
    assert "additionalContext" in second["hookSpecificOutput"]


def test_local_md_anywhere_is_loud_tier(repo_root: Path) -> None:
    target = repo_root / "nested" / "dir" / "coordinator.local.md"
    target.parent.mkdir(parents=True)
    offending = "see " + "X:" + r"\example-game-workbench-repo" + " for details"
    first = check(_write_payload(str(target), offending, session_id="local-md-session"))
    second = check(_write_payload(str(target), offending, session_id="local-md-session"))
    assert first is not None and "permissionDecision" not in first["hookSpecificOutput"]
    assert second is not None and "permissionDecision" not in second["hookSpecificOutput"]


def test_quiet_tier_outside_repo_is_advisory(tmp_target: str) -> None:
    offending = "the repo lives at " + "X:" + r"\example-game-workbench-repo"
    out = check(_write_payload(tmp_target, offending))
    assert out is not None
    assert "permissionDecision" not in out["hookSpecificOutput"]
    assert "WARN" in out["hookSpecificOutput"]["additionalContext"]
    assert "fix-concrete-path-citations" in out["hookSpecificOutput"]["additionalContext"]


def test_quiet_tier_inside_repo_scratch_dir_is_advisory(repo_root: Path) -> None:
    target = repo_root / "scratch" / "notes.md"
    target.parent.mkdir(parents=True)
    offending = "the repo lives at " + "X:" + r"\example-game-workbench-repo"
    out = check(_write_payload(str(target), offending))
    assert out is not None
    assert "permissionDecision" not in out["hookSpecificOutput"]
    assert "additionalContext" in out["hookSpecificOutput"]


def test_quiet_tier_dir_beats_loud_tier_extension(repo_root: Path) -> None:
    target_a = repo_root / "scratch" / "probe.py"
    target_a.parent.mkdir(parents=True, exist_ok=True)
    offending = "PATH = '" + "X:" + r"\example-game-workbench-repo" + "'"
    first = check(_write_payload(str(target_a), offending, session_id="scratch-py-session"))
    assert first is not None
    assert "permissionDecision" not in first["hookSpecificOutput"]
    assert "WARN" in first["hookSpecificOutput"]["additionalContext"]

    target_b = repo_root / "scratch" / "probe2.py"
    target_b.parent.mkdir(parents=True, exist_ok=True)
    second = check(_write_payload(str(target_b), offending, session_id="scratch-py-session"))
    assert second is None


def test_quiet_tier_fires_at_most_once_per_session(repo_root: Path) -> None:
    offending = "the repo lives at " + "X:" + r"\example-game-workbench-repo"

    target_a = repo_root / "scratch" / "a.md"
    target_a.parent.mkdir(parents=True)
    first = check(_write_payload(str(target_a), offending, session_id="warn-once-session"))
    assert first is not None
    assert "additionalContext" in first["hookSpecificOutput"]

    # A second, DIFFERENT file, same quiet-tier, same session -- still
    # suppressed. The once-per-session claim is session-wide, not per-file.
    target_b = repo_root / "scratch" / "b.md"
    target_b.parent.mkdir(parents=True, exist_ok=True)
    second = check(_write_payload(str(target_b), offending, session_id="warn-once-session"))
    assert second is None

    target_c = repo_root / "scratch" / "c.md"
    target_c.parent.mkdir(parents=True, exist_ok=True)
    third = check(_write_payload(str(target_c), offending, session_id="a-different-session"))
    assert third is not None
    assert "additionalContext" in third["hookSpecificOutput"]


def test_quiet_tier_outside_the_repo_also_fires_at_most_once_per_session(tmp_target: str) -> None:
    """The cap has to be REACHABLE for out-of-repo targets, which are the
    QUIET tier's own headline case.

    It previously was not: the claim short-circuited to "always warn"
    whenever no repo root resolved, i.e. for exactly those targets, so a
    session writing repeatedly under a tempdir got re-warned every write. The
    sentinel now falls back to the system temp dir when there is no git
    common dir to hang it on."""
    offending = "the repo lives at " + "X:" + r"\example-game-workbench-repo"
    session = _sid()
    first = check(_write_payload(tmp_target, offending, session_id=session))
    assert first is not None
    assert "additionalContext" in first["hookSpecificOutput"]

    with tempfile.TemporaryDirectory() as d:
        other = str(Path(d) / "another.md")
        second = check(_write_payload(other, offending, session_id=session))
    assert second is None


def test_quiet_tier_hint_does_not_claim_a_commit_time_failure(tmp_target: str) -> None:
    offending = "the repo lives at " + "X:" + r"\example-game-workbench-repo"
    out = check(_write_payload(tmp_target, offending))
    assert out is not None
    reason = out["hookSpecificOutput"]["additionalContext"]
    assert "commit-time sweep" not in reason
    assert "machine-local get paths.data_root" in reason
    assert f"--apply {tmp_target}" in reason
    assert "abs-path-ok:" in reason


def test_quiet_tier_scratch_hint_does_not_claim_a_commit_time_failure(repo_root: Path) -> None:
    target = repo_root / "scratch" / "brief.md"
    target.parent.mkdir(parents=True)
    offending = "the repo lives at " + "X:" + r"\example-game-workbench-repo"
    out = check(_write_payload(str(target), offending))
    assert out is not None
    reason = out["hookSpecificOutput"]["additionalContext"]
    assert "commit-time sweep" not in reason
    assert "fix-concrete-path-citations" in reason


def test_loud_tier_hint_keeps_the_commit_time_sweep_wording(repo_root: Path) -> None:
    target = repo_root / "coordinator" / "skills" / "doc.md"
    target.parent.mkdir(parents=True)
    offending = "the repo lives at " + "X:" + r"\example-game-workbench-repo"
    out = check(_write_payload(str(target), offending))
    assert out is not None
    assert "commit-time sweep will fail" in out["hookSpecificOutput"]["additionalContext"]


def test_state_dir_is_loud_tier_not_quiet(repo_root: Path) -> None:
    target = repo_root / "state" / "handoffs" / "note.md"
    target.parent.mkdir(parents=True)
    offending = "the repo lives at " + "X:" + r"\example-game-workbench-repo"
    first = check(_write_payload(str(target), offending, session_id="state-session"))
    second = check(_write_payload(str(target), offending, session_id="state-session"))
    assert first is not None and "permissionDecision" not in first["hookSpecificOutput"]
    assert second is not None and "permissionDecision" not in second["hookSpecificOutput"]


def test_archive_dir_is_exempt_transcript_not_citation(repo_root: Path) -> None:
    target = repo_root / "archive" / "bug-backlog" / "note.yaml"
    target.parent.mkdir(parents=True)
    offending = "the repo lives at " + "X:" + r"\example-game-workbench-repo"
    assert check(_write_payload(str(target), offending, session_id="archive-session")) is None


def test_subagent_share_sidecar_quoting_its_own_finding_is_allowed(repo_root: Path) -> None:
    target = repo_root / "state" / "subagent-share" / "some-session" / "coordinatorcode-reviewer-abc.md"
    target.parent.mkdir(parents=True)
    offending = "Finding: drive-letter citation -- `" + "X:" + r"\Users\realperson\notes.txt`"
    out = check(_write_payload(str(target), offending))
    assert out is None


def test_review_trail_diff_transcript_is_allowed(repo_root: Path) -> None:
    target = repo_root / "state" / "review-trail" / "diffs" / "corpus-path-sweep.diff"
    target.parent.mkdir(parents=True)
    offending = "-legacy: " + "X:" + r"\some-repo" + "\n+legacy: repo-alias:some-repo\n"
    out = check(_write_payload(str(target), offending))
    assert out is None


def test_clean_write_is_allowed(tmp_target: str) -> None:
    out = check(_write_payload(tmp_target, "nothing offending here, just prose"))
    assert out is None


def test_marked_line_is_allowed(repo_root: Path) -> None:
    target = repo_root / "coordinator" / "skills" / "doc.md"
    target.parent.mkdir(parents=True)
    offending = (
        "the repo lives at " + "X:" + r"\example-game-workbench-repo"
        + "  # abs-path-ok: quoting the incident"
    )
    out = check(_write_payload(str(target), offending))
    assert out is None


def test_edit_reintroducing_a_pre_existing_legacy_citation_unchanged_is_allowed(
    repo_root: Path,
) -> None:
    target = repo_root / "coordinator" / "skills" / "doc.md"
    target.parent.mkdir(parents=True)
    legacy = "legacy: " + "X:" + r"\some-repo" + "\n"
    target.write_text(legacy, encoding="utf-8")
    out = check(_edit_payload(str(target), "some-repo", "some-repo (renamed note)"))
    assert out is None


def test_edit_introducing_a_new_citation_is_advisory(repo_root: Path) -> None:
    target = repo_root / "coordinator" / "skills" / "doc.md"
    target.parent.mkdir(parents=True)
    target.write_text("clean file\n", encoding="utf-8")
    new_line = "\nnew: " + "/Users/" + "realperson" + "/x\n"
    out = check(_edit_payload(str(target), "clean file\n", "clean file\n" + new_line))
    assert out is not None
    assert "permissionDecision" not in out["hookSpecificOutput"]
    assert "additionalContext" in out["hookSpecificOutput"]


def test_loud_tier_message_names_the_matched_citation(repo_root: Path) -> None:
    target = repo_root / "coordinator" / "skills" / "doc.md"
    target.parent.mkdir(parents=True)
    offending = "the repo lives at " + "X:" + r"\example-game-workbench-repo"
    out = check(_write_payload(str(target), offending))
    assert out is not None
    reason = out["hookSpecificOutput"]["additionalContext"]
    assert "drive-letter" in reason
    assert r"C:\example-game-workbench-repo" in reason


def test_quiet_tier_message_names_the_matched_citation(tmp_target: str) -> None:
    offending = "the repo lives at " + "X:" + r"\example-game-workbench-repo"
    out = check(_write_payload(tmp_target, offending))
    assert out is not None
    reason = out["hookSpecificOutput"]["additionalContext"]
    assert "drive-letter" in reason
    assert r"C:\example-game-workbench-repo" in reason


def test_advisory_names_the_written_file_in_the_runnable_fixer_command(repo_root: Path) -> None:
    target = repo_root / "coordinator" / "skills" / "doc.md"
    target.parent.mkdir(parents=True)
    offending = "the repo lives at " + "X:" + r"\example-game-workbench-repo"
    out = check(_write_payload(str(target), offending))
    assert out is not None
    reason = out["hookSpecificOutput"]["additionalContext"]
    assert "fix-concrete-path-citations" in reason
    assert f"--apply {target}" in reason
    assert "abs-path-ok:" in reason


def test_advisory_names_settings_home_key_and_registry_forms_never_bare_reason(
    repo_root: Path,
) -> None:
    target = repo_root / "pkg" / "mod.py"
    target.parent.mkdir(parents=True)
    out = check(_write_payload(str(target), "ROOT = '" + "D:" + r"\cache\runs'"))
    assert out is not None
    hook = out["hookSpecificOutput"]
    reason = hook["additionalContext"]
    assert reason.index("machine-local get paths.cache_root") < reason.index("--apply")
    assert "settings-home-key-resolution.md" in reason
    assert "abs-path-ok: key=paths.cache_root" in reason and "carve-out=<id>" in reason
    assert "abs-path-ok: <reason>" not in reason
    assert "permissionDecision" not in hook


_DRIVE = "D"
_ROOT_CASES = [
    ('CACHE = "{d}:/likeness/cache"', "paths.cache_root"),
    ('OUT = "{d}:/runs/out"', "paths.run_output_root"),
    ('TMP = "{d}:/scratch"', "paths.scratch_root"),
    ('ROOT = "{d}:/likeness"', "paths.data_root"),
]


@pytest.mark.parametrize("relpath", ["pkg/mod.py", "tests/test_x.py", "launch/run.ps1"])
@pytest.mark.parametrize("template,key", _ROOT_CASES)
def test_advisory_names_key_for_root_class(
    repo_root: Path, relpath: str, template: str, key: str
) -> None:
    target = repo_root / relpath
    target.parent.mkdir(parents=True)
    out = check(_write_payload(str(target), template.format(d=_DRIVE)))
    assert out is not None
    hook = out["hookSpecificOutput"]
    assert f"machine-local get {key}" in hook["additionalContext"]
    assert "permissionDecision" not in hook


@pytest.mark.parametrize("relpath", ["pkg/mod.py", "tests/test_x.py", "launch/run.ps1"])
def test_bare_reason_tag_without_carve_out_still_advises(repo_root: Path, relpath: str) -> None:
    target = repo_root / relpath
    target.parent.mkdir(parents=True)
    line = 'CACHE = "' + _DRIVE + ':/likeness/cache"  # abs-path-ok: local only'
    out = check(_write_payload(str(target), line))
    assert out is not None
    assert "machine-local get paths.cache_root" in out["hookSpecificOutput"]["additionalContext"]


def test_listed_carve_out_in_target_repo_silences_the_advisory(repo_root: Path) -> None:
    target = repo_root / "pkg" / "mod.py"
    target.parent.mkdir(parents=True)
    line = "ROOT = '" + "D:" + r"\cache\runs'  # abs-path-ok: carve-out=fx"
    assert check(_write_payload(str(target), line)) is not None
    (repo_root / ".abs-path-carve-outs.toml").write_text(
        '[[carve_out]]\nid = "fx"\nreason = "fixture"\npaths = ["pkg/mod.py"]\n',
        encoding="utf-8",
    )
    assert check(_write_payload(str(target), line)) is None


def test_class_is_advisory_and_no_path_returns_permission_decision(repo_root: Path, tmp_target: str) -> None:
    assert CLASS == "advisory"

    loud_target = repo_root / "coordinator" / "skills" / "doc.md"
    loud_target.parent.mkdir(parents=True)
    offending = "the repo lives at " + "X:" + r"\example-game-workbench-repo"
    loud_out = check(_write_payload(str(loud_target), offending, session_id="class-loud-session"))
    assert loud_out is not None
    assert "permissionDecision" not in loud_out["hookSpecificOutput"]
    assert "permissionDecisionReason" not in loud_out["hookSpecificOutput"]

    quiet_out = check(_write_payload(tmp_target, offending, session_id=_sid()))
    assert quiet_out is not None
    assert "permissionDecision" not in quiet_out["hookSpecificOutput"]
    assert "permissionDecisionReason" not in quiet_out["hookSpecificOutput"]


def test_non_guarded_tool_is_allowed() -> None:
    assert check({"tool_name": "Bash", "tool_input": {"command": "ls"}}) is None


def test_missing_target_is_allowed() -> None:
    assert check({"tool_name": "Write", "tool_input": {"content": "C:\\foo"}}) is None


# --- general-work sessions: box-wide citations outside tracked repos ---------

_HOME = "/Use" + "rs/jdoe42"
_HOME_CITE = f"see {_HOME}/errands/notes.md for details"
_FOREIGN_HOME_CITE = f"see {_HOME}/foreignrepo/src/a.py for details"
_DRIVE_CITE = "see " + "X:" + r"\errands\notes.txt" + " for details"
_FOREIGN_DRIVE_CITE = "see " + "X:" + r"\foreignrepo\a.txt" + " for details"
_MIXED_CITE = "see " + "X:" + r"\errands/notes.txt" + " for details"


@pytest.fixture()
def general_work(monkeypatch, tmp_path: Path):
    from coordinator_core.session import general_work_scope as gws

    root = tmp_path / "general-work"
    root.mkdir()
    monkeypatch.setattr(gws, "general_work_root", lambda: str(root))

    def fake_foreign(path: str, root=None):
        return "/fake/checkout" if "foreignrepo" in path else None

    monkeypatch.setattr(gws, "foreign_checkout", fake_foreign)
    return root


def _gw_payload(target: Path, content: str, cwd: Path) -> dict:
    p = _write_payload(str(target), content)
    p["cwd"] = str(cwd)
    return p


@pytest.mark.parametrize("cite", [_HOME_CITE, _DRIVE_CITE])
def test_general_work_session_citing_outside_checkout_is_not_warned(
    general_work: Path, tmp_path: Path, cite: str
) -> None:
    target = tmp_path / "elsewhere" / "doc.md"
    assert check(_gw_payload(target, cite, general_work)) is None


@pytest.mark.parametrize("cite", [_FOREIGN_HOME_CITE, _FOREIGN_DRIVE_CITE])
def test_general_work_session_citing_into_foreign_checkout_still_warns(
    general_work: Path, tmp_path: Path, cite: str
) -> None:
    target = tmp_path / "elsewhere" / "doc.md"
    assert check(_gw_payload(target, cite, general_work)) is not None


def test_general_work_session_mixed_separators_still_warns(general_work: Path, tmp_path: Path) -> None:
    target = tmp_path / "elsewhere" / "doc.md"
    assert check(_gw_payload(target, _MIXED_CITE, general_work)) is not None


def test_general_work_session_writing_into_foreign_checkout_still_warns(
    general_work: Path, tmp_path: Path
) -> None:
    target = tmp_path / "foreignrepo" / "doc.md"
    assert check(_gw_payload(target, _HOME_CITE, general_work)) is not None


def test_non_general_work_session_still_warns(general_work: Path, tmp_path: Path) -> None:
    target = tmp_path / "elsewhere" / "doc.md"
    other_cwd = tmp_path / "other"
    other_cwd.mkdir()
    assert check(_gw_payload(target, _HOME_CITE, other_cwd)) is not None
