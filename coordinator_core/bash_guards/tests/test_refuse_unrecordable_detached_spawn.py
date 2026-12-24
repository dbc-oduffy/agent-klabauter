"""refuse_unrecordable_detached_spawn: deny a detached launch with a non-literal command, pass literal ones.

In-process, no spawn.
"""

from __future__ import annotations

import json

import pytest

from coordinator_core import deny_registry
from coordinator_core.bash_guards import refuse_unrecordable_detached_spawn as guard
from coordinator_core.guard_messages.testing import envelope_of


def verdict(command, tool="Bash"):
    payload = {"tool_name": tool, "tool_input": {"command": command}, "cwd": "."}
    out = envelope_of(guard.check(payload))
    if out is None:
        return None
    spec = out["hookSpecificOutput"]
    assert spec["permissionDecision"] == "deny"
    return spec["permissionDecisionReason"]


@pytest.mark.parametrize("command,tool", [
    ("nohup $CMD &", "Bash"),
    ("nohup $(make_cmd) > out.log 2>&1 &", "Bash"),
    ("setsid $RUNNER --flag", "Bash"),
    ("eval 'sleep 100' &", "Bash"),
    ("$CMD &", "Bash"),
    ('nohup bash -c "$PAYLOAD" &', "Bash"),
    ("Start-Process $exe -ArgumentList 'x'", "PowerShell"),
    ("Start-Process -FilePath $exe", "PowerShell"),
])
def test_opaque_detach_denies(command, tool):
    reason = verdict(command, tool)
    assert reason
    assert guard.ANCHOR in reason
    assert "proc.stop_own_child" in reason


@pytest.mark.parametrize("command,tool", [
    ("nohup python scratch/job.py > out.log 2>&1 &", "Bash"),
    ("sleep 100 &", "Bash"),
    ("setsid python job.py", "Bash"),
    ("Start-Process python -ArgumentList 'job.py'", "PowerShell"),
    ("Start-Process -FilePath python", "PowerShell"),
    ("nohup bash -c 'sleep 5' &", "Bash"),
])
def test_literal_detach_passes(command, tool):
    assert verdict(command, tool) is None


@pytest.mark.parametrize("command", [
    "ls -la",
    "git status && git diff",
    "echo $CMD",
    "$CMD --flag",
    "eval 'true'",
])
def test_non_detach_text_passes(command):
    assert verdict(command) is None


def test_prefilter_skips_text_without_a_detach_word(monkeypatch):
    def boom(_command):
        raise AssertionError("detach_shape reached for non-detach text")

    monkeypatch.setattr("coordinator_core.ops._spawn_ledger.detach_shape", boom)
    assert guard.check({"tool_name": "Bash", "tool_input": {"command": "echo $CMD"}}) is None


def test_internal_error_allows(monkeypatch):
    def boom(_command):
        raise RuntimeError("classifier broke")

    monkeypatch.setattr("coordinator_core.ops._spawn_ledger.detach_shape", boom)
    assert guard.check({"tool_name": "Bash", "tool_input": {"command": "nohup $CMD &"}}) is None


def test_other_tools_and_malformed_payloads_pass():
    assert guard.check({"tool_name": "Read", "tool_input": {"command": "nohup $CMD &"}}) is None
    assert guard.check({"tool_name": "Bash", "tool_input": None}) is None
    assert guard.check({"tool_name": "Bash", "tool_input": {"command": 7}}) is None


def test_registered_as_box_degrading_and_wired_in_the_cold_chain():
    from coordinator_core.host_hooks import cold_chain

    assert deny_registry.GUARD_DENY_CLASS[guard.GUARD_NAME] == deny_registry.BOX_DEGRADING
    assert guard.GUARD_NAME in cold_chain.shell_candidates("nohup $CMD &")
    assert guard.GUARD_NAME not in cold_chain.shell_candidates("ls -la")


_WRAPS = (
    "{c}",
    "$out = {c}",
    "$out = ({c})",
    "$({c})",
    "$out = $({c})",
    "out=$({c})",
    "{c} | Select-Object -Last 5",
    "$({c}) | Select-Object -Last 5",
    "& {c}",
)


def _engine_commands():
    from coordinator_core.ops.dispatch_emit.engine_command import engine_module_command

    root = "/repo"
    for shell in (None, "bash", "powershell"):
        for portable in (False, True):
            yield engine_module_command(
                "coordinator_core.testing.clean_export_verify", root, "--sha abc123", portable=portable, shell=shell
            )


@pytest.mark.parametrize("wrap", _WRAPS)
@pytest.mark.parametrize("background", [False, True])
def test_engine_composed_clean_export_launch_is_not_opaque(wrap, background):
    from coordinator_core.ops._spawn_ledger import detach_shape

    for engine in _engine_commands():
        if wrap == "& {c}" and engine.startswith("&"):
            continue
        command = wrap.format(c=engine)
        assert detach_shape(command, background) != "opaque", command


@pytest.mark.parametrize("command", [
    "$out = $CMD",
    "$out = ($CMD --flag)",
    "$($CMD)",
    "$out = $(eval 'x')",
    "out=$($RUNNER --flag)",
    "$CMD --flag",
])
def test_opaque_capture_wrap_still_opaque_in_background(command):
    from coordinator_core.ops._spawn_ledger import detach_shape

    assert detach_shape(command, True) == "opaque", command


def _dispatch(command, tmp_path, tool="Bash"):
    from coordinator_core.bash_guards import dispatch

    payload = {
        "tool_name": tool,
        "tool_input": {"command": command},
        "session_id": "sess-unrecordable-detach",
        "tool_use_id": "tu-unrecordable-detach",
        "cwd": str(tmp_path),
    }
    return dispatch.evaluate_payload_json(json.dumps(payload))


def test_dispatcher_denies_an_opaque_detach_and_passes_a_literal_one(tmp_path):
    out = _dispatch("nohup $CMD > out.log 2>&1 &", tmp_path)
    spec = (out or {}).get("hookSpecificOutput", {})
    assert spec.get("permissionDecision") == "deny"
    assert f"`{guard.GUARD_NAME}`" in spec.get("permissionDecisionReason", "")

    out = _dispatch("sleep 1 &", tmp_path)
    assert (out or {}).get("hookSpecificOutput", {}).get("permissionDecision") != "deny"


@pytest.mark.parametrize("command", [
    'python3 coordinator/bin/unimatrix-send.py peer "$MSG"',
    'python3 coordinator/bin/unimatrix-send.py peer "a & b"',
    "cat <<'EOF' | python3 coordinator/bin/unimatrix-send.py peer -\nit's a & b\nEOF",
    'python3 coordinator/bin/unimatrix-send.py peer "$(cat <<\'EOF\'\nit\'s a & b\nEOF\n)"',
])
def test_dispatcher_passes_foreground_message_data(command, tmp_path):
    out = _dispatch(command, tmp_path)
    reason = (out or {}).get("hookSpecificOutput", {}).get("permissionDecisionReason", "")
    assert guard.GUARD_NAME not in reason


def test_dispatcher_still_denies_detach_after_a_heredoc(tmp_path):
    out = _dispatch("cat <<'EOF'\na & b\nEOF\nnohup $CMD > out.log 2>&1 &", tmp_path)
    spec = (out or {}).get("hookSpecificOutput", {})
    assert spec.get("permissionDecision") == "deny"
    assert f"`{guard.GUARD_NAME}`" in spec.get("permissionDecisionReason", "")


_CALL_OPERATOR_TABLE = (
    ("if($LASTEXITCODE -eq 0){& $py s.py o.csv}", True, False),
    ("if($LASTEXITCODE -eq 0){& python s.py o.csv}", True, False),
    ("if($x) { & $py s }", True, False),
    ("try { & $py s } finally { & $q t }", True, False),
    ("foreach($i in 1..2){& $py s $i}", True, False),
    ("$sb={& python s.py}", True, False),
    ("if($x){return & python s.py}", True, False),
    ("a.exe; & $py s", False, False),
    ("gc x | & $py s", False, False),
    ("$o = & $py s", False, False),
    ("(& $py s)", False, False),
    ("& $py s &", True, True),
    ("if($x){$py s &}", True, True),
    ("if($x){& $py s &}", True, True),
    ("if($x){& $py a.py & disown}", True, True),
    ("if($x){& python a.py; $py b.py &}", True, True),
    ("if($x){& python a.py; Start-Process $exe}", True, True),
    ("if($x){& Start-Process $exe}", True, True),
    ("if($x){& nohup $CMD}", True, True),
    ("if($x){& setsid $CMD}", True, True),
    ("if($x){\n& $py s}", False, False),
    ("$tool {& python x} &", True, True),
    ("if($x){& python s.py} &", True, True),
    ("if($x){& python s.py} | Out-Null &", True, True),
    ('& $tool {& python x} -a "{" &', True, True),
    ("& $py s return & echo done", True, True),
    ("& $py s '{' & echo done", True, True),
    ("if($x){a} & $py s", True, False),
    ("if($x){a}else{b} & $py s", True, False),
    ("$sb={param($a) & $py $a}", True, False),
)


@pytest.mark.parametrize("command,bash_denies,powershell_denies", _CALL_OPERATOR_TABLE)
def test_call_operator_is_read_by_the_grammar_of_the_tool(command, bash_denies, powershell_denies):
    assert (verdict(command, "Bash") is not None) is bash_denies
    assert (verdict(command, "PowerShell") is not None) is powershell_denies


def test_dispatcher_passes_powershell_call_operator_inside_a_block(tmp_path):
    out = _dispatch("if($LASTEXITCODE -eq 0){& python s.py o.csv}", tmp_path, "PowerShell")
    reason = (out or {}).get("hookSpecificOutput", {}).get("permissionDecisionReason", "")
    assert guard.GUARD_NAME not in reason


def test_trailing_background_amp_after_empty_assignment_splits_stage():
    from coordinator_core.ops import _spawn_ledger as ledger

    assert ledger._stages_with_separator(["x=", "&"]) == [(["x="], "&")]
    assert ledger._stages_with_separator(["out=$(", "&", "python3", "a.py", ")"])[0][0][1] == "&"
