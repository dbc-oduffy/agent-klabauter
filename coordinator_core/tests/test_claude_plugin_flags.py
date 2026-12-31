"""The flags that load the coordinator plugin and its hooks module, and that every start of Claude takes them from one place."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core import claude_plugin_flags as flags
from coordinator_core.ops.workflow_fire import fire, worker_scope

ROOT = Path(flags.__file__).resolve().parents[1]


def checkout(tmp_path: Path, *parts: str) -> Path:
    for name in ("coordinator", *(f"hooks-module/{part}" for part in parts)):
        manifest = tmp_path / name / ".claude-plugin" / "plugin.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text("{}", encoding="utf-8")
    return tmp_path / "coordinator"


def folders(argv: list[str]) -> list[str]:
    return [value for flag, value in zip(argv, argv[1:]) if flag == "--plugin-dir"]


def test_the_module_comes_ahead_of_the_coordinator(tmp_path):
    folder = checkout(tmp_path, "watch", "module")
    want = [str(tmp_path / "hooks-module" / "watch"), str(tmp_path / "hooks-module" / "module"), str(folder)]
    assert folders(flags.plugin_dir_flags(folder)) == want
    assert folders(fire.build_fire_command("s.js", str(folder))) == want
    assert folders(worker_scope.resolve_worker_scope(plugin_root_resolver=lambda: str(folder)).argv) == want


@pytest.mark.parametrize("parts", [(), ("watch",), ("module",)])
def test_half_a_module_is_none(tmp_path, parts):
    folder = checkout(tmp_path, *parts)
    assert flags.plugin_dir_flags(str(folder)) == ["--plugin-dir", str(folder)]


def test_the_registered_checkout_is_loaded_unless_the_caller_chose(tmp_path, monkeypatch):
    folder = checkout(tmp_path, "watch", "module")
    monkeypatch.setattr("coordinator_core.content_root.read_content_root", lambda: str(tmp_path))
    assert flags.registered_plugin_flags() == flags.plugin_dir_flags(folder)
    assert flags.registered_plugin_flags(["--model", "m"]) == flags.plugin_dir_flags(folder)
    for chosen in (["--plugin-dir", "/p"], ["--plugin-dir=/p"], ["--bare"]):
        assert flags.registered_plugin_flags(chosen) == []
    monkeypatch.setattr("coordinator_core.content_root.read_content_root", lambda: str(tmp_path / "none"))
    assert flags.registered_plugin_flags() == []


@pytest.mark.spawns_process
def test_the_file_loads_without_the_engine(tmp_path):
    folder = checkout(tmp_path, "watch", "module")
    code = ("import importlib.util, sys; spec = importlib.util.spec_from_file_location('f', sys.argv[1]); "
            "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); print(len(m.plugin_dir_flags(sys.argv[2])), "
            "any(name.partition('.')[0] == 'coordinator_core' for name in sys.modules))")
    done = subprocess.run([sys.executable, "-I", "-c", code, flags._shared().__file__, str(folder)], capture_output=True, text=True,
                          timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert done.stdout.split() == ["6", "False"], done.stderr


@pytest.mark.parametrize("path", [
    "coordinator_core/codex_runner/workflow.py",
    "coordinator_core/ops/agent_leg_remote.py",
    "coordinator_core/ops/workflow_fire/fire.py",
    "coordinator_core/ops/workflow_fire/worker_scope.py",
    "coordinator_core/bash_guards/guard_headless_claude_plugin_dir.py",
    "coordinator/bin/claude-author.py",
    "coordinator/bin/coordinator-subsession.py",
    "coordinator/bin/headless-em-launch.py",
])
def test_no_start_writes_the_flags_itself(path):
    text = (ROOT / path).read_text(encoding="utf-8")
    assert "claude_plugin_flags" in text
    assert '"hooks-module"' not in text
