"""Tests for widened _STAGED_PROMPT_PTR inlining and _operation_allow compatibility."""
from pathlib import Path

import pytest

from coordinator_core.codex_runner import workflow


def test_inline_staged_prompts_inlines_prompts_briefs_requirements_and_pm_intent(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    run_state = repo / "state" / "warp" / "run-1"
    run_scratch = repo / "scratch" / "warp" / "run-1"
    (run_state / "prompts").mkdir(parents=True)
    (run_state / "briefs").mkdir(parents=True)
    (run_scratch / "briefs").mkdir(parents=True)

    p_prompt = run_state / "prompts" / "p-1.md"
    p_brief_state = run_state / "briefs" / "C1.md"
    p_req = run_state / "requirements.md"
    p_intent = run_state / "pm-intent.md"
    p_brief_scratch = run_scratch / "briefs" / "C2.md"

    p_prompt.write_text("PROMPT_BODY", encoding="utf-8")
    p_brief_state.write_text("STATE_BRIEF_BODY", encoding="utf-8")
    p_req.write_text("REQUIREMENTS_BODY", encoding="utf-8")
    p_intent.write_text("PM_INTENT_BODY", encoding="utf-8")
    p_brief_scratch.write_text("SCRATCH_BRIEF_BODY", encoding="utf-8")

    ptrs = [p.resolve().as_posix() for p in (p_prompt, p_brief_state, p_req, p_intent, p_brief_scratch)]
    prompt = "\n".join(f"Read {ptr} in full." for ptr in ptrs)

    inlined = workflow._inline_staged_prompts(prompt, repo)
    for token in ("PROMPT_BODY", "STATE_BRIEF_BODY", "REQUIREMENTS_BODY", "PM_INTENT_BODY", "SCRATCH_BRIEF_BODY"):
        assert token in inlined


def test_inline_staged_prompts_nested_dedup_and_idempotence(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    run_state = repo / "state" / "warp" / "run-2"
    (run_state / "prompts").mkdir(parents=True)
    (run_state / "briefs").mkdir(parents=True)

    p_req = run_state / "requirements.md"
    p_intent = run_state / "pm-intent.md"
    p_brief = run_state / "briefs" / "C2.md"
    p_prompt = run_state / "prompts" / "p-entry.md"

    p_req.write_text("NESTED_REQ", encoding="utf-8")
    p_intent.write_text("NESTED_INTENT", encoding="utf-8")
    p_brief.write_text(
        f"BRIEF_BODY\nRead {p_req.resolve().as_posix()} and {p_intent.resolve().as_posix()}.",
        encoding="utf-8",
    )
    p_prompt.write_text(
        f"ENTRY_BODY\nRead {p_brief.resolve().as_posix()} and {p_req.resolve().as_posix()}.",
        encoding="utf-8",
    )

    prompt = (
        f"First {p_prompt.resolve().as_posix()}\n"
        f"Duplicate {p_prompt.resolve().as_posix()}"
    )
    inlined_once = workflow._inline_staged_prompts(prompt, repo)
    assert inlined_once.count("ENTRY_BODY") == 1
    assert inlined_once.count("BRIEF_BODY") == 1
    assert inlined_once.count("NESTED_REQ") == 1
    assert inlined_once.count("NESTED_INTENT") == 1
    assert workflow._inline_staged_prompts(inlined_once, repo) == inlined_once


def test_inline_staged_prompts_rejects_non_allowlisted_and_unsafe_paths(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    run_state = repo / "state" / "warp" / "run-3"
    (run_state / "briefs").mkdir(parents=True)
    (repo / "docs" / "plans").mkdir(parents=True)

    commit_params = run_state / "terminal-commit-params.json"
    commit_params.write_text('{"secret": "COMMIT_PARAMS_BODY"}', encoding="utf-8")

    other_md = run_state / "other.md"
    other_md.write_text("OTHER_MD_BODY", encoding="utf-8")

    plan_md = repo / "docs" / "plans" / "foo.md"
    plan_md.write_text("PLAN_OUTSIDE_WARP_BODY", encoding="utf-8")

    outside_repo = tmp_path / "outside" / "state" / "warp" / "run-3" / "briefs" / "C2.md"
    outside_repo.parent.mkdir(parents=True)
    outside_repo.write_text("OUTSIDE_REPO_BODY", encoding="utf-8")

    sym_brief = run_state / "briefs" / "sym.md"
    try:
        sym_brief.symlink_to(outside_repo)
    except OSError as exc:
        pytest.skip(f"symlink creation not permitted on this host: {exc}")

    ptrs = [
        commit_params.resolve().as_posix(),
        other_md.resolve().as_posix(),
        plan_md.resolve().as_posix(),
        outside_repo.resolve().as_posix(),
        sym_brief.as_posix(),
    ]
    prompt = "\n".join(f"Read {ptr} in full." for ptr in ptrs)
    assert workflow._inline_staged_prompts(prompt, repo) == prompt


def test_staged_prompt_ptr_and_operation_allow_widened_surface(tmp_path: Path) -> None:
    c_drive, d_drive = "C", "D"
    win_brief = f"{c_drive}:/work/repo/scratch/warp/run-4/briefs/C2.md"
    win_req = f"{d_drive}:/work/repo/state/warp/run-4/requirements.md"
    win_intent = f"{c_drive}:/work/repo/state/warp/run-4/pm-intent.md"
    win_prompt = f"{c_drive}:/work/repo/state/warp/run-4/prompts/p-1.md"
    ignored_json = f"{c_drive}:/work/repo/state/warp/run-4/terminal-commit-params.json"
    ignored_other = f"{c_drive}:/work/repo/state/warp/run-4/other.md"
    ignored_plan = f"{c_drive}:/work/repo/docs/plans/foo.md"

    prompt = "\n".join([win_brief, win_req, win_intent, win_prompt, ignored_json, ignored_other, ignored_plan])
    matched = workflow._STAGED_PROMPT_PTR.findall(prompt)
    assert matched == [win_brief, win_req, win_intent, win_prompt]

    allow = workflow._operation_allow({"op_id": "dispatch.emit"}, prompt)
    for ptr in (win_brief, win_req, win_intent, win_prompt):
        assert f"Read({ptr})" in allow
    for ptr in (ignored_json, ignored_other, ignored_plan):
        assert f"Read({ptr})" not in allow
