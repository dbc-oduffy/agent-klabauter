"""Ask about command text only. Nothing is deleted and no computer is contacted."""

from __future__ import annotations

import json
import os

import pytest

from coordinator_core.bash_guards import _ps_blocks, dispatch
from coordinator_core.hooks.event_dispatch import dispatch_event

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_REFUSED = [
    "try { Remove-Item -Recurse -Force HOME } catch { }",
    "try\n{\n  Remove-Item -Recurse -Force HOME\n}\ncatch { Write-Output $_ }",
    "try { Get-Date } finally { Remove-Item -Recurse -Force HOME }",
    "try { Get-Date } catch [System.IO.IOException] { Remove-Item -Recurse -Force HOME }",
    "do { Remove-Item -Recurse -Force HOME } while ($false)",
    "Invoke-Command -ScriptBlock { Remove-Item -Recurse -Force HOME }",
    "Invoke-Command -NoNewScope { Get-Date; Remove-Item -Recurse -Force HOME }",
    "Start-Job { Remove-Item -Recurse -Force HOME }",
    "Measure-Command { try { Remove-Item -Recurse -Force HOME } catch { } }",
    "pwsh -Command \"try { Remove-Item -Recurse -Force HOME } catch { }\"",
    "Invoke-Command -ComputerName box -ScriptBlock { Remove-Item -Recurse -Force ~/dev }",
    "Invoke-Command -ScriptBlock { Get-Date; Remove-Item -Recurse -Force ~/dev } -ComputerName box",
    "Invoke-Command -Session $s { Remove-Item -Recurse -Force D:/dev }",
    "icm box { try { Remove-Item -Recurse -Force ~/dev } catch { } }",
    "pwsh -Command \"icm box { Remove-Item -Recurse -Force ~/dev }\"",
    "Get-ChildItem HOME -Recurse | Remove-Item -Force",
    "Get-ChildItem -Path HOME -Recurse -File | Remove-Item -Force",
    "gci HOME -r | ri -fo",
    "Get-ChildItem HOME -Recurse |\n  Remove-Item -Force",
    "try { Get-ChildItem HOME -Recurse | Remove-Item -Force } catch { }",
    "if ($x) { Get-ChildItem HOME -Recurse | Remove-Item -Recurse -Force }",
    "icm box { Get-ChildItem ~/dev -Recurse | Remove-Item -Force }",
]
#: Everyday lines. None may be refused.
_FREE = [
    "ssh box 'git status --short && git log --oneline -3'",
    "ssh box 'cd dev/app && git fetch && git merge --ff-only'",
    "ssh box 'tail -n 50 builds/app/log.txt'",
    "ssh box powershell -Command 'Get-ChildItem D:/builds -Recurse'",
    "try { Get-Content notes.txt } catch { Write-Output 'none' }",
    "try { Remove-Item one-file.tmp -Force } catch { }",
    "Invoke-Command -ComputerName box -ScriptBlock { Get-Process; git status }",
    "Invoke-Command -ComputerName box -ScriptBlock { Remove-Item -Recurse -Force ~/builds/app/old }",
    "Get-ChildItem HOME -Recurse -Filter *.log | Select-Object Name, Length",
    "Get-ChildItem HOME/scratch/none -Recurse -Filter *.tmp | Remove-Item -Force",
    "Get-ChildItem HOME/builds/none -Recurse -Include *.pyc | Remove-Item -Force",
    "Get-ChildItem HOME/scratch/none -Recurse | Remove-Item -Force",
    "Get-ChildItem HOME -Recurse | Remove-Item -Force -WhatIf",
    "icm box { Get-ChildItem ~/dev -Recurse -Filter *.tmp | Remove-Item -Force }",
    "Get-ChildItem HOME | Measure-Object",
    "Write-Output \"try { Remove-Item -Recurse -Force HOME }\"",
    "git commit -m 'icm box { Remove-Item -Recurse -Force ~/dev }'",
    "Get-Date # icm box { Remove-Item -Recurse -Force ~/dev }",
    "Get-Date # try { Remove-Item -Recurse -Force HOME }",
    "git commit -m 'Get-ChildItem HOME -Recurse | Remove-Item -Force'",
]


def _answers(text, tool, worker, cwd):
    payload = {"hook_event_name": "PreToolUse", "tool_name": tool, "cwd": str(cwd),
               "tool_input": {"command": text.replace("HOME", os.path.expanduser("~").replace("\\", "/"))},
               "session_id": "00000000-0000-0000-0000-000000000006"}
    if worker:
        payload.update(agent_id="deadbeef0123", agent_type="coordinator:executor")
    for answer in (dispatch.evaluate_payload_json(json.dumps(payload)), dispatch_event(payload)):
        yield ((answer or {}).get("hookSpecificOutput") or {}).get("permissionDecision") == "deny"


@pytest.mark.parametrize("worker", [False, True], ids=["main", "worker"])
@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("text", _REFUSED)
def test_a_protected_folder_is_refused_in_every_spelling(tmp_path, text, tool, worker):
    assert list(_answers(text, tool, worker, tmp_path)) == [True, True]


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("text", _FREE)
def test_everyday_lines_stay_free(tmp_path, text, tool):
    assert list(_answers(text, tool, False, tmp_path)) == [False, False]


@pytest.mark.parametrize("text", _REFUSED + _FREE)
def test_a_respelled_command_needs_no_second_respelling(text):
    once = _ps_blocks.local_spelling(text)
    assert once is None or _ps_blocks.local_spelling(once) is None


def test_a_long_run_of_blocks_is_read_in_time():
    import time

    text = "try { icm box { Get-Date } } catch { } ; " * 1500
    start = time.process_time()
    _ps_blocks.local_spelling(text)
    _ps_blocks.remote_spelling(text)
    assert time.process_time() - start < 0.5
