"""The repo-root conftest fails a run that leaves a new child in the real coordinator-sessions hub.

The root conftest is not loaded under `coordinator_core/pytest.ini`, so each scenario loads it by
path in a child interpreter and drives the guard's own session hook.
"""

import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
UUID_DIR = "01a22ec4-c7a5-7800-900e-23c3f16100c7"

_DRIVER = """
import importlib.util, json, sys, types
from pathlib import Path
spec = importlib.util.spec_from_file_location("_root_conftest_under_test", "conftest.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
root = Path(sys.argv[1])
hub = root / ".coordinator-local" / "coordinator-sessions"
hub.mkdir(parents=True, exist_ok=True)
for name in json.loads(sys.argv[2]):
    (hub / name).mkdir()
snap = None if sys.argv[4] == "nosnap" else m._session_hub_children(hub)
for name in json.loads(sys.argv[3]):
    if name.endswith(".json"):
        (hub / name).write_text("{}")
    else:
        (hub / name).mkdir()
cfg = types.SimpleNamespace(rootpath=root)
if snap is not None:
    cfg._session_hub_at_start = snap
session = types.SimpleNamespace(config=cfg, exitstatus=0)
leaked = m._check_session_hub_leak(session, 0)
print(json.dumps({"leaked": leaked, "exitstatus": int(session.exitstatus)}))
"""


def _run(tmp_path, preexisting, created, snapshot=True):
    proc = subprocess.run(
        [sys.executable, "-c", _DRIVER, str(tmp_path), json.dumps(preexisting), json.dumps(created), "snap" if snapshot else "nosnap"],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=120,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    return json.loads(proc.stdout.strip().splitlines()[-1]), proc.stderr


def test_new_fixture_dirs_fail_the_run_naming_each(tmp_path):
    result, err = _run(tmp_path, [], ["probe-session", "x-1a2b"])
    assert result == {"leaked": ["probe-session", "x-1a2b"], "exitstatus": 1}
    assert "probe-session" in err and "x-1a2b" in err


def test_nothing_new_reports_nothing(tmp_path):
    result, err = _run(tmp_path, ["s-123"], [])
    assert result == {"leaked": [], "exitstatus": 0}
    assert "session-hub-guard" not in err


def test_live_uuid_dirs_files_and_preexisting_children_are_ignored(tmp_path):
    result, err = _run(tmp_path, ["old-fixture"], [UUID_DIR, "freshness-pending.json"])
    assert result == {"leaked": [], "exitstatus": 0}
    assert "session-hub-guard" not in err


def test_no_snapshot_means_no_verdict(tmp_path):
    result, _ = _run(tmp_path, [], ["x-1"], snapshot=False)
    assert result == {"leaked": [], "exitstatus": 0}
