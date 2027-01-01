"""The real ``coordinator-queue-append --schema lessons`` refuses a non-temporary root under test.

The non-temporary root is a throwaway directory under the checkout's gitignored ``scratch/``,
removed afterwards, so a broken refusal leaves nothing behind.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from coordinator_core.ops import queue_append
from coordinator_core.telemetry import op_latency
from coordinator_core.win_portability import no_console_creationflags

pytestmark = pytest.mark.spawns_process

_BIN = Path(__file__).resolve().parents[1]
_CLI = _BIN / "coordinator-queue-append.py"
_REDIRECT = "QUEUE_APPEND_OUTPUT_ROOT"


def _git_init(path: Path) -> None:
    git_dir = path / ".git"
    (git_dir / "objects").mkdir(parents=True)
    (git_dir / "refs" / "heads").mkdir(parents=True)
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")


@pytest.fixture
def live_repo():
    if queue_append._is_under_any(str(_BIN), queue_append._lesson_temp_roots()):
        pytest.skip("checkout is under a temporary root: no non-temporary directory to aim at")
    root =_BIN.parents[1] / "scratch" / f"lesson-refusal-{uuid.uuid4().hex}"
    root.mkdir(parents=True)
    try:
        _git_init(root)
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _run(cwd: Path, *, redirect: "Path | None" = None, temp_root: "Path | None" = None):
    env = {**os.environ, "COORDINATOR_WARM": "0"}
    if temp_root is not None:
        env.update(dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(temp_root)))
    env.pop(_REDIRECT, None)
    env.pop(op_latency.ROUTE_ENV, None)
    if redirect is not None:
        env[_REDIRECT] = str(redirect)
    assert env.get("PYTEST_CURRENT_TEST")
    return subprocess.run(
        [
            sys.executable, str(_CLI), "--schema", "lessons",
            "--title", "refusal probe", "--body", "body",
            "--scope", "project", "--status", "open",
        ],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        **no_console_creationflags(),
    )


def _entries(root: Path) -> "list[str]":
    """What the CLI left in ``root``, the engine's own session records aside."""
    return sorted(p.name for p in root.iterdir() if p.name not in (".git", ".coordinator-local"))


def test_legacy_temp_roots_match_the_engine() -> None:
    spec = importlib.util.spec_from_file_location("queue_append_cli_roots", _CLI)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    ours = cli._lesson_temp_roots()
    engine = queue_append._lesson_temp_roots()
    assert [r for r in ours if r and not queue_append._is_under_any(r, engine)] == []
    assert [r for r in engine if r and not queue_append._is_under_any(r, ours)] == []


def test_engine_route_refuses_a_non_temporary_repo(live_repo: Path) -> None:
    result = _run(live_repo)
    assert result.returncode != 0, result.stdout
    assert "while a test is running" in result.stderr
    assert str(live_repo.name) in result.stderr
    assert _entries(live_repo) == []


def test_legacy_writer_refuses_a_non_temporary_redirect(live_repo: Path) -> None:
    target = live_repo / "redirect"
    target.mkdir()
    result = _run(live_repo, redirect=target)
    assert result.returncode != 0, result.stdout
    assert "while a test is running" in result.stderr
    assert str(target) in result.stderr.replace("\\\\", "\\")  # the message quotes the path with repr
    assert list(target.iterdir()) == []


def test_temporary_redirect_is_written(tmp_path: Path) -> None:
    result = _run(tmp_path, redirect=tmp_path, temp_root=tmp_path)
    assert result.returncode == 0, result.stderr
    assert len(list((tmp_path / "state" / "lessons").glob("*.yaml"))) == 1


def test_temporary_repo_is_written_without_a_redirect(tmp_path: Path) -> None:
    _git_init(tmp_path)
    result = _run(tmp_path, temp_root=tmp_path)
    assert result.returncode == 0, result.stderr
    assert len(list((tmp_path / "state" / "lessons").glob("*.yaml"))) == 1
