"""Tests for the Codex hook failure receipts doctor layer."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

from coordinator_core.ops import doctor
from coordinator_core.ops import doctor_hook_receipts as layer_mod

_AGENT_KLABAUTER_ROOT = Path(__file__).resolve().parents[3]


def _seed(home: Path, name: str, **fields) -> Path:
    directory = home / "hook-receipts" / "codex"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(json.dumps(fields), encoding="utf-8")
    return path


def test_subdir_literal_equals_the_receipt_module_constant():
    path = _AGENT_KLABAUTER_ROOT / "coordinator" / "bin" / "_unimatrix" / "hook_receipt.py"
    spec = importlib.util.spec_from_file_location("hook_receipt_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert layer_mod.RECEIPT_SUBDIR == module.RECEIPT_SUBDIR


def test_no_receipts_is_ok_with_an_info_line(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    layer = layer_mod.hook_receipts_layer()
    assert layer.name == "Codex hook failure receipts"
    assert layer.status == "ok"
    assert [f.severity for f in layer.findings] == ["info"]


def test_seeded_receipt_shows_event_and_exit_code(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    _seed(tmp_path, "20261203T221000Z-SessionStart-7.json", event="SessionStart", exit_code=3,
          ts="2026-12-03T22:10:00Z", hook_source="user", host="box", executable="python body.py",
          stderr_tail="boom\nline")
    layer = layer_mod.hook_receipts_layer()
    assert layer.status == "ok"
    message = layer.findings[0].message
    assert "event=SessionStart" in message and "exit=3" in message and "boom line" in message


def test_newest_first_and_capped_at_ten(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    for i in range(13):
        _seed(tmp_path, f"202612031200{i:02d}Z-Stop-1.json", event=f"E{i:02d}", exit_code=1)
    layer = layer_mod.hook_receipts_layer()
    messages = [f.message for f in layer.findings]
    assert len(messages) == 11
    assert "event=E12" in messages[0] and "event=E03" in messages[9]
    assert "3 older receipts" in messages[10]


def test_unreadable_receipt_is_one_info_line_and_never_raises(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    directory = tmp_path / "hook-receipts" / "codex"
    directory.mkdir(parents=True)
    (directory / "20261203T221000Z-Stop-1.json").write_text("{not json", encoding="utf-8")
    (directory / "20261203T221001Z-Stop-1.json").write_text("[1]", encoding="utf-8")
    layer = layer_mod.hook_receipts_layer()
    assert layer.status == "ok"
    assert len(layer.findings) == 2
    assert all("unreadable receipt" in f.message for f in layer.findings)


def test_extract_script_path_returns_the_body_not_the_runner():
    argv = ["python3", "/x/unimatrix-hook-run.py", "--event", "Stop", "--source", "user", "--", "/x/body.py", "a"]
    assert doctor._extract_script_path(argv) == "/x/body.py"
    assert doctor._extract_script_path(["python3", "/x/body.py"]) == "/x/body.py"
    assert doctor._extract_script_path(["python3", "hooks\\unimatrix-hook-run.py", "--", "hooks\\b.py"]) == "hooks\\b.py"
