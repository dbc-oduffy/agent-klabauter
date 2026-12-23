"""The warm engine's status line equals the line a cold `python statusline.py` prints."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from coordinator_core.benchmarks import statusline_render_full_path as full_path
from coordinator_core.ops import invoke_from_argv
from coordinator_core.usage import session_cost

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _ROOT / "coordinator" / "bin" / "statusline.py"
_SESSION = "sl-warm-parity"


@pytest.fixture
def settings(tmp_path, monkeypatch) -> Path:
    home = tmp_path / "settings"
    home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", str(_ROOT))
    for name in ("NO_COLOR", "COLUMNS", "COORDINATOR_STATUSLINE_GAUGE",
                 "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE", "CLAUDE_CODE_AUTO_COMPACT_WINDOW"):
        monkeypatch.delenv(name, raising=False)
    return home


def _payload(tmp_path: Path, settings: Path) -> str:
    transcript = tmp_path / "projects" / f"{_SESSION}.jsonl"
    full_path._write_rows(transcript, 20, "claude-opus-5-5")
    result = session_cost.advance(
        str(transcript), settings / "state" / "session-cost" / f"{_SESSION}.json",
        now=time.time(), byte_budget=1 << 62)
    assert result["complete"]
    return json.dumps({
        "session_id": _SESSION,
        "transcript_path": str(transcript),
        "model": {"id": "claude-opus-5-5", "display_name": "Opus 5.5"},
        "effort": {"level": "high"},
        "workspace": {"project_dir": str(tmp_path / "a-rather-long-project-folder-name")},
        "context_window": {"used_percentage": 15, "context_window_size": 1000000},
    })


def _both(payload: str, cwd: Path) -> tuple[str, str]:
    warm = invoke_from_argv._run_entrypoint("statusline", [], str(cwd), payload)
    assert warm["exit_code"] == 0, warm["stderr"]
    cold = subprocess.run(
        [sys.executable, str(_SCRIPT)], input=payload.encode("utf-8"), capture_output=True,
        cwd=str(cwd), env=dict(os.environ), timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert cold.returncode == 0, cold.stderr.decode("utf-8", "replace")
    return warm["stdout"], cold.stdout.decode("utf-8")


@pytest.mark.parametrize("env", [{}, {"NO_COLOR": "1"}, {"COLUMNS": "30"}], ids=["priced", "no-color", "narrow"])
def test_the_served_line_equals_the_cold_line(tmp_path, settings, monkeypatch, env):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    warm, cold = _both(_payload(tmp_path, settings), tmp_path)
    assert warm == cold
    assert re.search(r"~\$\d+\.\d\d", warm), warm
    if "NO_COLOR" in env:
        assert "\x1b" not in warm
    if "COLUMNS" in env:
        assert len(re.sub(r"\x1b\[[0-9;]*m", "", warm).rstrip("\n")) <= 30


def test_malformed_stdin_renders_the_same_either_way(tmp_path, settings):
    warm, cold = _both("{not json", tmp_path)
    assert warm == cold == ""


def test_a_served_render_with_an_inner_command_asks_to_run_cold(tmp_path, settings, monkeypatch):
    payload = _payload(tmp_path, settings)
    (settings / "statusline-inner.json").write_text(
        json.dumps({"type": "command", "command": "my-own-statusline"}), encoding="utf-8")

    def refuse(*args, **kwargs):
        raise AssertionError(f"a served render started a process: {args!r}")

    monkeypatch.setattr(subprocess, "run", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)
    result = invoke_from_argv._run_entrypoint("statusline", [], str(tmp_path), payload)
    assert (result["exit_code"], result["stdout"]) == (75, "")
