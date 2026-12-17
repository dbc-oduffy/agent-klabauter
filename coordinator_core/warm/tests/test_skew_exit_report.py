"""warm-skew-exit-report drives skew_exit_summary through the bin script on a temp engine root."""

import datetime
import json
import subprocess
import sys
from pathlib import Path

from coordinator_core.warm import telemetry

_SCRIPT = Path(__file__).resolve().parents[3] / "coordinator" / "bin" / "warm-skew-exit-report.py"


def _run(root, *extra):
    return subprocess.run(
        [sys.executable, str(_SCRIPT), "--engine-root", str(root), *extra],
        capture_output=True, text=True, timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _seed(root, lines):
    path = telemetry.telemetry_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _stamp(days_ago):
    return (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_no_telemetry_file_prints_empty_line_exit_zero(tmp_path):
    r = _run(tmp_path)
    assert r.returncode == 0
    assert r.stdout.strip() == "no skew exits recorded"


def test_table_and_json_count_skew_exits_within_window(tmp_path):
    _seed(tmp_path, [
        json.dumps({"exit_reason": "skew", "exit_detail": "source", "flushed_at": _stamp(1),
                    "skew_drain": {"drained": 2, "cut": 0, "drain_secs": 1.0}}),
        json.dumps({"exit_reason": "skew", "exit_detail": "token", "flushed_at": _stamp(2)}),
        json.dumps({"exit_reason": "skew", "exit_detail": "source", "flushed_at": _stamp(30)}),
        json.dumps({"exit_reason": "idle-demotion", "flushed_at": _stamp(1)}),
    ])
    table = _run(tmp_path)
    assert table.returncode == 0
    assert "skew exits since" in table.stdout and ": 2" in table.stdout
    assert "source  1" in table.stdout and "token  1" in table.stdout

    js = json.loads(_run(tmp_path, "--json").stdout)
    assert js["total"] == 2
    assert js["by_detail"] == {"source": 1, "token": 1}
    assert js["drained"] == 2 and js["cut"] == 0

    wide = json.loads(_run(tmp_path, "--json", "--days", "60").stdout)
    assert wide["total"] == 3


def test_only_non_skew_exits_prints_empty_line(tmp_path):
    _seed(tmp_path, [json.dumps({"exit_reason": "idle-demotion", "flushed_at": _stamp(1)})])
    r = _run(tmp_path)
    assert r.returncode == 0 and r.stdout.strip() == "no skew exits recorded"
