"""Every test command a dispatch_emit brief tells a subagent to run, rendered through its production composer
with literal sample paths, is admitted by check-test-suite-invocation and guard-heavy-command-admission for an
executor and a test-runner; the guards still refuse bare, directory, `$VAR` and worker-count shapes."""
from __future__ import annotations

import re
import types
from pathlib import Path

import pytest

from coordinator_core.bash_guards import check_test_suite_invocation as suite
from coordinator_core.bash_guards import guard_heavy_command_admission as heavy
from coordinator_core.ops.dispatch_emit import emit, ledger_recovery, reverify_delivery, self_correction, seam_repair
from coordinator_core.session import touch_record

_RUN_TRANSCRIPT = "projects/p/sess/subagents/workflows/wf_abc/agent-a1.jsonl"
TRANSCRIPTS = [_RUN_TRANSCRIPT, _RUN_TRANSCRIPT.replace("/", "\\")]
AGENTS = ["coordinator:executor", "coordinator:test-runner"]
SAMPLES = ["pkg/tests/test_a.py", "pkg/tests/test_b.py::test_case"]
SHA = "c" * 40
_SPAN = re.compile(r"`([^`\n]+)`")
_PLACEHOLDER = re.compile(r"<(?:test path|failing(?: node id)?)>")
_TOLD = re.compile(r"scoped[_-]pytest|^python3? -m pytest\s+\S")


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


def _payload(repo, command, agent_type, transcript):
    return {
        "tool_name": "Bash", "session_id": "sess-A", "agent_id": "a1", "agent_type": agent_type,
        "cwd": str(repo), "transcript_path": transcript, "tool_input": {"command": command},
    }


def _denied(result) -> bool:
    return result is not None and getattr(result, "verdict_kind", None) == "deny"


def _told_commands(text: str) -> list[str]:
    """The backticked commands in `text` that run pytest, each placeholder replaced by a sample path."""
    out = []
    for span in _SPAN.findall(text.replace('\\"', '"').replace("\\\\", "\\")):
        span = span.strip()
        if _TOLD.search(span):
            out.append(_PLACEHOLDER.sub(SAMPLES[0], span))
    return out


@pytest.fixture
def module_repo(tmp_path):
    launcher = tmp_path / "coordinator_core" / "testing" / "scoped_pytest.py"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("")
    return tmp_path


@pytest.fixture
def foreign_repo(tmp_path_factory):
    return tmp_path_factory.mktemp("foreign")


def _seam_js(repo_root) -> str:
    seam = emit.SeamLeg((), {}, (), {}, ())
    return "\n".join(emit._seam_leg_js(
        seam, None, plan_path=None, run_base_sha=SHA, js=emit._js_string_literal,
        head="", repo_flag="", sidecar_js="''", repo_root=repo_root,
    ))


def _clauses(repo, foreign) -> dict[str, str]:
    tests = [f"pkg/tests/test_{i}.py" for i in range(reverify_delivery._BATCH_SIZE + 1)]
    return {
        "row-run-clause-module": emit._launcher_run_clause(SAMPLES, repo),
        "row-run-clause-installed": emit._launcher_run_clause(SAMPLES, foreign),
        "row-scoped-steps": emit._scoped_test_steps(list(SAMPLES), repo, None, None, None, None, None),
        "seam-step-and-fix-module": _seam_js(str(repo)),
        "seam-step-and-fix-installed": _seam_js(str(foreign)),
        "halted-owed-gate-module": emit._owed_pytest_gate_command(SAMPLES, repo),
        "halted-owed-gate-installed": emit._owed_pytest_gate_command(SAMPLES, foreign),
        "reverify-scope-one-batch": reverify_delivery._scope_clause(SAMPLES, "", "b" * 40, repo_root=repo),
        "reverify-scope-batches": reverify_delivery._scope_clause(tests, "", "b" * 40, repo_root=repo),
        "seam-repair-fix": seam_repair.seam_fix_prompt("f", "p"),
        "halt-fix": self_correction.halt_fix_prompt("g", "s", "p", "notes.jsonl"),
        "ledger-fix": ledger_recovery.ledger_fix_prompt("r", "e", "f", "p"),
    }


CLAUSE_NAMES = [
    "row-run-clause-module", "row-run-clause-installed", "row-scoped-steps", "seam-step-and-fix-module",
    "seam-step-and-fix-installed", "halted-owed-gate-module", "halted-owed-gate-installed",
    "reverify-scope-one-batch", "reverify-scope-batches", "seam-repair-fix", "halt-fix", "ledger-fix",
]


@pytest.mark.parametrize("transcript", TRANSCRIPTS)
@pytest.mark.parametrize("agent_type", AGENTS)
@pytest.mark.parametrize("name", CLAUSE_NAMES)
def test_every_test_command_a_brief_names_is_admitted_by_both_guards(
    module_repo, foreign_repo, name, agent_type, transcript
):
    text = _clauses(module_repo, foreign_repo)[name]
    commands = _told_commands(text if "`" in text else f"`{text}`")
    assert commands, f"{name} names no test command"
    for command in commands:
        payload = _payload(module_repo, command, agent_type, transcript)
        assert not _denied(suite.check(payload)), (name, command)
        assert not _denied(heavy.check(payload)), (name, command)


@pytest.mark.parametrize("name", ["seam-step-and-fix-module", "seam-step-and-fix-installed"])
def test_the_seam_step_and_fix_leg_each_name_the_launcher(module_repo, foreign_repo, name):
    text = _clauses(module_repo, foreign_repo)[name]
    assert len(_told_commands(text)) >= 2
    assert "python -m pytest <failing>" not in text


@pytest.mark.parametrize("transcript", TRANSCRIPTS)
@pytest.mark.parametrize("agent_type", AGENTS)
@pytest.mark.parametrize("command", [
    "python -m pytest",
    "python -m pytest pkg/tests/",
    "python -m pytest $TARGET",
    "python -m pytest pkg/tests/test_a.py -n 4",
], ids=["bare", "directory", "var-path", "workers"])
def test_both_guards_still_refuse_the_shapes_they_exist_to_refuse(module_repo, command, agent_type, transcript):
    payload = _payload(module_repo, command, agent_type, transcript)
    assert _denied(suite.check(payload))
    assert _denied(heavy.check(payload))


TS_TARGET = "control/server/src/headless/cli-severity.test.ts"
_CAP = re.compile(r"--maxWorkers=\d+")


@pytest.fixture
def vitest_cap(monkeypatch):
    """The box's vitest worker cap set to 2 for both the brief composer and the heavy guard."""
    from coordinator_core import machine_resolver
    from coordinator_core.bash_guards._heavy_admission_contract import KEY_VITEST_MAX_WORKERS

    monkeypatch.setattr(machine_resolver, "registry_get", lambda key, **k: "2" if key == KEY_VITEST_MAX_WORKERS else None)
    monkeypatch.setattr(
        heavy, "_read_config",
        lambda: {"heavy_admission.free_ram_floor_mb": "4096", KEY_VITEST_MAX_WORKERS: "2"},
    )


@pytest.mark.parametrize("transcript", TRANSCRIPTS)
@pytest.mark.parametrize("agent_type", AGENTS)
@pytest.mark.parametrize("prefix", ["npx vitest run", "pnpm vitest run"])
def test_the_told_vitest_cap_over_a_test_ts_under_a_package_is_admitted_and_uncapped_is_refused(
    module_repo, vitest_cap, prefix, agent_type, transcript
):
    told = _CAP.search(emit._vitest_cap_clause())
    assert told, "the brief's vitest clause names no --maxWorkers cap"
    admitted = _payload(module_repo, f"{prefix} {told.group(0)} {TS_TARGET}", agent_type, transcript)
    assert not _denied(heavy.check(admitted))
    uncapped = _payload(module_repo, f"{prefix} {TS_TARGET}", agent_type, transcript)
    assert _denied(heavy.check(uncapped))


@pytest.mark.parametrize("agent_type", AGENTS)
def test_the_told_placeholder_left_unsubstituted_is_refused(module_repo, agent_type):
    payload = _payload(module_repo, "python -m pytest <failing> -q", agent_type, _RUN_TRANSCRIPT)
    assert _denied(suite.check(payload))
    assert _denied(heavy.check(payload))
