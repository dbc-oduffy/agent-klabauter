"""Drives coordinator/bin/publish-test-parity.py as a subprocess against seeded modules in a scratch git repo."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

CLI = Path(__file__).resolve().parents[1] / "publish-test-parity.py"

SENSITIVE = (
    "def test_name_is_stable():\n"
    "    assert 'agent-klabauter'.upper() == 'PROJECT-AGENT-KLABAUTER'\n"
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
    "    name = 'agent-klabauter'\n"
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
    assert "PARITY-SUMMARY modules=1 pass=1 source-fails=0 diverges=0 uncollected=0" in proc.stdout


def test_unmeasured_parity_exits_2_naming_the_collection_cause(tmp_path):
    repo = _sibling_repo(tmp_path, "import nonexistent_mod_xyz\n\n\ndef test_x():\n    pass\n", with_helper=False)
    proc = _run(repo, "bin/tests/test_sib.py")
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "collection cause" in proc.stderr and "nonexistent_mod_xyz" in proc.stderr
    assert "uncollected=1" in proc.stdout


def test_neutral_module_exits_0_without_findings(tmp_path):
    repo = _seed(tmp_path)
    proc = _run(repo, "tests/test_neutral.py")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "DIVERGES" not in proc.stdout
    assert "TOUCHED" not in proc.stdout
