"""Retest owners and the diverged-ref remedy name a non-live run only while its recorded hunks are in the
file."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.git import git_dir, git_objects
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import co_tenant_owner
from coordinator_core.ops.dispatch_emit import hunk_provenance as hp
from coordinator_core.ops.dispatch_emit import release_halted_path as rhp
from coordinator_core.ops.dispatch_emit import retest_targeted, run_token, upstream_behind
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process]

PATH = "test_a.py"
ME = "ask-20261222T000000-aaaaaa"
PEER = "ask-20261101T000000-bbbbbb"


def _text(edits: dict | None = None) -> bytes:
    edits = edits or {}
    return "".join(f"{edits.get(i, f'line{i}')}\n" for i in range(1, 40)).encode()


def _git(root: Path, *args: str) -> str:
    done = git_setup.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True, **no_console_creationflags()
    )
    return done.stdout.strip()


def _commit(root: Path, data: bytes) -> None:
    (root / PATH).write_bytes(data)
    _git(root, "add", PATH)
    _git(root, "commit", "-q", "-m", "c")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """`PATH` committed, a branch `up` diverged from HEAD on it; `peer_hunk_runs` names `PEER`."""
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda *a, **k: (PEER,))
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    _git(tmp_path, "config", "core.autocrlf", "false")
    _commit(tmp_path, _text())
    base = _git(tmp_path, "rev-parse", "HEAD")
    trunk = _git(tmp_path, "symbolic-ref", "--short", "HEAD")
    _git(tmp_path, "checkout", "-q", "-b", "up")
    _commit(tmp_path, _text({2: "theirs"}))
    _git(tmp_path, "checkout", "-q", trunk)
    _git(tmp_path, "reset", "-q", "--hard", base)
    _commit(tmp_path, _text({30: "mine"}))
    return tmp_path


def _write(root: Path, run: str, name: str, doc: object) -> None:
    rdir = root / "state" / "warp" / run
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / name).write_text(json.dumps(doc), encoding="utf-8")


def _store(root: Path, data: bytes) -> str:
    return git_objects.write_object(git_dir.resolve_git_common_dir(root), b"blob", data)


def _peer(root: Path, status: str, *, in_tree: bool) -> None:
    """A weeks-old peer that edited line 10 of `PATH`; the file is dirty, with that line only when `in_tree`."""
    _write(root, PEER, "manifest.json", {"rows": [{"id": "C1", "writes": [PATH]}]})
    _write(root, PEER, "halted.json", {"status": status, "run_id": PEER, "run_artifacts": {"withheld": {PATH: "halt-record-only"}}})
    _write(root, PEER, "kept.json", {"chunks": {"C1": {"paths": {PATH: _store(root, _text({30: "mine", 10: "peer"}))}}}, "plan_gate": None})
    edits = {30: "mine", 20: "dirt", **({10: "peer"} if in_tree else {})}
    (root / PATH).write_bytes(_text(edits))


def _owner(root: Path):
    node = f"{PATH}::t0"
    return retest_targeted._co_tenant_owners(root, ME, [node])[node]


def _remedy(root: Path, run_id=None) -> dict:
    return upstream_behind.diverged_remedy(root, "refs/heads/up", "up", run_id)


@pytest.mark.parametrize("status", ["resumed", "halted"])
@pytest.mark.parametrize("in_tree", [True, False])
def test_an_ended_run_is_named_only_while_its_hunk_is_in_the_file(repo, status, in_tree):
    _peer(repo, status, in_tree=in_tree)

    assert _owner(repo) == (PEER if in_tree else None)
    assert _remedy(repo)["collisions"] == {PATH: [PEER] if in_tree else []}


@pytest.mark.parametrize("in_tree", [True, False])
def test_a_red_is_foreign_on_an_ended_owner_only_while_its_hunk_is_in_the_file(repo, monkeypatch, in_tree):
    _peer(repo, "resumed", in_tree=in_tree)
    monkeypatch.setattr(retest_targeted, "_landing_paths", lambda *a: (["other.py"], "manifest"))
    node = f"{PATH}::t0"
    log = repo / "retest.log"
    log.write_text(f"=== short test summary info ===\nFAILED {node} - assert 0\n", encoding="utf-8")

    found = retest_targeted._classify_reds(repo, ME, {}, log, [node])

    assert (found[retest_targeted.NODE_VERDICTS_KEY][node] == "foreign") is in_tree
    assert found[retest_targeted.CO_TENANT_OWNER_KEY][node] == (PEER if in_tree else None)


@pytest.mark.parametrize("status", ["resumed", "halted"])
def test_the_remedy_gives_the_release_call_for_a_halted_owner_only(repo, status):
    _peer(repo, status, in_tree=True)

    text = _remedy(repo)["next_action"]

    assert PEER in text
    call = rhp.release_call(repo, PEER, PATH)
    assert (call is not None) is (status == "halted")
    assert (rhp.OP_NAME in text) is (status == "halted")
    if call:
        assert call in text


def test_a_live_peer_is_named_without_its_hunk_in_the_file(repo, monkeypatch):
    _peer(repo, "resumed", in_tree=False)
    monkeypatch.setattr(hp, "_non_live", lambda *a: False)

    assert _owner(repo) == PEER
    assert _remedy(repo)["collisions"] == {PATH: [PEER]}


def test_a_file_the_run_owns_whole_has_no_owner(repo):
    _peer(repo, "halted", in_tree=True)
    head = _store(repo, _text({30: "mine"}))
    _write(repo, ME, "manifest.json", {"rows": [{"id": "C1", "writes": [PATH]}], "write_baseline": {PATH: head}})
    _write(repo, ME, "stage-dirt.json", {"schema": 3, "marker_ns": 1, "pre_stage": {}})
    _write(repo, ME, "write_prints.json", {PATH: _store(repo, (repo / PATH).read_bytes())})
    assert hp.owned_whole(repo, ME, PATH)

    assert _owner(repo) is None
    assert _remedy(repo, ME)["collisions"] == {PATH: []}


def test_a_print_holding_a_live_peers_kept_line_is_not_owned_whole(repo):
    _peer(repo, "resumed", in_tree=True)
    run_token.mint(repo, PEER, "s.mjs", marker=True, session_id=f"sess-{PEER}", sizing_rel=None)
    _write(repo, ME, "manifest.json", {"rows": [{"id": "C1", "writes": [PATH]}], "write_baseline": {PATH: _store(repo, _text({30: "mine"}))}})
    _write(repo, ME, "stage-dirt.json", {"schema": 3, "marker_ns": 1, "pre_stage": {}})
    _write(repo, ME, "write_prints.json", {PATH: _store(repo, (repo / PATH).read_bytes())})

    assert not hp.owned_whole(repo, ME, PATH)
    assert _owner(repo) == PEER
