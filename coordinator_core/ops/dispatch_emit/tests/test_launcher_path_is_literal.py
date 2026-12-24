"""A delivered script or staged prompt names the launcher by this host's own path, so a guard that cannot expand
`${VAR:-default}` can read the command; the composers keep the portable form."""

from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path

import pytest

from coordinator_core.codex_runner import workflow
from coordinator_core.ops.dispatch_emit import (
    ask_compose,
    ask_contract,
    ask_phase_children,
    ask_staged_prompts,
    grind_stages,
    invoke_form,
)
from coordinator_core.ops.workflow_fire import worker_preamble
from coordinator_core.ops.workflow_scaffold import _js_string_literal
from coordinator_core.warm import server

_VAR = "COORDINATOR_SETTINGS_HOME"


@pytest.fixture
def spaced_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    home = tmp_path / "home folder" / ".agent-coordinator-settings"
    (home / "bin").mkdir(parents=True)
    monkeypatch.setenv(_VAR, str(home))
    return home


def _command(home: Path, cli: str = "coordinator-invoke") -> str:
    return f'"{home.as_posix()}/bin/{cli}"'


def test_a_delivered_script_carries_the_host_path_in_every_js_string_form(spaced_home: Path) -> None:
    command = f"{ask_compose._INVOKE} dispatch.ask_gate"
    template = "`" + command.replace("$", "\\$") + "`"
    js = f"const a = {_js_string_literal(command)};\nconst b = {template};\n"
    assert _VAR in js
    out = ask_staged_prompts.deliver_script(js)
    assert _VAR not in out and "\\/" not in out and out.count(spaced_home.as_posix()) == 2


def test_a_staged_prompt_carries_the_host_path(spaced_home: Path) -> None:
    sink: dict[str, str] = {}
    ask_staged_prompts.stage("p", f"Run {ask_compose._INVOKE} dispatch.ask_gate", sink, record_dir="/r")
    assert sink["p"] == f"Run {_command(spaced_home)} dispatch.ask_gate"
    compact: dict[str, str] = {}
    staged, _decl = ask_staged_prompts.compact_staging(compact, "/r")
    staged("p", f"Run {ask_compose._INVOKE} dispatch.ask_gate")
    assert list(compact.values()) == [f"Run {_command(spaced_home)} dispatch.ask_gate"]


def test_a_phase_child_is_hashed_over_its_delivered_text(spaced_home: Path) -> None:
    group = ask_phase_children.PhaseGroup(
        name="one", body_js=f"const x = {_js_string_literal(ask_compose._INVOKE)};", carried_in=(), carried_out=("x",)
    )
    manifest, files = ask_phase_children.build_manifest([group], "scratch/warp/r")
    ((_rel, text),) = files.items()
    assert _VAR not in text and spaced_home.as_posix() in text
    assert manifest["children"][0]["sha"] == ask_staged_prompts.body_sha256(text)


def test_the_poll_command_in_an_error_reply_carries_the_host_path(spaced_home: Path) -> None:
    envelope = server._with_reconcile_route({"error": {"code": -32004}}, "123-456")
    assert envelope["error"]["data"]["reconcile_command"].startswith(_command(spaced_home) + " ")


def test_the_operation_allow_rules_admit_the_staged_spelling(spaced_home: Path) -> None:
    rules = workflow._operation_allow({"op_id": "dispatch.land_run"})
    assert f"Bash({_command(spaced_home)} dispatch.land_run:*)" in rules


@pytest.mark.skipif(os.name == "nt", reason="runs a POSIX stub")
@pytest.mark.spawns_process
def test_a_shell_runs_each_launcher_from_a_home_with_a_space(spaced_home: Path) -> None:
    for cli, spelled in (("coordinator-invoke", ask_compose._INVOKE), ("backlog-grind-assemble", grind_stages.ASSEMBLE_CMD)):
        stub = spaced_home / "bin" / cli
        stub.write_text("#!/bin/sh\necho ran:$1\n", encoding="utf-8")
        stub.chmod(0o755)
        done = subprocess.run(
            ["/bin/sh", "-c", f"{invoke_form.bind_settings_home(spelled)} go"], capture_output=True, text=True, timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert done.stdout.strip() == "ran:go"


@pytest.mark.parametrize("spelled", [lambda: ask_compose._INVOKE, lambda: grind_stages.ASSEMBLE_CMD])
@pytest.mark.parametrize("shell", [invoke_form.GROK, invoke_form.CLAUDE, invoke_form.POWERSHELL])
def test_a_worker_gets_the_same_command_bound_or_portable(spaced_home: Path, shell: str, spelled) -> None:
    portable = f"{spelled()} go"
    out = invoke_form.render_invoke_for_shell(invoke_form.bind_settings_home(portable), shell)
    assert out == invoke_form.render_invoke_for_shell(portable, shell)
    cli = shlex.split(invoke_form.bind_settings_home(portable))[0]
    assert shlex.split(out) == [Path(cli).name if shell == invoke_form.POWERSHELL else cli, "go"]


@pytest.mark.parametrize("backend", ["codex", "agy", "grok"])
def test_the_sizing_command_reads_the_same_bound_or_portable(spaced_home: Path, backend: str) -> None:
    portable = f"Run {ask_contract.SIZING_ASSEMBLE_CMD} --tshirt S"
    bound = invoke_form.bind_settings_home(portable)
    assert bound != portable
    out = worker_preamble.with_worker_preamble(backend, bound)
    assert worker_preamble.SIZING_USAGE in out
    assert out == worker_preamble.with_worker_preamble(backend, portable)


@pytest.mark.skipif(os.name == "nt", reason="a character Windows paths cannot hold")
def test_a_home_a_quote_cannot_hold_keeps_the_expansion(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(_VAR, str(tmp_path / "a$b"))
    assert invoke_form.bind_settings_home(ask_compose._INVOKE) == ask_compose._INVOKE
