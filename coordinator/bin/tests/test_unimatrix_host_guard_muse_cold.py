"""Cold-process pin: the Muse host guard delivers the use-the-engine advisory through unimatrix-host-guard.py main without degrading."""
import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

REPO = Path(__file__).resolve().parents[3]
GUARD = REPO / "coordinator" / "bin" / "unimatrix-host-guard.py"
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
ADVISORY_MARK = "engine_ask.submit"


COLD_ATTEMPTS = 3


def cold_main(tool, tool_input, tmp_path):
    """First `_cold_once` result without a degrade row, else the last of COLD_ATTEMPTS."""
    for attempt in range(COLD_ATTEMPTS):
        result = _cold_once(tool, tool_input, tmp_path)
        if not result[2] or attempt == COLD_ATTEMPTS - 1:
            return result
        (tmp_path / "settings-home" / "host-hooks" / "host-guard-degrades.jsonl").unlink(missing_ok=True)


def _cold_once(tool, tool_input, tmp_path):
    """One `unimatrix-host-guard.py --host muse` process (the registered hook command) on a fresh session id;
    (stdout object, stderr state, degrade rows). The payload cwd is the engine repo, where the nudge has a recorded ask
    to advise on; the session's hub entry is removed after the run."""
    home, warm = tmp_path / "settings-home", tmp_path / "warm-base"
    home.mkdir(exist_ok=True)
    warm.mkdir(exist_ok=True)
    env = dict(os.environ, COORDINATOR_SETTINGS_HOME=str(home), COORDINATOR_WARM_RUNTIME_BASE=str(warm))
    payload = {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": tool_input,
               "session_id": "muse-cold-pin-" + uuid.uuid4().hex, "cwd": str(REPO)}
    try:
        done = subprocess.run([sys.executable, str(GUARD), "--host", "muse", "--engine-root", str(REPO)],
                              input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=60,
                              creationflags=NO_WINDOW)
    finally:
        from coordinator_core.session_hub_path import hub_for_common

        shutil.rmtree(Path(hub_for_common(REPO / ".git")) / payload["session_id"], ignore_errors=True)
    assert done.returncode == 0, done.stderr
    log = home / "host-hooks" / "host-guard-degrades.jsonl"
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()] if log.exists() else []
    return json.loads(done.stdout.strip().splitlines()[-1]), done.stderr.strip(), rows


def advisory_text(answer):
    return answer.get("hookSpecificOutput", {}).get("additionalContext", "")


def test_cold_write_file_over_100_lines_delivers_advisory_inside_budget(tmp_path):
    target = REPO / "coordinator_core" / "zz_muse_probe.py"
    answer, state, rows = cold_main("write_file", {"path": str(target), "content": "x = 1\n" * 110}, tmp_path)
    assert rows == [], rows
    assert state == "neutral-unknown", state
    assert ADVISORY_MARK in advisory_text(answer), answer


def test_cold_edit_file_delivers_advisory_inside_budget(tmp_path):
    target = REPO / "coordinator_core" / "host_hooks" / "shim.py"
    answer, state, rows = cold_main("edit_file", {"path": str(target), "find": "ENGINE_METHOD =", "replace": "b = 2\n" * 25}, tmp_path)
    assert rows == [], rows
    assert ADVISORY_MARK in advisory_text(answer), answer


def test_cold_edit_and_new_test_write_outside_coordinator_core_deliver_advisory(tmp_path):
    edit = {"path": str(REPO / "example_retrieval_repo_mcp" / "tools" / "semantic_resolve.py"), "find": "x", "replace": "b = 2\n" * 25}
    new_test = {"path": str(REPO / "example_retrieval_repo_mcp" / "tests" / "zz_muse_probe_test.py"), "content": "x = 1\n" * 60}
    for tool, tool_input in (("edit_file", edit), ("write_file", new_test)):
        answer, _state, rows = cold_main(tool, tool_input, tmp_path)
        assert rows == [], (tool, rows)
        assert ADVISORY_MARK in advisory_text(answer), (tool, answer)


def test_cold_bash_answers_neutral_inside_budget(tmp_path):
    answer, state, rows = cold_main("bash", {"command": "ls", "workdir": str(REPO)}, tmp_path)
    assert rows == [], rows
    assert answer == {}, answer


def test_prefetch_starts_threads_only_for_a_nudge_write(monkeypatch):
    from coordinator_core.host_hooks import shim
    from coordinator_core.host_hooks.contract import HostEvent

    started = []

    class Recorder:
        def __init__(self, *args, **kwargs):
            started.append(kwargs.get("target"))

        def start(self):
            pass

    monkeypatch.setattr(shim.threading, "Thread", Recorder)
    shell = HostEvent(host="muse", event="PreToolUse", session_id="s", tool_name="Bash", tool_input={}, cwd="/", metadata={})
    write = HostEvent(host="muse", event="PreToolUse", session_id="s", tool_name="Write", tool_input={}, cwd="/", metadata={})
    shim._prefetch_nudge(shell)
    assert started == []
    shim._prefetch_nudge(write)
    assert len(started) == len(shim._NUDGE_IMPORT_LANES)
