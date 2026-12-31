"""Pins the optional ``prompt`` / ``session_id`` / ``wait`` seam on fire.py."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys

import pytest

from coordinator_core.ops.workflow_fire import fire
from coordinator_core.ops.workflow_fire.rag_tools import CLAUDE_WORKER_RAG_TOOLS, CLAUDE_WORKER_SPLIT_TOOLS
from coordinator_core.testing import git_setup
from pathlib import Path

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_PINNED_ARGV = [
    "claude",
    "-p",
    fire.render_prompt("/s/wf.js"),
    "--allowedTools",
    "Workflow", "Read", "Write", "Edit", "Bash", "PowerShell", "Grep", "Glob", "ToolSearch",
    *CLAUDE_WORKER_RAG_TOOLS, *CLAUDE_WORKER_SPLIT_TOOLS,
    "--plugin-dir",
    "/plug",
    "--disable-slash-commands",
    "--model",
    "haiku",
    "--max-turns",
    "4",
    "--output-format",
    "json",
]


def test_default_argv_is_pinned() -> None:
    assert fire.build_fire_command("/s/wf.js", "/plug") == _PINNED_ARGV


def test_prompt_and_session_id_appear_once() -> None:
    argv = fire.build_fire_command(
        "/s/wf.js", "/plug", prompt="PROMPT-X", session_id="sid-123"
    )
    assert argv.count("PROMPT-X") == 1
    assert argv.count("--session-id") == 1
    assert argv.count("sid-123") == 1
    assert argv[argv.index("--session-id") + 1] == "sid-123"
    assert fire.render_prompt("/s/wf.js") not in argv


def _stub_claude(tmp_path):
    body = (
        "import json, sys, time\n"
        "time.sleep(0.8)\n"
        "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False,"
        " 'result': 'ok', 'session_id': 'stub'}))\n"
        "sys.exit(3)\n"
    )
    py = tmp_path / "stub_claude.py"
    py.write_text(body, encoding="utf-8")
    if sys.platform == "win32":
        launcher = tmp_path / "stub_claude.cmd"
        launcher.write_text(f'@"{sys.executable}" "{py}" %*\r\n', encoding="utf-8")
    else:
        launcher = tmp_path / "stub_claude"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{py}" "$@"\n', encoding="utf-8")
        launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR)
    return launcher


def _repo_with_script(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    cnw = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    git_setup.run(["git", "init", "-q", str(repo)], check=True, creationflags=cnw)
    script = repo / "wf.js"
    script.write_text("// workflow\n", encoding="utf-8")
    return repo, script


def test_wait_returns_exited_record_with_classified_outcome(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fire, "resolve_plugin_dir", lambda: str(tmp_path))
    repo, script = _repo_with_script(tmp_path)
    stub = _stub_claude(tmp_path)

    def _no_liveness(*_a, **_k):
        raise AssertionError("wait=True must not reach pid-liveness polling")

    monkeypatch.setattr(fire, "_pid_alive", _no_liveness)

    record = fire.fire_workflow(
        str(script), cwd=str(repo), claude_bin=str(stub),
        prompt="custom", session_id="11111111-1111-4111-8111-111111111111", wait=True,
    )
    assert record["state"] == "exited"
    assert record["exit_code"] == 3
    assert record["outcome"] in ("clean", "failed", "truncated", "unknown")
    assert record["outcome"] != "unknown"
    assert record["command"].count("--session-id") == 1
    on_disk = json.loads(
        (fire._record_path(fire._registry_dir(str(repo)), record["fire_id"])).read_text("utf-8")
    )
    assert on_disk["state"] == "exited" and on_disk["exit_code"] == 3


def test_spawn_failure_with_session_id_raises_and_discards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fire, "resolve_plugin_dir", lambda: str(tmp_path))
    repo, script = _repo_with_script(tmp_path)
    with pytest.raises(fire.ChildSpawnFailedError):
        fire.fire_workflow(
            str(script), cwd=str(repo), claude_bin=str(tmp_path / "no-such-claude"),
            session_id="22222222-2222-4222-8222-222222222222",
        )
    reg = fire._registry_dir(str(repo))
    assert not [p for p in reg.glob("*.json")]


def test_a_waited_fire_of_a_chaining_run_stamps_its_child_due_and_starts_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger
    from coordinator_core.ops.workflow_fire import headless
    from coordinator_core.ops.workflow_fire.tests.test_fire import _chained_child, _stage_run

    monkeypatch.setattr(fire, "resolve_plugin_dir", lambda: str(tmp_path))
    repo, script = _repo_with_script(tmp_path)
    _stage_run(repo, "run-seam", "sizing")
    ledger.bind_verified_route(repo, "run-seam", {
        "version": 1, "session_id": "33333333-3333-4333-8333-333333333333", "provider": "claude",
    })
    child = _chained_child(repo, "run-seam")
    launched = []

    def _launcher(script_path, **kwargs):
        assert kwargs["run_id"] == child and kwargs["backend"] == "claude"
        launched.append(script_path)
        return {"fire_id": "d" * 32}

    monkeypatch.setattr(headless, "start", _launcher)
    record = fire.fire_workflow(
        str(script), cwd=str(repo), claude_bin=str(_stub_claude(tmp_path)), run_id="run-seam",
        session_id="33333333-3333-4333-8333-333333333333", wait=True,
    )
    assert record["outcome"] == "chained"
    assert record["chained"]["child_run_id"] == child
    assert record["chained"]["due"] is True and record["chained"]["started"] is False
    assert launched == []
    stamp = fire.start_due_chained_child(repo, record)
    assert stamp["started"] is True and len(launched) == 1 and child in launched[0]


def test_prompt_never_inlines_json_and_forward_slashes_windows_paths() -> None:
    prompt = fire.render_prompt(r"E:\coordinator-content-repo\scratch\wf.js")
    assert "\\" not in prompt
    assert "'<json>'" not in prompt
    params = "E:/coordinator-content-repo/scratch/wf.js.terminal-params.json"
    quoted = f"'{params}'" if sys.platform == "win32" else params
    assert f"--params-file {quoted} " in prompt
