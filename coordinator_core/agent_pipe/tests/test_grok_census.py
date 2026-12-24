"""The grok census reader returns summary/usage per session and types absences."""
from pathlib import Path
import json
import subprocess
import sys

from coordinator_core.agent_pipe import grok_census

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _tree(tmp_path):
    a = tmp_path / "sessions" / "a"
    a.mkdir(parents=True)
    (a / "summary.json").write_text(json.dumps({"info": {"id": "sess-a"}, "num_messages": 3}))
    (a / "usage.json").write_text(json.dumps({"session": {"totalTokens": 7}}))
    return tmp_path


def test_reads_both_files(tmp_path):
    rec = grok_census.read_census(_tree(tmp_path))[0]
    assert rec["session_id"] == "sess-a"
    assert rec["summary"]["data"]["num_messages"] == 3
    assert rec["usage"]["data"]["session"]["totalTokens"] == 7


def test_missing_file_is_typed_absence_and_bad_json_unreadable(tmp_path):
    b = tmp_path / "sessions" / "slug" / "b"
    b.mkdir(parents=True)
    (b / "summary.json").write_text("{nope")
    rec = grok_census.read_census(tmp_path)[0]
    assert rec["session_id"] == "b"
    assert rec["usage"] == {"status": "missing", "data": None}
    assert rec["summary"]["status"] == "unreadable"


def test_no_sessions_dir_is_empty(tmp_path):
    assert grok_census.read_census(tmp_path) == []


def test_default_home_follows_env(tmp_path, monkeypatch):
    monkeypatch.setenv("GROK_HOME", str(_tree(tmp_path)))
    assert len(grok_census.read_census()) == 1


def test_module_entry_prints_json_record(tmp_path):
    out = subprocess.run(
        [sys.executable, "-m", "coordinator_core.agent_pipe.grok_census", "--home", str(_tree(tmp_path))],
        capture_output=True, text=True, check=True, cwd=_REPO_ROOT, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    rec = json.loads(out.stdout.splitlines()[0])
    assert rec["summary"]["data"]["num_messages"] == 3
    assert rec["usage"]["data"]["session"]["totalTokens"] == 7
