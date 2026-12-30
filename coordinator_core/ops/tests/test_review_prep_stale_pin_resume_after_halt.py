"""stale_pins on a resumed run: its own halt-landed paths and a peer-landed pinned path are not stale; uncommitted foreign drift is repinned, never stale."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import review_prep as rp
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

SESSION = "sess-resume"
RUN = "warp-2026-12-15-resume-after-halt-fixture-aaaaaa-20261215T100000-bbbbbb"
OTHER_RUN = "warp-2026-12-15-some-other-run-cccccc-20261215T100000-dddddd"
OWN = "pkg/own.py"
PEERED = "pkg/peered.py"
DELIVERY = f"docs/delivery/2026-12/{RUN}.md"
OTHER_DELIVERY = f"docs/delivery/2026-12/{OTHER_RUN}.md"
HALT_ARTIFACT = f"state/warp/{RUN}/halted.json"


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        capture_output=True, text=True, check=True, **no_console_creationflags(),
    ).stdout


def _write(repo: Path, rel: str, text: str) -> None:
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text(text, encoding="utf-8")


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "core.autocrlf", "false")
    for rel in (OWN, PEERED, OTHER_DELIVERY):
        _write(tmp_path, rel, "v = 1\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "init")
    record = record_dir(tmp_path, RUN)
    record.mkdir(parents=True, exist_ok=True)
    (record / "measured-touched.json").write_text(json.dumps([OWN]), encoding="utf-8")
    return tmp_path


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD").strip()


def _halt_and_peer_land(repo: Path) -> str:
    """The run's base, then its halt commit (delivery doc + artifact) and a peer commit on a pinned file."""
    base = _head(repo)
    _write(repo, DELIVERY, "halted\n")
    _write(repo, HALT_ARTIFACT, "{}\n")
    _git(repo, "add", DELIVERY, HALT_ARTIFACT)
    _git(repo, "commit", "-q", "-m", f"warp: record halted {RUN} run artifacts")
    _write(repo, PEERED, "v = 2\n")
    _git(repo, "add", PEERED)
    _git(repo, "commit", "-q", "-m", "peer lands pinned file")
    return base


def test_a_resumed_run_with_a_halt_landed_delivery_doc_and_a_peer_landed_pin_is_not_stale(repo):
    base = _halt_and_peer_land(repo)
    _write(repo, DELIVERY, "halted\nresumed\n")
    _write(repo, HALT_ARTIFACT, '{"resumed": true}\n')
    pins = [OWN, PEERED, DELIVERY, HALT_ARTIFACT]
    assert rp.stale_pins(repo, RUN, base, pins, SESSION) == ([], [], "reconciled")


def test_an_uncommitted_foreign_edit_to_a_peer_landed_pin_is_still_repinned(repo):
    base = _halt_and_peer_land(repo)
    _write(repo, PEERED, "v = 3\n")
    stale, repinned, _status = rp.stale_pins(repo, RUN, base, [OWN, PEERED], SESSION)
    assert stale == []
    assert repinned == [PEERED]


def test_another_runs_delivery_doc_with_uncommitted_edits_is_still_repinned(repo):
    base = _halt_and_peer_land(repo)
    _write(repo, OTHER_DELIVERY, "edited\n")
    stale, repinned, _status = rp.stale_pins(repo, RUN, base, [OWN, OTHER_DELIVERY], SESSION)
    assert stale == []
    assert repinned == [OTHER_DELIVERY]


def test_a_path_the_run_halt_commit_did_not_land_is_still_repinned_when_edited(repo):
    base = _halt_and_peer_land(repo)
    _write(repo, OWN, "v = 1\n")
    _write(repo, PEERED, "v = 9\n")
    _write(repo, DELIVERY, "halted\nresumed\n")
    stale, repinned, _status = rp.stale_pins(repo, RUN, base, [OWN, PEERED, DELIVERY], SESSION)
    assert stale == []
    assert repinned == [PEERED]


NEW_FILE = "coordinator/templates/new_doc.md"


def test_an_untracked_new_file_the_run_was_admitted_to_write_is_not_stale(repo):
    base = _head(repo)
    _write(repo, NEW_FILE, "new\n")
    (record_dir(repo, RUN) / "add_writes.jsonl").write_text(json.dumps({"path": NEW_FILE}) + "\n", encoding="utf-8")
    assert rp.stale_pins(repo, RUN, base, [OWN, NEW_FILE], SESSION) == ([], [], "reconciled")


def test_a_journaled_tracked_file_whose_bytes_equal_the_replay_is_not_stale(repo):
    from coordinator_core.ops.dispatch_emit import own_edit_journal

    base = _head(repo)
    own_edit_journal.append(record_dir(repo, RUN), PEERED, "edit", "v = 1\n", "v = 2\n", run_id=RUN)
    _write(repo, PEERED, "v = 2\n")
    assert rp.stale_pins(repo, RUN, base, [OWN, PEERED], SESSION) == ([], [], "reconciled")


def test_a_journaled_tracked_file_whose_bytes_moved_past_the_replay_is_still_repinned(repo):
    from coordinator_core.ops.dispatch_emit import own_edit_journal

    base = _head(repo)
    own_edit_journal.append(record_dir(repo, RUN), PEERED, "edit", "v = 1\n", "v = 2\n", run_id=RUN)
    _write(repo, PEERED, "v = 7\n")
    stale, repinned, _status = rp.stale_pins(repo, RUN, base, [OWN, PEERED], SESSION)
    assert stale == []
    assert repinned == [PEERED]


def test_an_untracked_new_file_no_record_of_the_run_names_is_still_repinned(repo):
    base = _head(repo)
    _write(repo, NEW_FILE, "new\n")
    stale, repinned, _status = rp.stale_pins(repo, RUN, base, [OWN, NEW_FILE], SESSION)
    assert stale == []
    assert repinned == [NEW_FILE]
