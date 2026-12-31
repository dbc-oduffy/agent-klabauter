"""overlay_verify_measure records child process time and spawn count per verify leg (the bounded figures),
beside wall_ms and files_written recorded only to tell IO wait apart, and `verify` enters the leg hook around
exactly its pytest leg: it makes no clone, checkout or base re-run."""

from __future__ import annotations

import json
import subprocess
import sys
from contextlib import contextmanager

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import overlay_verify_measure as ovm
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import _git, _write
from coordinator_core.win_portability import no_console_creationflags
from pathlib import Path

pytestmark = [pytest.mark.spawns_process, pytest.mark.complete, pytest.mark.cadence]

_PASSING = "t/test_ok.py"
_FAILING = "t/test_bad.py"


@pytest.fixture(autouse=True)
def _isolated_system_temp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))


def _repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    git_setup.run(["git", "init", "-q", str(root)], check=True, **no_console_creationflags())
    _write(root, "coordinator.local.md", f'---\ntargeted_test_python: "{Path(sys.executable).as_posix()}"\n---\n')
    _write(root, _PASSING, "def test_ok():\n    assert True\n")
    _write(root, _FAILING, "def test_bad():\n    assert False\n")
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init")
    return root, _git(root, "rev-parse", "HEAD").strip()


def _recording():
    seen: list = []

    @contextmanager
    def leg(name):
        seen.append(name)
        yield {}

    return seen, leg


def test_meter_records_cpu_and_spawns_of_a_real_child_and_wall_time_apart() -> None:
    with ovm.LegMeter() as meter:
        with meter("burn"):
            subprocess.run(
                [sys.executable, "-c", "sum(i * i for i in range(3_000_000))"], check=True, **no_console_creationflags(),
            )
    (rec,) = meter.records
    assert rec["leg"] == "burn"
    assert rec["spawns"] >= 1
    assert rec["process_ms"] > 0
    assert rec["wall_ms"] > 0 and rec["files_written"] == 0


def test_verify_enters_the_hook_for_the_pytest_leg_alone_every_time(tmp_path: Path) -> None:
    root, head = _repo(tmp_path)
    seen, leg = _recording()

    out = cov.verify(root, "r1", head, [_PASSING], leg=leg)

    assert out.verdict == "green", out
    assert seen == ["pytest"]

    seen.clear()
    assert cov.verify(root, "r1b", head, [_PASSING], leg=leg).verdict == "green"
    assert seen == ["pytest"]


def test_verify_enters_no_base_rerun_leg_for_a_red_with_a_distinct_base(tmp_path: Path) -> None:
    root, head = _repo(tmp_path)
    _write(root, "t/extra.txt", "x\n")
    _git(root, "add", "t/extra.txt")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "second")
    tip = _git(root, "rev-parse", "HEAD").strip()
    seen, leg = _recording()

    red = cov.verify(root, "r2", tip, [_FAILING], base_sha=head, leg=leg)

    assert seen == ["pytest"]
    assert red.verdict == "red", red


def test_measure_reports_the_pytest_leg_with_numbers_and_a_total(tmp_path: Path) -> None:
    root, head = _repo(tmp_path)

    result = ovm.measure(root, [_PASSING], candidate_sha=head)

    assert result["verdict"] == "green"
    assert [leg["leg"] for leg in result["legs"]] == list(ovm.LEGS) == ["pytest"]
    (pytest_leg,) = result["legs"]
    assert pytest_leg["ran"] is True
    assert pytest_leg["spawns"] >= 1
    assert pytest_leg["process_ms"] is not None
    assert pytest_leg["wall_ms"] > 0
    total = result["total"]
    assert total["total_spawns"] == pytest_leg["spawns"]
    assert total["total_wall_ms"] > 0 and total["total_files_written"] == 0


def test_the_cli_prints_one_json_line_per_leg_then_the_verdict_with_totals(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root, _head = _repo(tmp_path)

    assert ovm.main(["--repo-root", str(root), "--seeds", _PASSING]) == 0

    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [line["leg"] for line in lines[: len(ovm.LEGS)]] == list(ovm.LEGS)
    assert lines[-1]["verdict"] == "green" and "total_wall_ms" in lines[-1] and "total_files_written" in lines[-1]


def test_the_cli_no_longer_takes_a_cold_flag(tmp_path: Path) -> None:
    root, _head = _repo(tmp_path)

    with pytest.raises(SystemExit):
        ovm.main(["--repo-root", str(root), "--seeds", _PASSING, "--cold"])
