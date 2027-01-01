"""test_coordinator_lesson_add_meta_routing.py — hermetic env-driven coverage
of the meta-repo routing branch in coordinator-lesson-add._lessons_dir().

Targets the `_same_path(root, home)` conditional at coordinator-lesson-add:162,
which has two untested sub-cases when cwd's git root equals CLAUDE_HOME:

  (a) agent-klabauter resolvable    — AGENT_KLABAUTER_ROOT set → returns <AGENT_KLABAUTER_ROOT>/state/lessons
  (b) agent-klabauter unresolvable  — AGENT_KLABAUTER_ROOT unset AND machine-local resolution
                              disabled → _agent_klabauter_root() returns None →
                              falls back to <git-root>/state/lessons and emits
                              a stderr warning.

Unlike test_lesson_add.py's TestLessonsDirMetaRepoRouting (which mocks
_git_root/_claude_home/_agent_klabauter_root directly), this file drives the routing
through REAL env vars and a REAL git repo — closer to production behaviour,
and exercises _machine_local_get's OSError-catch fallback path via a
deliberately-nonexistent MACHINE_LOCAL_IMPL.

Converted from a hand-rolled unittest runner to collectable pytest functions.

Run: python3 -m pytest coordinator/bin/tests/test_coordinator_lesson_add_meta_routing.py

Spec backlink: state/bug-backlog/2026-07-06-lesson-add-dedup-scans-wrong-dir-in-meta.yaml
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import os
import subprocess
import unittest.mock
from pathlib import Path

import pytest

from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.testing import git_setup

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]

_TESTS_DIR = Path(__file__).resolve().parent
_BIN_DIR = _TESTS_DIR.parent
_CLI_PATH = _BIN_DIR / "coordinator-lesson-add.py"

_loader = importlib.machinery.SourceFileLoader("coordinator_lesson_add_meta_routing", str(_CLI_PATH))
_spec = importlib.util.spec_from_loader("coordinator_lesson_add_meta_routing", _loader)
_cli_mod = importlib.util.module_from_spec(_spec)  # type: ignore[arg-type]
_loader.exec_module(_cli_mod)

# Env vars this suite isolates (never leaked into the real process or across tests).
# "AGENT_KLABAUTER_ROOT" and "COORDINATOR_ENGINE_ROOT" are bare literals, not
# `_cli_mod` attributes: C23 routed `_agent_klabauter_root()` through
# `coordinator_engine_root_env`, which deleted the module-local
# `_AGENT_KLABAUTER_ROOT_ENV` constant these tests used to import.
_ENV_VARS = (
    _cli_mod._QUEUE_APPEND_OUTPUT_ROOT_ENV,
    _cli_mod._CLAUDE_HOME_ENV,
    "AGENT_KLABAUTER_ROOT",
    "COORDINATOR_ENGINE_ROOT",
    "CLAUDE_CONFIG_DIR",
    _cli_mod._MACHINE_LOCAL_IMPL_ENV,
)


@pytest.fixture
def meta_repo_home(tmp_path, monkeypatch):
    """Real git-init'd tmp dir acting as both cwd and CLAUDE_HOME.

    Arranges _git_root() == _claude_home() by git-init'ing a tmp dir and
    running with cwd set to that same dir, so `git rev-parse --show-toplevel`
    resolves to it. CLAUDE_CONFIG_DIR is pointed at the same dir via env override.
    """
    for k in _ENV_VARS:
        monkeypatch.delenv(k, raising=False)

    fake_home = os.path.realpath(str(tmp_path))

    git_setup.run(
        ["git", "init", "--quiet", fake_home],
        check=True,
        capture_output=True,
        **no_console_creationflags(),
    )

    monkeypatch.chdir(fake_home)
    # CLAUDE_HOME names the PARENT of `.claude` (Convention A); the config dir
    # itself is CLAUDE_CONFIG_DIR, which is what makes cwd's git root == claude_home().
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", fake_home)
    return fake_home


def test_agent_klabauter_resolvable_routes_to_agent_klabauter_state_lessons(meta_repo_home, tmp_path_factory, monkeypatch):
    """Sub-case (a): COORDINATOR_ENGINE_ROOT set → _lessons_dir() routes to
    <COORDINATOR_ENGINE_ROOT>/state/lessons (C23: the retired AGENT_KLABAUTER_ROOT no
    longer answers, per C14)."""
    fake_agent_klabauter = os.path.realpath(str(tmp_path_factory.mktemp("agent-klabauter")))
    monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", fake_agent_klabauter)

    assert os.environ.get(_cli_mod._QUEUE_APPEND_OUTPUT_ROOT_ENV) is None, (
        "precondition: QUEUE_APPEND_OUTPUT_ROOT must be unset so it doesn't short-circuit"
    )

    result = _cli_mod._lessons_dir()

    expected = os.path.join(fake_agent_klabauter, "state", "lessons")
    assert result == expected, (
        f"meta-repo cwd with resolvable agent-klabauter must route to <agent-klabauter>/state/lessons, got {result!r}"
    )


def test_agent_klabauter_unresolvable_falls_back_to_git_root_with_warning(meta_repo_home, monkeypatch):
    """Sub-case (b): COORDINATOR_ENGINE_ROOT unset AND machine-local resolution
    disabled → _agent_klabauter_root() returns None → falls back to <git-root>/state/lessons
    and emits a stderr warning.
    """
    fake_home = meta_repo_home
    # Point MACHINE_LOCAL_IMPL at a path that does not exist, so
    # _machine_local_get's subprocess.run raises OSError (caught -> None),
    # forcing _agent_klabauter_root() to return None without touching the real
    # ~/.claude/bin/_machine_local.py or the real machine-local registry.
    monkeypatch.setenv(
        _cli_mod._MACHINE_LOCAL_IMPL_ENV,
        os.path.join(fake_home, "nonexistent", "_machine_local.py"),
    )

    assert os.environ.get(_cli_mod._QUEUE_APPEND_OUTPUT_ROOT_ENV) is None, (
        "precondition: QUEUE_APPEND_OUTPUT_ROOT must be unset so it doesn't short-circuit"
    )
    assert os.environ.get("COORDINATOR_ENGINE_ROOT") is None, (
        "precondition: COORDINATOR_ENGINE_ROOT must be unset for this sub-case"
    )

    captured_err = io.StringIO()
    with unittest.mock.patch("sys.stderr", captured_err):
        result = _cli_mod._lessons_dir()

    expected = os.path.join(fake_home, "state", "lessons")
    assert _cli_mod._same_path(result, expected), (
        f"unresolvable agent-klabauter must degrade gracefully to <git-root>/state/lessons, got {result!r}"
    )
    assert "the coordinator engine was not found" in captured_err.getvalue(), (
        "unresolvable agent-klabauter must emit a warning to stderr"
    )
