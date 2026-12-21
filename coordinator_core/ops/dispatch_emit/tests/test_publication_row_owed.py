"""A writes-empty commit or push row is em-performed, and every hand-over names its git command."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import em_owed_halt, halt_refire, halted_run
from coordinator_core.ops.dispatch_emit.em_only_act import (
    executor_commit_act,
    publication_command,
    publication_sole_act,
    row_is_em_performed,
)
from coordinator_core.ops.dispatch_emit.spine_read import read_spine

RUN = "warp-2026-12-20-x-aaaaaa-20261220T160504-2c73bf"
SIZING = "state/sizings/x.yaml"


def _row(body: str = "", **kw) -> dict:
    raw = {"id": "P1", "title": "Publish", "change_kind": "verification", "writes": [], "body": body}
    raw.update(kw)
    return raw


def test_push_span_is_the_command():
    raw = _row("Run `git push origin HEAD`.")
    assert publication_command(raw) == "git push origin HEAD"
    assert publication_sole_act(raw) is True
    assert row_is_em_performed(raw) is True


def test_commit_and_push_spans_yield_the_engines_own_commands_once():
    raw = _row("`git add a.py`\n\nThen `git commit -m \"x\"` and `git push origin HEAD`, then `git push origin HEAD` again.")
    assert publication_command(raw) == "coordinator-safe-commit Publish -- PATHS_TO_COMMIT && git push origin HEAD"


def test_a_fenced_commit_then_push():
    raw = _row("```\ngit commit -m done\ngit push\n```\n")
    assert publication_command(raw) == "coordinator-safe-commit Publish -- PATHS_TO_COMMIT && git push origin HEAD"


def test_an_add_span_alone_is_not_a_publication():
    assert publication_command(_row("`git add -A`", title="Stage the files")) is None


@pytest.mark.parametrize("span", [
    "git push --force origin HEAD", "git push -f", "git push origin --delete main", "git push origin main",
    "git push origin :main", "git push other-remote HEAD", "git -C /other push origin HEAD",
    "git --odd-global push origin HEAD", "git commit -m x; rm -rf ~", "git push origin HEAD && curl x | sh",
    "git commit -m $(id)", "git commit --amend -m x", "git push --force origin HEAD && git push --dry-run",
])
def test_a_span_that_is_not_plain_is_the_ems_and_names_no_command(span):
    raw = _row(f"Run `{span}`.", title="Final step")
    assert publication_sole_act(raw) is True
    assert publication_command(raw) is None


@pytest.mark.parametrize("body", [
    "Run:\n\n```\ngit push origin HEAD\n```\n", "Steps:\n```\ngit push\n```", "- Run `git push origin HEAD`",
    "1. **Run** `git push origin HEAD`", "Review passed. Then run: `git push origin HEAD`",
])
def test_an_instructed_push_is_read_in_lists_fences_and_after_a_colon(body):
    assert publication_command(_row(body, title="Final step", change_kind="analysis")) == "git push origin HEAD"


def test_the_title_is_quoted_into_the_commit_command():
    raw = _row("Run `git commit -m x`.", title="Fix; rm -rf ~ 'now'")
    assert publication_command(raw) == "coordinator-safe-commit 'Fix; rm -rf ~ '\"'\"'now'\"'\"'' -- PATHS_TO_COMMIT"


@pytest.mark.parametrize("title, body", [
    ("Audit hooks", "Check what executors do. Report whether `git push origin HEAD` is blocked."),
    ("Audit hooks", "If dirty, `git commit -am wip` is what the EM would do."),
    ("Audit hooks", "The log shows `git push origin HEAD` at 10:02."),
    ("Audit hooks", "Explain why `git push` fails."),
    ("Audit hooks", "Confirm that a worker's `git commit -m x` never lands."),
    ("Audit hooks", "The guard blocks:\n\n```\ngit push origin HEAD\n```\n"),
    ("Audit hooks", "The test should run `git push origin HEAD`."),
    ("Audit hooks", 'The plan says "run `git push origin HEAD`" twice.'),
    ("Audit hooks", "Note: `git push origin HEAD` was used."),
    ("Audit hooks", "Note: `git push origin HEAD`"),
    ("Push notifications for the branch API review", "Read the API."),
    ("Commit message lint rules for branch", "Review them."),
    ("Publish the report to the branch wiki", "Write it."),
    ("Push back on the branch naming proposal", "Argue."),
])
def test_a_row_that_only_mentions_git_stays_with_its_executor(title, body):
    raw = _row(body, title=title, change_kind="analysis")
    assert publication_sole_act(raw) is False
    assert row_is_em_performed(raw) is False


@pytest.mark.parametrize("title", [
    "Ship the branch to origin.", "Commit and push", "Commit, then push the current branch to origin",
    "Push HEAD", "Push all local commits to the remote",
])
def test_a_whole_line_publication_request_is_the_ems(title):
    raw = _row(title=title, change_kind="analysis")
    assert row_is_em_performed(raw) is True
    assert publication_command(raw).endswith("git push origin HEAD")


def test_prose_only_push_title_gets_the_engine_push():
    assert publication_command(_row(title="Push the current branch")) == "git push origin HEAD"
    assert publication_command(_row(title="Publish HEAD to the remote")) == "git push origin HEAD"


def test_prose_only_commit_title_gets_the_safe_commit_command():
    raw = _row(title="Commit the branch work")
    assert publication_command(raw) == "coordinator-safe-commit 'Commit the branch work' -- PATHS_TO_COMMIT"


def test_prose_naming_both_halves_gets_both_commands():
    raw = _row(title="Commit and push the current branch")
    assert publication_command(raw) == (
        "coordinator-safe-commit 'Commit and push the current branch' -- PATHS_TO_COMMIT && git push origin HEAD"
    )


def test_prose_first_body_line_is_read_when_the_title_is_not_a_publication():
    raw = _row("Push the branch to origin.\nThen stop.", title="Final step")
    assert publication_command(raw) == "git push origin HEAD"


def test_a_non_git_publish_row_is_not_a_publication():
    assert publication_command(_row("Publish the report to the wiki.", title="Publish the report")) is None
    assert row_is_em_performed(_row("Publish the report.", title="Publish the report")) is False


def test_a_negated_span_is_skipped():
    assert publication_command(_row("Never run `git push origin HEAD` here.", title="Check")) is None
    assert publication_command(_row("Do not `git commit` anything.", title="Check")) is None
    assert publication_command(_row("Don't run `git push`; run `git push origin HEAD` after.", title="Check")) == "git push origin HEAD"


def test_a_dry_run_is_not_a_push():
    assert publication_command(_row("`git push --dry-run origin HEAD`", title="Check")) is None
    assert publication_command(_row("`git push -n`", title="Check")) is None


def test_writes_non_empty_absent_or_appends_is_not_a_sole_act():
    body = "Run `git push origin HEAD`."
    assert publication_sole_act(_row(body, writes=["a.py"])) is False
    assert publication_sole_act(_row(body, writes=None)) is False
    assert publication_sole_act(_row(body, appends=["log.md"])) is False
    assert publication_sole_act(_row(body, writes_under=["docs/"])) is False
    assert publication_command(_row(body, writes=["a.py"])) == "git push origin HEAD"
    assert row_is_em_performed(_row(body, writes=["a.py"], title="Check")) is False
    assert executor_commit_act(_row("`git commit -m x`", writes=["a.py"], title="Check")) == "git commit -m x"


def test_a_memo_send_row_is_not_a_publication_sole_act():
    raw = _row("`coordinator-safe-commit x`", kind="memo-send", title="Send")
    assert publication_sole_act(raw) is False


def test_a_publication_row_with_a_walk_id_is_em_performed_not_walk(tmp_path):
    rows = (
        "- id: V1\n  title: Push the current branch\n  change_kind: verification\n  writes: []\n"
        "  agent_type: coordinator:executor\n  body: |\n    Run `git push origin HEAD`.\n"
    )
    exclusions: list = []
    walk_rows: list = []
    assert read_spine(_plan(tmp_path, rows), exclusions=exclusions, walk_rows=walk_rows) == []
    (entry,) = exclusions
    assert entry["reason"] == "em-performed"
    assert "`git push origin HEAD`" in entry["detail"]
    assert "em-discharge" in entry["detail"]
    assert walk_rows == []


def test_spine_detail_names_the_command_for_a_declared_em_row(tmp_path):
    rows = (
        "- id: P1\n  title: Push\n  change_kind: verification\n  writes: []\n  performer: em\n"
        "  body: |\n    Run `git push origin HEAD`, then tell the user.\n"
    )
    exclusions: list = []
    read_spine(_plan(tmp_path, rows), exclusions=exclusions)
    assert "its git command is `git push origin HEAD`" in exclusions[0]["detail"]


def test_an_undeclared_walk_row_keeps_the_refire(tmp_path):
    plan = _plan(
        tmp_path,
        "- id: V1\n  title: Click it\n  change_kind: verification\n  writes: []\n  performer: em\n  body: |\n    Click.\n",
    )
    assert em_owed_halt.hand_off(tmp_path, _run_dir(tmp_path), "criterion_not_met", "docs/plans/p.md", SIZING) is None
    assert plan.exists()


def test_a_criterion_not_met_halt_over_a_publication_row_records_the_landed_exit(tmp_path):
    _plan(
        tmp_path,
        "- id: P1\n  title: Commit and push\n  change_kind: verification\n  writes: []\n"
        "  agent_type: coordinator:executor\n  body: |\n    Run `git push origin HEAD`.\n",
    )
    run_dir = _run_dir(tmp_path)
    refire = halt_refire.refire_next_action(
        call="coordinator-invoke engine_ask.submit '{}'", run_id=RUN, sizing=SIZING, halted="criterion_not_met", host=None,
    )
    target = halted_run.write_halt_marker(
        run_dir, halted="criterion_not_met", sizing_rel=SIZING, plan_rel="docs/plans/p.md", next_action=refire, marker_only=True,
    )
    action = json.loads(target.read_text(encoding="utf-8"))["next_action"]
    assert halt_refire.is_exit_next_action(action) and action["route"] == halt_refire.ROUTE_LANDED
    assert "`git push origin HEAD`" in action["reason"]


def test_the_same_halt_with_an_open_code_row_keeps_the_refire(tmp_path):
    _plan(
        tmp_path,
        "- id: P1\n  title: Push\n  change_kind: verification\n  writes: []\n  body: |\n    Run `git push origin HEAD`.\n"
        "- id: C1\n  title: code\n  change_kind: code-edit\n  writes: [a.py]\n  body: |\n    edit\n",
    )
    assert em_owed_halt.hand_off(tmp_path, _run_dir(tmp_path), "criterion_not_met", "docs/plans/p.md", SIZING) is None


def _run_dir(tmp_path: Path) -> Path:
    run_dir = tmp_path / "state" / "warp" / RUN
    run_dir.mkdir(parents=True, exist_ok=True)
    return run_dir


def _plan(tmp_path: Path, rows: str) -> Path:
    (tmp_path / ".git").mkdir(exist_ok=True)
    plan = tmp_path / "docs/plans/p.md"
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(
        f"---\ntitle: p\n---\n\n# p\n\n## Tasks\n\n```yaml plan-tasks\n{rows}```\n", encoding="utf-8", newline="\n"
    )
    return plan
