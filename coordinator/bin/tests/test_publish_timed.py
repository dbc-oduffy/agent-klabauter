"""Tests for publish-timed.py over literal round-log fixtures and a stubbed round child."""

from __future__ import annotations

import importlib.util
import io
import subprocess
import sys
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parent.parent / "publish-timed.py"
_spec = importlib.util.spec_from_file_location("publish_timed", _PATH)
assert _spec and _spec.loader
mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mod)

LOG = """\
  [timing] per-phase elapsed:
  [timing] round phases (contiguous; nested spans above are inside one of these):
  [timing]   <round>: phase:lease_and_dest_refresh: 81.000s wall / 1.500s cpu (6.1%)
  [timing]   <round>: phase:round_planning: 117.250s wall / 2.000s cpu (8.8%)
  [timing]   <round>: phase:end_of_run_gates: 87.000s wall / 3.000s cpu (6.5%)
  [timing] round wall time: 1328.500s; attributed: 285.250s; unattributed: 1043.250s
"""

EXPECTED = "lease_and_dest_refresh 81.000\nround_planning 117.250\nend_of_run_gates 87.000\nround_total 1328.500"


def test_extract_and_render() -> None:
    phases, total = mod.extract(LOG.splitlines())
    assert phases == [("lease_and_dest_refresh", 81.0), ("round_planning", 117.25), ("end_of_run_gates", 87.0)]
    assert total == 1328.5
    assert mod.render(phases, total) == EXPECTED


def test_doubled_log_extract_and_render_equal_single(tmp_path: Path) -> None:
    by_line = "".join(line * 2 for line in LOG.splitlines(keepends=True))
    for doubled in (by_line, LOG + LOG):
        phases, total = mod.extract(doubled.splitlines())
        assert mod.render(phases, total) == EXPECTED
        log = tmp_path / "d.log"
        log.write_text(doubled, encoding="utf-8")
        out = subprocess.run([sys.executable, str(_PATH), str(log)], capture_output=True, text=True)
        assert out.stdout.strip() == EXPECTED


def test_missing_total_is_reported_not_invented() -> None:
    phases, total = mod.extract(["  [timing]   <round>: phase:teardown: 1.000s wall / 0.1s cpu (1.0%)"])
    assert total is None
    assert mod.render(phases, total).endswith("round_total unavailable")


def test_log_argument(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    log = tmp_path / "round.log"
    log.write_text(LOG, encoding="utf-8")
    assert mod.main([str(log)]) == 0
    assert capsys.readouterr().out.strip() == EXPECTED


def test_stdin_argument(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(LOG))
    assert mod.main(["-"]) == 0
    assert capsys.readouterr().out.strip() == EXPECTED


def test_cli_entry_point(tmp_path: Path) -> None:
    log = tmp_path / "round.log"
    log.write_text(LOG, encoding="utf-8")
    out = subprocess.run([sys.executable, str(_PATH), str(log)], capture_output=True, text=True)
    assert out.returncode == 0
    assert out.stdout.strip() == EXPECTED


def test_no_args_runs_round_tees_log_and_returns_round_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stub = tmp_path / "percolate-round.py"
    stub.write_text(
        "import sys\nprint(" + repr(LOG) + ")\nprint('argv=' + ' '.join(sys.argv[1:]))\nsys.exit(3)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(mod, "_ROUND_SCRIPT", stub)
    monkeypatch.setattr(mod, "_REPO_ROOT", tmp_path)
    rc = mod.main(["--", "--flag", "x"])
    assert rc == 3
    assert capsys.readouterr().out.strip() == EXPECTED
    logs = list((tmp_path / ".coordinator-local" / "publish-rounds").glob("*-publish-timed.log"))
    assert len(logs) == 1
    text = logs[0].read_text(encoding="utf-8")
    assert "round_planning" in text and "argv=--flag x" in text
