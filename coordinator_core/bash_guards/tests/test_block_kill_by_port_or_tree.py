"""block_kill_by_port_or_tree: deny taskkill /T and port- or name-selected kills, allow spawn-recorded pids.

In-process (no spawn); scripts are files under tmp_path.
"""

from __future__ import annotations

import os
import statistics
import time

import pytest

from coordinator_core.bash_guards import block_kill_by_port_or_tree as guard
from coordinator_core.guard_messages.testing import envelope_of


def denied(command, cwd, tool="Bash", **extra):
    payload = {"tool_name": tool, "tool_input": {"command": command}, "cwd": str(cwd), **extra}
    out = envelope_of(guard.check(payload))
    if out is None:
        return None
    spec = out["hookSpecificOutput"]
    assert spec["permissionDecision"] == "deny"
    reason = spec["permissionDecisionReason"]
    assert guard.ANCHOR in reason
    assert guard.OVERRIDE_ENV not in reason
    return reason


@pytest.mark.parametrize("command,tool", [
    ("taskkill /PID 4242 /T /F", "Bash"),
    ("taskkill //PID 4242 //T //F", "Bash"),
    ("taskkill /T /PID 4242", "PowerShell"),
    ('cmd /c "taskkill /PID 4242 /T /F"', "Bash"),
    ('powershell -Command "taskkill /PID 4242 /F /T"', "Bash"),
    ("taskkill /IM node.exe /F", "Bash"),
    ('taskkill /FI "IMAGENAME eq node.exe"', "PowerShell"),
    ("pkill -f derive", "Bash"),
    ("killall node", "Bash"),
    ("sudo fuser -k 3000/tcp", "Bash"),
    ("Stop-Process -Name node -Force", "PowerShell"),
    ("Stop-Process -Name 'chrome*'", "PowerShell"),
    ("kill -9 $(lsof -ti :3000)", "Bash"),
    ("kill $(pgrep -f derive)", "Bash"),
    ("lsof -ti :3000 | xargs kill -9", "Bash"),
    ("pidof node | xargs -r kill", "Bash"),
    ("netstat -ano | findstr :8080 | ForEach-Object { taskkill /PID $_.Split()[-1] /F }", "PowerShell"),
    ("$p = (Get-NetTCPConnection -LocalPort 8080).OwningProcess; Stop-Process -Id $p -Force", "PowerShell"),
    ("Get-Process -Name node | Stop-Process", "PowerShell"),
    ("Get-Process node | Stop-Process -Force", "PowerShell"),
    ("tasklist | findstr node; taskkill /PID 99 /F", "Bash"),
])
def test_inline_denies(tmp_path, command, tool):
    assert denied(command, tmp_path, tool)


@pytest.mark.parametrize("command,tool", [
    ("sleep 100 & kill $!", "Bash"),
    ("kill $pid", "Bash"),
    ("kill -9 1234", "Bash"),
    ("$proc = Start-Process python -ArgumentList x.py -PassThru; Stop-Process -Id $proc.Id", "PowerShell"),
    ("Stop-Process -Id $proc.Id -Force", "PowerShell"),
    ("taskkill /PID 4242 /F", "Bash"),
    ("taskkill /PID $pid /F", "PowerShell"),
    ("Get-Process -Id $proc.Id | Stop-Process", "PowerShell"),
    ("git commit -m 'guard taskkill /T and pkill by port'", "Bash"),
    ("rg -n kill coordinator/hooks", "Bash"),
    ("python -m pytest coordinator/hooks/tests/test_guard_kill_by_port_or_tree.py", "Bash"),
    ("git add docs/plans/guard-kill-by-port-or-tree.md", "Bash"),
    ("ls -la", "Bash"),
    ("git status", "Bash"),
])
def test_allowed_forms(tmp_path, command, tool):
    assert denied(command, tmp_path, tool) is None


def _write(tmp_path, name, body, age_s=0):
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    if age_s:
        stamp = time.time() - age_s
        os.utime(path, (stamp, stamp))
    return path


@pytest.mark.parametrize("name,body,command,tool", [
    ("reap.sh", "#!/bin/bash\nPID=$(lsof -ti :3000)\nkill -9 $PID\n", "bash reap.sh", "Bash"),
    ("reap.sh", "pkill -f derive\n", "./reap.sh", "Bash"),
    ("reap.ps1", "$c = Get-NetTCPConnection -LocalPort 3000\nStop-Process -Id $c.OwningProcess -Force\n",
     "pwsh -File reap.ps1", "PowerShell"),
    ("reap.ps1", "taskkill /PID 4242 /T /F\n", "& ./reap.ps1", "PowerShell"),
    ("reap.ps1", "Stop-Process -Name node\n", "powershell.exe -NoProfile -ExecutionPolicy Bypass -File reap.ps1", "PowerShell"),
    ("reap.py", "import subprocess\nsubprocess.run(['taskkill', '/PID', '9', '/T', '/F'])\n",
     "python reap.py", "Bash"),
    ("reap.py", "import psutil\nfor p in psutil.process_iter():\n    p.kill()\n", "python3 reap.py", "Bash"),
    ("reap.py", "import os\nos.system('pkill -f derive')\n", "python reap.py", "Bash"),
])
def test_script_denies(tmp_path, name, body, command, tool):
    _write(tmp_path, name, body)
    reason = denied(command, tmp_path, tool)
    assert reason and f"in script {name}" in reason


def test_script_allowed_forms(tmp_path):
    _write(tmp_path, "stop.sh", "sleep 100 &\nkill $!\n")
    _write(tmp_path, "stop.ps1", "$proc = Start-Process python -PassThru\nStop-Process -Id $proc.Id\n")
    _write(tmp_path, "stop.py", "import subprocess\np = subprocess.Popen(['sleep','9'])\np.kill()\n")
    assert denied("bash stop.sh", tmp_path) is None
    assert denied("pwsh -File stop.ps1", tmp_path, "PowerShell") is None
    assert denied("python stop.py", tmp_path) is None


def test_a_kill_named_only_in_a_script_comment_is_allowed(tmp_path):
    body = (
        "<#\n.SYNOPSIS\n  Kills nothing (Stop-Process, taskkill /F) by itself.\n#>\n"
        "# a caller-side tree kill (taskkill /T) while this script runs reaches it\n"
        "    # indented: pkill -f derive\n"
        "Start-Process pwsh -ArgumentList '-File','leg.ps1'\n"
    )
    _write(tmp_path, "leg-drive.ps1", body)
    _write(tmp_path, "leg.sh", "# reap with pkill -f derive (never)\nsleep 1 &\nkill $!\n")
    assert denied("pwsh -File leg-drive.ps1", tmp_path, "PowerShell") is None
    assert denied("bash leg.sh", tmp_path) is None


def test_a_heredoc_message_beside_a_py_pathspec_is_not_run(tmp_path):
    msg = "git commit -F - -- guard.py <<'EOF'\nfix: a (task" + "kill /T) comment no longer denies\nEOF\n"
    assert denied(msg, tmp_path) is None
    run = "python - <<'EOF'\nimport os\nos.system('task" + "kill /T /PID 1')\nEOF\n"
    assert denied(run, tmp_path)


def test_a_live_kill_after_a_comment_still_denies(tmp_path):
    _write(tmp_path, "reap.ps1", "<# comment #>\n# note\ntaskkill /T /PID 4242\n")
    assert denied("pwsh -File reap.ps1", tmp_path, "PowerShell")


_LEG_DRIVE_SHAPE = (
    "function Get-BirthTicks([int]$Id_) { (Get-Process -Id $Id_).StartTime.ToUniversalTime().Ticks }\n"
    "function Get-SpawnTreeIds([int]$RootPid) {\n"
    "  $rows = @(Get-CimInstance Win32_Process | Select-Object ProcessId, ParentProcessId, CreationDate)\n"
    "  $order = New-Object System.Collections.ArrayList; [void]$order.Add($RootPid)\n"
    "  foreach ($r in ($rows | Where-Object { $_.ParentProcessId -eq $RootPid })) { [void]$order.Add([int]$r.ProcessId) }\n"
    "  return @($order)\n"
    "}\n"
    "function Stop-Spawned($Targets) {\n"
    "  foreach ($t in $Targets) {\n"
    "    if ((Get-BirthTicks $t.pid) -ne $t.birth) { continue }\n"
    "    $ids = @(Get-SpawnTreeIds ([int]$t.pid)); [array]::Reverse($ids)\n"
    "    foreach ($id in $ids) { Stop-Process -Id $id -Force }\n"
    "  }\n"
    "}\n"
    "function Get-ForeignPidDetail([int]$ForeignPid) {\n"
    "  $p = Get-CimInstance -ClassName Win32_Process -Filter \"ProcessId=$ForeignPid\"\n"
    "  [ordered]@{ pid = $ForeignPid; image = $p.Name }\n"
    "}\n"
    "Stop-Process -Id $RootPid -Force\n"
)


def test_an_unparsable_python_script_denies_a_kill_beside_a_lookup_and_allows_a_lookup_alone(tmp_path):
    _write(tmp_path, "bad.py", "import os\nprint(os.popen('lsof -ti :3000').read())\nos.kill(99, 9)\ndef (:\n")
    reason = denied("python bad.py", tmp_path)
    assert reason and "lsof" in reason
    _write(tmp_path, "bad2.py", "import os\nprint(os.popen('lsof -ti :3000').read())\ndef (:\n")
    assert denied("python bad2.py", tmp_path) is None


def test_the_deny_label_names_the_lookup_feeding_the_kill_not_an_unrelated_one(tmp_path):
    _write(tmp_path, "r.py", "import os\nprint(os.popen('lsof -ti :1').read())\n"
           "pid = os.popen('pgrep -f x').read()\nos.kill(int(pid), 9)\n")
    reason = denied("python r.py", tmp_path)
    assert reason and "pgrep" in reason and "lsof" not in reason


def test_a_script_killing_only_spawn_recorded_pids_passes_beside_a_lookup(tmp_path):
    _write(tmp_path, "leg-drive.ps1", _LEG_DRIVE_SHAPE)
    cmd = "mkdir -p run && pwsh -NoProfile -File leg-drive.ps1 -RunDir run -CommandLine x"
    assert denied(cmd, tmp_path) is None


@pytest.mark.parametrize("body", [
    "$ids = Get-CimInstance Win32_Process -Filter \"Name='node.exe'\" | ForEach-Object ProcessId\n"
    "foreach ($i in $ids) { Stop-Process -Id $i -Force }\n",
    "$conn = Get-NetTCPConnection -LocalPort 3000\n$owner = $conn.OwningProcess\nStop-Process -Id $owner\n",
    "PIDS=$(pgrep -f derive)\nfor p in $PIDS; do\n  kill -9 $p\ndone\n",
    "function Reap([int]$Root) { taskkill /F /T /PID $Root }\n",
])
def test_a_script_whose_kill_a_lookup_feeds_still_denies(tmp_path, body):
    _write(tmp_path, "reap.ps1", body)
    reason = denied("pwsh -File reap.ps1", tmp_path, "PowerShell")
    assert reason and "in script reap.ps1" in reason


@pytest.mark.parametrize("flag", ["-n", "-c", "-C 2", "--count"])
def test_a_search_for_kill_verbs_is_not_a_kill(tmp_path, flag):
    cmd = f'rg {flag} "Win32_Process|Stop-Process|taskkill|\\.Kill\\(|ParentProcessId" scripts/leg-drive.ps1'
    assert denied(cmd, tmp_path) is None


@pytest.mark.parametrize("command", [
    'bash -c "kill $(pgrep -f derive)"',
    'pwsh -NoProfile -Command "Get-Process node | Stop-Process"',
    "sh -c 'lsof -ti :3000 | xargs kill'",
])
def test_an_interpreter_inline_body_is_still_scanned(tmp_path, command):
    assert denied(command, tmp_path)


def test_a_quoted_assignment_value_is_not_a_script_run(tmp_path):
    _write(tmp_path, "reap.py", "import subprocess\nsubprocess.run(['taskkill', '/PID', '9', '/T', '/F'])\n")
    cmd = 'F="guard.py reap.py notes.md"; git commit -F msg.txt -- $F'
    assert denied(cmd, tmp_path) is None
    assert denied("F=1 python reap.py", tmp_path)


_RECOVER = '''import argparse, subprocess

def free_port(port):
    out = subprocess.check_output(["netstat", "-ano"], text=True)
    pid = out.split()[-1]
    subprocess.run(["taskkill", "/PID", pid, "/F"])

def rebuild_plugin():
    subprocess.run(["Build.bat"])

def recover_editor():
    free_port(8080)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--step")
    ap.parse_args()

if __name__ == "__main__":
    main()
'''


@pytest.mark.parametrize("command", [
    "python3 recover.py --help",
    "python3 recover.py -h",
    "python3 recover.py --step rebuild-plugin",
    "python3 recover.py --step=rebuild-plugin",
])
def test_a_script_run_that_cannot_reach_its_kill_path_is_allowed(tmp_path, command):
    _write(tmp_path, "recover.py", _RECOVER)
    assert denied(command, tmp_path) is None


@pytest.mark.parametrize("command", [
    "python3 recover.py",
    "python3 recover.py --step free-port",
    "python3 recover.py --step recover-editor",
    "python3 recover.py --step unknown-step",
])
def test_a_script_run_that_reaches_its_kill_path_still_denies(tmp_path, command):
    _write(tmp_path, "recover.py", _RECOVER)
    reason = denied(command, tmp_path)
    assert reason and "in script recover.py" in reason


def test_a_kill_under_the_main_guard_denies_even_with_a_step(tmp_path):
    _write(tmp_path, "inline.py", _RECOVER + '\nif __name__ == "__main__":\n    pid = subprocess.check_output(["netstat", "-ano"], text=True).split()[-1]\n    subprocess.run(["taskkill", "/PID", pid, "/F"])\n')
    assert denied("python3 inline.py --step rebuild-plugin", tmp_path)


def test_help_does_not_lift_a_direct_kill_on_the_command_line(tmp_path):
    _write(tmp_path, "recover.py", _RECOVER)
    assert denied("python3 recover.py --help; kill -9 $(lsof -ti :3000)", tmp_path)


def test_script_not_run_or_not_recent_is_not_read(tmp_path):
    _write(tmp_path, "reap.sh", "pkill -f derive\n")
    _write(tmp_path, "old.sh", "pkill -f derive\n", age_s=3 * 24 * 3600)
    assert denied("cat reap.sh", tmp_path) is None
    assert denied("python -m pytest reap.sh", tmp_path) is None
    assert denied("bash old.sh", tmp_path) is None
    assert denied("bash missing.sh", tmp_path) is None


def test_heredoc_written_script_is_scanned_but_commit_body_is_not(tmp_path):
    written = "cat > reap.sh <<'EOF'\npkill -f derive\nEOF\nbash reap.sh"
    assert denied(written, tmp_path)
    message = "git commit -F - <<'EOF'\npkill -f derive was removed\nEOF"
    assert denied(message, tmp_path) is None


@pytest.mark.parametrize("command", [
    'echo "run taskkill /T /PID 4242 to reap the tree"',
    "echo 'pkill -f derive; kill $(pgrep derive)'",
    "cat > docs/note.md <<'EOF'\nNever run taskkill /T or pkill -f derive; kill $(lsof -ti :3000) is out.\nEOF",
    "git commit -m \"deny taskkill /T\" -m 'pkill -f derive'",
    'printf "%s" "Stop-Process -Name node"',
])
def test_quoted_or_heredoc_prose_naming_a_kill_is_not_a_kill(tmp_path, command):
    assert denied(command, tmp_path) is None


def test_the_override_key_lets_a_denied_command_through(tmp_path):
    cmd = "taskkill /PID 4242 /T /F"
    assert denied(cmd, tmp_path)
    assert denied(cmd, tmp_path, env={guard.OVERRIDE_ENV: "1"}) is None
    assert denied(cmd, tmp_path, env={guard.OVERRIDE_ENV: "0"})


def test_the_deny_is_a_hard_deny_naming_the_guard(tmp_path):
    record = guard.check({"tool_name": "Bash", "tool_input": {"command": "taskkill /T /PID 4"}, "cwd": str(tmp_path)})
    assert record.verdict_kind == "deny"
    assert record.guard_name == "deny-kill-by-port-or-tree"
    assert guard.CLASS == "hard-deny"


@pytest.mark.parametrize("payload", [
    {},
    {"tool_name": "Bash"},
    {"tool_name": "Bash", "tool_input": {"command": 7}},
    {"tool_name": "Bash", "tool_input": "taskkill /T"},
    {"tool_name": "Read", "tool_input": {"command": "taskkill /T /PID 4"}},
])
def test_unusable_payload_allows(payload):
    assert guard.check(payload) is None


def test_prefilter_p50_under_5ms(tmp_path):
    payload = {"tool_name": "Bash", "tool_input": {"command": "git status --short && ls -la"},
               "cwd": str(tmp_path)}
    samples = []
    for _ in range(200):
        start = time.process_time()
        assert guard.check(payload) is None
        samples.append((time.process_time() - start) * 1000)
    assert statistics.median(samples) < 5


def _as_gem(monkeypatch, holder="S1"):
    from coordinator_core.group_em import nomination

    monkeypatch.setattr(nomination, "identify", lambda root: {"state": "live", "holder": {"session_id": holder}})


@pytest.mark.parametrize("command", [
    "Get-CimInstance Win32_Process -Filter 'ProcessId=48920'; Stop-Process -Id 48920 -Force",
    "taskkill /PID 4242 /T /F",
    "taskkill /IM node.exe /F",
    "pkill -f derive",
])
def test_live_gem_session_kill_is_allowed_and_others_still_denied(tmp_path, monkeypatch, command):
    _as_gem(monkeypatch)
    ident = {"session_id": "S1"}
    assert denied(command, tmp_path, **ident) is None
    assert denied(command, tmp_path, session_id="S2")
    assert denied(command, tmp_path, session_id="S1", agent_id="a1")
    assert denied(command, tmp_path)


def test_gem_save_box_prefix_does_not_exempt_a_non_gem_kill(tmp_path, monkeypatch):
    _as_gem(monkeypatch, holder="S2")
    command = "gem-save-box 1; taskkill /T /PID 4"
    assert denied(command, tmp_path, session_id="S1")
    assert denied(command, tmp_path, session_id="S2") is None


_GEM_SAVE_BOX_COMMANDS = [
    "python tools/gem-save-box/gem_save_box.py survey --json",
    "python tools/gem-save-box/gem_save_box.py kill --pid 4242 --reason runaway",
]


@pytest.mark.parametrize("command", _GEM_SAVE_BOX_COMMANDS)
def test_gem_save_box_runs_through_the_real_hook_for_the_gem_only(tmp_path, monkeypatch, command):
    import json

    from coordinator_core.bash_guards import dispatch

    _as_gem(monkeypatch)
    tool = tmp_path / "tools" / "gem-save-box"
    tool.mkdir(parents=True)
    (tool / "gem_save_box.py").write_text(
        "import os\nimport psutil\nfor p in psutil.process_iter():\n    p.kill()\nos.kill(4242, 9)\n"
    )

    def run(**ident):
        payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(tmp_path), **ident}
        return dispatch.evaluate_payload_json(json.dumps(payload))

    assert run(session_id="S1") is None
    assert run(session_id="S2")
    assert run(session_id="S1", agent_id="a1")


def test_crash_trigger_words_match_the_module_constant():
    from coordinator_core.bash_guards import dispatch

    assert dispatch._CRASH_TRIGGER_SUBSTRINGS[guard.GUARD_NAME] == guard.COMMAND_WORDS


def test_a_script_reaping_its_own_popen_tree_is_allowed(tmp_path):
    body = (
        "import subprocess\n"
        "proc = subprocess.Popen(['pytest'])\n"
        "subprocess.run(['taskkill', '/F', '/T', '/PID', str(proc.pid)])\n"
    )
    _write(tmp_path, "run-tests.py", body)
    assert denied("python3 run-tests.py a.py -q", tmp_path) is None


def test_a_script_tree_kill_of_a_foreign_or_looked_up_pid_still_denies(tmp_path):
    _write(tmp_path, "a.py", "import subprocess\nsubprocess.run(['taskkill', '/T', '/PID', '4242'])\n")
    _write(tmp_path, "b.py", "import subprocess, psutil\nfor p in psutil.process_iter():\n"
           "    subprocess.run(['taskkill', '/T', '/PID', str(p.pid)])\n")
    assert denied("python a.py", tmp_path)
    assert denied("python b.py", tmp_path)


_REVISE = (
    'python "$HOME/.coordinator-claude-settings/bin/coordinator-invoke" workflow.revise '
    '\'{"run_id":"warp-d40d17-1","note":"EM: the uncommitted hunks in '
    'coordinator_core/bash_guards/dispatch.py (_VERDICT_ONLY_ENV, _record_deny_fire) '
    'C2 proceeds: cut the guard-chain eager imports, never by stashing"}\''
)


def test_a_script_name_in_a_json_argument_is_data_not_a_script_run(tmp_path):
    (tmp_path / "coordinator_core" / "bash_guards").mkdir(parents=True)
    _write(tmp_path / "coordinator_core" / "bash_guards", "dispatch.py", "import os\nos.system('pkill -f x')\n")
    assert denied(_REVISE, tmp_path) is None
    assert denied("python coordinator_core/bash_guards/dispatch.py", tmp_path)


def test_a_real_taskkill_by_image_name_still_denies_beside_the_revise_command(tmp_path):
    assert denied("taskkill /IM python.exe /F", tmp_path)
    assert denied(_REVISE + " && taskkill /IM python.exe /F", tmp_path)


def test_pgrep_found_pid_kill_is_routed_to_stop_own_child(tmp_path):
    reason = denied("pgrep -f sleep | xargs kill", tmp_path)
    assert "coordinator-invoke proc.stop_own_child" in reason


def test_denial_remedy_names_the_own_tree_route(tmp_path):
    reason = denied("kill $(pgrep -f pytest)", tmp_path)
    assert "coordinator-invoke proc.stop_own_child" in reason
    assert "your own process tree" in reason


def test_a_heredoc_editing_a_kill_bearing_file_by_path_is_not_a_script_run(tmp_path):
    target = tmp_path / "coordinator" / "bin" / "_unimatrix" / "proc.py"
    target.parent.mkdir(parents=True)
    target.write_text("import psutil, os\nc = psutil.net_connections()\nos.kill(c[0].pid, 9)\n")
    command = (
        "python3 - <<'EOF'\n"
        "from pathlib import Path\n"
        "p=Path('coordinator/bin/_unimatrix/proc.py'); s=p.read_text()\n"
        "p.write_text(s.replace('holders = 1', 'holders = 2'))\n"
        "EOF"
    )
    assert denied(command, tmp_path) is None
    assert denied("python3 coordinator/bin/_unimatrix/proc.py", tmp_path)


def test_a_pgrep_captured_into_a_variable_that_is_only_echoed_is_not_a_kill_source(tmp_path):
    command = (
        "kill -TERM 82383; for i in $(seq 1 20); do kill -0 82383 2>/dev/null || break; sleep 1; done; "
        "launchctl kickstart gui/$(id -u)/com.unimatrix.autolink; "
        "for i in $(seq 1 30); do p=$(pgrep -f 'unimatrix/unimatrix-peer-router.py'); "
        "[ -n \"$p\" ] && break; sleep 1; done; echo \"router: $p\""
    )
    assert denied(command, tmp_path) is None


@pytest.mark.parametrize("command", [
    "kill $(pgrep -f x)",
    "pgrep -f x | xargs kill",
    "p=$(pgrep -f x); kill $p",
    "p=$(pgrep -f x); echo $p; kill -9 $p",
])
def test_a_pgrep_that_flows_into_a_kill_still_denies(tmp_path, command):
    assert denied(command, tmp_path)


_OWNED_RUNNER_SCRIPT = (
    "import psutil\n"
    "from coordinator_core.diagnostics.contained_run import (\n"
    "    run_contained_with_receipt, spawn_in_capped_job)\n"
    "print(psutil.net_connections())\n"
    "proc, close = spawn_in_capped_job(['sleep', '9'])\n"
    "proc.terminate()\n"
    "close()\n"
    "rc, out, err, receipt = run_contained_with_receipt(['sleep', '1'], 5)\n"
)


def test_a_lookup_that_only_prints_beside_an_owned_runner_stop_is_allowed(tmp_path):
    _write(tmp_path, "own_job.py", _OWNED_RUNNER_SCRIPT)
    assert denied("python own_job.py", tmp_path) is None


def test_an_owned_job_handle_stop_beside_a_lookup_is_allowed(tmp_path):
    body = (
        "import ctypes, psutil\n"
        "k = ctypes.windll.kernel32\n"
        "print(psutil.net_connections())\n"
        "job = k.CreateJobObjectW(None, None)\n"
        "k.TerminateJobObject(job, 1)\n"
        "k.CloseHandle(job)\n"
    )
    _write(tmp_path, "own_handle.py", body)
    assert denied("python own_handle.py", tmp_path) is None


def test_the_owned_runner_stop_route_is_pinned():
    assert guard._OWNED_STOP_CALLS == {"run_contained", "run_contained_with_receipt", "spawn_in_capped_job"}
    assert guard._OWNED_JOB_STOPS == {"TerminateJobObject", "CloseHandle"}
    assert guard._OWNED_JOB_MAKERS == {"CreateJobObjectW", "create_capped_job"}
    assert not guard._PY_SINK.search("TerminateJobObject(job, 1); CloseHandle(job); close()")


def test_a_looked_up_pid_killed_beside_an_owned_runner_still_denies(tmp_path):
    body = _OWNED_RUNNER_SCRIPT + "for c in psutil.net_connections():\n    os.kill(c.pid, 9)\n"
    _write(tmp_path, "mixed.py", "import os\n" + body)
    assert denied("python mixed.py", tmp_path)


@pytest.mark.parametrize("name,body", [
    ("loop_kill.py", "import os, psutil\nfor c in psutil.net_connections():\n    os.kill(c.pid, 9)\n"),
    ("iter_kill.py", "import psutil\nfor p in psutil.process_iter():\n    p.kill()\n"),
    ("iter_terminate.py", "import psutil\nprocs = list(psutil.process_iter())\nprocs[0].terminate()\n"),
    ("helper_return.py",
     "import os, psutil\ndef pids():\n    return [c.pid for c in psutil.net_connections()]\nos.kill(pids()[0], 9)\n"),
    ("helper_param.py",
     "import os, psutil\ndef reap(pid):\n    os.kill(pid, 9)\nfor c in psutil.net_connections():\n    reap(c.pid)\n"),
    ("lambda_return.py",
     "import os, psutil\nget = lambda: psutil.net_connections()[0].pid\nos.killpg(get(), 9)\n"),
    ("taskkill_pid.py",
     "import subprocess, psutil\npid = psutil.net_connections()[0].pid\n"
     "subprocess.run(['taskkill', '/PID', str(pid), '/F'])\n"),
    ("taskkill_tree.py",
     "import subprocess, psutil\nfor p in psutil.process_iter():\n"
     "    subprocess.run(['taskkill', '/T', '/PID', str(p.pid)])\n"),
    ("taskkill_im.py", "import subprocess\nsubprocess.run(['taskkill', '/IM', 'node.exe', '/F'])\n"),
    ("pkill.py", "import os\nos.system('pkill -f derive')\n"),
    ("killall.py", "import subprocess\nsubprocess.run(['killall', 'node'])\n"),
    ("stop_process.py", "import subprocess\nsubprocess.run(['powershell', 'Stop-Process -Name node'])\n"),
    ("netstat_pid.py",
     "import os, subprocess\nout = subprocess.check_output(['netstat', '-ano'], text=True)\n"
     "os.kill(int(out.split()[-1]), 9)\n"),
    ("syntax_error.py", "import os, psutil\nc = psutil.net_connections(\nos.kill(1, 9)\n"),
])
def test_a_python_script_kill_fed_by_a_lookup_still_denies(tmp_path, name, body):
    _write(tmp_path, name, body)
    reason = denied(f"python {name}", tmp_path)
    assert reason and f"in script {name}" in reason


def test_a_python_kill_of_a_spawned_child_beside_an_unfed_lookup_is_allowed(tmp_path):
    body = (
        "import os, psutil, subprocess\n"
        "listening = [c.laddr.port for c in psutil.net_connections()]\n"
        "child = subprocess.Popen(['sleep', '9'])\n"
        "print(listening)\n"
        "os.kill(child.pid, 9)\n"
        "child.kill()\n"
    )
    _write(tmp_path, "spawned.py", body)
    assert denied("python spawned.py", tmp_path) is None


def test_a_tree_kill_of_an_own_popen_child_beside_a_read_only_name_check_is_allowed(tmp_path):
    body = (
        "import subprocess, psutil\n"
        "def another_editor_running():\n"
        "    return any(p.name() == 'editor.exe' for p in psutil.process_iter())\n"
        "proc = subprocess.Popen(['editor'])\n"
        "if another_editor_running():\n"
        "    print('busy')\n"
        "subprocess.run(['taskkill', '/F', '/T', '/PID', str(proc.pid)])\n"
    )
    _write(tmp_path, "pilot_a.py", body)
    assert denied("python pilot_a.py", tmp_path) is None


def test_terminate_of_an_own_popen_child_beside_a_process_iter_loop_in_another_function_is_allowed(tmp_path):
    body = (
        "import subprocess, psutil\n"
        "def editor_running():\n"
        "    for proc in psutil.process_iter(['name']):\n"
        "        if proc.info['name'] == 'editor.exe':\n"
        "            return True\n"
        "    return False\n"
        "def run():\n"
        "    proc = subprocess.Popen(['editor'])\n"
        "    try:\n"
        "        proc.wait(timeout=5)\n"
        "    except subprocess.TimeoutExpired:\n"
        "        proc.terminate()\n"
        "        proc.kill()\n"
        "if not editor_running():\n"
        "    run()\n"
    )
    _write(tmp_path, "pilot_b.py", body)
    assert denied("python pilot_b.py", tmp_path) is None


@pytest.mark.parametrize("name,body", [
    ("iter_terminate_fn.py",
     "import subprocess, psutil\n"
     "def run():\n    proc = subprocess.Popen(['x'])\n    proc.wait()\n"
     "def reap():\n    for proc in psutil.process_iter():\n        proc.terminate()\n"),
    ("iter_tree.py",
     "import subprocess, psutil\nproc = subprocess.Popen(['x'])\n"
     "for p in psutil.process_iter():\n"
     "    subprocess.run(['taskkill', '/F', '/T', '/PID', str(p.pid)])\n"),
    ("rebound.py",
     "import os, subprocess, psutil\nproc = subprocess.Popen(['x'])\n"
     "proc = psutil.net_connections()[0]\nos.kill(proc.pid, 9)\n"),
    ("unparsable_tree.py",
     "import subprocess, psutil\nlist(psutil.process_iter()\nproc = subprocess.Popen(['x'])\n"
     "subprocess.run(['taskkill', '/T', '/PID', str(proc.pid)])\n"),
])
def test_a_lookup_pid_reaching_a_kill_denies_beside_an_own_popen_child(tmp_path, name, body):
    _write(tmp_path, name, body)
    assert denied(f"python {name}", tmp_path)


_LOOKUPS = (
    "import os, subprocess, psutil\n"
    "def names():\n"
    "    return subprocess.run(['powershell', '-Command', 'Get-CimInstance Win32_Process'],"
    " capture_output=True).stdout\n"
    "def pids():\n"
    "    return [p.pid for p in psutil.process_iter()]\n"
)
_MARKED = "process = subprocess.Popen(['sleep', names()])\n"


@pytest.mark.parametrize("body", [
    pytest.param(
        "def sup(process, target):\n    process.kill()\n"
        "def go(argv):\n    process = subprocess.Popen(argv)\n    sup(process, names())\n"
        "go(['sleep', '1'])\n", id="reproduction"),
    pytest.param(
        "def sup(target, process):\n    process.kill()\n"
        "def go(argv):\n    process = subprocess.Popen(argv)\n    sup(process=process, target=names())\n"
        "go(['sleep', '1'])\n", id="keyword"),
    pytest.param("def sup(process):\n    process.kill()\n" + _MARKED + "sup(process)\n", id="looked_up_launch_args"),
    pytest.param("def sup(process):\n    process.kill()\n" + _MARKED + "sup(process=process)\n", id="marked_keyword"),
    pytest.param(
        "def last(process):\n    process.terminate()\n"
        "def sup(process):\n    last(process)\n" + _MARKED + "sup(process)\n", id="two_functions"),
    pytest.param(
        "def sup(process, n):\n    if n:\n        sup(process, n - 1)\n    process.kill()\n"
        + _MARKED + "sup(process, 3)\n", id="recursive"),
    pytest.param(
        "def sup(process):\n    subprocess.run(['taskkill', '/F', '/PID', str(process.pid)])\n"
        + _MARKED + "sup(process)\n", id="taskkill_pid"),
    pytest.param(
        "def run(process):\n    process.kill()\n" + _MARKED + "run(process)\nsubprocess.run(['ls'])\n",
        id="name_shared_with_a_module_attribute"),
])
def test_a_kill_on_an_own_handle_received_as_a_parameter_is_allowed(tmp_path, body):
    _write(tmp_path, "own_child.py", _LOOKUPS + body)
    assert denied("python own_child.py", tmp_path) is None


_SUP = "def sup(process):\n    process.kill()\n"


@pytest.mark.parametrize("body", [
    pytest.param(_SUP + "for p in psutil.process_iter():\n    sup(p)\n", id="position"),
    pytest.param(_SUP + "for p in psutil.process_iter():\n    sup(process=p)\n", id="keyword"),
    pytest.param(_SUP + "sup(*psutil.process_iter())\n", id="star_args"),
    pytest.param(_SUP + "sup(**{'process': next(psutil.process_iter())})\n", id="star_kwargs"),
    pytest.param(
        "def sup(a, b):\n    os.kill(b, 9)\nrest = [1]\nsup(*rest, pids()[0])\n", id="after_star"),
    pytest.param("def sup(*rest):\n    os.kill(rest[0], 9)\nsup(*pids())\n", id="into_varargs"),
    pytest.param("def sup(pid):\n    os.kill(pid, 9)\nsup(pids()[0])\n", id="os_kill"),
    pytest.param("def sup(pid):\n    os.kill(pid, 9)\nsup(pid=pids()[0])\n", id="os_kill_keyword"),
    pytest.param(
        _SUP + _MARKED + "sup(process)\nfor p in psutil.process_iter():\n    sup(p)\n", id="one_bad_site"),
    pytest.param(
        "def sup(process=None):\n    process.kill()\n" + _MARKED + "sup(process)\nsup()\n", id="omitted"),
    pytest.param(_SUP + _MARKED + "sup(process)\ncallback = sup\n", id="passed_as_value"),
    pytest.param(_SUP + _MARKED + "sup(process)\nother.sup(1)\n", id="attribute_reference"),
    pytest.param(_SUP + _MARKED, id="no_call_site"),
    pytest.param(
        "def sup(process):\n    sup(process)\n    process.kill()\n" + _MARKED, id="only_calls_itself"),
    pytest.param(
        "def a(process):\n    b(process)\n    process.kill()\ndef b(process):\n    a(process)\n" + _MARKED,
        id="cycle_with_no_handle"),
    pytest.param(
        "def sup(process):\n    process = next(psutil.process_iter())\n    process.kill()\n"
        + _MARKED + "sup(process)\n", id="reassigned"),
    pytest.param(
        "def sup(process):\n    def swap():\n        nonlocal process\n        process = next(psutil.process_iter())\n"
        "    swap()\n    process.kill()\n" + _MARKED + "sup(process)\n", id="reassigned_nonlocal"),
    pytest.param(
        "class Reaper:\n    def sup(self, process):\n        process.kill()\n"
        "for p in psutil.process_iter():\n    Reaper().sup(p)\n", id="method"),
    pytest.param(
        _SUP + _MARKED + "sup(process)\nclass Other:\n    def sup(self, process):\n        process.kill()\n",
        id="name_defined_twice"),
    pytest.param(_SUP + "handle = next(psutil.process_iter())\nsup(handle)\n", id="unlaunched_handle"),
    pytest.param(
        "def wrap(f):\n    return f\n@wrap\n" + _SUP + _MARKED + "sup(process)\n", id="decorated"),
    pytest.param(
        "def sup(process):\n    match next(psutil.process_iter()):\n        case process:\n            pass\n"
        "    process.kill()\n" + _MARKED + "sup(process)\n", id="reassigned_match"),
])
def test_a_looked_up_target_reaching_a_kill_through_a_parameter_denies(tmp_path, body):
    _write(tmp_path, "reap.py", _LOOKUPS + body)
    assert denied("python reap.py", tmp_path)


def test_the_deny_reason_names_the_lookup_that_feeds_the_kill(tmp_path):
    body = (
        "import os, psutil\n"
        "print(psutil.process_iter())\n"
        "os.kill(psutil.net_connections()[0].pid, 9)\n"
    )
    _write(tmp_path, "label.py", body)
    reason = denied("python label.py", tmp_path)
    assert reason and "net_connections" in reason


@pytest.mark.parametrize("tail", ["", "child.kill()\n", "rows = psutil.process_iter()\n"])
def test_a_long_script_without_both_a_kill_and_a_lookup_is_not_walked(tmp_path, monkeypatch, tail):
    """The walk unparsed every node: 1.2 s for a script of 315 KB, past the half second a Codex question has."""
    _write(tmp_path, "long.py", "import psutil\n" + "x = [i for i in range(3)]\n" * 50 + tail)
    monkeypatch.setattr(guard.ast, "unparse", lambda _node: pytest.fail("unparsed"))
    guard._scan_python.cache_clear()
    assert denied("python long.py", tmp_path) is None


def test_only_code_around_a_lookup_is_unparsed(tmp_path, monkeypatch):
    filler = "".join(f"v{i} = [i for i in range({i})]\n" for i in range(200))
    _write(tmp_path, "reap.py", filler + "import os, psutil\nfor p in psutil.process_iter():\n    os.kill(p.pid, 9)\n")
    seen = []
    real = guard.ast.unparse
    monkeypatch.setattr(guard.ast, "unparse", lambda node: seen.append(node) or real(node))
    guard._scan_python.cache_clear()
    assert denied("python reap.py", tmp_path)
    assert 0 < len(seen) < 60, len(seen)
