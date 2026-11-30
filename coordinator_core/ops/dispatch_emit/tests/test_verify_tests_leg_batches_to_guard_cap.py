"""The verify test leg and the reverify reruns name at most the guard's file cap per pytest command, and every
composed command is admitted by check-test-suite-invocation (never `:`, never an empty target)."""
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
from coordinator_core.ops.dispatch_emit import ask_compose, clean_overlay_verify, reverify_delivery
from coordinator_core.ops.dispatch_emit.engine_command import engine_module_command
from coordinator_core.ops.review_mint import execute_review
from coordinator_core.session import touch_record
from coordinator_core.win_portability import no_console_creationflags

_TRANSCRIPT = "projects/p/sess/subagents/workflows/wf_abc/agent-a1.jsonl"
_BATCH_LINE = re.compile(r"^\[batch (\d+)/(\d+)\] (.+)$", re.MULTILINE)


@pytest.fixture(autouse=True)
def healthy_box(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(heavy, "_read_config", lambda: {"heavy_admission.free_ram_floor_mb": "4096"})
    monkeypatch.setattr(
        heavy, "_read_available", lambda: types.SimpleNamespace(trusted=True, avail_mb=32000, source="t")
    )
    monkeypatch.setattr(heavy, "_read_box_hold", lambda: None)
    monkeypatch.setattr(heavy, "_append_log", lambda *a, **k: None)
    monkeypatch.setattr(
        touch_record, "project_live_claims", lambda *a, **k: touch_record.TouchProjection(claims={}, degraded=False)
    )


def _targets(n: int) -> list[str]:
    files = [f"coordinator_core/ops/tests/test_file_{i}.py" for i in range(n)]
    return [*files, f"{files[0]}::test_a[x y]"] if files else files


def _payload(repo, command: str, tool: str, agent_type: str = "coordinator:test-runner") -> dict:
    return {
        "tool_name": tool, "session_id": "sess-A", "agent_id": "a1", "agent_type": agent_type,
        "cwd": str(repo), "transcript_path": _TRANSCRIPT, "tool_input": {"command": command},
    }


def _denied(result) -> bool:
    return result is not None and getattr(result, "verdict_kind", None) == "deny"


def _refusal(repo, command: str, tool: str) -> bool:
    payload = _payload(repo, command, tool)
    return _denied(suite.check(payload)) or _denied(heavy.check(payload))


def _export_prompt_lines(repo, targets: list[str]) -> list[str]:
    """The batch commands the verify export instruction renders for `targets`, evaluated by node as the workflow
    runtime does."""
    node = shutil.which("node")
    assert node is not None, "node must be on PATH: the emitted batching is JS and cannot be pinned without it"
    export = engine_module_command(
        ask_compose._OVERLAY_VERIFY_MODULE, str(repo), f"--export-run --run-id r1 --repo-root {repo.as_posix()} --"
    )
    js = ask_compose._test_instruction_js("HEAD", str(repo), export_command=export)
    harness = (
        f"const _INVOKE = 'inv'; const _runId = 'r1'; const _manifest = {json.dumps({'test_targets': targets})};\n"
        f"process.stdout.write({js});\n"
    )
    out = subprocess.run(
        [node, "-"], input=harness, capture_output=True, text=True, timeout=30, check=True, **no_console_creationflags()
    )
    return out.stdout


def _commands(prompt: str) -> list[tuple[int, int, str]]:
    return [(int(i), int(n), cmd) for i, n, cmd in _BATCH_LINE.findall(prompt)]


def _files_of(command: str) -> list[str]:
    tail = command.split(" -m pytest ", 1)[1]
    return [t.strip("'") for t in re.findall(r"'[^']*'", tail)]


@pytest.mark.parametrize("n", [1, CAP, CAP + 1, 2 * CAP, 2 * CAP + 1])
@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
def test_every_export_batch_of_the_verify_leg_is_admitted_and_names_at_most_the_cap(tmp_path, n, tool):
    targets = _targets(n)
    commands = _commands(_export_prompt_lines(tmp_path, targets))
    assert commands, "the instruction renders no batch command"
    assert [i for i, _, _ in commands] == list(range(1, len(commands) + 1))
    assert {total for _, total, _ in commands} == {len(commands)}
    named = []
    for _, _, command in commands:
        ids = _files_of(command)
        assert ids and all(ids) and ":" not in {t for t in ids}
        assert len({t.split("::", 1)[0] for t in ids}) <= CAP
        assert not _refusal(tmp_path, command, tool), command
        named.extend(ids)
    assert sorted(named) == sorted(targets)


def test_one_command_over_the_cap_is_what_the_guard_refuses(tmp_path):
    files = [t for t in _targets(2 * CAP) if "::" not in t]
    command = "python -m pytest " + " ".join(f"'{t}'" for t in files)
    assert _refusal(tmp_path, command, "Bash")
    assert not _refusal(tmp_path, "python -m pytest " + " ".join(f"'{t}'" for t in files[:CAP]), "Bash")


def test_a_node_id_stays_in_the_batch_of_its_file(tmp_path):
    targets = _targets(CAP + 1)
    (_, _, first), *_ = _commands(_export_prompt_lines(tmp_path, targets))
    assert targets[0] in _files_of(first) and targets[-1] in _files_of(first)


def test_an_empty_scope_renders_no_batch_command(tmp_path):
    assert _commands(_export_prompt_lines(tmp_path, [])) == []


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
def test_the_verify_test_leg_remote_command_for_more_than_the_cap_is_admitted(tmp_path, tool):
    shell = "bash" if tool == "Bash" else "powershell"
    quoted = " ".join(f"'{t}'" for t in _targets(2 * CAP))
    command = engine_module_command(
        "coordinator_core.ops.test_leg_remote", str(tmp_path),
        f"--base-sha abc --measured --run-id r1 --repo-root \"{tmp_path.as_posix()}\" --out /run/o.json -- {quoted}",
        shell=shell,
    )
    assert not _refusal(tmp_path, command, tool)


def test_the_reverify_scope_batches_name_at_most_the_cap_and_are_admitted(tmp_path):
    assert reverify_delivery._BATCH_SIZE == CAP
    paths = [t for t in _targets(3 * CAP + 1) if "::" not in t]
    text = reverify_delivery._batched_paths(paths)
    groups = re.findall(r"\[batch \d+/\d+\] ([^;]+)", text)
    assert len(groups) == 4
    for group in groups:
        files = group.split()
        assert len(files) <= CAP
        assert not _refusal(tmp_path, "python -m pytest " + " ".join(f"'{f}'" for f in files) + " -q", "PowerShell")
    assert [f for g in groups for f in g.split()] == paths


def test_the_reverify_export_rerun_clause_names_the_guard_cap(tmp_path):
    clause = execute_review._export_rerun_clause("run-1", str(tmp_path), "scratch/out.txt")
    assert f"at most {CAP} distinct test files" in clause
    assert f"at most {CAP} files" in clause


_SEEDS_OUT = (
    "FAILED coordinator_core/tests/test_v4_layers_band_parity.py::test_one - assert 1\n"
    "FAILED coordinator_core/tests/test_v4_layers_band_parity.py::test_two - assert 2\n"
    "=== 2 failed, 40 passed in 3.10s ===\n"
)
_SHARD_OUT = (
    "FAILED coordinator_core/tests/test_addon_compat.py::test_a - boom\n"
    "FAILED coordinator_core/tests/test_addon_compat.py::test_b - boom\n"
    "=== 13 failed, 749 passed, 18 skipped, 1 xfailed in 120.50s (0:02:00) ===\n"
)


def test_per_invocation_summaries_and_combined_failing_ids_are_both_kept():
    runs = [("seeds", _SEEDS_OUT), ("importer shard", _SHARD_OUT)]
    assert clean_overlay_verify.invocation_summaries(runs) == (
        "seeds: 2 failed, 40 passed in 3.10s",
        "importer shard: 13 failed, 749 passed, 18 skipped, 1 xfailed in 120.50s (0:02:00)",
    )
    combined = clean_overlay_verify.failing_ids(_SEEDS_OUT + _SHARD_OUT)
    assert len(combined) == 4 and combined[0].endswith("test_one")
    assert clean_overlay_verify.invocation_summaries(runs[:1]) == ()
    assert clean_overlay_verify.OverlayVerdict("green").summaries == ()
