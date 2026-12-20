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

MISSING = "io_counters: missing"
NO_GATES = "gate_reads: missing\ncheck_io: missing\nmirror_seed: warm=0 network=0"
EXPECTED_OUT = EXPECTED + "\n" + NO_GATES + "\n" + MISSING

GATE_LOG = """\
  [timing] round wall time: 10.000s; attributed: 1.000s; unattributed: 9.000s
  gate_reads: files=17003 opens=17003 requests=51009 injected_files=3 assembled_files=17003 assembled_opens=17003
  gate_reads: gate=private_name files=17003 judged=17003 reused=0
  gate_reads: gate=live_identifier files=17003 judged=0 reused=17003
  check_io: check=function_gate opens=12 bytes=3456 spawns=1
  check_io: check=total opens=12 bytes=3456 spawns=1
  Round mirror 'a' seeded from the warm mirror /w/a
  Round mirror 'b' seeded from the warm mirror /w/b
  Advisory: warm mirror seed of 'c' skipped (git clone failed: fatal: bad object); cloning from https://x/c.git
  Advisory: warm mirror seed of 'd' skipped (error: first line
second line of stderr
last line); cloning from https://x/d.git
  io_counters: full_compares=1 binary_sniffs=2
"""

GATE_OUT = (
    "gate_reads: files=17003 opens=17003 requests=51009 injected_files=3 assembled_files=17003 assembled_opens=17003\n"
    "gate_reads: gate=private_name files=17003 judged=17003 reused=0\n"
    "gate_reads: gate=live_identifier files=17003 judged=0 reused=17003"
)
CHECK_IO_OUT = (
    "check_io: check=function_gate opens=12 bytes=3456 spawns=1\n"
    "check_io: check=total opens=12 bytes=3456 spawns=1"
)
SEED_OUT = (
    "mirror_seed: warm=2 network=2\n"
    "mirror_seed: c skipped (git clone failed: fatal: bad object)\n"
    "mirror_seed: d skipped (error: first line)"
)


def test_gate_reads_and_mirror_seed_sections_between_round_substeps_and_io_counters(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = tmp_path / "gates.log"
    log.write_text(ROUND_LOG + GATE_LOG, encoding="utf-8")
    assert mod.main([str(log)]) == 0
    out = capsys.readouterr().out.strip()
    assert out.endswith(
        ROUND_SUBSTEPS
        + "\n"
        + GATE_OUT
        + "\n"
        + CHECK_IO_OUT
        + "\n"
        + SEED_OUT
        + "\nio_counters: full_compares=1 binary_sniffs=2"
    )


def test_check_io_lines_re_emitted_in_log_order_doubled_log_equal_and_missing_noted() -> None:
    lines = GATE_LOG.splitlines()
    doubled = "".join(line * 2 for line in GATE_LOG.splitlines(keepends=True)).splitlines()
    assert mod.extract_check_io(lines) == CHECK_IO_OUT == mod.extract_check_io(doubled)
    assert mod.extract_check_io(LOG.splitlines()) == "check_io: missing"


def test_gate_reads_and_mirror_seed_doubled_log_equals_single() -> None:
    lines = GATE_LOG.splitlines()
    doubled = "".join(line * 2 for line in GATE_LOG.splitlines(keepends=True)).splitlines()
    assert mod.extract_gate_reads(lines) == GATE_OUT == mod.extract_gate_reads(doubled)
    assert mod.extract_gate_reads(lines + lines) == GATE_OUT


def test_log_with_neither_prints_missing_and_zero_counts() -> None:
    assert mod.extract_gate_reads(LOG.splitlines()) == "gate_reads: missing"
    assert mod.extract_mirror_seed(LOG.splitlines()) == "mirror_seed: warm=0 network=0"


def test_mirror_seed_advisory_without_closing_text_counts_as_network() -> None:
    lines = ["  Advisory: warm mirror seed of 'k' skipped (git died", "more stderr"]
    assert mod.extract_mirror_seed(lines) == "mirror_seed: warm=0 network=1\nmirror_seed: k skipped (git died)"


def test_io_counters_line_re_emitted_from_child_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stub = tmp_path / "percolate-round.py"
    stub.write_text(
        "print(" + repr(LOG) + ")\nprint('  io_counters: full_compares=7 binary_sniffs=3')\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(mod, "_ROUND_SCRIPT", stub)
    monkeypatch.setattr(mod, "_REPO_ROOT", tmp_path)
    assert mod.main([]) == 0
    out = capsys.readouterr().out.strip()
    assert out == EXPECTED + "\n" + NO_GATES + "\nio_counters: full_compares=7 binary_sniffs=3"


def test_io_counters_missing_when_child_printed_none() -> None:
    assert mod.extract_io_counters(LOG.splitlines()) == MISSING


def test_module_counters_increment_and_reset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "lib"))
    from coordinator_core.percolate import surface
    from percolate import publish_sync

    a = tmp_path / "a"
    b = tmp_path / "b"
    a.write_bytes(b"xx")
    b.write_bytes(b"xy")
    publish_sync.reset_full_compares()
    assert publish_sync._needs_copy(a, b) is True
    assert publish_sync.FULL_COMPARES == 1
    publish_sync.reset_full_compares()
    assert publish_sync.FULL_COMPARES == 0
    surface.reset_binary_sniffs()
    surface._sniff_binary(a)
    assert surface.BINARY_SNIFFS == 1
    surface.reset_binary_sniffs()
    assert surface.BINARY_SNIFFS == 0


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
        assert out.stdout.strip() == EXPECTED_OUT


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


ROUND_SUBSTEPS_ROW_LOG = (
    "round_substeps\n"
    "dispatch_end_of_run_identity_check wall=9.000 cpu_total=99.000 calls=1"
)

ROUND_LOG = """\
  [timing] per-phase elapsed:
  [timing]   <round>: clone_seed: 3.000s wall / 0.100s cpu cpu_total=2.500 spawns=4 files= engine=
  [timing]   <round>: union_door: 40.000s wall / 0.200s cpu cpu_total=35.000 spawns=9 files= engine=
  [timing]   <round>: union_door: 2.000s wall / 0.200s cpu cpu_total=1.000 spawns=1 files= engine=
  [timing]   <round>: union_link: 0.500s wall / 0.100s cpu cpu_total=unavailable spawns=unavailable files= engine=
  [timing]   row-a: sync_manifest: 7.000s wall / 0.100s cpu cpu_total=1.000 spawns=1 files= engine=
  [timing]   <round>: phase:union_assembly_door_rebuild: 50.000s wall / 1.000s cpu (5.0%)
  [timing] round wall time: 100.000s; attributed: 50.000s; unattributed: 50.000s
"""

ROUND_SUBSTEPS = (
    "round_substeps\n"
    "union_door wall=42.000 cpu_total=36.000 calls=2\n"
    "clone_seed wall=3.000 cpu_total=2.500 calls=1\n"
    "union_link wall=0.500 cpu_total=unavailable calls=1"
)


def test_round_substeps_section_by_wall_descending_after_row_substeps_before_io_counters(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = tmp_path / "round.log"
    log.write_text(ROUND_LOG + "  io_counters: full_compares=0 binary_sniffs=0\n", encoding="utf-8")
    assert mod.main([str(log)]) == 0
    out = capsys.readouterr().out.strip()
    assert out.splitlines()[0] == "union_assembly_door_rebuild 50.000"
    assert "round_total 100.000\nrow_staging_substeps\nsync_manifest wall=7.000" in out
    assert out.endswith(ROUND_SUBSTEPS + "\n" + NO_GATES + "\nio_counters: full_compares=0 binary_sniffs=0")


def test_round_substeps_excludes_phase_lines_and_doubled_log_equals_single() -> None:
    lines = ROUND_LOG.splitlines()
    single = mod.render_round_substeps(mod.extract_round_substeps(lines))
    assert single == ROUND_SUBSTEPS
    assert "phase" not in single
    doubled = "".join(line * 2 for line in ROUND_LOG.splitlines(keepends=True)).splitlines()
    assert mod.render_round_substeps(mod.extract_round_substeps(doubled)) == single


def test_round_substeps_absent_when_log_has_no_round_label_lines() -> None:
    assert mod.render_round_substeps(mod.extract_round_substeps(LOG.splitlines())) == ""


def test_substeps_sorted_nested_marked_unavailable_last_and_unattributed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = tmp_path / "rows.log"
    log.write_text(ROW_LOG, encoding="utf-8")
    assert mod.main([str(log)]) == 0
    out = capsys.readouterr().out.strip()
    head, _, tail = out.partition("\nrow_staging_substeps\n")
    assert head == "row_staging 50.000\nround_total 100.000"
    assert "row_staging_substeps\n" + tail == SUBSTEPS + "\n" + ROUND_SUBSTEPS_ROW_LOG + "\n" + NO_GATES + "\n" + MISSING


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
    assert capsys.readouterr().out.strip() == EXPECTED_OUT


def test_stdin_argument(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(LOG))
    assert mod.main(["-"]) == 0
    assert capsys.readouterr().out.strip() == EXPECTED_OUT


def test_cli_entry_point(tmp_path: Path) -> None:
    log = tmp_path / "round.log"
    log.write_text(LOG, encoding="utf-8")
    out = subprocess.run([sys.executable, str(_PATH), str(log)], capture_output=True, text=True)
    assert out.returncode == 0
    assert out.stdout.strip() == EXPECTED_OUT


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
    assert capsys.readouterr().out.strip() == EXPECTED_OUT
    logs = list((tmp_path / ".coordinator-local" / "publish-rounds").glob("*-publish-timed.log"))
    assert len(logs) == 1
    text = logs[0].read_text(encoding="utf-8")
    assert "round_planning" in text and "argv=--flag x" in text


def _publish():
    import publish

    return publish


def test_clone_round_mirrors_appends_the_three_seed_spans(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    publish = _publish()
    warm = tmp_path / "warm"
    (warm / ".git").mkdir(parents=True)
    key = f"{publish._PUBLISH_MIRRORS_PREFIX}k{publish._PUBLISH_MIRROR_PATH_SUFFIX}"
    from coordinator_core import machine_resolver

    monkeypatch.setattr(machine_resolver, "registry_get", lambda k, *a, **kw: {key: str(warm)}.get(k))
    monkeypatch.setattr(
        publish, "_run_git_streaming", lambda *s, **_kw: SimpleNamespace(returncode=0, stderr="")
    )
    sink: list = []
    assert publish._clone_round_mirror_from_warm("k", "https://example.invalid/r.git", "main", tmp_path / "d", sink)
    assert [(row, label) for row, label, *_ in sink] == [
        ("<round>", "clone_seed"),
        ("<round>", "clone_seed"),
        ("<round>", "clone_fetch"),
        ("<round>", "clone_checkout"),
    ]
    assert publish._clone_round_mirror_from_warm("k", "https://example.invalid/r.git", "main", tmp_path / "d2")


def test_assemble_root_union_appends_union_spans_and_runs_without_a_sink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    publish = _publish()
    publish._bootstrap_engine()
    dest = tmp_path / "dest"
    dest.mkdir()
    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / "a.txt").write_text("a", encoding="utf-8")
    monkeypatch.setattr(publish, "_source_repo", lambda: tmp_path)
    monkeypatch.setattr(publish, "_source_deleted_paths", lambda targets: frozenset())
    monkeypatch.setattr(publish, "_row_publish_form", lambda _ctx: None)
    monkeypatch.setattr(publish, "_head_tree_blob_shas", lambda _root: {})
    monkeypatch.setattr(publish, "_source_declared_modes", lambda *a, **k: {})
    monkeypatch.setattr(publish, "_ignore_reaped_dest_rels", lambda *a, **k: frozenset())
    monkeypatch.setattr(publish, "_reconcile_stale_shipped_dest", lambda *a, **k: None)
    monkeypatch.setattr(
        publish, "_surviving_writes", lambda _root, entries, deletions, *a, **k: (dict(entries), list(deletions))
    )
    monkeypatch.setattr(publish, "_door_current_at_head", lambda *a, **k: True)
    monkeypatch.setattr(publish, "_round_engine_stamp", lambda *a, **k: None)
    target = SimpleNamespace(name="row", mode="mirror", dest_dir=dest, source_dir=tmp_path, allowlist="", source_map="")
    staged = SimpleNamespace(staging_dir=staging, row_removed_files=set(), seed_manifest=None)

    def drive(sink):
        plan = publish._RootPlan(cold=object(), warm=None, toplevel=None, head="h", signature=None)
        return publish._assemble_root_union(
            dest, plan, [(target, staged)], root_targets=[], succeeded_row_names=[],
            rows_feeding_root=None, round_pinned_shas={}, round_timings=sink,
        )

    sink: list = []
    with_sink = drive(sink)
    labels = [label for row, label, *_ in sink if row == "<round>"]
    for expected in (
        "union_deleted_history", "union_overlay", "union_declared_modes", "union_stale_reconcile",
        "union_link", "union_surviving_writes", "union_door",
    ):
        assert expected in labels
    assert set(with_sink.survivors) == set(drive(None).survivors)
