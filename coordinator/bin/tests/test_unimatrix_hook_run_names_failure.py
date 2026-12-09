"""unimatrix-hook-run names the failing hook, its event and exit code on stderr; success stays silent."""
import json
import os
import subprocess
import sys
from pathlib import Path

BIN = Path(__file__).resolve().parents[1]
RUNNER = BIN / "unimatrix-hook-run.py"


def _run(tmp_path, src):
    body = tmp_path / "my_hook_body.py"
    body.write_text(src, encoding="utf-8")
    home = tmp_path / "home"
    env = {**os.environ, "COORDINATOR_SETTINGS_HOME": str(home)}
    proc = subprocess.run(
        [sys.executable, str(RUNNER), "--event", "PreToolUse", "--source", "user", "--", str(body)],
        capture_output=True, text=True, env=env, timeout=60,
    )
    return proc, home


def test_nonzero_exit_names_hook_event_and_code_once_with_body_stderr(tmp_path):
    proc, home = _run(tmp_path, "import sys\nsys.stderr.write('body-says-boom\\n')\nsys.exit(3)\n")
    assert proc.returncode == 3
    name_line = "hook my_hook_body.py (event PreToolUse) failed with exit code 3"
    assert proc.stderr.count(name_line) == 1
    assert proc.stderr.count("body-says-boom") == 1
    receipts = list(home.rglob("*.json"))
    assert len(receipts) == 1
    tail = json.loads(receipts[0].read_text(encoding="utf-8"))["stderr_tail"]
    assert "body-says-boom" in tail
    assert "failed with exit code" not in tail


def test_exception_path_names_the_hook_too(tmp_path):
    proc, _ = _run(tmp_path, "raise RuntimeError('kaput')\n")
    assert proc.returncode == 1
    assert "hook my_hook_body.py (event PreToolUse) failed with exit code 1" in proc.stderr
    assert "kaput" in proc.stderr


def test_success_is_silent(tmp_path):
    proc, home = _run(tmp_path, "pass\n")
    assert proc.returncode == 0
    assert "failed with exit code" not in proc.stderr
    assert not list(home.rglob("*.json"))
