"""
coordinator_core.hooks.tests.test_context_pressure_precompact — tests for the
`## Active Workflow Runs` state-snapshot section
(`_build_workflow_runs_section`/`_render_resume_call`) added to carry a
persisted `Workflow` run-id capture across a `/compact` that killed the
background run's own session state.

Spec backlink: state/cross-repo/inbox/2026-09-25-coordinator-content-repo-em-mise-workflow-run-id-across-compaction.md
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from coordinator_core.hooks import context_pressure_precompact as cpp  # noqa: E402
from coordinator_core.testing import git_setup
from coordinator_core.session_hub_path import session_dir_for  # noqa: E402
from coordinator_core.temp_layout import managed_tempdir  # noqa: E402
from coordinator_core.win_portability import no_console_creationflags  # noqa: E402


SESSION = "test-session-precompact-wf"


def _write_record(tmp_path, session_id, task_id, **overrides):
    record = {
        "run_id": "wf_abc123",
        "scriptPath": "docs/plans/some-plan.workflow.mjs",  # abs-path-ok: fixture value, not a real repo path
        "args": [],
        "fired_at": 1234567890,
        "session_id": session_id,
    }
    record.update(overrides)
    from coordinator_core import launch_records

    path = Path(launch_records.record_path(str(tmp_path), session_id, task_id))
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# _render_resume_call
# ---------------------------------------------------------------------------


def test_render_resume_call_with_script_path_and_args():
    call = cpp._render_resume_call(
        {"run_id": "wf_abc123", "scriptPath": "some/plan.workflow.mjs", "args": ["--foo"]}
    )
    assert call == 'Workflow({scriptPath: "some/plan.workflow.mjs", args: ["--foo"], resumeFromRunId: "wf_abc123"})'


def test_render_resume_call_without_args():
    call = cpp._render_resume_call({"run_id": "wf_abc123", "scriptPath": "some/plan.workflow.mjs", "args": []})
    assert call == 'Workflow({scriptPath: "some/plan.workflow.mjs", resumeFromRunId: "wf_abc123"})'


def test_render_resume_call_missing_script_path_names_the_gap():
    call = cpp._render_resume_call({"run_id": "wf_abc123", "scriptPath": None, "args": None})
    assert "wf_abc123" in call
    assert "unknown" in call


def test_render_resume_call_missing_run_id_is_empty():
    assert cpp._render_resume_call({"run_id": None, "scriptPath": "some/plan.workflow.mjs"}) == ""


def test_render_resume_call_escapes_embedded_quote_in_script_path():
    """A scriptPath carrying a literal double quote must not close the
    rendered string early and splice text into the snapshot -- json.dumps
    escapes it in place rather than breaking out (Review: code-reviewer slice
    C, P2)."""
    call = cpp._render_resume_call(
        {"run_id": "wf_abc123", "scriptPath": 'evil"}); FAKE_INJECT', "args": None}
    )
    assert call == 'Workflow({scriptPath: "evil\\"}); FAKE_INJECT", resumeFromRunId: "wf_abc123"})'


def test_render_resume_call_rejects_newline_in_script_path():
    """A newline in scriptPath could inject a fake fresh line (e.g. a forged
    `## ` heading) into the one-line-per-entry state snapshot even through
    json.dumps' escaping -- rejected outright rather than rendered."""
    call = cpp._render_resume_call(
        {"run_id": "wf_abc123", "scriptPath": "a/b.mjs\n## FAKE HEADER", "args": None}
    )
    assert "unknown" in call
    assert "\n" not in call


def test_render_resume_call_rejects_control_char_in_run_id():
    call = cpp._render_resume_call({"run_id": "wf_abc\n123", "scriptPath": "a/b.mjs"})
    assert call == ""


# ---------------------------------------------------------------------------
# _build_workflow_runs_section
# ---------------------------------------------------------------------------


def test_build_workflow_runs_section_renders_persisted_record(tmp_path):
    _write_record(tmp_path, SESSION, "task-1")

    lines = cpp._build_workflow_runs_section(str(tmp_path), SESSION)

    assert "## Active Workflow Runs" in lines
    joined = "\n".join(lines)
    assert "wf_abc123" in joined
    assert "resume: Workflow({scriptPath:" in joined


def test_build_workflow_runs_section_none_when_no_records(tmp_path):
    lines = cpp._build_workflow_runs_section(str(tmp_path), SESSION)
    assert lines == ["", "## Active Workflow Runs", "(none)"]


def test_build_workflow_runs_section_ignores_other_sessions(tmp_path):
    _write_record(tmp_path, "some-other-session", "task-1")

    lines = cpp._build_workflow_runs_section(str(tmp_path), SESSION)

    assert lines == ["", "## Active Workflow Runs", "(none)"]


def test_build_workflow_runs_section_skips_malformed_record(tmp_path):
    from coordinator_core import launch_records

    path = Path(launch_records.record_path(str(tmp_path), SESSION, "task-bad"))
    path.write_text("not json", encoding="utf-8")

    lines = cpp._build_workflow_runs_section(str(tmp_path), SESSION)

    assert lines == ["", "## Active Workflow Runs", "(none)"]


def test_build_workflow_runs_section_no_session_id_is_none(tmp_path):
    lines = cpp._build_workflow_runs_section(str(tmp_path), "")
    assert lines == ["", "## Active Workflow Runs", "(none)"]


# ---------------------------------------------------------------------------
# run() end-to-end: the state snapshot carries the section.
# ---------------------------------------------------------------------------


def test_run_carries_active_workflow_run_into_state_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    _write_record(tmp_path, SESSION, "task-1")

    raw = json.dumps({"session_id": SESSION, "transcript_path": ""})
    cpp.run(raw)

    state_path = managed_tempdir() / f"compaction-state-{SESSION}.md"
    assert state_path.is_file()
    content = state_path.read_text(encoding="utf-8")
    assert "## Active Workflow Runs" in content
    assert "wf_abc123" in content
    assert "resume: Workflow({scriptPath:" in content


def test_run_never_raises_when_workflow_run_record_is_corrupt(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    from coordinator_core import launch_records

    bad = Path(launch_records.record_path(str(tmp_path), SESSION, "task-x"))
    bad.write_text("{not valid json", encoding="utf-8")

    raw = json.dumps({"session_id": SESSION, "transcript_path": ""})
    cpp.run(raw)  # must not raise

    state_path = managed_tempdir() / f"compaction-state-{SESSION}.md"
    assert state_path.is_file()


# ---------------------------------------------------------------------------
# _build_git_section: zero-spawn reads of branch, log and staged paths. The
# real-repo read lives in test_context_pressure_precompact_spawns.py.
# ---------------------------------------------------------------------------


def test_build_git_section_outside_repo(tmp_path):
    assert cpp._build_git_section(str(tmp_path)) == [
        "", "## Git State", "(not a git repository)",
    ]


# ---------------------------------------------------------------------------
# Compaction steering: run() returns the summarizer instructions.
# ---------------------------------------------------------------------------


def _git(repo, *args):
    return git_setup.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True, **no_console_creationflags())


def _session_repo(tmp_path, sid, *, notes=None, turns=0):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    sdir = session_dir_for(repo / ".git", sid)
    sdir.mkdir(parents=True)
    (sdir / "baton.json").write_text(
        json.dumps({"session_id": sid, "carry_forward": notes or []}), encoding="utf-8"
    )
    if turns:
        (sdir / "pm_turns.jsonl").write_text(
            "".join(json.dumps({"turn": i, "prompt": f"p{i}"}) + "\n" for i in range(turns)),
            encoding="utf-8",
        )
    return repo, sdir


def _within_caps(text):
    return (len(text.encode("utf-8")) < 200
            and len(text.splitlines()) == cpp.STEERING_MAX_LINES)


@pytest.fixture
def short_hub(monkeypatch):
    """Session journal dir short enough for the pointer to fit the cap; yields the expected line."""
    from coordinator_core.session_baton import store

    hub = Path("hub")
    monkeypatch.setattr(store, "baton_dir", lambda sid, cwd=None: hub / sid if sid else None)
    return f"PM turns: {hub / SESSION / 'pm_turns.jsonl'}"


def test_steering_points_at_journal_path_and_inlines_no_notes(tmp_path, short_hub):
    repo, _ = _session_repo(tmp_path, SESSION, notes=["next: wire the shim"], turns=3)

    text = cpp.build_steering(SESSION, str(repo))

    assert text == short_hub
    assert "wire the shim" not in text and "Compaction steering" not in text
    assert _within_caps(text)


def test_steering_names_the_path_before_the_journal_exists(tmp_path, short_hub):
    repo, _ = _session_repo(tmp_path, SESSION)
    assert cpp.build_steering(SESSION, str(repo)) == short_hub


def test_steering_never_pastes_typed_instructions(tmp_path):
    repo, _ = _session_repo(tmp_path, SESSION)
    text = cpp.build_steering(SESSION, str(repo), typed="focus on the parser " * 40)
    assert "parser" not in text and _within_caps(text)


def test_static_pointer_holds_the_caps():
    assert cpp.STEERING_MAX_LINES == 1 and cpp.STEERING_MAX_BYTES < 200
    assert "pm_turns.jsonl" in cpp._STEERING_RULES
    assert _within_caps(cpp._STEERING_RULES)


def test_oversize_path_falls_back_to_static_pointer(tmp_path):
    (tmp_path / ("d" * 150)).mkdir()
    repo, _ = _session_repo(tmp_path / ("d" * 150), SESSION)
    assert cpp.build_steering(SESSION, str(repo)) == cpp._STEERING_RULES


def test_steering_falls_back_to_static_pointer_without_session_dir(tmp_path):
    assert cpp.build_steering(SESSION, str(tmp_path)) == cpp._STEERING_RULES


def _log_injection(tmp_path, monkeypatch, sid, age_s, action="injected", run_id="run-77"):
    from datetime import datetime, timedelta, timezone

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    from coordinator_core.idle_compact.contract import injection_log_path

    path = injection_log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    ts = (datetime.now(timezone.utc) - timedelta(seconds=age_s)).isoformat()
    path.write_text(json.dumps({"ts": ts, "run_id": run_id, "session_id": sid, "pid": 1,
                                "action": action, "reason": "r"}) + "\n", encoding="utf-8")


@pytest.mark.parametrize("age_s,action,sid", [
    (5, "injected", SESSION), (3600, "injected", SESSION), (5, "skipped", SESSION),
    (5, "injected", "other-session"),
])
def test_steering_stays_one_pointer_line_whatever_the_idle_injection(
        tmp_path, monkeypatch, short_hub, age_s, action, sid):
    _log_injection(tmp_path, monkeypatch, sid, age_s, action=action)
    repo, _ = _session_repo(tmp_path, SESSION)
    text = cpp.build_steering(SESSION, str(repo), typed="focus " * 60)
    assert text == short_hub
    assert "run-77" not in text and _within_caps(text)


def test_steering_survives_corrupt_baton(tmp_path, short_hub):
    repo, sdir = _session_repo(tmp_path, SESSION)
    (sdir / "baton.json").write_text("{nope", encoding="utf-8")
    assert cpp.build_steering(SESSION, str(repo)) == short_hub


@pytest.mark.parametrize("raw", ["", "not json", "[]", json.dumps({"session_id": "../x"})])
def test_run_returns_static_pointer_on_unusable_payload(raw):
    assert cpp.run(raw) == cpp._STEERING_RULES


def test_run_returns_journal_steering(tmp_path, monkeypatch, short_hub):
    repo, _ = _session_repo(tmp_path, SESSION, turns=1)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.chdir(repo)

    text = cpp.run(json.dumps({"session_id": SESSION, "trigger": "auto"}))

    assert text == short_hub
    assert (managed_tempdir() / f"compaction-occurred-{SESSION}").is_file()


_TURN20_FIXTURE = Path(__file__).parent / "fixtures" / "pm_turns_two_directives.jsonl"


def _turn20_session(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    repo, sdir = _session_repo(tmp_path, SESSION)
    (sdir / "pm_turns.jsonl").write_bytes(_TURN20_FIXTURE.read_bytes())
    return repo, sdir


def test_steering_inlines_no_unmapped_directive_lines(tmp_path, monkeypatch):
    repo, _ = _turn20_session(tmp_path, monkeypatch)

    text = cpp.build_steering(SESSION, str(repo))

    assert "UNMAPPED" not in text and "pm_turns.jsonl" in text
    assert _within_caps(text)


def test_snapshot_pastes_no_open_directives(tmp_path, monkeypatch):
    repo, _ = _turn20_session(tmp_path, monkeypatch)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    cpp.run(json.dumps({"session_id": SESSION, "cwd": str(repo)}))

    snap = (managed_tempdir() / f"compaction-state-{SESSION}.md").read_text(encoding="utf-8")
    assert "## Git State" in snap
    assert "## Open PM directives" not in snap and "UNMAPPED PM directive" not in snap


def test_handoffs_section_names_the_newest_handoffs_in_month_folders(tmp_path):
    for rel in ("2026-10-01-old.md", *(f"2026-12/2026-12-0{d}-x.md" for d in range(1, 6))):
        (tmp_path / "handoffs" / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "handoffs" / rel).write_text("x", encoding="utf-8")
    lines = cpp._build_handoffs_section(str(tmp_path))
    assert [Path(line).name for line in lines[2:]] == [f"2026-12-0{d}-x.md" for d in (5, 4, 3, 2, 1)]
