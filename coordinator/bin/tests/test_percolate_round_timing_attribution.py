"""The percolate round driver attributes its wall time: a `step:` span for every driver phase
(pre-flight, child spawn, commit, push, teardown) and an `unattributed wall=` remainder that equals
round wall minus the sum of the spans.

Run: python -m pytest coordinator/bin/tests/test_percolate_round_timing_attribution.py -q
"""
from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_TESTS_DIR = Path(__file__).resolve().parent

_STEP = re.compile(r"^  \[timing\] [^:]+: step:(?P<step>[a-z0-9_]+): wall=(?P<wall>\d+\.\d{3})s ")
_REMAINDER = re.compile(
    r"^  \[timing\] [^:]+: unattributed wall=(?P<rem>-?\d+\.\d{3})s of wall=(?P<wall>\d+\.\d{3})s \((?P<pct>-?\d+\.\d)%\)$"
)

_DRIVER_PHASES = [
    "preflight_resolve",
    "preflight_source",
    "engine_import_probe",
    "preflight_commit_gates",
    "preflight_field7",
    "round_tempdir_setup",
    "real_run",
    "commit",
    "push",
    "shadow_reap",
    "round_tempdir_teardown",
]


@pytest.fixture(scope="module")
def _harness():
    spec = importlib.util.spec_from_file_location("_percolate_round_harness_attr", _TESTS_DIR / "test_percolate_round.py")
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    sys.modules[spec.name] = mod  # type: ignore[union-attr]
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


@pytest.fixture
def _round_err(_harness, tmp_path, monkeypatch, capsys) -> str:
    """stderr of one full round with a stubbed publish child and stubbed push."""
    mod = _harness._mod
    monkeypatch.setattr(mod._publish_slot, "slot_remote", lambda repo_root: None)
    monkeypatch.setattr(mod, "_early_engine_import_refusal", lambda *a, **k: None)
    _harness._install_commit_pipeline_stub(monkeypatch)
    monkeypatch.setattr(Path, "exists", lambda self: True)
    rc, _out, _spy, _dest = _harness._run_round(tmp_path, monkeypatch)
    assert rc == mod._EXIT_OK
    return capsys.readouterr().err


def test_every_driver_phase_reports_a_step_span(_round_err):
    steps = [m["step"] for m in map(_STEP.match, _round_err.splitlines()) if m]
    for phase in _DRIVER_PHASES:
        assert phase in steps, phase


def test_unattributed_wall_equals_round_wall_minus_the_sum_of_spans(_round_err):
    walls = {}
    for line in _round_err.splitlines():
        m = _STEP.match(line)
        if m:
            walls[m["step"]] = float(m["wall"])
    remainder = [m for m in map(_REMAINDER.match, _round_err.splitlines()) if m]
    assert len(remainder) == 1

    total = walls.pop("total")
    nested = walls.pop("commit_op", 0.0)
    spans = sum(walls.values())
    assert float(remainder[0]["wall"]) == pytest.approx(total, abs=0.002)
    assert float(remainder[0]["rem"]) == pytest.approx(total - spans, abs=0.02)
    assert nested <= walls["commit"]


def test_a_fixture_round_prints_no_unattributed_wall_fail_line(_round_err):
    fails = [line for line in _round_err.splitlines() if "FAIL: unattributed wall" in line]
    assert not fails, "\n".join(line[:120] for line in _round_err.splitlines() if "[timing]" in line)


def test_steps_tile_the_round_so_the_timers_own_accounting_is_not_left_unattributed(_harness, capsys):
    import time

    timer = _harness._mod._RoundTimer("alpha")
    timer.begin("one")
    time.sleep(0.05)
    timer.begin("two")
    time.sleep(0.05)
    timer.close()

    err = capsys.readouterr().err.splitlines()
    remainder = next(m for m in map(_REMAINDER.match, err) if m)
    assert abs(float(remainder["rem"])) < 0.01
    assert not [line for line in err if "FAIL: unattributed wall" in line]


def test_the_fail_line_fires_when_a_span_is_left_outside_every_step(_harness):
    mod = _harness._mod
    assert mod.unattributed_wall_fail_line("alpha", 100.0, 99.5) is None
    line = mod.unattributed_wall_fail_line("alpha", 1098.8, 558.3)
    assert line is not None and "FAIL: unattributed wall 540.500s" in line


def test_remainder_line_follows_the_cpu_remainder_and_reports_its_share(_harness):
    mod = _harness._mod
    line = mod.unattributed_wall_line("alpha", 200.0, 150.0)
    assert line == "  [timing] alpha: unattributed wall=50.000s of wall=200.000s (25.0%)"
    assert _REMAINDER.match(line)
    assert mod.unattributed_wall_line("alpha", 0.0, 0.0).endswith("(0.0%)")


def test_a_refusal_before_the_round_body_still_attributes_its_preflight_span(_harness, tmp_path, monkeypatch, capsys):
    mod = _harness._mod
    monkeypatch.setattr(mod, "_resolve_percolate_root", lambda override: None)
    args = mod._build_parser().parse_args(["alpha"])

    assert mod._cmd_round(args) == mod._EXIT_USAGE

    err = capsys.readouterr().err.splitlines()
    assert [m["step"] for m in map(_STEP.match, err) if m] == ["preflight_resolve", "total"]
    assert any(_REMAINDER.match(line) for line in err)
