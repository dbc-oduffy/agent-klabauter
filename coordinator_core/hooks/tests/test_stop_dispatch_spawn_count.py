"""Exact-equality spawn count for `hooks.stop_dispatch`'s one git read.

The terminal-review leg walks this session's commits with one `git log`; that is the
only process an ordinary Stop starts. A due producer adds one detached child each. Both
figures are read from the budget manifest, never chosen here.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys

import pytest

from coordinator_core.benchmarks.budget import load_manifest
from coordinator_core.testing import git_setup
from coordinator_core.benchmarks.spawn_counter import _count_spawns_attributed
from coordinator_core.hooks import stop_dispatch, stop_producers
from coordinator_core.win_portability import no_console_creationflags
from pathlib import Path

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]


def _git(repo, *args) -> None:
    git_setup.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True,
        **no_console_creationflags(),
    )


def _budget() -> dict:
    return load_manifest()["overrides"]["hooks.stop_dispatch"]["spawn_count_budget"]


def test_stop_with_a_session_commit_spawns_exactly_the_budgeted_git_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "work\n\nSession-Id: sess-stop-count")

    payload = {"session_id": "sess-stop-count", "cwd": str(repo)}
    with _count_spawns_attributed(monkeypatch) as spawns:
        asyncio.run(stop_dispatch._handler({"payload": payload}))

    assert len(spawns) == _budget()["terminal_review_session_walk"], [s.argv for s in spawns]
    assert [s.origin for s in spawns] == ["run_git"] * len(spawns)
    assert all("log" in s.argv for s in spawns), [s.argv for s in spawns]


def test_both_producers_due_adds_exactly_the_budgeted_detached_children(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = "11111111-2222-4333-8444-555555555555"
    home = tmp_path / "home"
    bin_dir = home / ".agent-coordinator-settings" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / ("update-docs-probes" + (".exe" if sys.platform == "win32" else ""))).write_text("", encoding="utf-8")
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    for name in (stop_producers._SWEEP_KILL_SWITCH, "CLAUDE_HOME", "COORDINATOR_SETTINGS_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(stop_producers, "_child_script", lambda name: str(tmp_path / name))

    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / ".coordinator-dev-repo").write_text("", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", f"work\n\nSession-Id: {session_id}")
    marker = repo / ".coordinator-local" / "coordinator-sessions" / session_id
    marker.mkdir(parents=True)
    (marker / "em-role-asserted").write_text("", encoding="utf-8")

    spawned: list = []
    real_popen = subprocess.Popen

    class _Recorder(real_popen):  # type: ignore[misc,valid-type]
        def __init__(self, args, *a, **kw) -> None:
            argv = [str(x) for x in args]
            spawned.append(argv)
            self._fake = "--child" in argv
            if self._fake:
                self.pid = 0
                self.returncode = 0
                self._child_created = False
                return
            super().__init__(args, *a, **kw)

    monkeypatch.setattr(subprocess, "Popen", _Recorder)
    asyncio.run(stop_dispatch._handler({"payload": {"session_id": session_id, "cwd": str(repo)}}))

    budget = _budget()
    assert len(spawned) == budget["terminal_review_session_walk"] + budget["detached_producer_children"], spawned
    children = sorted(Path(argv[1]).name for argv in spawned if "--child" in argv)
    assert children == sorted([stop_producers._SWEEP_CHILD, stop_producers._FRESHNESS_CHILD])


def test_deferred_release_leg_with_no_record_adds_no_spawn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {"session_id": "sess-no-record", "cwd": str(tmp_path)}
    with _count_spawns_attributed(monkeypatch) as spawns:
        stop_dispatch._deferred_release_stop_handler({"payload": payload})

    assert spawns == [], [s.argv for s in spawns]


def test_unmapped_directive_leg_adds_no_spawn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    entries = [{"turn": 20, "index": i, "text": f"fix thing {i}"} for i in range(3)]
    from coordinator_core.ops import pm_directive_map
    monkeypatch.setattr(pm_directive_map, "unmapped_directives", lambda *_a, **_k: entries)
    payload = {"session_id": "sess-pm-leg", "cwd": str(tmp_path)}
    with _count_spawns_attributed(monkeypatch) as spawns:
        result = stop_dispatch._pm_directive_unmapped_handler({"payload": payload})

    assert "3 UNMAPPED PM directive(s)" in str(result)
    assert spawns == [], [s.argv for s in spawns]
