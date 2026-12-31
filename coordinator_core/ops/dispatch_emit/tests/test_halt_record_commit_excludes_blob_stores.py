"""Committer-level: no record-dir committer puts a run-dir raw blob store (withheld-blobs/, stage-dirt-blobs/) in a commit's tree."""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import abandoned_runs, halt_tree_check, halt_tree_evict, kept_work, run_token, run_write_prints
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import halted_run_close_commit, land_run_halt, stage_dirt_snapshot, terminal_commit
from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM, RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.run_artifacts import outcome_rel
from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.ops.dispatch_emit.tests.conftest import records_only_halt

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_MINT = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
RUN = f"ask-{_MINT}-aaaaaa"
REC = f"{RECORD_DIR_ROOT}/{RUN}"
BLOB_SHA = "02779e0fd1134dde3820ff27acd1df8c257e6fd1"
BROKEN = "broken(\n"
STAGE_SHA = "1111111111111111111111111111111111111111"
STORE_PATH = re.compile(r"(^|/)(withheld-blobs|stage-dirt-blobs)/")
STORES = (halt_tree_evict.BLOBS_DIR, stage_dirt_snapshot.PRE_STAGE_BLOB_DIR)

# The real repo's run-artifact ignore block: only the record's own named files are re-included.
GITIGNORE = """\
.coordinator-local/
state/warp/*
!state/warp/*/
state/warp/*/*
!state/warp/*/run.json
!state/warp/*/requirements.md
!state/warp/*/pm-intent.md
!state/warp/*/ask.md
!state/warp/*/relayed-ask.md
!state/warp/*/kept.json
!state/warp/*/withheld-own-delta.json
!state/warp/*/returns.json
!state/warp/*/run-outcome.json
!state/warp/*/manifest.json
!state/warp/*/halted*
!state/warp/*/landed*
"""


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


def _write(root: Path, rel: str, text: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@t.example")
    _git(tmp_path, "config", "user.name", "t")
    _git(tmp_path, "config", "core.autocrlf", "false")
    _write(tmp_path, ".gitignore", GITIGNORE)
    _write(tmp_path, "mod.py", "x = 1\n")
    _write(tmp_path, "seed.txt", "seed\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "seed")
    return tmp_path


def _seed_record(root: Path, *, age: float = 0.0, with_halted: bool = False) -> None:
    """The run's record dir with both raw-bytes stores and both of their JSON indexes."""
    names = {"ask.md": "ask\n", "pm-intent.md": "intent\n", "run.json": "{}\n"}
    if with_halted:
        names["halted.json"] = json.dumps({"status": "halted", "halted": "ledger-check", "reason": "row R1 open"})
    for name, body in names.items():
        _write(root, f"{REC}/{name}", body)
    _write(root, f"{REC}/{halt_tree_evict.BLOBS_DIR}/{BLOB_SHA}", "raw withheld bytes\n" * 20)
    _write(root, f"{REC}/{stage_dirt_snapshot.PRE_STAGE_BLOB_DIR}/{STAGE_SHA}", "raw stage-dirt bytes\n" * 20)
    _write(root, f"{REC}/{halt_tree_evict.EVICTED_FILE}", json.dumps({"mod.py": {"blob": BLOB_SHA, "head": BLOB_SHA}}))
    _write(root, f"{REC}/{stage_dirt_snapshot.SNAPSHOT_FILE}", json.dumps({"paths": {}}))
    if age:
        stamp = time.time() - age
        for f in (root / REC).rglob("*"):
            os.utime(f, (stamp, stamp))


def _prestage_blob(root: Path) -> None:
    _git(root, "add", "-f", f"{REC}/{halt_tree_evict.BLOBS_DIR}/{BLOB_SHA}")


def _tree(root: Path) -> list[str]:
    return _git(root, "ls-tree", "-r", "--name-only", "HEAD").splitlines()


def _landed(root: Path, base: str, *, record_file: str) -> None:
    """HEAD moved off *base*, its tree carries *record_file* and not one blob-store path."""
    assert _git(root, "rev-parse", "HEAD").strip() != base, "the committer made no commit"
    tree = _tree(root)
    assert record_file in tree, f"{record_file} missing from {tree}"
    leaked = [p for p in tree if STORE_PATH.search(p)]
    assert not leaked, f"halt-record tree carries raw blob stores: {leaked}"
    changed = _git(root, "log", "--format=", "--name-only", f"{base}..HEAD").split()
    assert not [p for p in changed if STORE_PATH.search(p)], changed


def _drive_terminal_commit(root: Path) -> str:
    _write(root, "run.mjs", "// script\n")
    out = terminal_commit._handler(
        {"script_path": "run.mjs", "run_id": RUN, HALTED_RECORD_PARAM: {"halted": "refusal", "reason": "sizing refused"}},
        repo_root=root / ".git",
    )
    assert out["committed"] is True, out
    return outcome_rel(RUN)


def _drive_land_run_halt(root: Path) -> str:
    out = land_run_halt.land(
        root, root, {"script_path": "run.mjs", "run_id": RUN, HALTED_RECORD_PARAM: {"halted": "ledger-check", "reason": "row R1 open"}}
    )
    assert out["committed"] is True, out
    return f"{REC}/halted.json"


def _drive_reaper(root: Path) -> str:
    out = abandoned_runs._handler({}, repo_root=root / ".git")
    assert out["reaped"] == [RUN], out
    return outcome_rel(RUN)


def _drive_close_records(root: Path) -> str:
    out = halted_run_close_commit.commit_close_records(root, RUN, root / REC, "close: record", closed=False)
    assert out.get("records_commit"), out
    return f"{REC}/halted.json"


# name -> (driver, seeds a halted.json, age the record so the reaper takes it)
COMMITTERS = {
    "terminal_commit_halted_record": (_drive_terminal_commit, False, 0.0),
    "land_run_halt": (_drive_land_run_halt, False, 0.0),
    "reap_abandoned_runs": (_drive_reaper, False, run_token.TTL_SECONDS + 3600.0),
    "commit_close_records": (_drive_close_records, True, 0.0),
}


@pytest.mark.parametrize("prestaged", [False, True], ids=["unstaged", "blob-prestaged-in-index"])
@pytest.mark.parametrize("name", sorted(COMMITTERS))
def test_halt_record_commit_tree_holds_no_blob_store_path(repo, name, prestaged):
    drive, with_halted, age = COMMITTERS[name]
    _seed_record(repo, age=age, with_halted=with_halted)
    if prestaged:
        _prestage_blob(repo)
    base = _git(repo, "rev-parse", "HEAD").strip()

    record_file = drive(repo)

    _landed(repo, base, record_file=record_file)
    on_disk = [p for s in STORES for p in (repo / REC / s).iterdir()]
    assert len(on_disk) == 2, "the blob stores stay on disk, untracked"


@pytest.mark.parametrize("prestaged", [False, True], ids=["unstaged", "evicted-blob-prestaged-in-index"])
def test_an_evicted_path_lands_without_its_blob_in_the_tree(repo, monkeypatch, prestaged):
    """The run's own tracked path is parked by eviction: ``plan_tree_eviction`` records its blob, the commit never carries it."""
    _write(repo, "run.mjs", render_marker(CommitRequest(
        chunks=(ChunkCommit(id="C1", title="C1", paths=("mod.py",), report="report.md"),),
        session_id=None, repo_root=None, plan_path=None,
    )) + "\n")
    _write(repo, "report.md", "DONE: C1\n")
    _seed_record(repo)
    head_blob = _git(repo, "rev-parse", "HEAD:mod.py").strip()
    _write(repo, f"{REC}/manifest.json", json.dumps({"write_baseline": {"mod.py": head_blob}, "review_declared_paths": ["mod.py"]}))
    _write(repo, "mod.py", BROKEN)
    run_write_prints.record(repo, RUN, ["mod.py"])
    if prestaged:
        evicted_blob = f"{REC}/{halt_tree_evict.BLOBS_DIR}/{kept_work.blob_sha(BROKEN.encode())}"
        _write(repo, evicted_blob, BROKEN)
        _git(repo, "add", "-f", evicted_blob)
    monkeypatch.setattr(halt_tree_check, "broken_paths", lambda r, own, ws: {p: "x" for p in own})
    base = _git(repo, "rev-parse", "HEAD").strip()

    out = land_run_halt.land(
        repo, repo, {"script_path": "run.mjs", "run_id": RUN, HALTED_RECORD_PARAM: {"halted": "ledger-check", "reason": "row R1 open"}}
    )

    records_only_halt(out, "mod.py")
    _landed(repo, base, record_file=f"{REC}/halted.json")
    assert (repo / REC / halt_tree_evict.BLOBS_DIR).is_dir()
