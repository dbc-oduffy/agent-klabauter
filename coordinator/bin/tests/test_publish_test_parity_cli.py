"""Drives coordinator/bin/publish-test-parity.py as a subprocess against seeded modules in a scratch git repo."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

CLI = Path(__file__).resolve().parents[1] / "publish-test-parity.py"

SENSITIVE = (
    "def test_name_is_stable():\n"
    "    assert 'project-mak" + "ima'.upper() == 'PROJECT-MAK" + "IMA'\n"
)
NEUTRAL = (
    "def test_plain():\n"
    "    assert 1 + 1 == 2\n"
)


RED_AT_SOURCE = (
    "def test_always_red():\n"
    "    assert False\n"
)
TOUCHED_ONLY = (
    "def test_literal_unchecked():\n"
    "    name = 'project-mak" + "ima'\n"
    "    assert name\n"
)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=repo, check=True, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _seed(tmp_path: Path) -> Path:
    repo = tmp_path / "seed"
    (repo / "coordinator_core").mkdir(parents=True)
    (repo / "coordinator_core" / "__init__.py").write_text("")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_sensitive.py").write_text(SENSITIVE)
    (repo / "tests" / "test_neutral.py").write_text(NEUTRAL)
    (repo / "tests" / "test_red.py").write_text(RED_AT_SOURCE)
    (repo / "tests" / "test_touched.py").write_text(TOUCHED_ONLY)
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")
    return repo


def _run(repo: Path, *paths: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(CLI), "--repo-root", str(repo), "--paths", *paths],
        capture_output=True, text=True, timeout=600,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def test_seeded_transform_sensitive_module_exits_1_naming_the_test(tmp_path):
    repo = _seed(tmp_path)
    proc = _run(repo, "tests/test_sensitive.py")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "DIVERGES tests/test_sensitive.py::test_name_is_stable" in proc.stdout
    assert "TOUCHED tests/test_sensitive.py:2" in proc.stdout
    after = proc.stdout.split("DIVERGES tests/test_sensitive.py::test_name_is_stable\n", 1)[1]
    detail = [ln for ln in after.splitlines() if ln.startswith("    ")]
    assert detail and any("assert" in ln for ln in detail), proc.stdout


def test_module_red_at_source_exits_0_with_source_fails_line(tmp_path):
    repo = _seed(tmp_path)
    proc = _run(repo, "tests/test_red.py")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "SOURCE-FAILS tests/test_red.py" in proc.stdout
    assert "DIVERGES" not in proc.stdout


def test_touched_literal_only_exits_0_with_touched_line(tmp_path):
    repo = _seed(tmp_path)
    proc = _run(repo, "tests/test_touched.py")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "TOUCHED tests/test_touched.py:2" in proc.stdout
    assert "DIVERGES" not in proc.stdout


def test_source_fails_alongside_diverges_still_exits_1(tmp_path):
    repo = _seed(tmp_path)
    proc = _run(repo, "tests/test_red.py", "tests/test_sensitive.py")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "SOURCE-FAILS tests/test_red.py" in proc.stdout
    assert "DIVERGES tests/test_sensitive.py::test_name_is_stable" in proc.stdout


def _sibling_repo(tmp_path: Path, test_body: str, with_helper: bool = True) -> Path:
    repo = tmp_path / "sib"
    (repo / "bin" / "tests").mkdir(parents=True)
    if with_helper:
        (repo / "bin" / "helper.py").write_text("VALUE = 1\n")
    (repo / "bin" / "tests" / "test_sib.py").write_text(test_body)
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")
    return repo


SIBLING_LOADER = (
    "from pathlib import Path\n\n\n"
    "def test_sib():\n"
    "    assert (Path(__file__).parent.parent / 'helper.py').read_text().strip() == 'VALUE = 1'\n"
)


def test_sibling_loading_module_collects_and_passes_from_a_foreign_cwd(tmp_path):
    repo = _sibling_repo(tmp_path, SIBLING_LOADER)
    foreign = tmp_path / "elsewhere"
    foreign.mkdir()
    proc = subprocess.run(
        [sys.executable, str(CLI), "--repo-root", str(repo), "--source-ref", "HEAD", "--paths", "bin/tests/test_sib.py"],
        capture_output=True, text=True, timeout=600, cwd=foreign,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "SOURCE-FAILS" not in proc.stdout
    assert "PARITY-SUMMARY modules=1 pass=1 source-fails=0 diverges=0 uncollected=0 deselected=0" in proc.stdout


def test_unmeasured_parity_exits_2_naming_the_collection_cause(tmp_path):
    repo = _sibling_repo(tmp_path, "import nonexistent_mod_xyz\n\n\ndef test_x():\n    pass\n", with_helper=False)
    proc = _run(repo, "bin/tests/test_sib.py")
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "collection cause" in proc.stderr and "nonexistent_mod_xyz" in proc.stderr
    assert "uncollected=1" in proc.stdout


def test_tier_deselected_module_is_counted_deselected_not_uncollected(tmp_path):
    body = "import pytest\n\npytestmark = pytest.mark.complete\n\n\ndef test_x():\n    assert True\n"
    repo = _sibling_repo(tmp_path, body, with_helper=False)
    proc = _run(repo, "bin/tests/test_sib.py")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "SOURCE-FAILS" not in proc.stdout
    assert "uncollected=0 deselected=1" in proc.stdout


def test_two_red_modules_print_a_shared_detail_block_once(tmp_path):
    repo = _seed(tmp_path)
    (repo / "tests" / "test_red2.py").write_text(RED_AT_SOURCE)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "second red")
    proc = _run(repo, "tests/test_red.py", "tests/test_red2.py")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "SOURCE-FAILS tests/test_red.py" in proc.stdout and "SOURCE-FAILS tests/test_red2.py" in proc.stdout
    assert proc.stdout.count("short test summary info") == 1, proc.stdout


def _run_logged(repo: Path, log: Path, *args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "COORDINATOR_ROUND_LOG": str(log)}
    return subprocess.run(
        [sys.executable, str(CLI), "--repo-root", str(repo), *args],
        capture_output=True, text=True, timeout=600, env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def test_round_log_carries_per_stage_timing_with_spawns_and_unchanged_stdout(tmp_path):
    repo = _seed(tmp_path)
    log = tmp_path / "rounds" / "parity.log"
    proc = _run_logged(repo, log, "--paths", "tests/test_sensitive.py")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "DIVERGES tests/test_sensitive.py::test_name_is_stable" in proc.stdout
    assert "[timing]" not in proc.stdout
    text = log.read_text(encoding="utf-8")
    assert "DIVERGES tests/test_sensitive.py::test_name_is_stable" in text
    for stage in ("sweep", "pytest", "total"):
        line = next((ln for ln in text.splitlines() if f"[timing] publish-test-parity: step:{stage}:" in ln), None)
        assert line is not None, text
        assert " wall=" in line and " cpu=" in line and "spawns=" in line and "files=" in line and "engine=" in line
        assert " leg_cpu=" in line
    pytest_line = next(ln for ln in text.splitlines() if "step:pytest:" in ln)
    leg_cpu = _timing_field(pytest_line, "leg_cpu")
    assert leg_cpu is None or leg_cpu >= 0, pytest_line


def test_default_candidates_run_marks_memo_on_the_candidates_line(tmp_path):
    repo = _seed(tmp_path)
    log = tmp_path / "rounds" / "default.log"
    build_root = tmp_path / "build"
    env = {**os.environ, "COORDINATOR_ROUND_LOG": str(log), "MACHINE_LOCAL_PATHS_BUILD_ROOT": str(build_root)}
    proc = subprocess.run(
        [sys.executable, str(CLI), "--repo-root", str(repo), "--all"],
        capture_output=True, text=True, timeout=600, env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "DIVERGES tests/test_sensitive.py::test_name_is_stable" in proc.stdout
    text = log.read_text(encoding="utf-8")
    cand = next((ln for ln in text.splitlines() if "step:candidates:" in ln), "")
    assert "memo=miss" in cand, text
    assert any(build_root.rglob("parity-candidates-*.json")), list(build_root.rglob("*"))


def _timing_field(line: str, key: str) -> float | None:
    """The numeric value of ` key=` on a timing line; None when the host could not measure it (`unavailable`, or a cost field `unavailable:<reason>`)."""
    raw = line.split(f" {key}=")[1].split()[0].rstrip("s")
    try:
        return float(raw)
    except ValueError:
        assert raw.startswith("unavailable"), line
        return None


def _sweep_step_spawns(log: Path) -> int | None:
    line = next(ln for ln in log.read_text(encoding="utf-8").splitlines() if "step:sweep:" in ln)
    value = _timing_field(line, "spawns")
    return None if value is None else int(value)


def test_sweep_step_reports_cpu_and_spawns_that_do_not_grow_with_the_file_count(tmp_path):
    counts = {}
    for n in (3, 30):
        repo = tmp_path / f"many{n}"
        (repo / "coordinator_core").mkdir(parents=True)
        (repo / "coordinator_core" / "__init__.py").write_text("")
        (repo / "tests").mkdir()
        for i in range(n):
            (repo / "tests" / f"test_n{i}.py").write_text(NEUTRAL)
        _git(repo, "init", "-q")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "seed")
        log = tmp_path / f"rounds{n}" / "parity.log"
        proc = _run_logged(repo, log, "--paths", *(f"tests/test_n{i}.py" for i in range(n)))
        assert proc.returncode == 0, proc.stdout + proc.stderr
        sweep = next(ln for ln in log.read_text(encoding="utf-8").splitlines() if "step:sweep:" in ln)
        assert " cpu=" in sweep and " spawns=" in sweep, sweep
        counts[n] = _sweep_step_spawns(log)
    if None in counts.values():
        import pytest

        pytest.skip("host cannot measure spawns")
    assert counts[30] <= counts[3] + 2, counts


def test_operational_error_still_exits_2_and_logs_stage_lines(tmp_path):
    repo = _seed(tmp_path)
    log = tmp_path / "rounds" / "err.log"
    proc = _run_logged(repo, log, "--source-ref", "no-such-ref", "--paths", "tests/test_neutral.py")
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "step:total:" in log.read_text(encoding="utf-8")


def test_neutral_module_exits_0_without_findings(tmp_path):
    repo = _seed(tmp_path)
    proc = _run(repo, "tests/test_neutral.py")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "DIVERGES" not in proc.stdout
    assert "TOUCHED" not in proc.stdout


def test_a_pytest_side_past_budget_secs_exits_2_unmeasured(tmp_path):
    repo = tmp_path / "slow"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_slow.py").write_text("import time\n\n\ndef test_slow():\n    time.sleep(30)\n")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")
    proc = subprocess.run(
        [sys.executable, str(CLI), "--repo-root", str(repo), "--source-ref", "HEAD", "--budget-secs", "3",
         "--paths", "tests/test_slow.py"],
        capture_output=True, text=True, timeout=600,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "parity unmeasured, 0 of 1 modules judged" in proc.stderr and "tests/test_slow.py" in proc.stderr
    assert "pass=0" in proc.stdout and "partial=yes" in proc.stdout
