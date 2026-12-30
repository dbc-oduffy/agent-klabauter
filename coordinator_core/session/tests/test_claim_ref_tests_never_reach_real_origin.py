"""Guard: no test that exercises the memo claim ref may resolve the repo's real origin URL."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from coordinator_core.testing import git_setup

pytestmark = pytest.mark.complete

_REPO = Path(__file__).resolve().parents[3]

# Every test file that reaches fleet_memo_claim (directly or through the CLI / pickup / transition seam).
_CLAIM_PATH_TESTS = (
    "coordinator_core/session/tests/test_fleet_memo_claim.py",
    "coordinator_core/session/tests/test_memo_claim_fleet_gate.py",
    "coordinator_core/tests/test_pickup_brief_fleet_claim.py",
    "coordinator_core/ops/memo/tests/test_memo_transition_unit.py",
    "coordinator/bin/tests/test_session_claim_cli_memo_takeover.py",
    "coordinator/bin/tests/test_session_claim_cli_take_over_handoff.py",
)

_FIXTURE_MARKERS = ("--bare", "_claim_path_never_reaches_real_origin")


def _git(cwd, *args) -> str:
    return git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@localhost", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


def has_fixture_marker(text: str) -> bool:
    return any(m in text for m in _FIXTURE_MARKERS)


def _real_origin_url() -> str:
    try:
        return _git(_REPO, "config", "--get", "remote.origin.url")
    except subprocess.CalledProcessError:
        return ""


def resolves_real_origin(repo_root, real_url: str) -> bool:
    """True when the remote a claim-path call from ``repo_root`` would use is ``real_url``."""
    if not real_url:
        return False
    try:
        branch = _git(repo_root, "symbolic-ref", "--quiet", "--short", "HEAD")
        name = _git(repo_root, "config", "--get", f"branch.{branch}.remote")
    except subprocess.CalledProcessError:
        name = ""
    if not name or name == ".":
        names = _git(repo_root, "remote").split()
        name = names[0] if len(names) == 1 else ""
    if not name:
        return False
    try:
        url = _git(repo_root, "config", "--get", f"remote.{name}.url")
    except subprocess.CalledProcessError:
        return False
    return url.rstrip("/") == real_url.rstrip("/")


@pytest.mark.parametrize("rel", _CLAIM_PATH_TESTS)
def test_claim_path_test_file_uses_a_local_bare_remote(rel):
    path = _REPO / rel
    assert path.is_file(), f"claim-path test file missing: {rel}"
    text = path.read_text(encoding="utf-8")
    assert has_fixture_marker(text), (
        f"{rel} exercises the claim ref without a local bare-repo remote or the real-origin guard fixture"
    )


@pytest.mark.parametrize("rel", _CLAIM_PATH_TESTS)
def test_claim_path_test_file_never_names_the_real_origin_url(rel):
    real = _real_origin_url()
    if not real:
        pytest.skip("repo has no origin configured")
    text = (_REPO / rel).read_text(encoding="utf-8")
    assert real not in text, f"{rel} names the real origin URL"


def test_guard_trips_on_a_clone_whose_remote_is_the_real_origin(tmp_path):
    real = "https://example.invalid/real.git"
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "remote", "add", "origin", real)
    assert resolves_real_origin(repo, real) is True


def test_guard_passes_a_clone_whose_remote_is_a_local_bare_repo(tmp_path):
    real = "https://example.invalid/real.git"
    bare = tmp_path / "remote.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-q")
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "remote", "add", "origin", str(bare))
    assert resolves_real_origin(repo, real) is False


def test_guard_fails_a_claim_path_file_without_a_fixture(tmp_path):
    offender = tmp_path / "test_offender.py"
    offender.write_text("def test_x():\n    pass\n", encoding="utf-8")
    assert not has_fixture_marker(offender.read_text(encoding="utf-8"))
