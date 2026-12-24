"""Test-leg two-fire probe: a target set too long for one fire passes over two fires of one run.

Fire 1 builds a temp git repo of sleeping test files under `--workdir`; fire 2 reuses it. Each fire runs
`test_leg_run.main` at the default budget, in its own worker process with one test worker pinned, and prints
one JSON line of the result.

    python -m coordinator_core.benchmarks.test_leg_two_fire_probe --workdir scratch/two-fire-probe --fire 1
    python -m coordinator_core.benchmarks.test_leg_two_fire_probe --workdir scratch/two-fire-probe --fire 2

Run each as a foreground command with a 600 s timeout.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from coordinator_core.benchmarks import declare_benchmark_origin  # noqa: E402
from coordinator_core.win_portability import no_console_creationflags  # noqa: E402

RUN_ID = "two-fire-probe"
FILES = 7
#: Under `test_leg_run.PER_TEST_TIMEOUT_S`; FILES of them together exceed one leg budget.
SLEEP_S = 100


def _targets() -> list[str]:
    return [f"tests/test_sleep_{n}.py" for n in range(1, FILES + 1)]


def _git(repo: Path, *args: str) -> None:
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=probe", "-c", "user.email=probe@example.invalid",
                    "-c", "commit.gpgsign=false", "-c", "core.hooksPath=" + os.devnull, *args],
                   check=True, capture_output=True, env=env, **no_console_creationflags())


def _force_remove(func, path, _exc) -> None:
    os.chmod(path, stat.S_IWRITE)
    func(path)


def _build_repo(repo: Path) -> None:
    """Replace any earlier probe repo with a fresh committed one."""
    if repo.exists():
        shutil.rmtree(repo, onerror=_force_remove)
    (repo / "tests").mkdir(parents=True)
    (repo / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (repo / "coordinator.local.md").write_text(
        f'---\ntargeted_test_python: "{Path(sys.executable).as_posix()}"\n---\n', encoding="utf-8")
    for rel in _targets():
        (repo / rel).write_text(f"import time\n\n\ndef test_sleep():\n    time.sleep({SLEEP_S})\n", encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")


def _worker(repo: Path, fire: int) -> int:
    """Run one fire in this process and print its result line."""
    from coordinator_core.install import derive_worker_cap
    from coordinator_core.ops import test_leg_run as tlr
    from coordinator_core.testing import leg_batch

    try:
        box_cap: object = int(derive_worker_cap.derive_cap())
    except Exception as exc:  # noqa: BLE001 -- reported, the leg runs on the pinned cap
        box_cap = f"unknown: {type(exc).__name__}"
    leg_batch.worker_cap = lambda n_legs: 1
    out = repo / "state" / "warp" / RUN_ID / "test.json"
    out.unlink(missing_ok=True)
    began = time.monotonic()
    with contextlib.redirect_stdout(io.StringIO()):
        rc = tlr.main(["--repo-root", str(repo), "--run-id", RUN_ID, "--out", str(out), "--", *_targets()])
    elapsed = round(time.monotonic() - began, 1)
    result = json.loads(out.read_text(encoding="utf-8"))
    line = {"fire": fire, "exit_code": rc, "status": result.get("status"), "over_budget": result.get("over_budget"),
            "elapsed_s": elapsed, "tests_run": result.get("tests_run"), "unrun_targets": result.get("unrun_targets", []),
            "credited_files": result.get("credited_files", []), "pinned_cap": 1, "box_cap": box_cap}
    print(json.dumps(line), flush=True)
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="test_leg_two_fire_probe")
    parser.add_argument("--workdir", required=True)
    parser.add_argument("--fire", type=int, choices=(1, 2), required=True)
    parser.add_argument("--worker", action="store_true")
    args = parser.parse_args(argv)
    repo = Path(args.workdir).resolve() / "repo"
    if args.worker:
        return _worker(repo, args.fire)
    declare_benchmark_origin()
    if args.fire == 1:
        _build_repo(repo)
    elif not (repo / ".git").is_dir():
        parser.error(f"no probe repo at {repo}; run --fire 1 first")
    cmd = [sys.executable, "-m", "coordinator_core.benchmarks.test_leg_two_fire_probe", "--worker",
           "--workdir", str(repo.parent), "--fire", str(args.fire)]
    # cwd, not PYTHONPATH: the leg's pytest child would inherit it and read the engine root, which bars all credit.
    return subprocess.run(cmd, cwd=str(_REPO), **no_console_creationflags()).returncode


if __name__ == "__main__":
    sys.exit(main())
