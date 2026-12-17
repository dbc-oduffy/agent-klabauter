"""cc7d57: a file holding stranded hunks of a halted run settles to HEAD plus the live run's journaled own
hunks, never to bare HEAD."""

from __future__ import annotations

import json

import pytest

from coordinator_core.git import git_objects
from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.ops.dispatch_emit import halted_hunk_attribution as hha
from coordinator_core.ops.dispatch_emit import hunk_provenance as hp
from coordinator_core.ops.dispatch_emit import own_edit_journal, peer_hunk_gate
from coordinator_core.tests._fixtures import init_repo, run_git

PATH = "src/live_cell.py"
ME = "warp-2026-12-10-cc7d57-1"
HALTED = "warp-2026-12-09-099243-1"
LINES = 40


def _text(edits: dict[int, str]) -> str:
    return "".join(f"{edits.get(i, f'line{i}')}\n" for i in range(1, LINES + 1))


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "r"
    init_repo(root)
    (root / "src").mkdir()
    (root / PATH).write_text(_text({}), encoding="utf-8", newline="")
    run_git(root, "add", PATH)
    run_git(root, "commit", "-m", "base")
    # a halted run's stranded hunk, then this run's own hunks, all uncommitted in one file
    (root / PATH).write_text(
        _text({3: "STRANDED", 12: "own-a", 30: "own-b"}), encoding="utf-8", newline=""
    )
    record = root / "state" / "warp" / ME
    record.mkdir(parents=True)
    (record / "run.json").write_text(json.dumps({"run_id": ME}), encoding="utf-8")
    for old, new in (("line12", "own-a"), ("line30", "own-b")):
        own_edit_journal.append(record, PATH, "edit", old, new, run_id=ME)
    monkeypatch.setattr(hha, "_baseline", lambda r, run: {})
    monkeypatch.setattr(peer_hunk_gate, "co_declared_peer_holds", lambda *a, **k: [])
    monkeypatch.setattr(hp, "_halted_holder", lambda r, run, plan, path: HALTED)
    return root


def test_an_unjournaled_run_still_settles_to_bare_head(repo):
    (repo / "state" / "warp" / ME / "own-edits.jsonl").unlink()
    settled: dict = {}
    hp.unproduced_hunks(repo, ME, [PATH], own_plan="plan-a", settled=settled)
    got = git_objects.read_object(resolve_git_common_dir(repo), settled[PATH]["blob"])
    assert got is not None and "own-a" not in got[1].decode("utf-8")


def test_stranded_hunks_do_not_withhold_the_runs_journaled_own_hunks(repo):
    settled: dict = {}
    found = hp.unproduced_hunks(repo, ME, [PATH], own_plan="plan-a", settled=settled)
    assert found == []
    blob = settled[PATH]["blob"]
    got = git_objects.read_object(resolve_git_common_dir(repo), blob)
    assert got is not None
    text = got[1].decode("utf-8")
    assert "own-a" in text and "own-b" in text
    assert "STRANDED" not in text
