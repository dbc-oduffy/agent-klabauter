"""The verify stage's test leg and its one-shot reshape, composed for a manifest over the guard's file cap, are
each admitted by check-test-suite-invocation, in the Bash and PowerShell shapes."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import types

import pytest

from coordinator_core.bash_guards import check_test_suite_invocation as suite
from coordinator_core.bash_guards import guard_heavy_command_admission as heavy
from coordinator_core.bash_guards._heavy_command_class import _SCOPED_PYTEST_MAX_FILES as CAP
from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.session import touch_record
from coordinator_core.win_portability import no_console_creationflags

_TRANSCRIPT = "projects/p/sess/subagents/workflows/wf_abc/agent-a1.jsonl"
N_TARGETS = 14
_COMMAND_LINE = re.compile(r"^.*(?:test_leg_remote|scoped_pytest|scoped-pytest).* -- .+$", re.MULTILINE)


@pytest.fixture(autouse=True, params=[False, True], ids=["installed-launcher", "module-launcher"])
def healthy_box(request, tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    if request.param:
        launcher = tmp_path / "coordinator_core" / "testing" / "scoped_pytest.py"
        launcher.parent.mkdir(parents=True)
        launcher.write_text("")
    monkeypatch.setattr(heavy, "_read_config", lambda: {"heavy_admission.free_ram_floor_mb": "4096"})
    monkeypatch.setattr(
        heavy, "_read_available", lambda: types.SimpleNamespace(trusted=True, avail_mb=32000, source="t")
    )
    monkeypatch.setattr(heavy, "_read_box_hold", lambda: None)
    monkeypatch.setattr(heavy, "_append_log", lambda *a, **k: None)
    monkeypatch.setattr(
        touch_record, "project_live_claims", lambda *a, **k: touch_record.TouchProjection(claims={}, degraded=False)
    )


def _payload(repo, command: str, tool: str, agent_type: str) -> dict:
    return {
        "tool_name": tool, "session_id": "sess-A", "agent_id": "a1", "agent_type": agent_type,
        "cwd": str(repo), "transcript_path": _TRANSCRIPT, "tool_input": {"command": command},
    }


def _denial(repo, command: str, tool: str, agent_type: str):
    payload = _payload(repo, command, tool, agent_type)
    for result in (suite.check(payload), heavy.check(payload)):
        if result is not None and getattr(result, "verdict_kind", None) == "deny":
            return result
    return None


def _composed_prompt(repo, targets: list[str]) -> str:
    """The verify test leg's prompt, evaluated by node as the workflow runtime does."""
    node = shutil.which("node")
    assert node is not None, "node must be on PATH: the composed prompt is JS"
    call = ask_compose._verify_tests_call(
        head="H", anchor="A", test_js=ask_compose._test_instruction_js("HEAD", str(repo)), run_id="r1",
        repo_root=str(repo), out_path="/run/o.json", base_sha="abc123",
    )
    harness = (
        f"const _runId = 'r1'; const _INVOKE = 'inv'; const _lateFoldText = () => '';\n"
        f"const _manifest = {json.dumps({'test_targets': targets, 'review_declared_paths': []})};\n"
        f"const agent = (prompt) => prompt;\nprocess.stdout.write(String({call}));\n"
    )
    out = subprocess.run(
        [node, "-"], input=harness, capture_output=True, text=True, timeout=30, check=True, **no_console_creationflags()
    )
    return out.stdout


def _targets(n: int) -> list[str]:
    files = [f"coordinator_core/ops/tests/test_file_{i}.py" for i in range(n)]
    return [*files, f"{files[0]}::test_a[x y]"]


def _tool_commands(prompt: str) -> list[tuple[str, str]]:
    """(tool, command) for each composed leg and reshape command line, by the shell heading above it."""
    out = []
    tool = "Bash"
    for line in prompt.splitlines():
        if line.rstrip().endswith("PowerShell:"):
            tool = "PowerShell"
        elif line.rstrip().endswith("Bash:"):
            tool = "Bash"
        elif _COMMAND_LINE.match(line):
            out.append((tool, line))
    return out


@pytest.mark.parametrize("agent_type", ["coordinator:test-runner", "coordinator:executor"])
def test_every_composed_leg_and_reshape_command_over_the_cap_is_admitted(tmp_path, agent_type):
    targets = _targets(N_TARGETS)
    commands = _tool_commands(_composed_prompt(tmp_path, targets))
    kinds = {(tool, "test_leg_remote" in cmd) for tool, cmd in commands}
    assert kinds >= {("Bash", True), ("PowerShell", True), ("Bash", False), ("PowerShell", False)}, commands
    for tool, command in commands:
        denial = _denial(tmp_path, command, tool, agent_type)
        assert denial is None, f"{tool}: {getattr(denial, 'reason', denial)}: {command[:200]}"


def test_the_reshape_commands_name_every_target_at_most_the_cap_per_command(tmp_path):
    targets = _targets(N_TARGETS)
    reshape = [c for _, c in _tool_commands(_composed_prompt(tmp_path, targets)) if "test_leg_remote" not in c]
    named = []
    for command in reshape:
        ids = re.findall(r"'((?:[^']|'\"'\"'|'')*)'", command.split(" -- ", 1)[1])
        assert len({t.split("::", 1)[0] for t in ids}) <= CAP
        named.extend(ids)
    assert set(named) == set(targets)


def test_a_bare_over_cap_pytest_run_by_a_subagent_is_still_refused(tmp_path):
    files = [t for t in _targets(N_TARGETS) if "::" not in t]
    command = "python -m pytest " + " ".join(f"'{t}'" for t in files)
    assert _denial(tmp_path, command, "Bash", "coordinator:test-runner") is not None
