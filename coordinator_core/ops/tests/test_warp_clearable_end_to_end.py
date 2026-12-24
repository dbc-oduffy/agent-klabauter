"""Warp clean-up through its default entry points never deletes or untracks held-back work.

Every delete and untrack here runs for real, against a temporary repository only.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core import run_scratch
from coordinator_core.install.runtime_ignore_apply import apply_runtime_ignore
from coordinator_core.ipc import get_op_handler
from coordinator_core.ops import cruft_sweep, state_run_prune
from coordinator_core.ops.dispatch_emit.run_artifacts import outcome_locate
from coordinator_core.ops.workflow_fire import fire
from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

LOG = "state/distillation-log.md"
FOLDERS = ("prompts", "withheld-blobs")
AGE_SECONDS = 90 * 86400
STATES = ("open", "usage-limit", "parked", "unlanded", "object-only", "landed")


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True,
        **no_console_creationflags(),
    ).stdout.strip()


def _write(path: Path, data: "bytes | str | dict") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, dict):
        data = json.dumps(data)
    path.write_bytes(data.encode("utf-8") if isinstance(data, str) else data)


def _blob_sha(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _repo(root: Path) -> Path:
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "T")
    _git(root, "config", "core.autocrlf", "false")
    _write(root / "README.md", "root\n")
    _git(root, "add", "--", "README.md")
    _git(root, "commit", "-q", "-m", "root")
    return root


def _folder(root: Path, run_id: str) -> Path:
    return root / "state" / "warp" / run_id


def _mkrun(root: Path, run_id: str, *, records: dict, data: bytes) -> str:
    """A run holding a prompt and one evicted blob of `data`; returns the evicted repo path."""
    run = _folder(root, run_id)
    rel = f"src/{run_id}.py"
    sha = _blob_sha(data)
    _write(run / "prompts" / "p.md", "prompt\n")
    _write(run / "withheld-blobs" / sha, data)
    _write(run / "evicted.json", {rel: {"blob": sha}})
    _write(run / "run-outcome.json", {})
    for name, record in records.items():
        _write(run / name, record)
    return rel


def _commit_harvest(root: Path, run_ids: list, landed: list) -> str:
    """Commit the `landed` paths and a distillation log naming every run; returns the commit."""
    rows = [f"- state/warp/{run_id}/ -> EPHEMERAL, fate (run: r1)" for run_id in run_ids]
    _write(root / LOG, "\n".join(["## Run r1", *rows]) + "\n")
    _git(root, "add", "--", LOG, *landed)
    _git(root, "commit", "-q", "-m", "harvest")
    return _git(root, "rev-parse", "HEAD")


def _age(root: Path) -> None:
    then = time.time() - AGE_SECONDS
    for path in (root / "state" / "warp").rglob("*"):
        os.utime(path, (then, then))


def _on_disk(root: Path, run_id: str) -> list:
    return [name for name in FOLDERS if any((_folder(root, run_id) / name).glob("*"))]


def _in_index(root: Path, run_id: str) -> set:
    listed = _git(root, "ls-files", "--", f"state/warp/{run_id}").splitlines()
    return {p.split("/")[3] for p in listed if p.count("/") >= 4}


def _sweep_op(tmp_path: Path, root: Path) -> None:
    """The default scratch class of ``cruft_sweep.run`` with apply on."""
    asyncio.run(get_op_handler("cruft_sweep.run")(
        {
            "class_": "scratch",
            "apply": True,
            "quiet": True,
            "repo_root_override": str(root),
            "lock_dir": str(tmp_path / f"{root.name}.lock.d"),
            "log_path": str(tmp_path / f"{root.name}.log.md"),
        },
        repo_root=None,
    ))


@pytest.fixture(autouse=True)
def _pinned_scratch_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The scratch class also sweeps the box's scratch and build roots; point both under tmp_path."""
    for env, name in ((run_scratch.SCRATCH_PIN_ENV, "box-scratch"), (run_scratch.BUILD_PIN_ENV, "box-build")):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(env, str(tmp_path / name))


def _six_states(root: Path) -> list:
    """Each state twice, ``<state>-untracked`` and ``<state>-tracked`` (folders force-added)."""
    base = _git(root, "rev-parse", "HEAD")
    landed_marker = {"status": "landed", "sha": base}
    records = {
        "open": {"run-stage.json": {"stage": "executing"}},
        "usage-limit": {"halted.json": {"status": "halted", "halted": "usage_limit"}},
        "parked": {"halted.json": {"status": "halted", "halted": "parked"}},
        "unlanded": {"halted.json": landed_marker},
        "object-only": {"halted.json": landed_marker},
        "landed": {"halted.json": landed_marker},
    }
    run_ids, committed = [], []
    for state in STATES:
        for copy in ("untracked", "tracked"):
            run_id = f"warp-{state}-{copy}"
            data = f"{run_id}\n".encode("utf-8")
            rel = _mkrun(root, run_id, records=records[state], data=data)
            run_ids.append(run_id)
            # The not-ended runs hold nothing unlanded, so only their state keeps them.
            if state not in ("unlanded", "object-only"):
                _write(root / rel, data)
                committed.append(rel)
            if state == "object-only":
                loose = _folder(root, run_id) / "withheld-blobs" / _blob_sha(data)
                assert _git(root, "hash-object", "-w", "--", str(loose)) == _blob_sha(data)
    _commit_harvest(root, run_ids, committed)
    for run_id in run_ids:
        if run_id.endswith("-tracked"):
            _git(root, "add", "-f", "--", *(f"state/warp/{run_id}/{name}" for name in FOLDERS))
    _git(root, "commit", "-q", "-m", "tracked run folders")
    _age(root)
    return run_ids


def test_default_cleanup_takes_folders_from_the_landed_run_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo(tmp_path / "repo")
    run_ids = _six_states(root)
    landed = ["warp-landed-tracked", "warp-landed-untracked"]

    spawned: list = []
    real_popen = subprocess.Popen

    class _Counting(real_popen):
        def __init__(self, argv, *args, **kwargs):
            spawned.append(argv)
            super().__init__(argv, *args, **kwargs)

    listed, held, after = [], {}, None
    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "Popen", _Counting)
        while True:
            before = len(spawned)
            reply = get_op_handler("dispatch.clearable_runs")({"after": after} if after else {}, repo_root=root)
            assert reply["ok"] and len(spawned) - before <= 1, spawned
            listed += reply["clearable"]
            for reason, count in reply["held_counts"].items():
                held[reason] = held.get(reason, 0) + count
            after = reply["next_after"]
            if after is None:
                break
    assert listed == landed
    assert held == {"not-ended": 6, "unlanded-blob": 4}
    for run_id in run_ids:
        assert _on_disk(root, run_id) == list(FOLDERS), run_id

    # Apply first: the prune removes a landed run's untracked evicted.json, and its still-tracked
    # blobs then read as unindexed, which holds them.
    apply_runtime_ignore(root)
    _sweep_op(tmp_path, root)
    state_run_prune.prune(root)

    for run_id in run_ids:
        if run_id in landed:
            assert _in_index(root, run_id) == set(), run_id
            assert _on_disk(root, run_id) == [], run_id
        else:
            tracked = set(FOLDERS) if run_id.endswith("-tracked") else set()
            assert _on_disk(root, run_id) == list(FOLDERS), run_id
            assert _in_index(root, run_id) == tracked, run_id


HELD, CONTROL = "warp-held", "warp-control"


def _halted_pair(root: Path) -> str:
    """A halted run holding only ``evicted.json`` and its blob, and a control whose blob is at HEAD."""
    registry = fire._registry_dir(str(root))
    committed = []
    for run_id in (HELD, CONTROL):
        fire_id = f"fire-{run_id}"
        _write(fire._record_path(registry, fire_id), {"state": "exited"})
        data = f"{run_id}\n".encode("utf-8")
        marker = {"status": "halted", "halted": "misaligned", "fire_id": fire_id}
        rel = _mkrun(root, run_id, records={"halted.json": marker}, data=data)
        if run_id == CONTROL:
            _write(root / rel, data)
            edit = {"path": rel, "kind": "write", "old": "", "new": data.decode("utf-8")}
            _write(_folder(root, run_id) / "own-edits.jsonl", json.dumps(edit) + "\n")
            committed.append(rel)
    harvest = _commit_harvest(root, [HELD, CONTROL], committed)
    # warp.consumed_cleanup ends a halted run only on its tracked outcome.
    _write(root / outcome_locate(root, CONTROL), {"state": "landed"})
    _age(root)
    return harvest


@pytest.mark.parametrize("deleter", ["op", "warp_prompts", "warp_runs", "prune", "consumed_cleanup"])
def test_a_halted_run_holding_evicted_work_survives_each_deleter(tmp_path: Path, deleter: str) -> None:
    root = _repo(tmp_path / "repo")
    harvest = _halted_pair(root)

    if deleter == "op":
        _sweep_op(tmp_path, root)
    elif deleter == "warp_prompts":
        cruft_sweep.sweep_warp_prompts(root, now=time.time(), dry_run=False, quiet=True)
    elif deleter == "warp_runs":
        cruft_sweep.sweep_warp_runs(root, now=time.time(), dry_run=False, quiet=True)
    elif deleter == "prune":
        state_run_prune.prune(root)
    else:
        asyncio.run(get_op_handler("warp.consumed_cleanup")(
            {"harvest_committed_sha": harvest}, repo_root=root / ".git"
        ))

    assert _on_disk(root, CONTROL) == [], deleter
    assert _on_disk(root, HELD) == list(FOLDERS), deleter
    assert (_folder(root, HELD) / "evicted.json").is_file()
