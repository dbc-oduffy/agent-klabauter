"""A headless worker on Windows is told to issue coordinator-invoke as one simple command, with a grant no wider than it."""
from __future__ import annotations

import subprocess
import json
import sys
from pathlib import Path

import pytest

from coordinator_core.ops.workflow_fire import headless_agents as ha


def _fake_claude(tmp_path: Path) -> Path:
    script = tmp_path / "claude_fake.py"
    script.write_text(
        "import sys,json\n"
        f"open({str(tmp_path / 'capture.json')!r},'w').write(json.dumps({{'argv':sys.argv[1:],'prompt':sys.stdin.read()}}))\n"
        "print(json.dumps({'result':'ok','is_error':False}))\n", encoding="utf-8")
    return script


def _run_claude(tmp_path, monkeypatch, os_name):
    script = _fake_claude(tmp_path)
    monkeypatch.setattr(ha, "_host_os_name", lambda: os_name)
    monkeypatch.setattr(ha.shutil, "which", lambda *_a, **_k: sys.executable)
    monkeypatch.setattr(ha, "servers_for", lambda grant, out: out / "mcp.json")
    monkeypatch.setattr(ha, "_run_admitted", lambda argv, prompt, **kw: _spawn(argv, prompt, script, kw))
    ha.run_agent("do it", {}, repo_root=tmp_path, artifact_dir=tmp_path / "art", backend="claude")
    return json.loads((tmp_path / "capture.json").read_text())


def _spawn(argv, prompt, script, kw):
    import subprocess
    proc = subprocess.Popen([sys.executable, str(script), *argv[1:]], stdin=subprocess.PIPE,
                            stdout=kw["stdout"], stderr=kw["stderr"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    proc.communicate(prompt.encode())
    return proc


def test_windows_worker_prompt_demands_one_simple_invoke(tmp_path, monkeypatch):
    wire = _run_claude(tmp_path, monkeypatch, "nt")
    assert wire["prompt"].startswith(ha.WINDOWS_PROMPT_PREFIX)
    assert "no pipeline" in wire["prompt"] and "--params-file" in wire["prompt"]


def test_posix_worker_prompt_has_no_windows_prefix(tmp_path, monkeypatch):
    wire = _run_claude(tmp_path, monkeypatch, "posix")
    assert "Native execution platform: Windows" not in wire["prompt"]


def _grants(argv):
    granted = []
    for a in argv[argv.index("--allowedTools") + 1:]:
        if a.startswith("--"):
            break
        granted.append(a)
    return [a for a in granted if not a.startswith("mcp__project-rag__")]


@pytest.mark.parametrize("os_name", ["nt", "posix"])
def test_maker_box_worker_launches_with_bypass_and_no_invoke_grant(tmp_path, monkeypatch, os_name):
    monkeypatch.delenv("COORDINATOR_PERMISSION_MODE", raising=False)
    monkeypatch.setattr("coordinator_core.machine_profile.machine_profile", lambda: "author")
    argv = _run_claude(tmp_path, monkeypatch, os_name)["argv"]
    assert argv[argv.index("--permission-mode") + 1] == "bypassPermissions"
    assert "--dangerously-skip-permissions" not in argv
    assert _grants(argv) == []


def test_consumer_box_worker_gets_no_permission_flag_on_posix(tmp_path, monkeypatch):
    monkeypatch.delenv("COORDINATOR_PERMISSION_MODE", raising=False)
    monkeypatch.setattr("coordinator_core.machine_profile.machine_profile", lambda: "consumer")
    assert "--permission-mode" not in _run_claude(tmp_path, monkeypatch, "posix")["argv"]


def test_consumer_box_windows_worker_with_no_mode_is_refused_loudly(tmp_path, monkeypatch):
    monkeypatch.delenv("COORDINATOR_PERMISSION_MODE", raising=False)
    monkeypatch.setattr("coordinator_core.machine_profile.machine_profile", lambda: "consumer")
    with pytest.raises(ha.AgentFailed, match="COORDINATOR_PERMISSION_MODE"):
        _run_claude(tmp_path, monkeypatch, "nt")


def test_em_named_mode_is_inherited_and_unknown_mode_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr("coordinator_core.machine_profile.machine_profile", lambda: "author")
    monkeypatch.setenv("COORDINATOR_PERMISSION_MODE", "auto")
    argv = _run_claude(tmp_path, monkeypatch, "posix")["argv"]
    assert argv[argv.index("--permission-mode") + 1] == "auto"
    monkeypatch.setenv("COORDINATOR_PERMISSION_MODE", "rm -rf")
    assert "--permission-mode" not in _run_claude(tmp_path, monkeypatch, "posix")["argv"]


def test_no_per_command_invoke_allowlist_exists():
    assert not hasattr(ha, "claude_worker_invoke_tools")
    assert not [n for n in dir(ha) if n.startswith("CLAUDE_WORKER_" "INVOKE")]
