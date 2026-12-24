"""The submit call per host: `fire_command`, `fire_step` and `codex_ask_command`."""

import json
import os
import shutil
import subprocess
import sys

import pytest

from coordinator_core import warp_fire


INVOKE = "coordinator-invoke engine_ask.submit"


def test_sizing_is_carried():
    assert "state/sizings/x.yaml" in warp_fire.fire_step("state/sizings/x.yaml")
    assert "state/sizings/x.yaml" not in warp_fire.fire_step()


def test_non_claude_hosts_get_the_invoke_route():
    for host in ("codex", "agy", "grok", "mistral", "muse"):
        assert warp_fire.fire_command(host=host) == INVOKE
        step = warp_fire.fire_step(host=host)
        assert INVOKE in step and "Workflow" not in step


def test_fresh_codex_uses_positional_json():
    codex = {"host": "codex", "codex_env": {}}
    command = warp_fire.fire_command(**codex)
    assert command == INVOKE + """ '{"ask":"<verbatim PM ask>","ask_source":"pm","session_id":"<CODEX_SESSION_ID>"}'"""
    step = warp_fire.fire_step(**codex)
    assert command in step
    assert "em-submit.json" not in step and "--params-file" not in step
    assert warp_fire.fire_command("state/sizings/routed.yaml", **codex) == INVOKE
    assert "em-submit.json" in warp_fire.fire_step("state/sizings/routed.yaml", **codex)


def test_generic_codex_guidance_keeps_staged_submit():
    assert warp_fire.fire_command(host="codex") == INVOKE
    step = warp_fire.fire_step(host="codex")
    assert "em-submit.json" in step and '"ask_source":"pm"' not in step


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize("shell", ["sh", "pwsh"])
@pytest.mark.parametrize("ask", ["Check the approved marker.", "O'Brien’s marker\nCheck \"café\" and 東京\\notes."])
def test_codex_submit_command_roundtrips_as_one_native_operand(tmp_path, shell, ask):
    from coordinator_core.invoke.__main__ import _build_arg_parser, _loads_params

    executable = shutil.which(shell)
    if executable is None:
        pytest.skip(f"{shell} is unavailable")
    session_id = "00000000-0000-4000-8000-000000000002"
    command = warp_fire.codex_ask_command(ask, session_id, powershell=shell == "pwsh")
    assert command.startswith("coordinator-invoke ")
    env = {
        **os.environ,
        "REPLAY_PYTHON": sys.executable,
        "REPLAY_RECORD": "import json, sys; print(json.dumps(sys.argv[1:]))",
    }
    # Swap only the executable for the native argv recorder.
    if shell == "pwsh":
        prefix = "& $env:REPLAY_PYTHON -c $env:REPLAY_RECORD"
        shell_args = ["-NoProfile", "-NonInteractive", "-Command"]
    else:
        prefix = '"$REPLAY_PYTHON" -c "$REPLAY_RECORD"'
        shell_args = ["-c"]
    replay = command.replace("coordinator-invoke", prefix, 1)
    result = subprocess.run(
        [executable, *shell_args, replay], cwd=tmp_path, env=env, check=True,
        capture_output=True, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    argv = json.loads(result.stdout)
    assert len(argv) == 2 and argv[0] == "engine_ask.submit"
    parsed = _build_arg_parser().parse_intermixed_args(argv)
    assert parsed.op == "engine_ask.submit" and parsed.params_file is None
    assert _loads_params(parsed.params_json) == {"ask": ask, "ask_source": "pm", "session_id": session_id}


def test_claude_and_unknown_hosts_keep_workflow():
    for host in (None, "", "claude"):
        assert warp_fire.fire_command(host=host).startswith("Workflow({name:")
        assert INVOKE not in warp_fire.fire_step(host=host)


def test_invoke_route_is_the_agy_allow_rule_text():
    import re
    from pathlib import Path

    src = (Path(__file__).resolve().parents[2] / "coordinator/bin/unimatrix-install.py").read_text(encoding="utf-8")
    rule = re.search(r'^AGY_ALLOW_RULE = "command\((.*)\)"$', src, re.MULTILINE)
    assert rule and rule.group(1) == warp_fire.INVOKE_SUBMIT_COMMAND


def test_agy_hand_off_is_the_granted_command_first_with_no_prep_step():
    step = warp_fire.fire_step(host="agy")
    assert step.split("`")[1] == INVOKE and "as your first act" in step
    # every other backticked span is the staged file or a flag value; no shell verb the grant would refuse
    for verb in ("Get-ChildItem", "git ", "powershell", "`ls ", "`cat ", "`echo "):
        assert verb not in step
    assert step.index("first act") < step.index("em-submit.json")
