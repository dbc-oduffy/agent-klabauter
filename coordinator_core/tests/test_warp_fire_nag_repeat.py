"""nag_text: full fire_step on a session's first nag, then nothing unless the caller opts into the terse repeat."""

import json
import os
import shutil
import subprocess
import sys

import pytest

from coordinator_core import warp_fire


def test_first_full_then_nothing_by_default(tmp_path):
    first = warp_fire.nag_text("s1", state_dir=tmp_path)
    assert first == warp_fire.fire_step()
    assert warp_fire.nag_text("s1", state_dir=tmp_path) == ""
    assert warp_fire.nag_text("s1", state_dir=tmp_path) == ""


def test_opted_in_repeat_is_the_terse_counted_line(tmp_path):
    first = warp_fire.nag_text("s1", state_dir=tmp_path, repeat=True)
    assert first == warp_fire.fire_step()
    second = warp_fire.nag_text("s1", state_dir=tmp_path, repeat=True)
    third = warp_fire.nag_text("s1", state_dir=tmp_path, repeat=True)
    assert second.startswith("[engine-ask nag #2]") and third.startswith("[engine-ask nag #3]")
    assert "\n" not in second and len(second) < len(first)
    assert warp_fire.fire_command() in second


def test_sessions_independent_and_sizing_carried(tmp_path):
    warp_fire.nag_text("a", state_dir=tmp_path)
    assert warp_fire.nag_text("b", "state/sizings/x.yaml", state_dir=tmp_path) == warp_fire.fire_step(
        "state/sizings/x.yaml"
    )
    assert "state/sizings/x.yaml" in warp_fire.nag_text("b", "state/sizings/x.yaml", state_dir=tmp_path, repeat=True)


INVOKE = "coordinator-invoke engine_ask.submit"


def test_non_claude_hosts_get_the_invoke_route_in_every_nag_form(tmp_path):
    for host in ("codex", "agy", "grok", "mistral", "muse"):
        assert warp_fire.fire_command(host=host) == INVOKE
        assert INVOKE in warp_fire.fire_step(host=host)
        first = warp_fire.nag_text(f"s-{host}", state_dir=tmp_path, host=host, repeat=True)
        second = warp_fire.nag_text(f"s-{host}", state_dir=tmp_path, host=host, repeat=True)
        assert INVOKE in first and INVOKE in second
        assert "Reconcile any prior mint or fire receipt first" in second
        assert "For new work after admission" in second
        assert "Workflow" not in first and "Workflow" not in second


def test_fresh_codex_nags_use_positional_json_and_keep_continuations(tmp_path):
    codex = {"host": "codex", "codex_env": {}}
    command = warp_fire.fire_command(**codex)
    assert command == INVOKE + """ '{"ask":"<verbatim PM ask>","ask_source":"pm","session_id":"<CODEX_SESSION_ID>"}'"""
    first = warp_fire.nag_text("codex", state_dir=tmp_path, repeat=True, **codex)
    again = warp_fire.nag_text("codex", state_dir=tmp_path, repeat=True, **codex)
    assert command in first and command in again
    assert "em-submit.json" not in first and "--params-file" not in first
    assert warp_fire.fire_command("state/sizings/routed.yaml", **codex) == INVOKE
    assert "em-submit.json" in warp_fire.fire_step("state/sizings/routed.yaml", **codex)

    script = "state/warp/run/deferred.json"
    warp_fire.note_minted("codex", script, state_dir=tmp_path)
    assert warp_fire.nag_text("codex", state_dir=tmp_path, **codex) == warp_fire.minted_step(script)


def test_generic_codex_guidance_keeps_staged_submit(tmp_path):
    assert warp_fire.fire_command(host="codex") == INVOKE
    first = warp_fire.nag_text("codex", state_dir=tmp_path, host="codex", repeat=True)
    again = warp_fire.nag_text("codex", state_dir=tmp_path, host="codex", repeat=True)
    assert "em-submit.json" in first and '"ask_source":"pm"' not in first + again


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


def test_claude_and_unknown_hosts_keep_workflow(tmp_path):
    for host in (None, "", "claude"):
        assert warp_fire.fire_command(host=host).startswith("Workflow({name:")
        assert INVOKE not in warp_fire.fire_step(host=host)
    assert INVOKE not in warp_fire.nag_text("c", state_dir=tmp_path)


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


def test_write_budget_advisory_threads_host_from_payload():
    from coordinator_core.hooks import _em_write_budget as wb

    assert INVOKE in wb.route_unfired_deny("codex") and "Workflow" not in wb.route_unfired_deny("codex")
    assert INVOKE in wb.sized_advisory("agy")
    assert wb._host({"host": "codex"}) == "codex" and wb._host({}) is None
    assert wb.route_unfired_deny() == wb._ROUTE_UNFIRED_DENY and "Workflow" in wb._ROUTE_UNFIRED_DENY


def test_turn_budget_and_prefire_texts_follow_host(tmp_path):
    from coordinator_core.hooks import guard_em_prefire_survey as g
    from coordinator_core.hooks import nudge_em_turn_budget as t

    assert INVOKE in t.pre_fire_text(11, 10, host="grok")
    assert "Workflow" in t.pre_fire_text(11, 10)
    assert INVOKE in g.prefire_advisory_text(9, 8, host="codex")
    assert "Workflow" in g.prefire_advisory_text(9, 8)


def test_truncated_edit_size_reads_at_least_and_an_exact_count_does_not(tmp_path):
    cut = warp_fire.nag_text("t1", state_dir=tmp_path, host="grok", edit_size=(3, 16), edit_size_truncated=True)
    assert "at least 3 files / 16 lines" in cut
    exact = warp_fire.nag_text("t2", state_dir=tmp_path, host="grok", edit_size=(3, 16))
    assert "is 3 files / 16 lines" in exact and "at least" not in exact
    again = warp_fire.nag_text(
        "t1", state_dir=tmp_path, host="grok", edit_size=(3, 16), edit_size_truncated=True, repeat=True
    )
    assert again.startswith(warp_fire.NAG_REPEAT_PREFIX) and "at least 3 files / 16 lines" in again


def test_unwritable_store_still_returns_text(tmp_path):
    blocker = tmp_path / "f"
    blocker.write_text("x")
    assert warp_fire.nag_text("s", state_dir=blocker / "sub") == warp_fire.fire_step()
