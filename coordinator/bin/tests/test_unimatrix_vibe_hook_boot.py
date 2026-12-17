import json
import subprocess
import sys
from pathlib import Path


def test_launch_preserves_stdin_argv_sibling_imports_and_exit_status(tmp_path):
    launcher = Path(__file__).resolve().parents[1] / "unimatrix-vibe-hook-boot.py"
    (tmp_path / "hook_support.py").write_text("VALUE = 17\n", encoding="utf-8")
    target = tmp_path / "hook.py"
    target.write_text(
        "import json, os, sys\n"
        "from hook_support import VALUE\n"
        "print(json.dumps([os.getpid(), sys.argv[1:], sys.stdin.read(), VALUE]))\n"
        "sys.exit(7)\n",
        encoding="utf-8",
    )
    proc = subprocess.Popen(
        [sys.executable, str(launcher), str(target), "arg"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    stdout, stderr = proc.communicate("input", timeout=5)
    assert stderr == ""
    assert proc.returncode == 7
    assert json.loads(stdout) == [proc.pid, ["arg"], "input", 17]
