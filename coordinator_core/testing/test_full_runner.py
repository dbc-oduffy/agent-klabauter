
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.testing.full_runner import main
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _run_cli(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "coordinator_core.testing.full_runner", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=60,
        **no_console_creationflags(),
        cwd=_REPO_ROOT,
    )


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def test_subprocess_exit_zero_on_all_pass(fixture_tree) -> None:
    tree = fixture_tree()
    proc = _run_cli(["--repo", str(tree.repo_root), "--jobs", "1"])
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_subprocess_exit_nonzero_on_injected_failure(fixture_tree) -> None:
    tree = fixture_tree(
        extra_files=(("fail.test.py", "import sys\nsys.exit(1)\n"),)
    )
    proc = _run_cli(["--repo", str(tree.repo_root), "--jobs", "1"])
    assert proc.returncode != 0, proc.stdout + proc.stderr


def test_inprocess_main_supplement_matches_subprocess_contract(fixture_tree) -> None:
    tree = fixture_tree()
    assert main(["--repo", str(tree.repo_root), "--jobs", "1"]) == 0

    failing_tree = fixture_tree(
        root=tree.repo_root.parent / "repo-failing",
        extra_files=(("fail.test.py", "import sys\nsys.exit(1)\n"),),
    )
    assert main(["--repo", str(failing_tree.repo_root), "--jobs", "1"]) != 0


def test_expect_named_empty_family_fails(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    _write(repo_root / "test_example.py", "def test_ok():\n    assert True\n")

    proc = _run_cli(
        ["--repo", str(repo_root), "--expect", "js-suffix", "--jobs", "1"]
    )
    assert proc.returncode != 0, proc.stdout + proc.stderr
    assert "js-suffix" in proc.stderr
    assert "WARN" in proc.stderr


def test_expect_all_fails_when_any_family_empty(fixture_tree) -> None:
    tree = fixture_tree()
    tree.family_files["js-suffix"].unlink()

    proc = _run_cli(["--repo", str(tree.repo_root), "--expect", "all", "--jobs", "1"])
    assert proc.returncode != 0, proc.stdout + proc.stderr
    assert "js-suffix" in proc.stderr


def test_no_expect_empty_family_stays_green(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    _write(repo_root / "test_example.py", "def test_ok():\n    assert True\n")

    proc = _run_cli(["--repo", str(repo_root), "--jobs", "1"])
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "WARN" in proc.stderr


def test_repo_dot_self_run_smoke_no_expect(tmp_path: Path) -> None:
    repo_root = tmp_path / "self-run-repo"
    repo_root.mkdir()
    _write(
        repo_root / "test_smoke.py",
        "def test_smoke():\n    assert True\n",
    )
    proc = _run_cli(["--repo", str(repo_root), "--jobs", "1"])
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_repo_dot_family_warn_semantics_no_expect(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    _write(repo_root / "test_example.py", "def test_ok():\n    assert True\n")

    rc = main(["--repo", str(repo_root), "--families", "js-prefix", "--jobs", "1"])
    captured = capsys.readouterr()
    assert rc == 0, captured.out + captured.err
    assert "js-prefix" in captured.err
    assert "WARN" in captured.err


def test_tally_line_shape(fixture_tree) -> None:
    tree = fixture_tree()
    proc = _run_cli(["--repo", str(tree.repo_root), "--jobs", "1"])
    lines = proc.stdout.splitlines()
    tally_lines = [
        line for line in lines if "passed" in line and "failed" in line and "across" in line
    ]
    assert len(tally_lines) == 1, proc.stdout
    tally = tally_lines[0]
    assert " passed, " in tally
    assert " failed across " in tally
    assert " families (" in tally
    assert tally.rstrip().endswith("s)")


def test_per_suite_pass_fail_streamed(fixture_tree) -> None:
    tree = fixture_tree(
        extra_files=(("fail.test.py", "import sys\nsys.exit(1)\n"),)
    )
    proc = _run_cli(["--repo", str(tree.repo_root), "--jobs", "1"])
    assert "[PASS]" in proc.stdout
    assert "[FAIL]" in proc.stdout


def test_timeout_surfaces_as_failed_in_tally(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    _write(repo_root / "slow.test.py", "import time\ntime.sleep(5)\n")

    proc = _run_cli(["--repo", str(repo_root), "--jobs", "1", "--timeout", "1"])
    assert proc.returncode != 0, proc.stdout + proc.stderr
    assert "[FAIL]" in proc.stdout


@pytest.fixture
def admission_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "admission-home"
    home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    return home


def test_run_holds_the_repo_resource_for_the_duration_of_the_run(
    fixture_tree, monkeypatch, admission_home
):
    from coordinator_core.testing import full_runner, suite_admission, suite_mutex

    tree = fixture_tree()
    resources = suite_admission.resource_key(tree.repo_root)
    observed = {}
    real_run_suites = full_runner.run_suites

    def spy(*args, **kwargs):
        observed["holder_during_run"] = suite_admission.holder_for(resources)
        observed["legacy_during_run"] = suite_mutex.holder()
        return real_run_suites(*args, **kwargs)

    monkeypatch.setattr(full_runner, "run_suites", spy)
    assert full_runner.main(["--repo", str(tree.repo_root), "--jobs", "1"]) == 0

    held = observed["holder_during_run"]
    assert held is not None and held["resource"] == resources[0] and held["legacy"] is False
    assert observed["legacy_during_run"] is None, "the machine-wide lock must stay free"
    assert suite_admission.holder_for(resources) is None, "resource not released after the run"


def test_other_repo_resource_does_not_block_the_run(fixture_tree, tmp_path, admission_home):
    from coordinator_core.testing import full_runner, suite_admission, suite_mutex

    tree = fixture_tree()
    other = tmp_path / "other-repo"
    (other / ".git").mkdir(parents=True)
    other_key = suite_admission.resource_key(other)
    assert suite_mutex.acquire(
        "other-owner", "other-suite-run", path=suite_mutex.lock_path(other_key[0])
    )
    try:
        assert full_runner.main(["--repo", str(tree.repo_root), "--jobs", "1"]) == 0
    finally:
        suite_mutex.release("other-owner", path=suite_mutex.lock_path(other_key[0]))


def test_resource_released_when_the_run_raises(fixture_tree, monkeypatch, admission_home):
    from coordinator_core.testing import full_runner, suite_admission

    def boom(*args, **kwargs):
        raise RuntimeError("injected")

    tree = fixture_tree()
    monkeypatch.setattr(full_runner, "run_suites", boom)
    with pytest.raises(RuntimeError):
        full_runner.main(["--repo", str(tree.repo_root), "--jobs", "1"])

    assert suite_admission.holder_for(suite_admission.resource_key(tree.repo_root)) is None


def test_contended_run_refuses_exit_75_and_never_runs(
    fixture_tree, monkeypatch, capsys, admission_home
):
    from coordinator_core.testing import full_runner, suite_admission, suite_mutex

    tree = fixture_tree()
    key = suite_admission.resource_key(tree.repo_root)
    ran = []
    monkeypatch.setattr(full_runner, "run_suites", lambda *a, **k: ran.append(True) or [])
    monkeypatch.setattr(full_runner.suite_mutex, "MUTEX_WAIT_SECS", 0.0)
    assert suite_mutex.acquire(
        "other-owner", "other-suite-run", path=suite_mutex.lock_path(key[0])
    )
    try:
        assert full_runner.main(["--repo", str(tree.repo_root), "--jobs", "1"]) == 75
    finally:
        suite_mutex.release("other-owner", path=suite_mutex.lock_path(key[0]))
    assert ran == []
    err = capsys.readouterr().err
    assert "suite mutex held by other-owner" in err
    assert "proceeding unserialized" not in err


def test_measured_shortage_refuses_exit_75_naming_the_axis(
    fixture_tree, monkeypatch, capsys, admission_home
):
    from coordinator_core.group_em import capacity_record, job_peaks
    from coordinator_core.testing import full_runner

    tree = fixture_tree()
    assert capacity_record.stamp(
        {
            "cores_logical": 16,
            "cores_physical": 8,
            "load_pct": 10.0,
            "ram_total_mb": 65536.0,
            "ram_avail_mb": 100.0,
            "gpus": [],
        }
    )
    assert job_peaks.record(full_runner._job_type(tree.repo_root), {"ram_mb": 50000.0})
    ran = []
    monkeypatch.setattr(full_runner, "run_suites", lambda *a, **k: ran.append(True) or [])
    monkeypatch.setattr(full_runner.suite_mutex, "MUTEX_WAIT_SECS", 0.0)
    assert full_runner.main(["--repo", str(tree.repo_root), "--jobs", "1"]) == 75
    assert ran == []
    assert "box headroom short on ram;" in capsys.readouterr().err


def test_timeout_ends_a_gil_holding_test(tmp_path: Path) -> None:
    import time  # noqa: PLC0415

    (tmp_path / "test_stuck.py").write_text(
        "import re\n"
        "def test_stuck():\n"
        "    re.match(r'(a+)+$', 'a' * 60 + 'b')\n"
    )
    start = time.monotonic()
    proc = subprocess.run(
        [
            sys.executable, "-m", "pytest", "test_stuck.py",
            "-p", "coordinator_core.testing.gil_watchdog",
            "-p", "no:cacheprovider", "-p", "no:randomly", "--timeout=2",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=60,
        **no_console_creationflags(),
        cwd=tmp_path,
        env={**__import__("os").environ, "PYTHONPATH": str(_REPO_ROOT)},
    )
    assert proc.returncode != 0, proc.stdout
    assert time.monotonic() - start < 20, proc.stdout
