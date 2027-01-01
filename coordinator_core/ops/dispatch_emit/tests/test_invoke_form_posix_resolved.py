"""A POSIX worker prompt names coordinator-invoke by an already-resolved absolute path, runnable without a shell."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys

import pytest

from coordinator_core.codex_runner import workflow as agents

_SPELLING = '"${COORDINATOR_SETTINGS_HOME:-$HOME/.agent-coordinator-settings}/bin/coordinator-invoke"'

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX worker prompt form")


def test_worker_prompt_launcher_execs_without_a_shell(tmp_path, monkeypatch):
    home = tmp_path / "set tings"
    (home / "bin").mkdir(parents=True)
    stub = home / "bin" / "coordinator-invoke"
    stub.write_text("#!/bin/sh\necho ran:$1\n", encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))

    def spawn(argv, prompt, **_kw):
        raise OSError("stubbed spawn")

    monkeypatch.setattr(agents, "_run_admitted", spawn)
    monkeypatch.setattr(agents, "resolve_codex", lambda **_kw: [sys.executable])
    monkeypatch.setattr(agents, "preflight_auth", lambda **_kw: None)
    monkeypatch.setattr(agents, "_persona", lambda _t: "")
    monkeypatch.setattr(agents, "shape_codex_child", lambda *a, **kw: None)
    with pytest.raises(agents.AgentFailed):
        agents.run_agent(f"RUN: {_SPELLING} dispatch.emit", {}, repo_root=tmp_path,
                         artifact_dir=tmp_path / "art", backend="codex")
    text = (tmp_path / "art" / "prompt.txt").read_text(encoding="utf-8")
    line = next(l for l in text.splitlines() if l.startswith("RUN: "))
    assert "${" not in line
    argv = shlex.split(line[len("RUN: "):])
    assert argv[0] == (home / "bin" / "coordinator-invoke").as_posix()
    done = subprocess.run(argv, shell=False, capture_output=True, text=True, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert done.stdout.strip() == "ran:dispatch.emit"


def test_operation_allow_admits_the_resolved_launcher(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    rules = agents._operation_allow({"op_id": "dispatch.ask_gate"})
    assert f"Bash({(tmp_path / 'bin' / 'coordinator-invoke').as_posix()} dispatch.ask_gate:*)" in rules
