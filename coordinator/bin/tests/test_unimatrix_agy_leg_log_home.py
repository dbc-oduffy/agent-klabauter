"""A pending agy leg started without AGY_LEG_LOG keeps its log and spool under settings-home unimatrix/agy-legs, never the engine tree."""
import importlib.util
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
CONV = "2a49865c-2678-4d7f-967e-cc9f86f19b99"


@pytest.fixture
def leg(tmp_path, monkeypatch):
    monkeypatch.delenv("AGY_LEG_LOG", raising=False)
    monkeypatch.delenv("AGY_LEG_SPOOL", raising=False)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", CONV)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    spec = importlib.util.spec_from_file_location("agy_leg_log_home", BIN / "unimatrix-agy-leg.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def legs_dir(tmp_path):
    return tmp_path / "settings" / "unimatrix" / "agy-legs"


def test_default_log_is_the_conversation_log_under_settings_home(leg, tmp_path):
    assert Path(leg.log_path()) == legs_dir(tmp_path) / f"{CONV}.log"


def test_default_log_without_a_conversation_id_is_the_generic_name_under_settings_home(leg, tmp_path, monkeypatch):
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID")
    assert Path(leg.log_path()) == legs_dir(tmp_path) / "unimatrix-agy-leg.log"


def test_default_spool_is_the_conversation_queue_beside_the_default_log(leg, tmp_path):
    assert Path(leg.spool_path()) == legs_dir(tmp_path) / f"{CONV}.queue.jsonl"


def test_default_log_creates_its_directory_so_the_first_write_lands(leg, tmp_path):
    path = Path(leg.log_path())
    assert path.parent == legs_dir(tmp_path)  # asserted before any write: a wrong default must not be written to
    leg.log("first-line")
    assert "first-line" in path.read_text(encoding="utf-8")


def test_default_spool_is_writable_without_any_override(leg, tmp_path):
    spool = Path(leg.spool_path())
    assert spool.parent == legs_dir(tmp_path)  # asserted before any write: a wrong default must not be written to
    leg.log("make-the-dir")
    msg_id = leg.enqueue("queued-under-settings-home")
    assert msg_id and "queued-under-settings-home" in spool.read_text(encoding="utf-8")


def test_unset_settings_home_refuses_naming_the_key(leg, monkeypatch):
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME")
    with pytest.raises(RuntimeError, match="COORDINATOR_SETTINGS_HOME"):
        leg.log_path()


def test_nothing_defaults_into_the_engine_tree(leg, tmp_path):
    assert BIN not in Path(leg.log_path()).parents
    assert BIN not in Path(leg.spool_path()).parents


def test_explicit_log_override_still_wins_and_the_spool_follows_it(leg, tmp_path, monkeypatch):
    monkeypatch.setenv("AGY_LEG_LOG", str(tmp_path / "elsewhere" / "late.log"))
    assert leg.log_path() == str(tmp_path / "elsewhere" / "late.log")
    assert Path(leg.spool_path()) == tmp_path / "elsewhere" / f"{CONV}.queue.jsonl"


def test_explicit_spool_override_still_wins(leg, tmp_path, monkeypatch):
    monkeypatch.setenv("AGY_LEG_SPOOL", str(tmp_path / "custom.queue.jsonl"))
    assert leg.spool_path() == str(tmp_path / "custom.queue.jsonl")


def test_hook_and_leg_concurrent_writes_share_the_cap(leg, tmp_path):
    spec = importlib.util.spec_from_file_location("agy_pretool_log", BIN / "unimatrix-agy-hook-pretool.py")
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    path = Path(leg.log_path())
    path.write_bytes(b"x" * (1024 * 1024 + 1))
    gate = threading.Barrier(2)

    def write_hook():
        gate.wait(timeout=3)
        for _ in range(10):
            hook.log_hook(CONV, "PreToolUse", path.parent)

    thread = threading.Thread(target=write_hook)
    thread.start()
    gate.wait(timeout=3)
    for _ in range(10):
        leg.log("leg-line")
    thread.join(timeout=3)
    assert not thread.is_alive()
    data = path.read_text(encoding="utf-8")
    assert len(data.encode()) <= 1024 * 1024
    assert data.count("hook PreToolUse\n") == data.count("leg-line\n") == 10


def test_hook_executable_and_leg_writer_share_the_cap(leg, tmp_path):
    path = Path(leg.log_path())
    path.write_bytes(b"x" * (leg.LOG_MAX_BYTES + 1))
    # Exercise the actual hook executable without attaching a lifecycle engine.
    for index in range(3):
        result = subprocess.run(
            [sys.executable, str(BIN / "unimatrix-agy-hook-pretool.py"),
             "--event", "PostToolUse", "--engine-root", str(tmp_path)],
            input=json.dumps({"conversationId": CONV}), text=True,
            capture_output=True, check=True, timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert json.loads(result.stdout) == {}
        assert path.stat().st_size <= leg.LOG_MAX_BYTES
        leg.log(f"leg-line-{index}")
        assert path.stat().st_size <= leg.LOG_MAX_BYTES
    data = path.read_text(encoding="utf-8")
    assert data.count("hook PostToolUse\n") == 3
    assert all(f"leg-line-{index}\n" in data for index in range(3))


def test_retired_log_lock_blocks_hook_creation_but_keeps_leg_writes(leg):
    path = Path(leg.log_path())
    leg.log("old writer")
    with leg._delivery()._locked(path):
        leg.mark_child_log_retired(path)
        path.unlink()

    leg.append_log(path, "late hook", allow_create=lambda: True)
    assert not path.exists()
    leg.log("replacement writer")
    leg.append_log(path, "active hook", allow_create=lambda: True)
    assert "replacement writer" in path.read_text()
    assert "active hook" in path.read_text()
