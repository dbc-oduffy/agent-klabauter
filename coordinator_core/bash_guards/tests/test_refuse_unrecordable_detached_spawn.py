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


_REPORTED_LOOP = (
    "foreach($n in 1,4,16){foreach($p in 10,800){ & .\\x.exe 139 $n $p > ('out-' + $n + '-' + $p + '.txt') }}"
)
_PS_TARGETS = ("'.\\a b\\x.exe'", "$exe")
_PS_FOREGROUND_SHAPES = (
    "$sb={{& {t} 1}}",
    "if($true){{ & {t} 1 }}",
    "a.exe; & {t} 1",
    "if($true){{ a.exe; & {t} 1 }}",
    "(& {t} 1)",
    "a.exe\n& {t} 1",
    "if($true){{\n& {t} 1\n}}",
    "foreach($n in 1,4){{foreach($p in 10,800){{ & {t} $n $p }}}}",
    "if($x){{ try {{ & {t} }} catch {{ & {t} }} finally {{ & {t} }} }}",
)
_PS_ALLOWED = (_REPORTED_LOOP,) + tuple(s.format(t=t) for s in _PS_FOREGROUND_SHAPES for t in _PS_TARGETS)
_PS_REFUSED = (
    "Invoke-Command -ScriptBlock {& $exe 1 &}",
    "$sb={& $exe 1 &}",
    "if($true){ & $exe 1 & }",
    "a.exe; & $exe 1 &",
    "if($true){ a.exe; & $exe 1 & }",
    "a.exe\n& $exe 1 &",
    "foreach($n in 1,4){foreach($p in 10,800){ & $exe $n $p & }}",
    "if($x){ try { & $exe & } catch { & $exe & } finally { & $exe & } }",
    'if($true){ & "$d\\a b\\x.exe" 1 & }',
    "Start-Process $exe",
    "if($x){& nohup $exe}",
    "if($x){& setsid $exe}",
    "(& $e &)",
    "& $exe &;b",
    "(& $exe 1 &)",
    "$x = (& $exe 1 &)",
    "& $exe 1 &\nb.exe",
    "if($true){\n& $exe 1 &\n}",
    "if($true){ & $exe 1 &\n}",
    "(& $exe a) &",
    "Start-Job { & $exe }",
    "Start-Job -ScriptBlock $sb",
    "start /b $exe",
    "saps $exe",
    "icm -ScriptBlock $sb -AsJob",
    "cmd /c start /b $exe",
    'cmd.exe /c start "" /b $exe',
)


def test_a_hash_inside_a_word_hides_no_background_amp() -> None:
    assert guard._may_detach("echo ${#a[@]}; $x &")


@pytest.mark.parametrize("command", ["& .\\start.cmd $port", "cmd /c start /wait $exe"])
def test_a_start_script_and_a_waited_cmd_start_pass_for_powershell(command) -> None:
    assert verdict(command, "PowerShell") is None


def _set_windows(monkeypatch, windows):
    monkeypatch.setattr(
        "coordinator_core.bash_guards._platform_verdict.resolve_host_is_windows", lambda _given: windows
    )


def _host_denies(command, host, shell=None):
    tool_input = {"command": command}
    if shell is not None:
        tool_input["shell"] = shell
    payload = {"tool_name": "Bash", "tool_input": tool_input, "cwd": "."}
    if host is not None:
        payload["host"] = host
    return guard.check(payload) is not None


@pytest.mark.parametrize("command", _PS_ALLOWED)
def test_call_operator_shapes_pass_for_powershell_and_codex_on_windows(command, monkeypatch):
    _set_windows(monkeypatch, True)
    assert verdict(command, "PowerShell") is None
    assert not _host_denies(command, "codex")


@pytest.mark.parametrize("command", _PS_REFUSED)
def test_real_detach_stays_refused_for_powershell_and_codex_on_windows(command, monkeypatch):
    _set_windows(monkeypatch, True)
    assert verdict(command, "PowerShell") is not None
    assert _host_denies(command, "codex")


@pytest.mark.parametrize("command", ["Start-Job { python a.py }", "start notepad", "git commit -m 'start $x'"])
def test_literal_job_and_start_word_pass_for_powershell_and_codex_on_windows(command, monkeypatch) -> None:
    _set_windows(monkeypatch, True)
    assert verdict(command, "PowerShell") is None
    assert not _host_denies(command, "codex")


@pytest.mark.parametrize("command", ["start /b $exe", "Start-Job -ScriptBlock $sb", "icm -AsJob $sb", "sajb $sb"])
def test_job_and_start_words_reach_the_cold_chain(command) -> None:
    from coordinator_core.host_hooks import cold_chain

    assert guard.GUARD_NAME in cold_chain.shell_candidates(command)


@pytest.mark.parametrize("command", [
    "& $exe a 2>&1\nb.exe",
    "(& $exe a 2>&1)",
    "if($x){ & $exe a *>&1\n}",
    "foreach($i in 1,2){ & .\\x.exe $i *>&1 }",
])
def test_redirect_and_amp_after_closed_parenthesis_keep_their_powershell_verdict(command):
    assert verdict(command, "PowerShell") is None


@pytest.mark.parametrize("command", [
    "if($x){ & $exe | Out-Null & }",
    "if($x){ & (Get-X) & }",
    "if($x){ & $exe && c & }",
    "if($x){ & $exe || c & }",
    "if($x){ & $exe `\n & }",
    "if($x){ & a.exe }; & nohup $e",
    "if($x){ & a.exe }; & setsid $e",
    "if($x){ & a.exe }; $p = Start-Process $exe",
    "if($x){ Start-ThreadJob { & $exe } }",
    "if($x){ icm -AsJob { & $exe } }",
    "if($x){ & a.exe }; start $exe",
    "if($x){ & a.exe; start $exe }",
    'eval "$c" \\\n& echo',
    "$cmd \\\n& echo hi",
    "$cmd \\\r\n& echo hi",
    "$x a\\| & echo",
    "$x \\{ & echo",
    "$x a\\; & echo",
    "$x \"it's\" \\\n& echo 'a'",
    'eval "$c" { & echo',
    'eval "$c" a{ & echo',
    'eval "$c" { { & echo',
    'eval "$(x)" { & echo',
    'eval "$c" a= { & echo',
    "$SERVER don\\'t & echo 'ok'",
    '$SERVER "\\"" & echo "done"',
])
def test_codex_real_detach_refused_by_the_bash_reading_is_never_lifted(command, monkeypatch):
    _set_windows(monkeypatch, True)
    assert verdict(command, "Bash") is not None
    assert _host_denies(command, "codex")


@pytest.mark.parametrize("command", [
    "if($x){ & $exe 2>&1 }",
    "if($x){ & $exe && b.exe }",
    "if($x){ & $exe 'a & b' # c & d\n}",
    "if($x){ & $exe start now }",
])
def test_codex_foreground_amp_that_is_no_background_is_lifted(command, monkeypatch):
    _set_windows(monkeypatch, True)
    assert verdict(command, "PowerShell") is None
    assert not _host_denies(command, "codex")


@pytest.mark.parametrize("command", [
    "if($x){ & $exe @'\na & b > c\n'@\n}",
    "if($x){ & $exe }; $t = @'\nnohup a & b > c\n'@",
    "if($x){ & $exe }; cat <<'EOF'\na & b > c\nEOF",
    "cat <<'EOF'\nif($x){ & $exe & }\nEOF",
    'a.exe; & "./a b/tool.exe" args',
    'a.exe | & "./a b/tool.exe" args',
    'if($x){ & "./a b/tool.exe" args }',
    'a.exe\n& "./a b/tool.exe" args',
])
def test_data_and_call_operators_pass_for_powershell_and_codex_on_windows(command, monkeypatch) -> None:
    _set_windows(monkeypatch, True)
    assert verdict(command, "PowerShell") is None
    assert not _host_denies(command, "codex")


def test_codex_on_windows_refuses_what_only_the_powershell_reading_refuses(monkeypatch) -> None:
    monkeypatch.setattr(
        "coordinator_core.ops._spawn_ledger.detach_shape",
        lambda _command, powershell=False: "opaque" if powershell else "none",
    )
    _set_windows(monkeypatch, True)
    assert _host_denies("a & b", "codex")
    assert not _host_denies("a & b", "claude")
    _set_windows(monkeypatch, False)
    assert not _host_denies("a & b", "codex")


@pytest.mark.parametrize("command", [
    "if($x){ & a.exe; disown }",
    "if($x){ & $exe }; cat <<'EOF'\ntext\nEOF\n$exe 1 &",
])
def test_codex_on_windows_refuses_a_detach_beside_call_operators(command, monkeypatch) -> None:
    _set_windows(monkeypatch, True)
    assert _host_denies(command, "codex") is (verdict(command, "Bash") is not None)
    assert _host_denies(command, "codex")


@pytest.mark.parametrize("command", [
    "if($x){ Start-Job -ScriptBlock { & $exe } }",
    "if($x){ sajb { & $exe } }",
])
def test_codex_start_job_refused_by_the_bash_reading_stays_refused(command, monkeypatch):
    _set_windows(monkeypatch, True)
    assert _host_denies(command, "codex")


@pytest.mark.parametrize("command", _PS_ALLOWED + _PS_REFUSED)
def test_bash_payloads_off_codex_windows_keep_the_bash_reading(command, monkeypatch):
    today = verdict(command, "Bash") is not None
    _set_windows(monkeypatch, True)
    for host in (None, "claude", "agy", "grok", "muse", "mistral"):
        assert _host_denies(command, host) is today, host
    _set_windows(monkeypatch, False)
    assert _host_denies(command, "codex") is today


@pytest.mark.parametrize("shell", ["bash", "/usr/bin/zsh", "Git\\bin\\bash.exe", "sh"])
def test_codex_payload_naming_a_bash_shell_keeps_the_bash_reading(shell, monkeypatch):
    _set_windows(monkeypatch, True)
    assert _host_denies(_REPORTED_LOOP, "codex", shell)


@pytest.mark.parametrize("shell", ["pwsh", "PowerShell\\7\\pwsh.exe", "powershell.exe"])
def test_codex_payload_naming_powershell_is_read_as_powershell(shell, monkeypatch):
    _set_windows(monkeypatch, True)
    assert not _host_denies(_REPORTED_LOOP, "codex", shell)


def test_codex_command_without_a_detach_word_asks_no_platform(monkeypatch):
    def boom(_given):
        raise AssertionError("platform asked for non-detach text")

    monkeypatch.setattr("coordinator_core.bash_guards._platform_verdict.resolve_host_is_windows", boom)
    assert not _host_denies("echo $CMD", "codex")


@pytest.mark.parametrize("command,denied", [
    (_REPORTED_LOOP, False),
    ("if($true){ & $exe 1 & }", True),
    ('eval "$c" \\\n& echo', True),
])
def test_raw_codex_exec_command_reaches_the_guard_with_its_host(command, denied, monkeypatch, tmp_path):
    from coordinator_core.host_hooks import tool_policy
    from coordinator_core.host_hooks.codex_adapter import CodexAdapter

    _set_windows(monkeypatch, True)
    adapter = CodexAdapter()
    event = adapter.engine_event(adapter.adapt_event({
        "hook_event_name": "PreToolUse",
        "session_id": "sess-codex-detach",
        "cwd": str(tmp_path),
        "tool_name": "exec_command",
        "tool_input": {"cmd": command},
    }))
    assert (guard.ANCHOR in json.dumps(tool_policy.evaluate(event))) is denied
