"""After a full remove, the singularity check is clean and setup.py --check names no retired engine.

Builds the post-remove sandbox with coordinator/tests/uninstall/harness.py, runs the real
full-remove orchestration, then drives check_install_singularity.main and scripts/setup.py --check.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.install import check_install_singularity, uninstall_legs
from coordinator_core.install.receipt import InstallReceipt

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "coordinator" / "tests" / "uninstall"))
from harness import build_maximalist_sandbox  # noqa: E402

_STRIPPED_ENV = (
    "VIBE_HOME",
    "GROK_HOME",
    "COORDINATOR_DISABLE_MACHINE_MUTATION",
    "COORDINATOR_ROOT",
    "COORDINATOR_CLONE",
    "COORDINATOR_ENGINE_ROOT",
    "CLAUDE_PLUGIN_ROOT",
    "AGENT_KLABAUTER_ROOT",
)


@pytest.fixture
def removed_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Path:
    home = tmp_path / "home"
    build_maximalist_sandbox(home)
    settings_home = home / ".coordinator-claude-settings"
    for var in _STRIPPED_ENV:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("CLAUDE_HOME", str(home))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings_home))
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(settings_home / "machine-local"))
    monkeypatch.setattr(
        uninstall_legs,
        "_load_install_receipt",
        lambda: InstallReceipt(entries=(), reported_writer_ids=frozenset()),
    )
    if sys.platform == "win32":
        monkeypatch.setattr(uninstall_legs, "uninstall_strip_cmd_autorun", lambda: True)
        monkeypatch.setattr(uninstall_legs, "uninstall_strip_host_sampler_task", lambda: True)
    assert uninstall_legs.orchestrate_uninstall([]) == 0
    capsys.readouterr()
    return home


def test_singularity_exits_zero_with_no_tree_resolved_after_remove(
    removed_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = check_install_singularity.main([])
    captured = capsys.readouterr()
    assert rc == 0, captured.err
    assert "coordinator install singularity OK — no coordinator tree resolved" in captured.out


def test_setup_check_names_no_retired_engine_or_clone_instruction_after_remove(removed_home: Path) -> None:
    env = {k: v for k, v in os.environ.items() if k not in _STRIPPED_ENV}
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "setup.py"), "--check", "--skip-fleet-test-env"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    combined = (proc.stdout + proc.stderr).lower()
    assert "claude-klabauter" not in combined and "claude_klabauter" not in combined
    assert "agent-klabauter" not in combined
    assert "git clone" not in combined
    assert "no engine install" in combined
    assert proc.returncode != 0
