"""Tests for coordinator_core.benchmarks.box_concurrency_probe."""
from __future__ import annotations

import json
import textwrap
from pathlib import Path

import pytest

from coordinator_core.benchmarks import box_concurrency_probe as probe


def test_overlap_seconds_is_interval_intersection() -> None:
    assert probe.overlap_seconds((0.0, 10.0), (4.0, 20.0)) == 6.0
    assert probe.overlap_seconds((0.0, 5.0), (5.0, 9.0)) == 0.0
    assert probe.overlap_seconds((0.0, 5.0), (7.0, 9.0)) == 0.0


def test_content_root_absent_key_is_a_typed_refusal_naming_the_key() -> None:
    with pytest.raises(probe.DoeRepoKeyMissing) as exc:
        probe.resolve_content_root(lambda key: None)
    assert exc.value.key == probe.DOE_REPO_KEY and probe.DOE_REPO_KEY in str(exc.value)


def test_content_root_key_pointing_at_no_directory_is_refused(tmp_path: Path) -> None:
    with pytest.raises(probe.DoeRepoKeyMissing):
        probe.resolve_content_root(lambda key: str(tmp_path / "missing"))
    assert probe.resolve_content_root(lambda key: str(tmp_path)) == tmp_path


def test_main_reports_the_missing_key_and_exits_2(monkeypatch, capsys) -> None:
    def refuse(hold_s: float):
        raise probe.DoeRepoKeyMissing(probe.DOE_REPO_KEY)

    monkeypatch.setattr(probe, "probe", refuse)
    assert probe.main(["--json"]) == 2
    assert json.loads(capsys.readouterr().out)["key"] == probe.DOE_REPO_KEY


_PASSTHROUGH = textwrap.dedent(
    """
    import subprocess, sys
    argv = sys.argv[1:]
    sys.exit(subprocess.call(argv[argv.index("--") + 1:]))
    """
)

_SERIALIZING = textwrap.dedent(
    """
    import os, subprocess, sys, time
    lock = os.path.join(os.environ["COORDINATOR_SETTINGS_HOME"], "fake.lock")
    while True:
        try:
            os.mkdir(lock)
            break
        except FileExistsError:
            time.sleep(0.05)
    try:
        argv = sys.argv[1:]
        rc = subprocess.call(argv[argv.index("--") + 1:])
    finally:
        os.rmdir(lock)
    sys.exit(rc)
    """
)


def _wrapper(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "fake-wrapper.py"
    path.write_text(body, encoding="utf-8")
    return path


def test_run_pair_reports_overlap_for_an_unserialized_wrapper(tmp_path: Path) -> None:
    report = probe.run_pair("p", (tmp_path, tmp_path), 1.0, wrapper=_wrapper(tmp_path, _PASSTHROUGH), timeout_s=60)
    assert report["exit_codes"] == [0, 0]
    assert report["overlap_s"] is not None and report["overlap_s"] > 0.3
    assert report["wait_rows"] == []


def test_run_pair_reports_zero_overlap_for_a_serializing_wrapper(tmp_path: Path) -> None:
    report = probe.run_pair("p", (tmp_path, tmp_path), 0.6, wrapper=_wrapper(tmp_path, _SERIALIZING), timeout_s=60)
    assert report["exit_codes"] == [0, 0]
    assert report["overlap_s"] == 0.0


def test_run_pair_reports_none_overlap_when_a_workload_never_ran(tmp_path: Path) -> None:
    refuse = _wrapper(tmp_path, "import sys\nprint('REFUSED: held', file=sys.stderr)\nsys.exit(75)\n")
    report = probe.run_pair("p", (tmp_path, tmp_path), 0.1, wrapper=refuse, timeout_s=60)
    assert report["overlap_s"] is None and report["exit_codes"] == [75, 75]
    assert any("REFUSED" in ln for ln in report["refusal_lines"])


def test_suite_job_type_is_per_repo_and_collection(tmp_path: Path) -> None:
    assert probe.suite_job_type(tmp_path, "c1") != probe.suite_job_type(tmp_path, "c2")
    assert probe.suite_job_type(tmp_path, "c1").startswith("suite:")


def test_suite_job_type_matches_the_key_the_wrapper_books(tmp_path: Path) -> None:
    from coordinator_core.testing import suite_admission

    root = Path(__file__).resolve().parents[3]
    assert probe.suite_job_type(root, "c1") == suite_admission.job_type(suite_admission.resource_key(root), "c1")


def test_shortage_pair_seeds_a_peak_above_any_headroom(tmp_path: Path) -> None:
    from coordinator_core.group_em import job_peaks

    seen: dict = {}
    real_record = job_peaks.record

    def spy(job_type, measured, home=None, now=None):
        seen[job_type] = measured
        return real_record(job_type, measured, home, now)

    job_peaks.record = spy
    try:
        probe.run_pair("s", (tmp_path, tmp_path), 0.1, wrapper=_wrapper(tmp_path, _PASSTHROUGH), shortage=True, timeout_s=60)
    finally:
        job_peaks.record = real_record
    assert seen and all(v == {"ram_mb": probe.SHORTAGE_RAM_MB} for v in seen.values())
