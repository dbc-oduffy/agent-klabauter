"""The source and land scripts of a source-only selected-rows run."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import selected_rows_execute_compose as comp
from coordinator_core.ops.dispatch_emit.commit_request import parse_manifest_marker
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW

BIND = {"receipt_sha256": "r" * 64, "manifest_sha256": "m" * 64}
MANIFEST = {
    "rows": [{
        "id": "C0", "agent_type": "coordinator:executor", "model": "sonnet", "writes": ["pkg/a.py", "tests/test_a.py"],
        "deps": [],
    }],
    "selected_rows_fence": ["pkg/a.py", "tests/test_a.py"],
}
SPINE = [{
    "id": "C0", "title": "selected row", "acceptance": "ACCEPTANCE-TEXT",
    "body": "Change the function.\nThen run pytest tests/test_a.py until green.\nKeep the name.",
}]
OWED = {"rows": [{"id": "C1", "title": "run pytest", "reason": "x"}], "tests": [{"target": "pytest -m slow", "reason": "y"}]}


def _source(exact=()) -> str:
    return comp.compose_source(
        MANIFEST, SPINE, OWED, run_id="r1", plan_path="docs/plans/p.md", binding=BIND, exact_tests=list(exact)
    )


def _land(tmp_path: Path) -> str:
    return comp.compose_land(
        MANIFEST, OWED, {"paths": {}}, repo_root=tmp_path, run_id="r1", plan_path="docs/plans/p.md",
        run_base_sha="a" * 40, session_id="s1", binding=BIND, **REVIEW_KW,
    )


def test_source_script_runs_one_executor_and_no_review_or_commit(tmp_path: Path) -> None:
    script = _source()
    assert script.count("_rows[\"C0\"] = _runRow(") == 1
    assert "_step('drain'" in script and "_step('verify')" in script
    for absent in ("phase('Review", "dispatch.terminal_commit", "_step('seal')", "_step('test')"):
        assert absent not in script


def test_source_script_tests_only_with_an_exact_list() -> None:
    script = _source(["tests/test_a.py"])
    assert script.count("_step('test')") == 1
    assert 'const _EXACT = ["tests/test_a.py"];' in script


def test_row_prompt_drops_runner_lines_and_acceptance() -> None:
    script = _source()
    assert "until green" not in script and "ACCEPTANCE-TEXT" not in script
    assert "(owed to the EM)" in script and "Keep the name." in script
    assert "Run no test, build or editor" in script


def test_land_script_reviews_seals_and_commits_without_a_test_step(tmp_path: Path) -> None:
    script = _land(tmp_path)
    assert "phase('Review wave')" in script and "dispatch.terminal_commit" in script
    assert script.index("phase('Review wave')") < script.index("_step('seal')") < script.index("_commit = await")
    assert "_step('test')" not in script and "Review re-verify" not in script
    assert parse_manifest_marker(script) == "state/warp/r1/manifest.json"
    for passed in ("script_path:", "run_id:", "run_token: _ARGS.runToken", "incomplete_chunks:", "integration_stem:", "slices:"):
        assert passed in script


@pytest.mark.parametrize("line", [
    "await host_test_leg();",
    "await _op('dispatch.test_leg', {});",
    "await agent('python -m pytest tests');",
    "await agent('line one\\npytest tests');",
    "await agent('npm run build');",
    "phase('Review re-verify');",
    "await agent('Re-run the tests before replying.');",
    "await _step('test');",
    "await _op('dispatch.terminal_commit', {});",
    "phase('Review wave');",
])
def test_assert_source_only_raises_on_each_forbidden_form(line: str) -> None:
    script = _source()
    comp.assert_source_only(script)
    with pytest.raises(ValueError):
        comp.assert_source_only(script + line + "\n")


def test_assert_source_only_refuses_a_second_test_step_and_one_in_the_land_script(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="second test step"):
        comp.assert_source_only(_source(["tests/test_a.py"]) + "await _step('test');\n")
    with pytest.raises(ValueError, match="land script"):
        comp.assert_source_only(_land(tmp_path) + "await _step('test');\n")


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not on PATH")
def test_both_scripts_parse_under_node(tmp_path: Path) -> None:
    for name, script in (("s", _source(["tests/test_a.py"])), ("l", _land(tmp_path))):
        body = script.replace("export const meta", "const meta", 1)
        path = tmp_path / f"{name}.js"
        path.write_text(f"(async () => {{\n{body}\n}});\n", encoding="utf-8")
        done = subprocess.run(
            [shutil.which("node"), "--check", str(path)], capture_output=True, text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert done.returncode == 0, done.stderr


@pytest.mark.parametrize("text,hit", [
    (r"C:\Temp\pytest\25159-ab\repo", False), (r"C:\\Temp\\pytest\\25159-ab\\repo", False), (r"D:\UE\UBT\.cache", False),
    ("/tmp/pytest/1/repo", False),
    (r"C:\Py\Scripts\pytest -q", True), (r'run \"pytest\" now', True), ("pytest -q a.py", True),
])
def test_a_folder_named_like_a_runner_is_not_a_test_command(text, hit):
    assert bool(comp._RUNNER.search(text)) is hit


def test_a_row_staged_by_another_family_runs_under_a_tier_name_every_backend_takes() -> None:
    from coordinator_core.codex_runner import workflow

    manifest = {**MANIFEST, "rows": [{**MANIFEST["rows"][0], "model": "gpt-6.2-sol"}]}
    script = comp.compose_source(
        manifest, SPINE, OWED, run_id="r1", plan_path="docs/plans/p.md", binding=BIND, exact_tests=[]
    )
    assert "gpt-" not in script and '"model": "sonnet"' in script
    options = {"model": "sonnet", "agentType": "coordinator:executor"}
    assert workflow._resolve_launch("claude", options)[1] == "sonnet"
    assert workflow._resolve_launch("codex", options)[1].startswith("gpt-")
