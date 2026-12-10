"""The first idle tick of a fresh process loads the scratch/build-root exclusion at import, never inside the tick."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from coordinator_core.ops.dispatch_emit.tests._git_fixture import write_checkout_head

SCRIPT = """
import json, sys, time
from pathlib import Path
root = Path(sys.argv[1])
from coordinator_core.ops.dispatch_emit import stranded_wait
from coordinator_core.warm import recovery_roots
recovery_roots.registered_roots = lambda: frozenset({root.resolve()})
needed = ["coordinator_core.run_scratch", "coordinator_core.ask_spool.drain", "coordinator_core.ask_spool.record",
          "coordinator_core.git.git_state", "coordinator_core.ops.dispatch_emit.unlanded_ask",
          "coordinator_core.ops.dispatch_emit.halted_run", "coordinator_core.warm.live_runs"]
missing = [name for name in needed if name not in sys.modules]
start = time.process_time()
stranded_wait.on_idle_tick([root], 1.0e9)
print(json.dumps({"preloaded": not missing, "missing": missing, "ms": (time.process_time() - start) * 1000}))
"""


def test_the_exclusion_module_is_loaded_by_import_not_by_the_first_tick(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[4]
    write_checkout_head(tmp_path / "repo")
    done = subprocess.run(
        [sys.executable, "-c", SCRIPT, str(tmp_path / "repo")],
        cwd=repo_root, capture_output=True, text=True, timeout=120,
        env={**os.environ, "COORDINATOR_SETTINGS_HOME": str(tmp_path / "settings"), "PYTHONPATH": str(repo_root)},
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert done.returncode == 0, done.stderr
    result = json.loads(done.stdout.strip().splitlines()[-1])
    assert result["preloaded"] is True, result["missing"]
    assert result["ms"] < 50
