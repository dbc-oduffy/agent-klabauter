"""undeclared_edits_for_run hands the run's touched set to the stage dirt scan, never a tracked-tree walk."""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ops import review_prep as rp
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import stage_dirt_snapshot as snap
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.tests.conftest import stub_own_write_claims
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

SESSION = "sess-own"
RUN = "ask-20261201T000000-6dcfe1"
STRAY = "wikisrc/stray.txt"
DECLARED = "a/one.py"


def _git(repo: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, **no_console_creationflags()
    )


@pytest.fixture
def repo(tmp_path, monkeypatch):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "T")
    for rel, text in ((STRAY, "stray v1 line\n" * 20), (DECLARED, "x = 0\n")):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "init")
    snap.write_snapshot(tmp_path, record_dir(tmp_path, RUN))
    stub_own_write_claims(monkeypatch, SESSION)
    return tmp_path


def _touch_events(repo: Path, *paths: str) -> None:
    from coordinator_core.session import core, touch_record

    sink = touch_record.sink_path(Path(core.sessions_dir(str(repo))) / SESSION)
    for rel in paths:
        touch_record.append_event(
            sink, session_id=SESSION, agent_id=None, verb=touch_record.VERB_TOUCH, path=rel, kind=touch_record.KIND_WRITE
        )


def _edit(repo: Path) -> None:
    later = time.time() + 5
    for rel, text in ((DECLARED, "x = 1\n"), (STRAY, "stray v2 line\n" * 3)):
        (repo / rel).write_text(text, encoding="utf-8")
        os.utime(repo / rel, (later, later))


def test_default_path_passes_the_touched_set_not_none(repo, monkeypatch):
    _edit(repo)
    _touch_events(repo, DECLARED, STRAY)
    seen = {}
    real = snap.undeclared_edits

    def spy(root, record, declared, touched=None):
        seen["touched"] = touched
        return real(root, record, declared, touched=touched)

    monkeypatch.setattr(snap, "undeclared_edits", spy)
    assert rp.undeclared_edits_for_run(repo, RUN, [DECLARED], SESSION) == [STRAY]
    assert seen["touched"] is not None
    assert {STRAY, DECLARED} <= set(seen["touched"])


def test_default_path_never_walks_the_tracked_tree(repo, monkeypatch):
    _edit(repo)
    _touch_events(repo, STRAY)

    def boom(*a, **k):
        raise AssertionError("tracked-tree scan on the default path")

    monkeypatch.setattr(snap, "_stat_dirty", boom)
    assert rp.undeclared_edits_for_run(repo, RUN, [DECLARED], SESSION) == [STRAY]


def test_untouched_edit_is_not_scanned_on_the_default_path(repo):
    _edit(repo)
    _touch_events(repo, DECLARED)
    assert rp.undeclared_edits_for_run(repo, RUN, [DECLARED], SESSION) == []


def test_in_place_rewrite_of_a_touched_file_is_caught(repo):
    stat_before = os.stat(repo / STRAY)
    _edit(repo)
    os.utime(repo / STRAY, (stat_before.st_atime, time.time() + 5))
    _touch_events(repo, STRAY)
    assert rp.undeclared_edits_for_run(repo, RUN, [DECLARED], SESSION) == [STRAY]
