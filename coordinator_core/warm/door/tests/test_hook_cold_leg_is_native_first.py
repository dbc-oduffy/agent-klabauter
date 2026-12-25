"""A hook call the server did not answer is judged by the installed native program; Python only after that fails.

Every command below is question text on the door's stdin; nothing runs it.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from coordinator_core.install import native_engine
from coordinator_core.warm.door.tests import test_hook_post_delivery_reverdicts_cold as harness
from coordinator_core.warm.door.tests.test_hook_post_delivery_reverdicts_cold import (  # noqa: F401 -- fixtures
    built_door,
    repo,
    runtime_base,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.warm_tier]

_NATIVE = Path(__file__).resolve().parents[3] / "native"
_PYTHON_SAID = {"systemMessage": "python was asked"}


@pytest.fixture
def ask(built_door, tmp_path, runtime_base, repo, monkeypatch):
    system = native_engine.target()
    if system is None or not (_NATIVE / system / "routes.txt").is_file():
        pytest.skip("this release carries no native engine for this system")
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    monkeypatch.setattr(harness, "_OP", "hooks.dispatch_event")
    monkeypatch.setattr(harness, "_COLD_ENTRYPOINT", f"print({json.dumps(json.dumps(_PYTHON_SAID))})\n")
    given = harness._payload
    root = harness._engine_root(tmp_path)
    shutil.copytree(_NATIVE / system, root / "coordinator_core" / "native" / system)
    home = tmp_path / "settings-home"
    native_engine.install(root, home)

    def call(command: str, mode: str = "closes-after-request", **payload):
        body = {**json.loads(given(command, repo)), **payload}
        monkeypatch.setattr(harness, "_payload", lambda _command, _cwd: json.dumps(body).encode())
        proc = harness._run_door(built_door, root, runtime_base, mode, command, repo)
        assert proc.returncode == 0, proc.stderr
        text = proc.stdout.decode("utf-8").strip()
        return json.loads(text) if text else {}

    call.home = home
    call.program = next(home.glob("native/*/engine*"))
    return call


@pytest.mark.parametrize("mode", harness._MODES)
@pytest.mark.parametrize("command", ["git push --force origin main", "git clean -fd", "git reset --hard", "rm -rf state"])
def test_the_native_program_refuses_what_the_server_did_not_judge(ask, repo, mode, command):
    answer = ask(command, mode)
    assert harness._hso(answer).get("permissionDecision") == "deny", answer
    assert (repo / "state" / "handoffs" / "unsaved-baton.md").exists()


def test_a_harmless_command_passes_without_python(ask):
    assert ask("ls") == {}


def test_python_is_asked_when_native_is_switched_off(ask):
    native_engine.switch(ask.home, on=False)
    assert ask("ls") == _PYTHON_SAID


@pytest.mark.skipif(os.name == "nt", reason="the stand-in is a shell script")
@pytest.mark.parametrize(
    "script",
    ["exit 3", "kill -9 $$", "sleep 30", "cat >/dev/null; echo '{\"systemMessage\": \"Not checked: no rule\"}'"],
    ids=["fails", "dies", "hangs", "checked-nothing"],
)
def test_python_is_asked_when_the_native_program_does_not_judge(ask, script):
    ask.program.unlink()
    ask.program.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
    ask.program.chmod(0o755)
    assert ask("ls") == _PYTHON_SAID


def test_a_recording_call_is_not_judged_again(ask):
    assert "guard" in json.dumps(ask("ls", hook_event_name="PostToolUse"))
