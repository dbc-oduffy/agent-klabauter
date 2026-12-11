"""Unit pins for the warm-handover bench's own-CPU measurement: the sitecustomize shim writes the stop
process's record and `_run_op` reports it, or reports None when no record exists."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from coordinator_core.benchmarks import warm_handover_converge_bench as bench


def _shim_dir(tmp_path: Path) -> Path:
    shim = tmp_path / "shim"
    shim.mkdir()
    (shim / "sitecustomize.py").write_text(
        bench._SHIM_SOURCE % {"delay": bench._DELAY_ENV, "token": "BENCH_UNUSED_TOKEN", "cpu": bench._OWN_CPU_ENV},
        encoding="utf-8",
    )
    return shim


def _env(shim: Path) -> dict:
    return {**os.environ, "PYTHONPATH": str(shim)}


def test_shim_on_stop_named_script_writes_record_and_run_op_reports_it(tmp_path: Path) -> None:
    script = tmp_path / "warm-engine-stop.py"
    script.write_text("x = sum(range(200000))\n", encoding="utf-8")
    cpu_path = tmp_path / "own_cpu.json"
    op = bench._run_op([sys.executable, str(script)], _env(_shim_dir(tmp_path)), tmp_path, tmp_path / "err", cpu_path)
    assert op["rc"] == 0
    record = json.loads(cpu_path.read_text(encoding="utf-8"))
    assert record["cpu_s"] == record["user_s"] + record["system_s"] > 0
    assert op["op_cpu_ms"] == round(record["cpu_s"] * 1000.0, 1)


def test_shim_stays_inert_for_a_script_not_named_warm_engine_stop(tmp_path: Path) -> None:
    script = tmp_path / "other.py"
    script.write_text("pass\n", encoding="utf-8")
    cpu_path = tmp_path / "own_cpu.json"
    op = bench._run_op([sys.executable, str(script)], _env(_shim_dir(tmp_path)), tmp_path, tmp_path / "err", cpu_path)
    assert op["rc"] == 0
    assert not cpu_path.exists()
    assert op["op_cpu_ms"] is None


def test_missing_record_is_none_and_never_a_descendant_inclusive_figure(tmp_path: Path) -> None:
    assert bench._read_own_cpu_ms(tmp_path / "absent.json") is None
    bad = tmp_path / "bad.json"
    bad.write_text("not json", encoding="utf-8")
    assert bench._read_own_cpu_ms(bad) is None
    assert "RUSAGE_" + "CHILDREN" not in Path(bench.__file__).read_text(encoding="utf-8")
