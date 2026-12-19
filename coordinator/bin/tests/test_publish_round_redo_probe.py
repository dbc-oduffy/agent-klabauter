"""Tests for publish_round_redo_probe over literal round-log fixtures."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

_PATH = Path(__file__).resolve().parent.parent / "publish_round_redo_probe.py"
_spec = importlib.util.spec_from_file_location("publish_round_redo_probe", _PATH)
assert _spec and _spec.loader
probe_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(probe_mod)

KEY = "('/repo/dest', 'abc123')"

LOG_A = f"""\
  [timing] _git_materialize_ref: cache MISS for {KEY}: extracted in 350.500s
  clone engine: Receiving objects:  10% (1/10)
  clone engine: Receiving objects: 100% (10/10)
  Round mirror 'docs' seeded from the warm mirror /warm/docs
  [timing]   <round>: phase:round_mirror_clone: 187.000s wall / 1.000s cpu (14.0%)
  [timing]   <round>: phase:round_planning: 117.000s wall / 2.000s cpu (9.0%)
"""

LOG_B_REDO = f"""\
  [timing] _git_materialize_ref: store WAIT 12.500s for {KEY}
  [timing] _git_materialize_ref: store HIT for {KEY}
  [timing] _git_materialize_ref: cache MISS for {KEY}: extracted in 100.000s
  Advisory: warm mirror seed of 'engine' skipped (clone exited 1); cloning from git@x:engine.git
  [timing]   <round>: phase:round_planning: 20.000s wall / 1.000s cpu (5.0%)
"""

LOG_B_CLEAN = f"""\
  [timing] _git_materialize_ref: store WAIT 12.500s for {KEY}
  [timing] _git_materialize_ref: store HIT for {KEY}
"""


def _write(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def test_redo_counted_across_logs(tmp_path: Path) -> None:
    a = _write(tmp_path, "a.log", LOG_A)
    b = _write(tmp_path, "b.log", LOG_B_REDO)
    result = probe_mod.probe([a, b])
    assert result["redo_events"] == {"source_materialize": 1, "round_mirror_clone": 1, "round_planning": 1}
    assert result["phases"]["round_planning"] == 137.0
    assert result["keys"]["source_materialize"][KEY]["miss"] == 2
    assert result["keys"]["source_materialize"][KEY]["wait_s"] == 12.5
    assert result["keys"]["round_mirror_clone"]["engine"]["network_clone_logs"] == [str(a), str(b)]
    assert "docs" not in result["keys"]["round_mirror_clone"]


def test_warm_seed_and_wait_hit_are_not_redo(tmp_path: Path) -> None:
    a = _write(tmp_path, "a.log", LOG_A)
    b = _write(tmp_path, "b.log", LOG_B_CLEAN)
    result = probe_mod.probe([a, b])
    assert result["redo_events"] == {"source_materialize": 0, "round_mirror_clone": 0, "round_planning": 0}
    assert result["keys"]["source_materialize"][KEY]["hit"] == 1


def test_warm_mirror_seed_line_does_not_count_as_network_clone(tmp_path: Path) -> None:
    text = "  clone docs (warm mirror): Receiving objects\n  Round mirror 'docs' seeded from the warm mirror /w\n"
    log = _write(tmp_path, "a.log", text)
    result = probe_mod.probe([log, log])
    assert result["redo_events"]["round_mirror_clone"] == 0
    assert "docs" not in result["keys"]["round_mirror_clone"]


def _doubled_by_line(text: str) -> str:
    return "".join(line * 2 for line in text.splitlines(keepends=True))


def test_doubled_log_gives_single_log_phases_and_redo_events(tmp_path: Path) -> None:
    single = probe_mod.probe([_write(tmp_path, "s.log", LOG_A)])
    for name, doubled in (("line.log", _doubled_by_line(LOG_A)), ("block.log", LOG_A + LOG_A)):
        result = probe_mod.probe([_write(tmp_path, name, doubled)])
        assert result["phases"] == single["phases"] == {"round_mirror_clone": 187.0, "round_planning": 117.0}
        assert result["redo_events"] == single["redo_events"] == {
            "source_materialize": 0,
            "round_mirror_clone": 0,
            "round_planning": 0,
        }
        assert result["keys"]["source_materialize"] == single["keys"]["source_materialize"]


def test_doubled_redo_log_keeps_genuine_cross_log_redo(tmp_path: Path) -> None:
    a = _write(tmp_path, "a.log", _doubled_by_line(LOG_A))
    b = _write(tmp_path, "b.log", LOG_B_REDO + LOG_B_REDO)
    result = probe_mod.probe([a, b])
    assert result["redo_events"] == {"source_materialize": 1, "round_mirror_clone": 1, "round_planning": 1}
    assert result["phases"]["round_planning"] == 137.0


def test_cli_over_doubled_fixture_matches_single(tmp_path: Path) -> None:
    single = _write(tmp_path, "s.log", LOG_A)
    doubled = _write(tmp_path, "d.log", _doubled_by_line(LOG_A))
    outs = [subprocess.run([sys.executable, str(_PATH), str(p)], capture_output=True, text=True) for p in (single, doubled)]
    assert [o.returncode for o in outs] == [0, 0]
    a, b = (json.loads(o.stdout) for o in outs)
    assert a["phases"] == b["phases"] and a["redo_events"] == b["redo_events"]


def test_cli_exit_code_and_json(tmp_path: Path) -> None:
    a = _write(tmp_path, "a.log", LOG_A)
    b_redo = _write(tmp_path, "b.log", LOG_B_REDO)
    b_clean = _write(tmp_path, "c.log", LOG_B_CLEAN)
    bad = subprocess.run([sys.executable, str(_PATH), str(a), str(b_redo)], capture_output=True, text=True)
    assert bad.returncode == 1
    assert json.loads(bad.stdout)["redo_events"]["source_materialize"] == 1
    good = subprocess.run([sys.executable, str(_PATH), str(a), str(b_clean)], capture_output=True, text=True)
    assert good.returncode == 0
    assert set(json.loads(good.stdout)) == {"phases", "redo_events", "keys"}


def test_a_record_doubled_on_one_physical_line_collapses_to_one_copy():
    # Witness: line 3 of Machine-a's 20261219T012341Z-agent-klabauter.log, two [timing] records on one line.
    rec = (
        "  [timing] agent-klabauter: step:preflight_resolve: wall=0.095s cpu=0.094s cpu_total=0.062s "
        "spawns=0 files=0 engine=unavailable:FileNotFoundError"
    )
    plain = "Round mirror 'k' seeded from the warm mirror"
    out = probe_mod.collapse_double_write([rec + rec, "", plain + "  " + plain, "solo  line"])
    assert out == [rec, "", plain, "solo  line"]


def test_interleaved_timing_copies_collapse_and_distinct_records_stay():
    # Witness: D8's re-probe of Machine-a's 231640Z, 001110Z and 012341Z logs; [timing] records twice as A B A B.
    a = "  [timing] agent-klabauter: step:preflight_resolve: wall=0.095s cpu=0.094s spawns=0"
    b = "  [timing] agent-klabauter: step:row_staging: wall=5.100s cpu=3.200s spawns=4"
    b2 = "  [timing] agent-klabauter: step:row_staging: wall=4.900s cpu=3.100s spawns=4"
    note = "Round mirror 'k' seeded"
    out = probe_mod.collapse_double_write([a, note, b, a, note, b, b2])
    assert out == [a, note, b, note, b2]
