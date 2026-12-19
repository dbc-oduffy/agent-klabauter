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


ROW_LOG = """\
  [timing] per-phase elapsed:
  [timing]   row-a: dispatch_percolate_post_rsync: 10.000s wall / 0.500s cpu cpu_total=8.000 spawns=40 files= engine=
  [timing]   row-a: snapshot_staging_seed: 4.000s wall / 0.100s cpu cpu_total=3.000 spawns=15 files= engine=
  [timing]   row-b: dispatch_percolate_post_rsync: 20.000s wall / 0.500s cpu cpu_total=12.000 spawns=60 files= engine=
  [timing]   row-b: snapshot_staging_seed: 6.000s wall / 0.100s cpu cpu_total=5.000 spawns=25 files= engine=
  [timing]   row-a: sync_manifest: 2.000s wall / 0.100s cpu cpu_total=unavailable spawns=unavailable files= engine=
  [timing]   row-b: sync_manifest: 1.000s wall / 0.100s cpu cpu_total=unavailable spawns=unavailable files= engine=
  [timing]   row-a: _report_staged_diff: 1.000s wall / 0.100s cpu cpu_total=30.000 spawns=7 files= engine=
  [timing]   <round>: dispatch_end_of_run_identity_check: 9.000s wall / 0.100s cpu cpu_total=99.000 spawns=99 files= engine=
  [timing]   <round>: phase:row_staging: 50.000s wall / 1.000s cpu (5.0%)
  [timing] round wall time: 100.000s; attributed: 50.000s; unattributed: 50.000s
"""

SUBSTEPS = (
    "row_staging_substeps\n"
    "_report_staged_diff wall=1.000 cpu_total=30.000 spawns=7 rows=1\n"
    "dispatch_percolate_post_rsync wall=30.000 cpu_total=20.000 spawns=100 rows=2\n"
    "snapshot_staging_seed wall=10.000 cpu_total=8.000 spawns=40 rows=2 parent=dispatch_percolate_post_rsync\n"
    "sync_manifest wall=3.000 cpu_total=unavailable spawns=unavailable rows=2\n"
    "row_staging_unattributed wall=16.000"
)


def test_substeps_sorted_nested_marked_unavailable_last_and_unattributed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = tmp_path / "rows.log"
    log.write_text(ROW_LOG, encoding="utf-8")
    assert mod.main([str(log)]) == 0
    out = capsys.readouterr().out.strip()
    head, _, tail = out.partition("\nrow_staging_substeps\n")
    assert head == "row_staging 50.000\nround_total 100.000"
    assert "row_staging_substeps\n" + tail == SUBSTEPS


def test_substeps_doubled_log_equals_single() -> None:
    lines = ROW_LOG.splitlines()
    single = mod.render_substeps(mod.extract_substeps(lines), mod.extract(lines)[0])
    by_line = "".join(line * 2 for line in ROW_LOG.splitlines(keepends=True))
    for d in (by_line.splitlines(), (ROW_LOG + ROW_LOG).splitlines()):
        assert mod.render_substeps(mod.extract_substeps(d), mod.extract(d)[0]) == single == SUBSTEPS


SWEEP_LOG = """\
  [timing]   row-a: dispatch_percolate_post_rsync: 30.000s wall / 0.500s cpu cpu_total=8.000 spawns=40 files= engine=
  [timing]   row-a: content_transform_sweep: 20.000s wall / 19.000s cpu (driver only); cpu_total=19.000 spawns=0 parent=dispatch_percolate_post_rsync
  [timing]   row-a: sync_manifest: 5.000s wall / 0.100s cpu cpu_total=unavailable spawns=unavailable files= engine=
  [timing]   row-a: some_inner: 2.000s wall / 0.100s cpu cpu_total=1.000 spawns=1 parent=sync_manifest
  [timing]   row-a: run_pre_sync_gates: 6.000s wall / 0.100s cpu cpu_total=2.000 spawns=3 files= engine=
  [timing]   <round>: phase:row_staging: 36.000s wall / 1.000s cpu (5.0%)
  [timing] round wall time: 100.000s; attributed: 36.000s; unattributed: 64.000s
"""


def test_content_transform_sweep_nests_and_unattributed_nonnegative() -> None:
    lines = SWEEP_LOG.splitlines()
    out = mod.render_substeps(mod.extract_substeps(lines), mod.extract(lines)[0])
    assert "content_transform_sweep wall=20.000 cpu_total=19.000 spawns=0 rows=1 parent=dispatch_percolate_post_rsync" in out
    assert "some_inner wall=2.000 cpu_total=1.000 spawns=1 rows=1 parent=sync_manifest" in out
    assert "run_pre_sync_gates wall=6.000 cpu_total=2.000 spawns=3 rows=1 phase=pre_sync_gates" in out
    assert out.splitlines()[-1] == "row_staging_unattributed wall=1.000"
    steps = {s.label: s for s in mod.extract_substeps(lines)}
    assert steps["dispatch_percolate_post_rsync"].parent is None and steps["sync_manifest"].parent is None


def test_no_row_lines_prints_no_substeps_section() -> None:
    assert mod.render_substeps(mod.extract_substeps(LOG.splitlines()), []) == ""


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
