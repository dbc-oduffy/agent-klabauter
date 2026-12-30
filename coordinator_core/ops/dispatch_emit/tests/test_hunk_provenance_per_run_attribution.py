"""hunk_provenance.attribute_run_hunks: per-run attribution of a path's worktree hunks, and its peer_split use."""

from __future__ import annotations

import json
import subprocess

import pytest

from coordinator_core.git import git_dir, git_objects
from coordinator_core.ops.dispatch_emit import hunk_provenance as hp
from coordinator_core.ops.dispatch_emit import own_edit_journal

PATH = "src/target.py"
ME = "ask-20261025T000000-aaaaaa"
PEER = "ask-20261024T000000-bbbbbb"
HEAD_LINES = [f"line{i}" for i in range(1, 21)]


def _text(edits: dict[int, str]) -> bytes:
    return "".join(f"{edits.get(i, line)}\n" for i, line in enumerate(HEAD_LINES, 1)).encode()


def _git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    _git(tmp_path, "config", "core.autocrlf", "false")
    (tmp_path / "src").mkdir()
    (tmp_path / PATH).write_bytes(_text({}))
    _git(tmp_path, "add", PATH)
    _git(tmp_path, "commit", "-q", "-m", "base")
    return tmp_path


def _journal(root, run_id, old, new):
    rdir = root / "state" / "warp" / run_id
    own_edit_journal.append(rdir, PATH, "edit", old, new)


def _blob_text(root, sha) -> str:
    obj = git_objects.read_object(git_dir.resolve_git_common_dir(root), sha)
    return obj[1].decode()


def _no_spawn(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("attribute_run_hunks must not spawn")

    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(subprocess, "Popen", boom)


def test_two_runs_one_file_blob_is_head_plus_only_my_hunk(repo, monkeypatch):
    (repo / PATH).write_bytes(_text({3: "mine3", 15: "peer15"}))
    _journal(repo, ME, "line3\n", "mine3\n")
    _journal(repo, PEER, "line15\n", "peer15\n")
    _no_spawn(monkeypatch)

    got = hp.attribute_run_hunks(repo, ME, PATH)

    assert got is not None
    assert got["own"] == "3,1"
    assert got["unattributable"] == "15,1"
    assert _blob_text(repo, got["blob"]) == _text({3: "mine3"}).decode()


def test_all_hunks_own_names_no_unattributable(repo):
    (repo / PATH).write_bytes(_text({3: "mine3", 15: "mine15"}))
    _journal(repo, ME, "line3\n", "mine3\n")
    _journal(repo, ME, "line15\n", "mine15\n")

    got = hp.attribute_run_hunks(repo, ME, PATH)

    assert got is not None and got["unattributable"] == ""
    assert _blob_text(repo, got["blob"]) == _text({3: "mine3", 15: "mine15"}).decode()


def test_write_print_blob_attributes_its_hunk(repo):
    (repo / PATH).write_bytes(_text({3: "mine3", 15: "peer15"}))
    printed = git_objects.write_object(git_dir.resolve_git_common_dir(repo), b"blob", _text({3: "mine3"}))
    rdir = repo / "state" / "warp" / ME
    rdir.mkdir(parents=True)
    (rdir / "write_prints.json").write_text(json.dumps({PATH: printed}), encoding="utf-8")

    got = hp.attribute_run_hunks(repo, ME, PATH)

    assert got is not None
    assert got["own"] == "3,1" and got["unattributable"] == "15,1"
    assert _blob_text(repo, got["blob"]) == _text({3: "mine3"}).decode()


def test_run_without_records_names_every_hunk_unattributable(repo):
    (repo / PATH).write_bytes(_text({3: "x3", 15: "x15"}))

    got = hp.attribute_run_hunks(repo, ME, PATH)

    assert got is not None
    assert got["own"] == ""
    assert got["unattributable"] == "3,1, 15,1"
    assert _blob_text(repo, got["blob"]) == _text({}).decode()


def test_corrupt_journal_is_unreadable_not_unattributable(repo):
    (repo / PATH).write_bytes(_text({3: "x3"}))
    rdir = repo / "state" / "warp" / ME
    rdir.mkdir(parents=True)
    (rdir / own_edit_journal.JOURNAL_FILE).write_text("{not json\n", encoding="utf-8")

    assert hp.attribute_run_hunks(repo, ME, PATH) is None


def test_missing_worktree_file_returns_none(repo):
    (repo / PATH).unlink()

    assert hp.attribute_run_hunks(repo, ME, PATH) is None


def _undetermined_world(monkeypatch):
    def unreadable(root, run_id, path):
        raise ValueError("baseline delta is too coarse to attribute")

    monkeypatch.setattr(hp, "_unproduced", unreadable)
    monkeypatch.setattr(hp, "_never_rewritten", lambda *a: False)
    monkeypatch.setattr(hp, "_peer_owner", lambda *a: None)
    monkeypatch.setattr(hp, "_parked_holder", lambda *a: None)
    monkeypatch.setattr(hp, "_baseline_names", lambda *a: True)
    monkeypatch.setattr(hp, "_predecessor_measured", lambda *a: False)
    monkeypatch.setattr(hp, "_is_run_own_artifact", lambda *a: False)


def test_peer_split_all_own_path_has_no_split_and_is_not_undetermined(repo, monkeypatch):
    _undetermined_world(monkeypatch)
    (repo / PATH).write_bytes(_text({3: "mine3"}))
    _journal(repo, ME, "line3\n", "mine3\n")
    undetermined: list = []
    unattributable: dict = {}

    split, unsettled = hp.peer_split(
        repo, ME, [PATH], undetermined=undetermined, unattributable=unattributable,
    )

    assert (split, unsettled, undetermined, unattributable) == ({}, {}, [], {})


def test_peer_split_names_peer_hunk_and_splits_to_own(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import sibling_claims

    _undetermined_world(monkeypatch)
    monkeypatch.setattr(sibling_claims, "_unlanded_run_ids", lambda *a, **k: [PEER])
    (repo / PATH).write_bytes(_text({3: "mine3", 15: "peer15"}))
    _journal(repo, ME, "line3\n", "mine3\n")
    _journal(repo, PEER, "line15\n", "peer15\n")
    undetermined: list = []
    unattributable: dict = {}

    split, _unsettled = hp.peer_split(
        repo, ME, [PATH], undetermined=undetermined, unattributable=unattributable,
    )

    assert undetermined == []
    assert unattributable == {PATH: "15,1"}
    assert split[PATH]["owner"] == hp.UNKNOWN_OWNER and split[PATH]["lines"] == "15,1"
    assert _blob_text(repo, split[PATH]["blob"]) == _text({3: "mine3"}).decode()


def test_peer_split_unreadable_records_stay_undetermined(repo, monkeypatch):
    _undetermined_world(monkeypatch)
    (repo / PATH).write_bytes(_text({3: "x3"}))
    rdir = repo / "state" / "warp" / ME
    rdir.mkdir(parents=True)
    (rdir / own_edit_journal.JOURNAL_FILE).write_text("{not json\n", encoding="utf-8")
    undetermined: list = []

    split, _unsettled = hp.peer_split(repo, ME, [PATH], undetermined=undetermined, unattributable={})

    assert undetermined == [PATH] and split == {}


def test_own_hunk_refusal_text_reaches_the_path_reason(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import own_hunk_stage

    _undetermined_world(monkeypatch)
    (repo / PATH).write_bytes(_text({3: "mine3"}))
    _journal(repo, ME, "line3\n", "mine3\n")

    def refuse(*a, **k):
        raise own_hunk_stage.OwnHunkRefused(f"{PATH}: hunk (3, 1, 3, 1) is not a current difference from HEAD")

    monkeypatch.setattr(hp, "_settled_blob", refuse)
    undetermined: list = []
    unattributable: dict = {}

    hp.peer_split(repo, ME, [PATH], undetermined=undetermined, unattributable=unattributable)

    assert undetermined == [PATH]
    assert "is not a current difference from HEAD" in unattributable[PATH]
    assert hp.attribute_run_hunks(repo, ME, PATH) == {"refused": unattributable[PATH]}
