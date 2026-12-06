"""wiring_clause_refusal accepts a statement naming an entry point and a check, refuses the rest."""

from __future__ import annotations

import pytest

from coordinator_core.roadmap.post_stamp_clause import (
    EXIT_CRITERION_REFUSAL_HEAD,
    REMEDIATION_MARKER,
)
from coordinator_core.roadmap.wiring_clause import wiring_clause_refusal

PM_EXIT = (
    "`coordinator-invoke sizing.accept_exit_criterion` refuses a criterion that names no wiring "
    "path, and tests covering touched files pass"
)


@pytest.mark.parametrize(
    "text",
    [
        PM_EXIT,
        "`coordinator-invoke sizing.accept_exit_criterion` refuses it; `python -m pytest a/test_x.py` passes",
        "sizing.accept_exit_criterion refuses it, verified by python -m pytest coordinator_core/ops/tests",
        "`python bin/agent-klabauter-doctor-probe.py --json` exits 0 and `grep -c wired x.py` prints 1",
        "coordinator/bin/publish.py runs and coordinator_core/tests/test_publish.py passes",
    ],
)
def test_entry_point_and_check_pass(text):
    assert wiring_clause_refusal(text) is None


@pytest.mark.parametrize("path", [
    "Engine/Binaries/Win64/UnrealEditor-Cmd.exe",
    r"Program Files\Engine\Binaries\Win64\UnrealEditor-Cmd.EXE",
])
def test_native_cli_path_and_independent_check(path):
    from coordinator_core.roadmap.wiring_clause import named_wiring

    entry = f"`{path}` runs the ExampleGameRepoBatch commandlet"
    assert named_wiring(entry)[0] == [f"`{path}` is the entry point"]
    assert "runnable check" in wiring_clause_refusal(entry)
    check = " and `python -m pytest tools/likeness-prototype/tests` passes"
    assert wiring_clause_refusal(entry + check) is None
    assert "wiring path" in wiring_clause_refusal(entry.replace(path, path + ".bak") + check)


@pytest.mark.parametrize(
    "text,missing",
    [
        ("the feature works end to end", "wiring path"),
        ("we did our best and it is done", "runnable check"),
        ("", "wiring path"),
        (None, "wiring path"),
        ("see plan.md and notes.txt; `pytest -q` passes", "wiring path"),
        ("tests covering touched files pass", "wiring path"),
    ],
)
def test_refused_statements(text, missing):
    msg = wiring_clause_refusal(text)
    assert msg is not None
    assert msg.startswith(EXIT_CRITERION_REFUSAL_HEAD)
    assert REMEDIATION_MARKER in msg
    assert missing in msg


def test_a_backticked_entry_point_with_arguments_is_itself_a_runnable_check():
    assert wiring_clause_refusal("`coordinator-invoke plan.validate` is reachable") is None


def test_bare_tests_pass_prose_with_an_entry_point_names_no_runnable_check():
    msg = wiring_clause_refusal("sizing.accept_exit_criterion refuses it and tests covering touched files pass")
    assert msg is not None and "runnable check" in msg and "wiring path" not in msg


def test_no_check_names_only_the_check_as_missing():
    msg = wiring_clause_refusal("the op sizing.accept_exit_criterion is wired")
    assert "runnable check" in msg and "wiring path" not in msg


def test_refusal_is_one_line_with_template():
    msg = wiring_clause_refusal("it works")
    assert "\n" not in msg
    assert msg.split(REMEDIATION_MARKER, 1)[1].startswith("name the entry point and the check")


def test_an_interpreter_running_a_script_at_any_repo_path_is_entry_point_and_check():
    text = (
        "Run python Tools/verify_prebuild.py from the repository root. It names both launcher "
        "entry points and checks all eight tracked descriptors."
    )
    assert wiring_clause_refusal(text) is None


def test_a_typescript_script_run_by_a_ts_runner_is_entry_point_and_check():
    text = (
        "Run `pnpm exec tsx scripts/export-player-preview-appearance.ts` to export the preview; "
        "the export script is the entry point and the checker passes."
    )
    assert wiring_clause_refusal(text) is None


MCP_EXIT = (
    "the entry point is the `project_semantic_search` MCP tool; "
    "`python -m pytest tests/test_usage_probe_budget.py` passes"
)


@pytest.mark.parametrize(
    "text",
    [
        MCP_EXIT,
        "the MCP tool `project_symbol` is wired; `python -m pytest tests/test_x.py` passes",
        "mcp__project-rag__project_symbol answers; `python -m pytest tests/test_x.py` passes",
    ],
)
def test_a_named_mcp_tool_is_an_entry_point(text):
    assert wiring_clause_refusal(text) is None


@pytest.mark.parametrize(
    "text",
    [
        "the MCP tool works; `python -m pytest tests/test_x.py` passes",
        "an MCP tool is wired and tests covering touched files pass",
    ],
)
def test_a_bare_mcp_tool_claim_without_a_name_is_still_refused(text):
    assert wiring_clause_refusal(text) is not None


def test_a_named_mcp_tool_without_a_check_is_still_refused_for_the_check():
    msg = wiring_clause_refusal("the entry point is the `project_semantic_search` MCP tool")
    assert msg is not None and "runnable check" in msg and "wiring path" not in msg


def test_a_bare_script_name_without_an_interpreter_is_still_refused():
    assert wiring_clause_refusal("Tools/verify_prebuild.py checks the descriptors") is not None


def test_named_wiring_extracts_only_names_present() -> None:
    from coordinator_core.roadmap.wiring_clause import named_wiring

    entries, checks = named_wiring("the `project_semantic_search` MCP tool; run tests/test_usage_probe_budget.py")
    assert entries == ["`project_semantic_search` MCP tool is the entry point"]
    assert checks == ["`python -m pytest tests/test_usage_probe_budget.py` passes"]
    assert named_wiring("Ship it") == ([], [])


def test_a_backticked_consumer_command_is_an_entry_point():
    assert wiring_clause_refusal("`fitter report --json` shows points.json consumed counts above zero") is None


def test_a_backticked_consumer_command_is_extracted_as_named_wiring():
    from coordinator_core.roadmap.wiring_clause import named_wiring

    entries, _ = named_wiring("`fitter report --json` shows points.json consumed counts above zero")
    assert entries == ["`fitter report --json` is the entry point"]


def test_a_backticked_check_invocation_is_not_an_entry_point():
    msg = wiring_clause_refusal("the MCP tool works; `python -m pytest tests/test_x.py` passes")
    assert msg is not None and "wiring path" in msg and "runnable check" not in msg


def test_a_producer_only_criterion_with_no_command_is_still_refused():
    msg = wiring_clause_refusal("the loader writes points.json that feeds the fitter")
    assert msg is not None and "wiring path" in msg
