"""`--export-run` ends every non-green leg fast, with stderr naming the command and its exit or kill.

`cov.EXPORT_TIMEOUT_ENV` narrows the pre-spawn budget; that case runs `main` in a child interpreter,
because the budget expiry ends the process (`os._exit(2)`)."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov

pytestmark = [pytest.mark.spawns_process]

PRESPAWN_ENV = cov.EXPORT_TIMEOUT_ENV
WITHIN_BUDGET_S = 10.0


def _route_export(monkeypatch, tmp_path: Path) -> None:
    @contextmanager
    def fake_export(root, run_id, paths, leg=None, argv=(), overrides=None):
        yield tmp_path

    monkeypatch.setattr(cov, "clean_export", fake_export)
    monkeypatch.setattr(cov, "_mirror_env", lambda env, dest: env)
    monkeypatch.setattr(cov, "own_delta", lambda root, run_id, paths, **kw: (list(paths), {}))


def _record(tmp_path: Path) -> None:
    record = cov.measured_rev_record_path(tmp_path, "r")
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text('{"paths": ["pkg/mine.py"]}', encoding="utf-8")


def _drive(monkeypatch, tmp_path: Path, capsys, child: str) -> tuple:
    _route_export(monkeypatch, tmp_path)
    _record(tmp_path)
    started = time.monotonic()
    code = cov.main(["--run-id", "r", "--repo-root", str(tmp_path), "--export-run", "--", sys.executable, "-c", child])
    return code, time.monotonic() - started, capsys.readouterr()


def _only_scan_report(err: str) -> bool:
    """Stderr holds the leg's one `scan_report` line and nothing else."""
    lines = err.splitlines()
    return len(lines) == 1 and lines[0].startswith("clean-overlay-verify: scanned=")


def test_a_child_that_exits_silently_with_a_status_passes_it_through(monkeypatch, tmp_path: Path, capsys) -> None:
    code, _, seen = _drive(monkeypatch, tmp_path, capsys, "import sys; sys.exit(3)")

    assert code == 3
    assert _only_scan_report(seen.err)


def test_a_child_killed_by_a_signal_is_named_with_the_signal(monkeypatch, tmp_path: Path, capsys) -> None:
    code, _, seen = _drive(monkeypatch, tmp_path, capsys, "import os, signal; os.kill(os.getpid(), signal.SIGKILL)")

    assert code == 2
    assert sys.executable in seen.err and f"killed by signal {int(signal.SIGKILL)}" in seen.err


def test_a_child_that_prints_keeps_its_own_returncode(monkeypatch, tmp_path: Path, capsys) -> None:
    code, _, seen = _drive(monkeypatch, tmp_path, capsys, "import sys; print('1 failed'); sys.exit(1)")

    assert code == 1
    assert "1 failed" in seen.out


def test_a_silent_child_that_exits_zero_stays_green(monkeypatch, tmp_path: Path, capsys) -> None:
    code, _, seen = _drive(monkeypatch, tmp_path, capsys, "pass")

    assert code == 0 and _only_scan_report(seen.err)


def test_a_hung_child_is_killed_and_named_within_the_budget(monkeypatch, tmp_path: Path, capsys) -> None:
    monkeypatch.setenv(cov.EXPORT_RUN_STALL_ENV, "1")
    monkeypatch.setenv(cov.COLLECT_STARTUP_ENV, "1")

    code, took, seen = _drive(monkeypatch, tmp_path, capsys, "import time; time.sleep(600)")

    assert code == 2
    assert took < WITHIN_BUDGET_S
    assert sys.executable in seen.err and "killed" in seen.err.lower()


_PRE_SPAWN_HANG = """
import sys, time
from pathlib import Path
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov

cov.own_delta = lambda root, run_id, paths, **kw: time.sleep(60)
sys.exit(cov.main(["--run-id", "r", "--repo-root", sys.argv[1], "--export-run", "--", sys.executable, "-c", "pass"]))
"""


@pytest.mark.deliberate_wall_clock(reason="a phase hangs; the budget must end it")
def test_a_hang_before_the_spawn_is_named_with_its_phase_within_the_budget(monkeypatch, tmp_path: Path) -> None:
    _record(tmp_path)
    env = {**os.environ, PRESPAWN_ENV: "1"}
    repo = Path(cov.__file__).resolve().parents[3]
    started = time.monotonic()
    try:
        done = subprocess.run(
            [sys.executable, "-c", _PRE_SPAWN_HANG, str(tmp_path)],
            cwd=str(repo), env=env, capture_output=True, text=True, timeout=WITHIN_BUDGET_S,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        pytest.fail(f"the leg was still hung before its spawn after {WITHIN_BUDGET_S:g}s")

    assert done.returncode == 2
    assert time.monotonic() - started < WITHIN_BUDGET_S
    assert cov.EXPORT_INFRA_LINE in done.stderr
    assert sys.executable in done.stderr and "own_delta" in done.stderr
