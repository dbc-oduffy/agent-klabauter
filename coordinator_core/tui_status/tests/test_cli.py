from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

ROOT = Path(__file__).resolve().parents[3]


def run(host, stdin, tmp_path):
    env = {**os.environ, "COORDINATOR_SETTINGS_HOME": str(tmp_path), "PYTHONIOENCODING": "utf-8"}
    return subprocess.run([sys.executable, "-m", "coordinator_core.tui_status", host], input=stdin, text=True,
                          encoding="utf-8", capture_output=True, cwd=ROOT, env=env, timeout=30)


def test_grok_stdin_prints_name_context_and_spend(tmp_path):
    peers = tmp_path / "unimatrix" / "peers.json"
    peers.parent.mkdir()
    peers.write_text(json.dumps({"peers": [{"vendor": "grok", "target": "s1", "name": "grok-one"}]}), encoding="utf-8")
    (tmp_path / "unimatrix" / "router").mkdir()
    (tmp_path / "unimatrix" / "router" / "footer-routes.json").write_text(
        json.dumps({"grok": {"s1": "grok-one"}}), encoding="utf-8")
    payload = {"session_id": "s1", "context_window": {"remaining_percentage": 60},
               "auto_compact_threshold_percent": 80, "cost": {"total_cost_usd": 2}}
    done = run("grok", json.dumps(payload), tmp_path)
    assert done.returncode == 0
    assert done.stdout.strip() == "grok-one · ## 50% ctx · ~$2.00 · wf idle"
    assert "unknown" not in done.stdout and "▰" not in done.stdout and "▱" not in done.stdout


def test_agy_stdin_without_threshold_prints_labelled_window_context(tmp_path):
    done = run("agy", json.dumps({"session_id": "x", "remaining_percentage": 70, "cost": 1}), tmp_path)
    assert done.returncode == 0
    assert done.stdout.strip() == "▰▰▱▱▱ 30% win · ~$1.00 · wf idle"


def test_no_argument_prints_one_line_per_family_and_a_conformant_count(tmp_path):
    env = {**os.environ, "COORDINATOR_SETTINGS_HOME": str(tmp_path), "PYTHONIOENCODING": "utf-8"}
    done = subprocess.run([sys.executable, "-m", "coordinator_core.tui_status"], text=True, encoding="utf-8",
                          capture_output=True, cwd=ROOT, env=env, timeout=60)
    assert done.returncode == 0
    lines = done.stdout.splitlines()
    assert [line.split(":", 1)[0] for line in lines[:6]] == ["claude", "codex", "grok", "agy", "vibe", "muse"]
    assert lines[6].startswith("conformant ") and lines[6].endswith("/6")


def test_bad_json_or_unknown_host_exits_zero_with_unknown(tmp_path):
    for host, stdin in (("grok", "{not json"), ("agy", ""), ("nope", "{}"), ("grok", "[1]")):
        done = run(host, stdin, tmp_path)
        assert done.returncode == 0 and done.stdout.strip() == "unknown · unknown"
