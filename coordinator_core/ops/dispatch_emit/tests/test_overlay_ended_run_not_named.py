"""The overlay verdict names an ended run only while its recorded hunks are in the file, never for a file
the landing run owns whole, and names the release call of a halted holder."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.git import git_dir, git_objects
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import co_tenant_owner
from coordinator_core.ops.dispatch_emit import release_halted_path as rhp
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process]

PATH = "src/mod.py"
ME = "ask-20261222T000000-aaaaaa"
PEER = "ask-20261101T000000-bbbbbb"


def _text(edits: dict | None = None) -> bytes:
    edits = edits or {}
    return "".join(f"{edits.get(i, f'line{i}')}\n" for i in range(1, 41)).encode()


def _git(root: Path, *args: str) -> None:
    git_setup.run(["git", "-C", str(root), *args], check=True, capture_output=True, **no_console_creationflags())


def _store(root: Path, data: bytes) -> str:
    return git_objects.write_object(git_dir.resolve_git_common_dir(root), b"blob", data)


def _write(root: Path, run: str, name: str, doc: object) -> None:
    rdir = root / "state" / "warp" / run
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / name).write_text(json.dumps(doc), encoding="utf-8")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    _git(tmp_path, "config", "core.autocrlf", "false")
    (tmp_path / "src").mkdir()
    (tmp_path / PATH).write_bytes(_text())
    _git(tmp_path, "add", PATH)
    _git(tmp_path, "commit", "-q", "-m", "base")
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda _r, _p, *, exclude_run_id: (PEER,))
    monkeypatch.setattr(cov, "_peer_trimmed", lambda *_a, kept_whole=None, **_k: kept_whole.append((3, 4, "merged")))
    return tmp_path


def _peer(root: Path, status: str, kept: bytes | None) -> None:
    _write(root, PEER, "manifest.json", {"rows": [{"id": "C1", "writes": [PATH]}]})
    _write(root, PEER, "halted.json", {"status": status, "run_id": PEER, "run_artifacts": {"withheld": {PATH: "halt-record-only"}}})
    if kept is not None:
        _write(root, PEER, "kept.json", {"chunks": {"C1": {"paths": {PATH: _store(root, kept)}}}, "plan_gate": None})


def test_a_file_the_run_owns_whole_lists_nothing(repo):
    tree = _text({10: "own10"})
    sha = _store(repo, _text())
    _write(repo, ME, "manifest.json", {"rows": [{"id": "C1", "writes": [PATH]}], "write_baseline": {PATH: sha}})
    _write(repo, ME, "stage-dirt.json", {"schema": 3, "marker_ns": 1, "pre_stage": {}})
    _write(repo, ME, "write_prints.json", {PATH: _store(repo, tree)})
    _peer(repo, "halted", None)
    (repo / PATH).write_bytes(tree)

    assert cov.inseparable_peer_hunks(repo, ME, [PATH]) == []


@pytest.mark.parametrize("in_tree", [True, False])
def test_an_ended_run_is_listed_only_while_its_hunk_is_in_the_tree(repo, in_tree):
    peer_hunk = {30: "peer30"}
    (repo / PATH).write_bytes(_text({10: "own10", **(peer_hunk if in_tree else {})}))
    _peer(repo, "resumed", _text(peer_hunk))

    found = cov.inseparable_peer_hunks(repo, ME, [PATH])

    assert [e["run"] for e in found] == ([PEER] if in_tree else [])
    assert all("release" not in e for e in found)


def test_a_halted_holder_is_listed_with_its_release_call(repo):
    (repo / PATH).write_bytes(_text({10: "own10"}))
    _peer(repo, "halted", None)

    found = cov.inseparable_peer_hunks(repo, ME, [PATH])
    call = rhp.release_call(repo, PEER, PATH)

    assert call and found[0]["release"] == [call]
    assert f"release with {call}" in cov.inseparable_detail(found)
    assert f"release with {call}" in cov.unresolved_peer_hunk_detail(found)


@pytest.mark.parametrize("split", [True, False])
def test_name_peer_owners_adds_the_release_call_of_a_halted_owner(repo, split):
    _peer(repo, "halted", None)
    measured = {"peer_hunks": {PATH: {"split": split, "owner": PEER, "lines": "30"}}}
    red = cov.OverlayVerdict("red", "1 failed")

    assert f"release with {rhp.release_call(repo, PEER, PATH)}" in cov.name_peer_owners(red, measured, root=repo).detail
    assert "release with" not in cov.name_peer_owners(red, measured).detail

    _peer(repo, "resumed", None)
    assert "release with" not in cov.name_peer_owners(red, measured, root=repo).detail
