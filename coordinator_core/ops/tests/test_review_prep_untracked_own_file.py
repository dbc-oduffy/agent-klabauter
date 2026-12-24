"""stale_pins admits a declared untracked file the run's own-edit journal records, and repins (never refuses) an
untracked file the run did not create or a tracked file whose bytes moved."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import review_prep as rp
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import own_edit_journal
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

RUN = "warp-2026-12-10-untracked-own-aaaaaa-20261210T100000-bbbbbb"
OWN = "pkg/own.py"
CREATED = "tests/fixtures/ask-created.json"
FOREIGN_NEW = "tests/fixtures/ask-foreign.json"
TRACKED = "pkg/tracked.py"
SESSION = "sess-untracked"


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "T")
    for rel in (OWN, TRACKED):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("v = 1\n", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "init")
    record = record_dir(tmp_path, RUN)
    record.mkdir(parents=True, exist_ok=True)
    (record / "measured-touched.json").write_text(json.dumps([OWN]), encoding="utf-8")
    for rel in (CREATED, FOREIGN_NEW):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text('{"a": 1}\n', encoding="utf-8")
    (tmp_path / OWN).write_text("v = 2\n", encoding="utf-8")
    return tmp_path


def _stale(repo: Path, pinned) -> list:
    base = _git(repo, "rev-parse", "HEAD").strip()
    return rp.stale_pins(repo, RUN, base, pinned, SESSION)[1]


def test_an_untracked_file_in_the_own_edit_journal_is_not_stale(repo):
    own_edit_journal.append(record_dir(repo, RUN), CREATED, "write", "", '{"a": 1}\n', run_id=RUN)
    assert _stale(repo, [OWN, CREATED]) == []


def test_an_untracked_file_the_run_did_not_create_is_still_repinned(repo):
    own_edit_journal.append(record_dir(repo, RUN), CREATED, "write", "", '{"a": 1}\n', run_id=RUN)
    assert _stale(repo, [OWN, CREATED, FOREIGN_NEW]) == [FOREIGN_NEW]


def test_a_journaled_tracked_file_whose_bytes_moved_is_still_repinned(repo):
    own_edit_journal.append(record_dir(repo, RUN), TRACKED, "edit", "v = 1\n", "v = 2\n", run_id=RUN)
    (repo / TRACKED).write_text("v = 99\n", encoding="utf-8")
    assert _stale(repo, [OWN, TRACKED]) == [TRACKED]
