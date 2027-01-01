"""Behavioral tests for coordinator/bin/coordinator-precommit-state-blob-check, run as a real subprocess."""
from __future__ import annotations

import gzip
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops.state_commit_policy import STATE_BLOB_MAX_BYTES, STATE_BLOB_REMEDY
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_SCRIPT = Path(__file__).resolve().parents[2] / "coordinator" / "bin" / "coordinator-precommit-state-blob-check"


def _git(args: list, cwd: Path) -> None:
    git_setup.run(["git", *args], cwd=str(cwd), capture_output=True, check=True, **no_console_creationflags())


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    _git(["init", "-q"], r)
    _git(["config", "user.email", "t@t.example"], r)
    _git(["config", "user.name", "t"], r)
    return r


def _stage(repo: Path, rel: str, data: bytes) -> None:
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_bytes(data)
    _git(["add", rel], repo)


def _run(repo: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(_SCRIPT)], cwd=str(repo), capture_output=True, text=True, **no_console_creationflags()
    )


def test_staged_binary_state_blob_blocks(repo) -> None:
    _stage(repo, "state/warp/w/x.bin", b"\x00\x01")
    proc = _run(repo)
    assert proc.returncode == 1
    assert "state/warp/w/x.bin: binary" in proc.stderr


def test_staged_oversize_state_blob_blocks(repo) -> None:
    _stage(repo, "state/warp/w/big.txt", b"a" * (STATE_BLOB_MAX_BYTES + 1))
    proc = _run(repo)
    assert proc.returncode == 1
    assert "STATE_BLOB_MAX_BYTES" in proc.stderr
    assert STATE_BLOB_REMEDY in proc.stderr


def test_staged_gzip_evidence_passes_and_elsewhere_blocks(repo) -> None:
    gz = gzip.compress(b"a" * (STATE_BLOB_MAX_BYTES + 1))
    _stage(repo, "state/run-evidence/t/big.txt.gz", gz)
    assert _run(repo).returncode == 0
    _stage(repo, "state/audits/big.txt.gz", gz)
    proc = _run(repo)
    assert proc.returncode == 1
    assert "state/audits/big.txt.gz: binary" in proc.stderr


def test_small_text_state_blob_passes(repo) -> None:
    _stage(repo, "state/warp/w/halted.json", b"{}\n")
    assert _run(repo).returncode == 0


def test_binary_outside_state_passes(repo) -> None:
    _stage(repo, "src/x.bin", b"\x00\x01")
    assert _run(repo).returncode == 0


def test_nothing_staged_passes(repo) -> None:
    assert _run(repo).returncode == 0
