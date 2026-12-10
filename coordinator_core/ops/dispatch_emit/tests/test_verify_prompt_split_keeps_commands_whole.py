"""A verify-tests prompt staged into continuation files keeps every command whole, and the measured
test-leg command never carries the launcher's `--allow`."""
from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_staged_prompts import stage_literal_runs
from coordinator_core.ops.workflow_scaffold import _js_string_literal
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process]

TARGETS = ["a/t.py", "b/t2.py"]
_POINTER = re.compile(r"<<[^>]+>>")
_LAUNCHER = re.compile(r"scoped-pytest|testing\.scoped_pytest")


def _fragments(repo_root, floor: int) -> list[str]:
    call = ask_compose._verify_tests_call(
        head="H", anchor="A", test_js=ask_compose._test_instruction_js("HEAD", "REPO"), run_id="r1",
        repo_root=str(repo_root), out_path="/run/test-leg.json", base_sha="abc123",
    )
    sink: dict[str, str] = {}

    def stager(name: str, text: str) -> str:
        sink[name] = text
        return _js_string_literal(f"<<{name}>>")

    staged = stage_literal_runs(call, "vt", stager, floor=floor)
    program = (
        f"const _manifest={{test_targets:{json.dumps(TARGETS)}}};const _runId='r1';const _lateFoldText=()=>'';"
        "const agent=async(p,o)=>p;(async()=>{console.log(JSON.stringify(await " + staged + "))})()"
        ".catch(e=>{console.error(String(e));process.exitCode=1})"
    )
    node = shutil.which("node")
    assert node, "node required to evaluate the composed prompt expression"
    run = subprocess.run([node, "-"], input=program, capture_output=True, text=True, timeout=30,
                         **no_console_creationflags())
    assert run.returncode == 0, run.stderr
    prompt = json.loads(run.stdout)
    return _POINTER.split(prompt) + list(sink.values())


@pytest.mark.parametrize("module_form", [False, True])
@pytest.mark.parametrize("floor", [40, 120, 200, 400])
def test_every_launcher_command_is_whole_in_one_fragment_and_the_measured_command_has_no_allow(
        tmp_path, module_form, floor):
    if module_form:
        launcher = tmp_path / "coordinator_core" / "testing" / "scoped_pytest.py"
        launcher.parent.mkdir(parents=True)
        launcher.write_text("")
    fragments = _fragments(tmp_path, floor)
    launcher_lines = [line for text in fragments for line in text.splitlines() if _LAUNCHER.search(line)]
    assert launcher_lines, "the reshape commands vanished from the prompt"
    for line in launcher_lines:
        assert "--allow" in line and " -- " in line, f"launcher command split across fragments: {line!r}"
        assert line.rstrip().endswith(tuple(f"'{t}'" for t in TARGETS)), line
    measured = [line for text in fragments for line in text.splitlines()
                if "coordinator_core.ops.test_leg_remote" in line]
    assert measured and all("--measured" in line and "--allow" not in line for line in measured), measured
