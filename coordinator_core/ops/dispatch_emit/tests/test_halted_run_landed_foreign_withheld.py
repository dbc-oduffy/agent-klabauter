"""A halted run records landed when some of its withheld paths hold only a concurrent run's hunks.

Halt side: a path the run's own checkpoint landed, whose remaining dirt its kept record does not
fingerprint, is not withheld. Record side: ``dropped`` and ``foreign`` void unchanged owed paths and are
echoed and trailered; ``foreign`` also needs another live or landed run declaring the path.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.git import git_objects
from coordinator_core.testing import git_setup
from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.ops.dispatch_emit import halted_run_landed as hrl
from coordinator_core.ops.dispatch_emit import kept_work
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.tests.test_halt_withheld_only_run_changed_paths import _baseline
from coordinator_core.ops.dispatch_emit.tests.test_land_run_halt_record import (  # noqa: F401
    RUN, _call, _chunks, _git, _record, _write, repo,
)
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

PLAN = "docs/plans/p.md"
PEER_PATHS = ["peer1.py", "peer2.py"]
HALT = {"halted": "refusal", "reason": "x", "plan": PLAN}


@pytest.fixture(autouse=True)
def _no_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hrl, "_launch", lambda root, run_id: True)
    monkeypatch.setattr("coordinator_core.machine_resolver.registry_get", lambda key: None)


def _commit(root: Path, message: str, *paths: str) -> str:
    _git(root, "add", "--", *paths)
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", message)
    return _git(root, "rev-parse", "HEAD").strip()


def _halt_shape(root: Path) -> None:
    """Own work checkpointed on peer1/peer2; a peer then edits them; own2.py is the run's uncommitted product."""
    _write(root, PLAN, "plan\n")
    _commit(root, "plan", PLAN)
    _record(root)
    _chunks(root, {"C1": [*PEER_PATHS, "own2.py"]})
    _baseline(root, {"peer1.py": None, "peer2.py": None, "own2.py": None})
    _commit(root, f"checkpoint(wave 1): 1 row — C1\n\nCheckpoint-Plan: {PLAN}\n", *PEER_PATHS)
    for p in PEER_PATHS:
        _write(root, p, f"{p} edited by a concurrent run\n")


def _chain_readable(root: Path) -> None:
    """A parseable run ledger and a recorded base, so the chain's kept blobs compare against HEAD."""
    record_dir = root / RECORD_DIR_ROOT / RUN
    _write(root, f"{RECORD_DIR_ROOT}/{RUN}/run.json", "{}\n")
    manifest = json.loads((record_dir / "manifest.json").read_text(encoding="utf-8"))
    manifest["head_sha"] = _git(root, "rev-parse", "HEAD").strip()
    _write(root, f"{RECORD_DIR_ROOT}/{RUN}/manifest.json", json.dumps(manifest))


def test_halt_drops_a_path_only_a_peer_edited_after_the_run_checkpoint(repo) -> None:
    _halt_shape(repo)

    out = _call(repo, HALT)

    assert out["withheld"] == {"own2.py": "halt-record-only"}


def test_halt_keeps_a_path_its_own_kept_record_fingerprints(repo) -> None:
    _halt_shape(repo)
    record_dir = repo / RECORD_DIR_ROOT / RUN
    kept_work.write(record_dir, {"C1": {"paths": {"peer1.py": kept_work.fingerprint(repo, "peer1.py")}}}, None)

    out = _call(repo, HALT)

    assert set(out["withheld"]) == {"peer1.py", "own2.py"}


def test_halt_withholds_every_path_when_no_checkpoint_landed_it(repo) -> None:
    _halt_shape(repo)

    out = _call(repo, {"halted": "refusal", "reason": "x", "plan": "docs/plans/other.md"})

    assert set(out["withheld"]) == {*PEER_PATHS, "own2.py"}


def test_default_call_records_the_halted_run_landed_with_its_own_sha(repo) -> None:
    _halt_shape(repo)
    _chain_readable(repo)
    assert _call(repo, HALT)["halt_commit"]["committed"] is True
    record_dir = repo / RECORD_DIR_ROOT / RUN
    blob = json.loads((record_dir / "withheld-own-delta.json").read_text(encoding="utf-8"))["paths"]["own2.py"]["blob"]
    kind, data = git_objects.read_object(resolve_git_common_dir(repo), blob)
    assert kind == "blob"
    _write(repo, "own2.py", data.decode("utf-8"))
    landed = _commit(repo, "hand-land own2", "own2.py")

    out = hrl._handler({"run_id": RUN, "sha": landed}, repo)

    assert out["ok"] is True and out["written"] is True, out
    assert out["covers"] == {landed: ["own2.py"]}


def _marker(root: Path, base: str, withheld: list) -> str:
    rid = "warp-2026-11-09-x-20261109T000000-abcdef"
    d = root / "state" / "warp" / rid
    d.mkdir(parents=True)
    (d / "halted.json").write_text(json.dumps({
        "status": "halted", "halted": "x", "sizing_rel": None, "run_base_sha": base,
        "run_artifacts": {"withheld": {p: "halt-record-only" for p in withheld}},
    }), encoding="utf-8")
    return rid


def _peer_run(root: Path, paths: list, status: str = "landed", name: str = "warp-2026-11-09-peer-20261109T000000-123456") -> str:
    """A run dir whose staged manifest declares *paths*; its halt marker reads *status*."""
    d = root / "state" / "warp" / name
    d.mkdir(parents=True)
    (d / "manifest.json").write_text(json.dumps({"review_declared_paths": paths}), encoding="utf-8")
    (d / "halted.json").write_text(json.dumps({"status": status, "sha": "a" * 40}), encoding="utf-8")
    return name


def _ten_withheld(tmp_path: Path):
    """Ten withheld paths: five the landing sha changes, five that hold only a peer's dirt."""
    def git(*a):
        return git_setup.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=str(tmp_path),
                              check=True, capture_output=True, text=True, **no_console_creationflags()).stdout.strip()

    own = [f"own{i}.py" for i in range(5)]
    peer = [f"peer{i}.py" for i in range(5)]
    git("init", "-q", "-b", "main")
    for p in own + peer:
        (tmp_path / p).write_text("v0\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    base = git("rev-parse", "HEAD")
    for p in own:
        (tmp_path / p).write_text("own work\n", encoding="utf-8")
    git("commit", "-q", "-am", "own hunks")
    landed = git("rev-parse", "HEAD")
    for p in peer:
        (tmp_path / p).write_text("peer hunk\n", encoding="utf-8")
    return _marker(tmp_path, base, own + peer), landed, own, peer


def test_owed_peer_paths_refuse_by_default(tmp_path: Path) -> None:
    rid, landed, _own, peer = _ten_withheld(tmp_path)

    out = hrl._handler({"run_id": rid, "sha": landed}, tmp_path)

    assert out["ok"] is False and "did not change withheld peer0.py (+4 more)" in out["error"]


def test_default_refusal_names_the_dropped_foreign_and_shas_params(tmp_path: Path) -> None:
    rid, landed, _own, peer = _ten_withheld(tmp_path)

    out = hrl._handler({"run_id": rid, "sha": landed}, tmp_path)

    err = out["error"]
    assert out["ok"] is False and "dropped=[<path>" in err and "foreign=[<path>" in err
    assert "shas=[<commit>" in err


def test_dropped_param_named_from_the_refusal_records_landed(tmp_path: Path) -> None:
    rid, landed, own, peer = _ten_withheld(tmp_path)

    out = hrl._handler({"run_id": rid, "sha": landed, "dropped": peer}, tmp_path)

    assert out["ok"] is True and out["written"] is True, out
    assert out["dropped"] == peer and out["covers"] == {landed: own}


def test_foreign_param_voids_the_peer_paths_and_records_landed(tmp_path: Path) -> None:
    rid, landed, own, peer = _ten_withheld(tmp_path)
    owner = _peer_run(tmp_path, peer)

    out = hrl._handler({"run_id": rid, "sha": landed, "foreign": peer}, tmp_path)

    assert out["ok"] is True and out["written"] is True, out
    assert sorted(out["voided"]) == peer
    assert out["covers"] == {landed: own}
    assert out["foreign_owners"] == {p: owner for p in peer}


def test_foreign_param_refuses_a_path_no_other_run_declares(tmp_path: Path) -> None:
    rid, landed, _own, peer = _ten_withheld(tmp_path)

    out = hrl._handler({"run_id": rid, "sha": landed, "foreign": peer}, tmp_path)

    assert out["ok"] is False and "peer0.py" in out["error"] and "no other live or landed run" in out["error"]


def test_foreign_param_refuses_a_path_only_a_halted_not_live_run_declares(tmp_path: Path) -> None:
    rid, landed, _own, peer = _ten_withheld(tmp_path)
    _peer_run(tmp_path, peer, status="halted")

    out = hrl._handler({"run_id": rid, "sha": landed, "foreign": peer}, tmp_path)

    assert out["ok"] is False and "no other live or landed run" in out["error"]


def test_foreign_param_refuses_a_path_only_the_run_itself_declares(tmp_path: Path) -> None:
    rid, landed, _own, peer = _ten_withheld(tmp_path)
    (tmp_path / "state" / "warp" / rid / "manifest.json").write_text(
        json.dumps({"review_declared_paths": peer}), encoding="utf-8")

    out = hrl._handler({"run_id": rid, "sha": landed, "foreign": peer}, tmp_path)

    assert out["ok"] is False and "no other live or landed run" in out["error"]


def test_foreign_param_refuses_a_kept_fingerprinted_path_no_other_run_declares(tmp_path: Path) -> None:
    rid, landed, _own, peer = _ten_withheld(tmp_path)
    _peer_run(tmp_path, [p for p in peer if p != "peer2.py"])
    kept_work.write(tmp_path / "state" / "warp" / rid, {"C1": {"paths": {"peer2.py": "0" * 40}}}, None)

    out = hrl._handler({"run_id": rid, "sha": landed, "foreign": peer}, tmp_path)

    assert out["ok"] is False and "foreign peer2.py" in out["error"]


def test_foreign_param_records_a_path_the_kept_record_fingerprints(tmp_path: Path) -> None:
    rid, landed, own, peer = _ten_withheld(tmp_path)
    _peer_run(tmp_path, peer)
    record_dir = tmp_path / "state" / "warp" / rid
    kept_work.write(record_dir, {"C1": {"paths": {"peer2.py": "0" * 40}}}, None)

    out = hrl._handler({"run_id": rid, "sha": landed, "foreign": peer}, tmp_path)

    assert out["ok"] is True and out["written"] is True, out
    assert sorted(out["foreign"]) == peer and "peer2.py" in out["voided"]
    assert out["covers"] == {landed: own}


def test_dropped_param_records_a_kept_fingerprinted_path_as_dropped(tmp_path: Path) -> None:
    rid, landed, own, peer = _ten_withheld(tmp_path)
    record_dir = tmp_path / "state" / "warp" / rid
    kept_work.write(record_dir, {"C1": {"paths": {"peer2.py": "0" * 40}}}, None)
    _peer_run(tmp_path, peer)

    out = hrl._handler({"run_id": rid, "sha": landed, "foreign": [p for p in peer if p != "peer2.py"],
                        "dropped": ["peer2.py"]}, tmp_path)

    assert out["ok"] is True and out["written"] is True, out
    assert out["dropped"] == ["peer2.py"] and "peer2.py" not in out["foreign"]
    assert sorted(out["voided"]) == peer


def test_dropped_param_naming_a_changed_path_does_not_void_it(tmp_path: Path) -> None:
    rid, landed, own, peer = _ten_withheld(tmp_path)

    out = hrl._handler({"run_id": rid, "sha": landed, "dropped": [*own, *peer]}, tmp_path)

    assert out["ok"] is True, out
    assert out["dropped"] == peer and out["covers"] == {landed: own}
    assert not set(own) & set(out.get("voided", []))


def test_dropped_param_naming_only_changed_paths_leaves_the_rest_owed(tmp_path: Path) -> None:
    rid, landed, own, _peer = _ten_withheld(tmp_path)

    out = hrl._handler({"run_id": rid, "sha": landed, "dropped": own}, tmp_path)

    assert out["ok"] is False and "peer0.py" in out["error"]


def test_records_commit_carries_dropped_and_foreign_trailers(tmp_path: Path) -> None:
    rid, landed, _own, peer = _ten_withheld(tmp_path)
    owner = _peer_run(tmp_path, peer[:2])

    out = hrl._handler({"run_id": rid, "sha": landed, "foreign": peer[:2], "dropped": peer[2:]}, tmp_path)

    assert out["ok"] is True and "records_commit" in out, out
    msg = subprocess.run(["git", "log", "-1", "--format=%B", out["records_commit"]], cwd=str(tmp_path), check=True,
                         capture_output=True, text=True, **no_console_creationflags()).stdout
    for p in peer[2:]:
        assert f"Withheld-Dropped: {p}" in msg
    for p in peer[:2]:
        assert f"Withheld-Foreign: {p} {owner}" in msg


def test_dropped_param_does_not_excuse_a_path_it_does_not_name(tmp_path: Path) -> None:
    rid, landed, _own, peer = _ten_withheld(tmp_path)

    out = hrl._handler({"run_id": rid, "sha": landed, "dropped": peer[:4]}, tmp_path)

    assert out["ok"] is False and "peer4.py" in out["error"]


def test_dropped_param_must_be_a_list_of_paths(tmp_path: Path) -> None:
    rid, landed, _own, _peer = _ten_withheld(tmp_path)

    out = hrl._handler({"run_id": rid, "sha": landed, "dropped": "peer0.py"}, tmp_path)

    assert out["ok"] is False and "dropped" in out["error"]


def test_naming_the_runs_own_kept_path_does_not_excuse_a_sha_lacking_its_blobs(tmp_path: Path) -> None:
    rid, _landed, own, peer = _ten_withheld(tmp_path)
    (tmp_path / "unrelated.txt").write_text("x\n", encoding="utf-8")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
    for args in (["add", "unrelated.txt"], ["commit", "-q", "-m", "unrelated"]):
        git_setup.run([*git, *args], cwd=str(tmp_path), check=True, capture_output=True, **no_console_creationflags())
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(tmp_path), check=True, capture_output=True,
                          text=True, **no_console_creationflags()).stdout.strip()
    kept_work.write(tmp_path / "state" / "warp" / rid, {"C1": {"paths": {"peer0.py": "0" * 40}}}, None)

    out = hrl._handler({"run_id": rid, "sha": base, "foreign": peer, "dropped": peer}, tmp_path)

    assert out["ok"] is False and own[0] in out["error"]


def test_foreign_param_does_not_excuse_a_path_it_does_not_name(tmp_path: Path) -> None:
    rid, landed, _own, peer = _ten_withheld(tmp_path)
    _peer_run(tmp_path, peer)

    out = hrl._handler({"run_id": rid, "sha": landed, "foreign": peer[:4]}, tmp_path)

    assert out["ok"] is False and "peer4.py" in out["error"]


def test_foreign_param_must_be_a_list_of_paths(tmp_path: Path) -> None:
    rid, landed, _own, _peer = _ten_withheld(tmp_path)

    out = hrl._handler({"run_id": rid, "sha": landed, "foreign": "peer0.py"}, tmp_path)

    assert out["ok"] is False and "foreign" in out["error"]
