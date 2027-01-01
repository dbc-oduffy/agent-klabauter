"""After a full remove, the singularity check is clean.

Builds the post-remove sandbox with coordinator/tests/uninstall/harness.py, runs the real
full-remove orchestration, then drives check_install_singularity.main.
"""

from __future__ import annotations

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
