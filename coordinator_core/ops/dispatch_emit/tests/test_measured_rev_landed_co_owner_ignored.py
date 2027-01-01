"""measured_rev ignores a co-owner that landed or whose recorded delta is already in HEAD; a live co-owner still counts."""

from __future__ import annotations

import json
import subprocess

import pytest

from coordinator_core.git import git_dir, git_objects
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import halted_hunk_attribution as hha
from coordinator_core.ops.dispatch_emit import land_run, own_edit_journal, peer_hunk_gate
from coordinator_core.ops.dispatch_emit import measured_rev as mr

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

ME = "warp-2026-12-10-aaaaaa-20261210T115946-9f1b5d"
PEER = "warp-2026-12-10-bbbbbb-20261210T100000-7b9316"
PATH = "src/structural_index.py"
HEAD_LINES = [f"line{i}" for i in range(1, 21)]
MINE = {3: "mine3", 15: "mine15"}


def _text(edits: dict) -> bytes:
    return "".join(f"{edits.get(i, line)}\n" for i, line in enumerate(HEAD_LINES, 1)).encode()


def _git(root, *args):
    return git_setup.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.decode().strip()


def _rdir(root, run):
    return root / "state" / "warp" / run


@pytest.fixture(params=["baseline-unreadable", "baseline-partial"])
def repo(request, tmp_path, monkeypatch):
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@e.com")
    _git(tmp_path, "config", "user.name", "t")
    _git(tmp_path, "config", "core.autocrlf", "false")
    (tmp_path / "src").mkdir()
    (tmp_path / PATH).write_bytes(_text({}))
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")

    if request.param == "baseline-unreadable":
        def _baseline(root, run):
            raise OSError("baseline unreadable")
    else:
        common = git_dir.resolve_git_common_dir(tmp_path)
        partial = git_objects.write_object(common, b"blob", _text({3: "mine3"}))

        def _baseline(root, run):
            return {PATH: partial}

    monkeypatch.setattr(hha, "_baseline", _baseline)
    monkeypatch.setattr(hha, "_manifest", lambda root, run: {"rows": [{"writes": [PATH]}]})
    monkeypatch.setattr(peer_hunk_gate, "co_declared_peer_holds", lambda *a, **k: [(PATH, PEER)])
    monkeypatch.setattr(land_run, "foreign_halted_withheld", lambda *a, **k: {})
    for line, text in ((3, "mine3"), (15, "mine15")):
        own_edit_journal.append(_rdir(tmp_path, ME), PATH, "edit", f"line{line}\n", f"{text}\n")
    return tmp_path


def _peer_lists_the_path(root) -> None:
    own_edit_journal.append(_rdir(root, PEER), PATH, "edit", "line7\n", "peer7\n")


def _mark_landed(root) -> None:
    (_rdir(root, PEER) / "halted.json").write_text(
        json.dumps({"run_id": PEER, "status": "landed", "sha": "9bc3e82a07"}), encoding="utf-8",
    )


def _measure(root):
    return mr.measured_rev(ME, [PATH], repo_root=root)


def _assert_peer_never_named(out):
    assert out["sha"]
    assert PEER not in json.dumps(out.get("peer_hunks") or {})
    assert "unattributable_hunks" not in out or PEER not in json.dumps(out["unattributable_hunks"])


def test_a_landed_co_owner_listing_the_path_is_ignored(repo):
    (repo / PATH).write_bytes(_text(MINE))
    _peer_lists_the_path(repo)
    _mark_landed(repo)

    _assert_peer_never_named(_measure(repo))


def test_a_co_owner_whose_recorded_delta_is_already_in_head_is_ignored(repo):
    (repo / PATH).write_bytes(_text({7: "peer7"}))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "peer7 committed")
    head_blob = _git(repo, "rev-parse", f"HEAD:{PATH}")
    (repo / PATH).write_bytes(_text({7: "peer7", **MINE}))
    _peer_lists_the_path(repo)
    (_rdir(repo, PEER) / "withheld-own-delta.json").write_text(
        json.dumps({"paths": {PATH: {"blob": head_blob}}}), encoding="utf-8",
    )

    _assert_peer_never_named(_measure(repo))


def test_a_live_unlanded_co_owner_still_counts(repo):
    (repo / PATH).write_bytes(_text({7: "peer7", **MINE}))
    _peer_lists_the_path(repo)

    out = _measure(repo)

    assert out["peer_hunks"][PATH]["owner"] == PEER
