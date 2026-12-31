"""measured_rev on a file two runs edited: the overlay is HEAD plus only this run's hunks and a hunk no record
attributes is named in unattributable_hunks, never a refusal of the leg."""

from __future__ import annotations

import json
import subprocess

import pytest

from coordinator_core.git import git_dir, git_objects
from coordinator_core.testing import git_setup
from coordinator_core.ops import warp_run_deliverable
from coordinator_core.ops.dispatch_emit import halted_hunk_attribution as hha
from coordinator_core.ops.dispatch_emit import hunk_provenance as hp
from coordinator_core.ops.dispatch_emit import measured_rev as mr
from coordinator_core.ops.dispatch_emit import own_edit_journal, sibling_claims

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

ME = "ask-20261210T100000-aaaaaa"
PEER = "ask-20261210T090000-bbbbbb"
PATH = "src/target.py"
HEAD_LINES = [f"line{i}" for i in range(1, 21)]


def _text(edits: dict) -> bytes:
    return "".join(f"{edits.get(i, line)}\n" for i, line in enumerate(HEAD_LINES, 1)).encode()


def _git(root, *args):
    return git_setup.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.decode().strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@e.com")
    _git(tmp_path, "config", "user.name", "t")
    _git(tmp_path, "config", "core.autocrlf", "false")
    (tmp_path / "src").mkdir()
    (tmp_path / PATH).write_bytes(_text({}))
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    def _raising_baseline(root, run):
        raise OSError("baseline unreadable")

    monkeypatch.setattr(hha, "_baseline", _raising_baseline)
    monkeypatch.setattr(hha, "_manifest", lambda root, run: {"rows": [{"writes": [PATH]}]})
    monkeypatch.setattr(hp, "_halted_holder", lambda *a, **k: None)
    monkeypatch.setattr(hp, "_owners", lambda *a, **k: [])
    monkeypatch.setattr(hp, "_own_chain", lambda *a, **k: False)
    monkeypatch.setattr(sibling_claims, "_unlanded_run_ids", lambda *a, **k: [])
    monkeypatch.setattr(warp_run_deliverable, "_halted", lambda *a, **k: False)
    return tmp_path


def _another_writer(repo, monkeypatch) -> None:
    """An unlanded run outside the chain whose own-edit journal names PATH: positive evidence of another writer."""
    monkeypatch.setattr(sibling_claims, "_unlanded_run_ids", lambda *a, **k: [PEER])
    own_edit_journal.append(repo / "state" / "warp" / PEER, PATH, "edit", "line15\n", "peer15\n")


def _blob_text(root, sha) -> str:
    return git_objects.read_object(git_dir.resolve_git_common_dir(root), sha)[1].decode()


def _overlay_file(root, overlay_sha) -> str:
    return _git(root, "show", f"{overlay_sha}:{PATH}")


def test_overlay_is_head_plus_own_hunks_and_the_peer_hunk_is_named(repo, monkeypatch):
    _another_writer(repo, monkeypatch)
    (repo / PATH).write_bytes(_text({3: "mine3", 15: "peer15"}))
    own_edit_journal.append(repo / "state" / "warp" / ME, PATH, "edit", "line3\n", "mine3\n")

    out = mr.measured_rev(ME, [PATH], repo_root=repo)

    assert _blob_text(repo, out["own_blobs"][PATH]) == _text({3: "mine3"}).decode()
    assert _overlay_file(repo, out["overlay_sha"]) + "\n" == _text({3: "mine3"}).decode()
    assert "15,1" in out["unattributable_hunks"][PATH]
    assert "3,1" not in out["unattributable_hunks"][PATH].split(", ")
    assert _blob_text(repo, out["blobs"][PATH]) == _text({3: "mine3", 15: "peer15"}).decode()


def test_write_print_attributes_own_hunk_without_a_journal(repo, monkeypatch):
    _another_writer(repo, monkeypatch)
    (repo / PATH).write_bytes(_text({3: "mine3", 15: "peer15"}))
    printed = git_objects.write_object(git_dir.resolve_git_common_dir(repo), b"blob", _text({3: "mine3"}))
    rdir = repo / "state" / "warp" / ME
    rdir.mkdir(parents=True)
    (rdir / "write_prints.json").write_text(json.dumps({PATH: printed}), encoding="utf-8")

    out = mr.measured_rev(ME, [PATH], repo_root=repo)

    assert _blob_text(repo, out["own_blobs"][PATH]) == _text({3: "mine3"}).decode()
    assert out["unattributable_hunks"][PATH] == "15,1"


def test_a_run_with_no_records_and_no_other_writer_measures_the_whole_file(repo):
    expected = _text({3: "x3", 15: "x15"})
    (repo / PATH).write_bytes(expected)

    out = mr.measured_rev(ME, [PATH], repo_root=repo)

    assert {"unattributable_hunks", "peer_hunks", "own_blobs", "overlay_sha"}.isdisjoint(out)
    assert _blob_text(repo, out["blobs"][PATH]) == expected.decode()


def test_all_own_hunks_report_no_unattributable_hunks(repo):
    (repo / PATH).write_bytes(_text({3: "mine3", 15: "mine15"}))
    own_edit_journal.append(repo / "state" / "warp" / ME, PATH, "edit", "line3\n", "mine3\n")
    own_edit_journal.append(repo / "state" / "warp" / ME, PATH, "edit", "line15\n", "mine15\n")

    out = mr.measured_rev(ME, [PATH], repo_root=repo)

    assert "unattributable_hunks" not in out
