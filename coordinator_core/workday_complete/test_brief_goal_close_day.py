"""
coordinator_core.workday_complete.test_brief_goal_close_day — conformance
suite for the C4 day-goal close-out wiring into the `workday-complete-
assemble` computed-skill engine (`jp_day_goal_closeout` + `d_goal_close_day`).

Scope (docs/plans/2026-07-25-day-goal-close-out-lifecycle.md § C4): the
judgment point + its gated directive are emitted ONLY when C2's
`collect_open_day_goals` reports at least one open row (today or stale),
absent otherwise; the directive never fires on an unresolved judgment
point (halt contract, per `workday_complete.apply`); and
`workday-complete-apply` resolves the new `goal-close-day` CLI name through
`_CLI_DISPATCH` without raising `UnrecognizedDirective` (AC10).

Run scoped only:
    python3 -m pytest coordinator_core/workday_complete/test_brief_goal_close_day.py -q
Spec backlink: pln-day-scoped-goal-close-out-life-69a25c § C4
"""

from __future__ import annotations

import subprocess
import types
from datetime import datetime
from pathlib import Path

from coordinator_core.workday_complete import apply as wc_apply
from coordinator_core.testing import git_setup
from coordinator_core.workday_complete import brief as wc_brief

import pytest

from coordinator_core.win_portability import no_console_creationflags

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]

_EMPTY = {"today": [], "stale": [], "unreadable_error": None}


def _run_git(args: list[str], cwd: Path) -> None:
    git_setup.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True, **no_console_creationflags())


def _init_real_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _run_git(["init", "-q"], cwd=repo)
    _run_git(["config", "user.email", "test@example.com"], cwd=repo)
    _run_git(["config", "user.name", "Test"], cwd=repo)
    (repo / "README.md").write_text("placeholder\n")
    _run_git(["add", "README.md"], cwd=repo)
    _run_git(["commit", "-q", "-m", "init"], cwd=repo)
    return repo.resolve()


def _rows(*, today: list[dict] | None = None, stale: list[dict] | None = None) -> dict:
    return {"today": today or [], "stale": stale or [], "unreadable_error": None}


def _row(goal_id: str, text: str = "some priority") -> dict:
    return {"goal_id": goal_id, "text": text}


def _stub_operator_config(monkeypatch) -> None:
    # Pins the concluding period mode: before 15:00 local the clock selects
    # catch-up, which drops jp_day_goal_closeout.
    monkeypatch.setattr(wc_brief, "_compute_backfill_scan", lambda: (wc_brief.GapScan(), ""))
    monkeypatch.setattr(wc_brief, "local_now", lambda: datetime(2026, 10, 22, 16, 0))
    monkeypatch.setattr(
        wc_brief,
        "resolve_operator_config",
        lambda env=None: {
            "settings_home": "",
            "agent_klabauter_bin": "",
            "agent_klabauter_root": "",
            "content_root": "",
        },
    )


def test_judgment_point_and_directive_absent_when_no_open_day_rows(monkeypatch):
    _stub_operator_config(monkeypatch)
    monkeypatch.setattr(wc_brief, "_compute_open_day_goals", lambda: _EMPTY)
    exit_code, envelope = wc_brief.brief(decisions={})
    assert exit_code == 0
    jp_ids = {jp["id"] for jp in envelope["judgment_points"]}
    directive_ids = {d["id"] for d in envelope["directives"]}
    assert "jp_day_goal_closeout" not in jp_ids
    assert "d_goal_close_day" not in directive_ids


def test_judgment_point_and_directive_present_when_only_today_rows_open(monkeypatch):
    _stub_operator_config(monkeypatch)
    monkeypatch.setattr(
        wc_brief, "_compute_open_day_goals", lambda: _rows(today=[_row("today-1")])
    )
    exit_code, envelope = wc_brief.brief(decisions={})
    assert exit_code == 0
    jp_ids = {jp["id"] for jp in envelope["judgment_points"]}
    directive_ids = {d["id"] for d in envelope["directives"]}
    assert "jp_day_goal_closeout" in jp_ids
    assert "d_goal_close_day" in directive_ids


def test_judgment_point_and_directive_present_when_only_stale_rows_open(monkeypatch):
    _stub_operator_config(monkeypatch)
    monkeypatch.setattr(
        wc_brief, "_compute_open_day_goals", lambda: _rows(stale=[_row("stale-1")])
    )
    exit_code, envelope = wc_brief.brief(decisions={})
    assert exit_code == 0
    jp_ids = {jp["id"] for jp in envelope["judgment_points"]}
    directive_ids = {d["id"] for d in envelope["directives"]}
    assert "jp_day_goal_closeout" in jp_ids
    assert "d_goal_close_day" in directive_ids


def test_judgment_point_question_and_evidence_present_today_and_stale_distinctly(monkeypatch):
    _stub_operator_config(monkeypatch)
    open_day_goals = _rows(
        today=[_row("today-1", "ship the thing")],
        stale=[_row("stale-1", "an older priority")],
    )
    monkeypatch.setattr(wc_brief, "_compute_open_day_goals", lambda: open_day_goals)
    exit_code, envelope = wc_brief.brief(decisions={})
    assert exit_code == 0
    [jp] = [j for j in envelope["judgment_points"] if j["id"] == "jp_day_goal_closeout"]
    assert "1 day goal(s) due today" in jp["question"]
    assert "1 stale day goal(s)" in jp["question"]
    assert "today-1" in jp["evidence"]
    assert "stale-1" in jp["evidence"]
    assert jp["recommendation"] is None
    assert {d["value"] for d in jp["dispositions"]} == {"record", "skip"}


def test_evidence_previews_stale_goals_with_more_tail_and_source_line():
    stale = [_row(f"stale-{i}", "x" * 200) for i in range(40)]
    jp = wc_brief._build_day_goal_closeout_judgment_point(_rows(stale=stale))
    n = wc_brief._GOAL_PREVIEW_LIMIT
    assert f"+{40 - n} more" in jp["evidence"]
    assert f"stale-{n - 1}:" in jp["evidence"]
    assert f"stale-{n}:" not in jp["evidence"]
    assert "x" * 81 not in jp["evidence"]
    assert "source: goal.close_day (open day goals, today and stale)" in jp["evidence"]
    assert "top-level key decisions['day_goal_closeout']" in jp["question"]
    assert "done|lapsed|dropped" in jp["question"]
    assert "lapsed means expired with no decision" in jp["question"]


def test_evidence_lists_every_goal_id_of_a_small_fixture():
    jp = wc_brief._build_day_goal_closeout_judgment_point(
        _rows(today=[_row("a-1")], stale=[_row("b-2"), _row("c-3")])
    )
    for gid in ("a-1", "b-2", "c-3"):
        assert gid in jp["evidence"]
    assert "more" not in jp["evidence"]


def test_directive_carries_depends_on_and_decisions_are_threaded_into_args(monkeypatch):
    _stub_operator_config(monkeypatch)
    monkeypatch.setattr(
        wc_brief, "_compute_open_day_goals", lambda: _rows(today=[_row("today-1")])
    )
    decisions = {"day_goal_closeout": {"today-1": "done"}}
    exit_code, envelope = wc_brief.brief(decisions=decisions)
    assert exit_code == 0
    [directive] = [d for d in envelope["directives"] if d["id"] == "d_goal_close_day"]
    assert directive["cli"] == "goal-close-day"
    assert directive["depends_on"] == "jp_day_goal_closeout"
    assert directive["args"] == ["--decisions", '{"today-1": "done"}']


def test_directive_blocked_when_judgment_point_unresolved():
    jp = wc_brief._build_day_goal_closeout_judgment_point(_rows(today=[_row("today-1")]))
    directive = {
        "id": "d_goal_close_day",
        "cli": "goal-close-day",
        "args": [],
        "depends_on": "jp_day_goal_closeout",
        "already_satisfied": False,
    }
    jp_by_id = wc_apply._judgment_points_by_id([jp])
    assert wc_apply._directive_gate_open(directive, jp_by_id, {}) is False


def test_directive_fires_once_judgment_point_resolves_to_record():
    jp = wc_brief._build_day_goal_closeout_judgment_point(_rows(today=[_row("today-1")]))
    directive = {
        "id": "d_goal_close_day",
        "cli": "goal-close-day",
        "args": [],
        "depends_on": "jp_day_goal_closeout",
        "already_satisfied": False,
    }
    jp_by_id = wc_apply._judgment_points_by_id([jp])
    decisions = {"jp_day_goal_closeout": {"disposition": "record"}}
    assert wc_apply._directive_gate_open(directive, jp_by_id, decisions) is True


def test_directive_stays_blocked_when_judgment_point_resolves_to_skip():
    jp = wc_brief._build_day_goal_closeout_judgment_point(_rows(today=[_row("today-1")]))
    directive = {
        "id": "d_goal_close_day",
        "cli": "goal-close-day",
        "args": [],
        "depends_on": "jp_day_goal_closeout",
        "already_satisfied": False,
    }
    jp_by_id = wc_apply._judgment_points_by_id([jp])
    decisions = {"jp_day_goal_closeout": {"disposition": "skip"}}
    assert wc_apply._directive_gate_open(directive, jp_by_id, decisions) is False


# ---------------------------------------------------------------------------
# AC10 — workday-complete-apply resolves goal-close-day through _CLI_DISPATCH
# without raising UnrecognizedDirective.
# ---------------------------------------------------------------------------


def test_goal_close_day_is_a_consumes_manifest_member():
    assert "goal-close-day" in wc_brief.CONSUMES_MANIFEST


def test_apply_resolves_goal_close_day_cli_without_raising():
    resolved = wc_apply._resolve_cli("goal-close-day")
    assert resolved.name == "goal-close-day.py"
    assert resolved.is_file()


def test_resolve_repo_common_dir_for_ceremony_returns_git_common_dir(tmp_path):
    repo = _init_real_repo(tmp_path)
    common_dir = wc_brief._resolve_repo_common_dir_for_ceremony(start=repo)
    assert common_dir is not None
    assert Path(common_dir).resolve() == (repo / ".git").resolve()


def test_compute_open_day_goals_resolves_context_at_main_worktree_root(
    tmp_path, monkeypatch
):
    repo = _init_real_repo(tmp_path)
    monkeypatch.chdir(repo)

    captured_roots: list[Path] = []

    def _spy_resolve_context(repo_root):
        captured_roots.append(Path(repo_root).resolve())
        return types.SimpleNamespace(
            central_state_root=tmp_path / "state", repo_name="test-org/test-repo"
        )

    monkeypatch.setattr(wc_brief, "resolve_context", _spy_resolve_context)
    monkeypatch.setattr(wc_brief, "collect_open_day_goals", lambda *a, **k: dict(_EMPTY))

    result = wc_brief._compute_open_day_goals()

    assert result == _EMPTY
    assert captured_roots == [repo]


def test_compute_open_day_goals_scopes_to_main_worktree_from_linked_worktree(
    tmp_path, monkeypatch
):
    repo = _init_real_repo(tmp_path)
    linked = tmp_path / "linked-worktree"
    _run_git(["worktree", "add", str(linked), "-b", "linked-branch"], cwd=repo)
    linked = linked.resolve()

    monkeypatch.chdir(linked)

    captured_roots: list[Path] = []

    def _spy_resolve_context(repo_root):
        captured_roots.append(Path(repo_root).resolve())
        return types.SimpleNamespace(
            central_state_root=tmp_path / "state", repo_name="test-org/test-repo"
        )

    monkeypatch.setattr(wc_brief, "resolve_context", _spy_resolve_context)
    monkeypatch.setattr(wc_brief, "collect_open_day_goals", lambda *a, **k: dict(_EMPTY))

    result = wc_brief._compute_open_day_goals()

    assert result == _EMPTY
    assert captured_roots == [repo], (
        f"must resolve context at the MAIN worktree root {repo}, not the "
        f"linked worktree {linked}; got {captured_roots}"
    )
    assert captured_roots[0] != linked
