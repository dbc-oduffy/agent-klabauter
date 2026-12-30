"""``dispatch.land_verified_remainder`` frozen-snapshot modes: ``freeze`` records a blob set, ``snapshot_id`` lands
those blobs by sha, refusing or taking the frozen bytes when the worktree diverges and re-attributing a snapshot
recorded under another run."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.ops.dispatch_emit import land_remainder as lane
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import land_remainder_contract as contract
from coordinator_core.ops.dispatch_emit import land_remainder_snapshot as snapshot
from coordinator_core.ops.dispatch_emit import land_remainder_writeset as writeset
from coordinator_core.ops.dispatch_emit.tests._git_fixture import journaled_write
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.complete, pytest.mark.cadence]

RUN = "warp-test-run"
OTHER_RUN = "warp-wrong-run"
FROZEN = "VALUE = 1\n"
EDITED = "VALUE = 2\n"


def _git(args, cwd: Path) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True, **no_console_creationflags(),
    ).stdout


def _row(rid, writes):
    return SimpleNamespace(id=rid, writes=list(writes), surface="", writes_under=[])


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    _git(["init", "-q"], root)
    _git(["config", "user.email", "t@example.com"], root)
    _git(["config", "user.name", "t"], root)
    _git(["config", "core.autocrlf", "false"], root)
    (root / "seed.txt").write_text("seed\n", encoding="utf-8")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "seed"], root)
    run_dir = root / "state" / "warp" / RUN
    run_dir.mkdir(parents=True)
    (run_dir / "run.json").write_text(json.dumps({"sizing_rel": "state/sizings/s.yaml"}), encoding="utf-8")
    (run_dir / "halted.json").write_text(json.dumps({"halted": "commit"}), encoding="utf-8")
    (root / "state" / "sizings").mkdir(parents=True)
    (root / "state" / "sizings" / "s.yaml").write_text("plan: docs/plans/p.md\n", encoding="utf-8")
    (root / "docs" / "plans").mkdir(parents=True)
    (root / "docs" / "plans" / "p.md").write_text("plan\n", encoding="utf-8")
    rows = [_row("C1", ["a/one.py"]), _row("C2", ["b/two.py"])]
    monkeypatch.setattr(writeset, "read_spine", lambda plan: rows)
    monkeypatch.setattr("coordinator_core.ops.dispatch_emit.spine_read.read_spine", lambda plan: rows)
    return root


def _write(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8", newline="\n")


@pytest.fixture
def child_spawns(monkeypatch):
    """The retest child is not launched: its spawn is recorded and ``_settle`` runs the child body in-process."""
    spawned: list[tuple] = []
    real = lane.verify.verify_remainder

    def wrapped(root, run_id, paths, **kw):
        return real(root, run_id, paths, spawn=lambda *a, **k: spawned.append(a) or True, **kw)

    monkeypatch.setattr(lane.verify, "verify_remainder", wrapped)
    return spawned


def _settle(repo: Path, sid: str) -> None:
    record = snapshot.load(repo, RUN, sid)
    assert lane.verify.run_child(repo, RUN, [], blobs=record["blobs"]) == 0


def _freeze(repo: Path, *paths: str) -> str:
    reply = lane.land(repo, {"run_id": RUN, "freeze": True, "paths": list(paths)})
    assert reply["refused"] is None, reply
    return reply["snapshot_id"]


def test_freeze_replies_a_snapshot_id_and_records_the_blobs(repo) -> None:
    journaled_write(repo, RUN, "a/one.py", FROZEN)
    sid = _freeze(repo, "a/one.py")
    record = snapshot.load(repo, RUN, sid)
    assert record is not None and set(record["blobs"]) == {"a/one.py"}
    assert _git(["log", "--oneline"], repo).count("\n") == 1


def test_freeze_refuses_a_path_outside_the_write_set(repo) -> None:
    _write(repo, "z/stray.py", FROZEN)
    reply = lane.land(repo, {"run_id": RUN, "freeze": True, "paths": ["z/stray.py"]})
    assert reply["refused"] == contract.REFUSED_OUT_OF_WRITE_SET
    assert reply["out_of_write_set"] == ["z/stray.py"]


def test_post_freeze_worktree_edit_is_not_landed(repo, child_spawns) -> None:
    journaled_write(repo, RUN, "a/one.py", FROZEN)
    sid = _freeze(repo, "a/one.py")
    _write(repo, "a/one.py", EDITED)
    pending = lane.land(repo, {"run_id": RUN, "snapshot_id": sid, "take_frozen": True})
    assert pending["refused"] == contract.REFUSED_RETEST_PENDING and len(child_spawns) == 1
    _settle(repo, sid)
    reply = lane.land(repo, {"run_id": RUN, "snapshot_id": sid, "take_frozen": True})
    assert reply["landed"] is True and reply["refused"] is None
    assert reply["diverged"] == ["a/one.py"]
    assert _git(["show", f"{reply['sha']}:a/one.py"], repo) == FROZEN
    assert (repo / "a" / "one.py").read_text(encoding="utf-8") == EDITED
    assert "Run-Id: " + RUN in _git(["log", "-1", "--format=%B"], repo)


def test_a_diverged_worktree_is_refused_naming_the_path_and_commits_nothing(repo) -> None:
    journaled_write(repo, RUN, "a/one.py", FROZEN)
    sid = _freeze(repo, "a/one.py")
    _write(repo, "a/one.py", EDITED)
    before = _git(["rev-parse", "HEAD"], repo)
    reply = lane.land(repo, {"run_id": RUN, "snapshot_id": sid})
    assert reply["refused"] == contract.REFUSED_WORKTREE_DIVERGES
    assert reply["diverged"] == ["a/one.py"]
    assert reply["landed"] is False
    assert _git(["rev-parse", "HEAD"], repo) == before


def test_an_undiverged_worktree_lands_the_frozen_blobs_without_take_frozen(repo) -> None:
    journaled_write(repo, RUN, "a/one.py", FROZEN)
    journaled_write(repo, RUN, "b/two.py", FROZEN)
    sid = _freeze(repo, "a/one.py", "b/two.py")
    reply = lane.land(repo, {"run_id": RUN, "snapshot_id": sid})
    assert reply["landed"] is True and reply["diverged"] == []
    assert set(_git(["show", "--name-only", "--format=", "HEAD"], repo).split()) == {"a/one.py", "b/two.py"}
    assert "Lands-Chunks: C1, C2" in _git(["log", "-1", "--format=%B"], repo)


def test_an_unknown_snapshot_is_refused(repo) -> None:
    reply = lane.land(repo, {"run_id": RUN, "snapshot_id": "0" * 64})
    assert reply["refused"] == contract.REFUSED_SNAPSHOT_UNKNOWN
    reply = lane.land(repo, {"run_id": RUN, "snapshot_id": "../escape"})
    assert reply["refused"] == contract.REFUSED_SNAPSHOT_UNKNOWN


def test_a_snapshot_with_a_path_outside_the_write_set_is_refused(repo) -> None:
    _write(repo, "z/stray.py", FROZEN)
    sid = snapshot.freeze(repo, RUN, ["z/stray.py"])
    reply = lane.land(repo, {"run_id": RUN, "snapshot_id": sid})
    assert reply["refused"] == contract.REFUSED_OUT_OF_WRITE_SET
    assert reply["landed"] is False


def test_a_snapshot_recorded_under_the_wrong_run_lands_and_is_reattributed(repo) -> None:
    journaled_write(repo, RUN, "a/one.py", FROZEN)
    sid = snapshot.freeze(repo, OTHER_RUN, ["a/one.py"])
    unknown = lane.land(repo, {"run_id": RUN, "snapshot_id": sid})
    assert unknown["refused"] == contract.REFUSED_SNAPSHOT_UNKNOWN
    reply = lane.land(repo, {"run_id": RUN, "snapshot_id": sid, "snapshot_run_id": OTHER_RUN})
    assert reply["landed"] is True and reply["reattributed"] == [OTHER_RUN]
    assert snapshot.load(repo, OTHER_RUN, sid) is None
    moved = snapshot.load(repo, RUN, sid)
    assert moved is not None and moved["reattributed_from"] == [OTHER_RUN]


def test_an_external_snapshot_id_lands_the_given_blob_map(repo, child_spawns) -> None:
    journaled_write(repo, RUN, "a/one.py", FROZEN)
    blob = _git(["hash-object", "-w", "a/one.py"], repo).strip()
    reply = lane.land(
        repo, {"run_id": RUN, "freeze": True, "frozen_blobs": {"a/one.py": blob}, "snapshot_id": "peer-gate-31"},
    )
    assert reply["snapshot_id"] == "peer-gate-31"
    _write(repo, "a/one.py", EDITED)
    lane.land(repo, {"run_id": RUN, "snapshot_id": "peer-gate-31", "take_frozen": True})
    _settle(repo, "peer-gate-31")
    landed = lane.land(repo, {"run_id": RUN, "snapshot_id": "peer-gate-31", "take_frozen": True})
    assert landed["landed"] is True
    assert _git(["show", f"{landed['sha']}:a/one.py"], repo) == FROZEN


def test_a_frozen_blob_missing_from_the_object_store_is_a_commit_refusal(repo, monkeypatch) -> None:
    monkeypatch.setattr(lane.verify, "verify_remainder", lambda root, run_id, paths, **kw: {"retest": {"status": "pass"}})
    reply = lane.land(repo, {"run_id": RUN, "freeze": True, "frozen_blobs": {"a/one.py": "1" * 40}})
    before = _git(["rev-parse", "HEAD"], repo)
    landed = lane.land(repo, {"run_id": RUN, "snapshot_id": reply["snapshot_id"], "take_frozen": True})
    assert landed["landed"] is False
    assert landed["refused"] == "commit-refused"
    assert _git(["rev-parse", "HEAD"], repo) == before


def test_a_non_hex_blob_sha_is_refused_at_freeze(repo) -> None:
    reply = lane.land(repo, {"run_id": RUN, "freeze": True, "frozen_blobs": {"a/one.py": "abc\nd" + "1" * 36}})
    assert reply["refused"] == "freeze-failed"


def test_a_snapshot_id_with_a_path_list_is_refused_at_freeze(repo) -> None:
    journaled_write(repo, RUN, "a/one.py", FROZEN)
    reply = lane.land(repo, {"run_id": RUN, "freeze": True, "paths": ["a/one.py"], "snapshot_id": "x1"})
    assert reply["refused"] == "freeze-failed"
    ok = lane.land(repo, {"run_id": RUN, "freeze": True, "paths": ["a/one.py"]})
    assert ok["refused"] is None and ok["snapshot_id"]


def test_freeze_with_nothing_to_freeze_is_refused(repo) -> None:
    reply = lane.land(repo, {"run_id": RUN, "freeze": True})
    assert reply["refused"] == "freeze-empty"
