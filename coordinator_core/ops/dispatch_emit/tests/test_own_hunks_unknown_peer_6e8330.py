"""6e8330: a path whose provenance read raises (the exception branch of `_unproduced_hunks`, here an
unreadable baseline blob) while a peer of unknown or halted owner shares it settles to HEAD plus the run's
journaled own hunks, never to bare HEAD marked `provenance unreadable`."""

from __future__ import annotations

import json

import pytest

from coordinator_core.git import git_objects
from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.ops.dispatch_emit import halted_hunk_attribution as hha
from coordinator_core.ops.dispatch_emit import hunk_provenance as hp
from coordinator_core.ops.dispatch_emit import own_edit_journal, peer_hunk_gate
from coordinator_core.tests._fixtures import init_repo, run_git

PATH = "scripts/unimatrix-doctor.py"
ME = "warp-2026-12-09-6e8330-1"
HALTED = "warp-2026-12-09-peer-1"
LINES = 40
MISSING_BLOB = "d" * 40


def _text(edits: dict[int, str]) -> str:
    return "".join(f"{edits.get(i, f'line{i}')}\n" for i in range(1, LINES + 1))


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "r"
    init_repo(root)
    (root / "scripts").mkdir()
    (root / PATH).write_text(_text({}), encoding="utf-8", newline="")
    run_git(root, "add", PATH)
    run_git(root, "commit", "-m", "base")
    (root / PATH).write_text(_text({4: "PEER", 20: "own-a", 33: "own-b"}), encoding="utf-8", newline="")
    record = root / "state" / "warp" / ME
    record.mkdir(parents=True)
    (record / "run.json").write_text(json.dumps({"run_id": ME}), encoding="utf-8")
    for old, new in (("line20", "own-a"), ("line33", "own-b")):
        own_edit_journal.append(record, PATH, "edit", old, new, run_id=ME)
    monkeypatch.setattr(hha, "_baseline", lambda r, run: {PATH: MISSING_BLOB})
    monkeypatch.setattr(peer_hunk_gate, "co_declared_peer_holds", lambda *a, **k: [])
    monkeypatch.setattr(hp, "_may_name_owner", lambda r, owner, path: True)
    return root


@pytest.mark.parametrize("holder", [None, HALTED], ids=["owner-unknown", "owner-halted"])
def test_a_peer_of_unknown_owner_never_withholds_the_runs_journaled_hunks(repo, monkeypatch, holder):
    monkeypatch.setattr(hp, "_halted_holder", lambda r, run, plan, path: holder)
    settled: dict = {}
    found = hp.unproduced_hunks(repo, ME, [PATH], own_plan="plan-a", advisories=[], settled=settled)
    assert found == []
    assert PATH in settled
    assert settled[PATH]["lines"] != hp.UNATTRIBUTABLE_LINES
    got = git_objects.read_object(resolve_git_common_dir(repo), settled[PATH]["blob"])
    assert got is not None
    text = got[1].decode("utf-8")
    assert "own-a" in text and "own-b" in text
    assert "PEER" not in text
