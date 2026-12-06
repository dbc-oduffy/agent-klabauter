"""The portable engine command is bound to the argv-only runner at delivery, and that runner resolves the engine
root from machine-local when the agent shell inherits no COORDINATOR_ENGINE_ROOT, instead of dying
ModuleNotFoundError (a zero-run test leg)."""
import os
import shlex
import subprocess
import sys
from pathlib import Path

from coordinator_core.ops.dispatch_emit.engine_command import engine_module_command
from coordinator_core.ops.workflow_fire.worker_preamble import bind_engine_commands

ENGINE = Path(__file__).resolve().parents[4]
RUNNER = ENGINE / "coordinator_core" / "run_engine_module.py"


def _argv(module: str) -> list[str]:
    # -S: this interpreter's site-packages may already expose coordinator_core, which would hide the fallback.
    return [sys.executable, "-S", str(RUNNER), "-", module]


def _fake_machine_local(bin_dir: Path, value: str) -> None:
    bin_dir.mkdir()
    if os.name == "nt":
        (bin_dir / "machine-local.cmd").write_text(f"@echo {value}\r\n", encoding="utf-8")
    else:
        script = bin_dir / "machine-local"
        script.write_text(f"#!/bin/sh\necho '{value}'\n", encoding="utf-8")
        script.chmod(0o755)


def _env(bin_dir: Path) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in ("COORDINATOR_ENGINE_ROOT", "PYTHONPATH")}
    env["PATH"] = str(bin_dir)
    return env


def _run(tmp_path: Path, value: str) -> subprocess.CompletedProcess:
    bin_dir = tmp_path / "bin"
    _fake_machine_local(bin_dir, value)
    cwd = tmp_path / "consumer"
    cwd.mkdir()
    return subprocess.run(_argv("coordinator_core.ops.test_leg_run"), cwd=cwd, env=_env(bin_dir),
                          capture_output=True, text=True, timeout=120)


def test_unset_engine_root_resolves_through_machine_local(tmp_path):
    proc = _run(tmp_path, str(ENGINE))
    # Under -S a third-party engine dep (yaml) may be missing; the engine package itself must be found.
    assert "No module named 'coordinator_core'" not in proc.stderr
    last = (proc.stderr.strip().splitlines() or [""])[-1]
    assert not last.startswith("coordinator engine root unresolved")


def test_unresolvable_engine_root_exits_with_the_named_remedy(tmp_path):
    proc = _run(tmp_path, str(tmp_path / "no-engine-here"))
    assert proc.returncode != 0
    assert "ModuleNotFoundError" not in proc.stderr
    assert "machine-local set repos.agent_klabauter" in proc.stderr


def test_the_runner_never_names_the_agent_klabauter_registry_key():
    assert "repos.agent_klabauter" not in RUNNER.read_text(encoding="utf-8")
    assert "repos.agent_klabauter" not in engine_module_command("m", ".", "", portable=True, shell="bash")


def test_portable_shell_command_carries_no_inline_code_or_host_path():
    for shell in ("bash", "powershell"):
        command = engine_module_command("coordinator_core.ops.test_leg_run", ".", "--x", portable=True, shell=shell)
        assert command == "python -m coordinator_core.ops.test_leg_run --x"
        assert "-c" not in shlex.split(command) and str(ENGINE) not in command


def test_portable_command_is_bound_to_the_runner_at_delivery():
    command = engine_module_command("coordinator_core.ops.test_leg_run", ".", "", portable=True, shell="bash")
    assert "run_engine_module.py" in bind_engine_commands(f"Run `{command}` once.")


def test_non_portable_shell_command_is_the_runner_script_with_no_inline_code():
    for shell in ("bash", "powershell"):
        command = engine_module_command("coordinator_core.ops.test_leg_run", ".", "--x", shell=shell)
        assert "run_name" not in command and " -c " not in command
        assert " -P " not in command and "run_engine_module.py" in command
        assert command.endswith("coordinator_core.ops.test_leg_run --x") or command.endswith("'coordinator_core.ops.test_leg_run' --x")
