"""Every route that deletes or untracks on `clearable_runs` keeps the journal of a run with uncommitted edits.

Each case builds `warp-held` (its journal records a line in the tree and not in HEAD) beside `warp-control`
(its journaled line is in HEAD); the control losing its files proves the route ran. Temporary repositories only.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core import run_scratch
from coordinator_core.testing import git_setup
from coordinator_core.install.runtime_ignore_apply import apply_runtime_ignore
from coordinator_core.ipc import dispatch_message, get_op_handler
from coordinator_core.ops import cache_caps, cruft_sweep, prune_claude_temp
from coordinator_core.ops import repo_byproduct_prune, retention_run, state_run_prune
from coordinator_core.ops.dispatch_emit import run_clearable
from coordinator_core.ops.dispatch_emit.run_artifacts import outcome_locate
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

HELD, CONTROL = "warp-held", "warp-control"
RUNS = (HELD, CONTROL)
LOG = "state/distillation-log.md"
HANDOFF = "archive/handoffs/eligible.md"
KEPT_ITEMS = ("prompts/p.md", "own-edits.jsonl", "own-delta-index.jsonl")
AGE_SECONDS = 90 * 86400


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True,
        **no_console_creationflags(),
    ).stdout.strip()


def _write(path: Path, data: "str | dict") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((json.dumps(data) if isinstance(data, dict) else data).encode("utf-8"))


def _folder(root: Path, run_id: str) -> Path:
    return root / "state" / "warp" / run_id


def _line(rel: str, text: str) -> str:
    return json.dumps({"path": rel, "kind": "write", "old": "", "new": text}) + "\n"


def _age(root: Path) -> None:
    then = time.time() - AGE_SECONDS
    for path in (root / "state" / "warp").rglob("*"):
        os.utime(path, (then, then))


def _repo(tmp_path: Path, *, bad_line: bool = False, blobs: bool = False) -> "tuple[Path, str]":
    """The two aged, distill-read, landed runs; returns the repo and the harvest sha.

    `bad_line` gives the held run no landed sha and a journal of committed lines around one bad line.
    `blobs` force-adds each run's `withheld-blobs/`, named by an `evicted.json` whose file is at HEAD."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "T")
    _git(root, "config", "core.autocrlf", "false")
    _write(root / "README.md", "root\n")
    _git(root, "add", "--", "README.md")
    _git(root, "commit", "-q", "-m", "root")
    base = _git(root, "rev-parse", "HEAD")

    committed = [LOG]
    for run_id in RUNS:
        run = _folder(root, run_id)
        rel, text = f"src/{run_id}.py", f"{run_id}\n"
        _write(root / rel, text)
        journal = _line(rel, text)
        marker = {"status": "landed", "sha": base}
        if run_id == CONTROL:
            committed.append(rel)
        elif bad_line:
            committed.append(rel)
            journal = journal + "{not json\n" + _line("README.md", "root\n")
            marker = {"status": "landed"}
        _write(run / "prompts" / "p.md", "prompt\n")
        _write(run / "own-edits.jsonl", journal)
        _write(run / "own-delta-index.jsonl", "{}\n")
        _write(run / "halted.json", marker)
        _write(run / "run-outcome.json", {})
        # warp.consumed_cleanup ends a halted-marker run only on its tracked outcome.
        _write(root / outcome_locate(root, run_id), {"state": "landed"})
        if blobs:
            evicted, data = f"src/{run_id}-evicted.py", f"{run_id} evicted\n"
            sha = hashlib.sha1(b"blob %d\0" % len(data) + data.encode()).hexdigest()
            _write(root / evicted, data)
            committed.append(evicted)
            _write(run / "withheld-blobs" / sha, data)
            _write(run / "evicted.json", {evicted: {"blob": sha}})

    rows = [f"- state/warp/{run_id}/ -> EPHEMERAL, fate (run: r1)" for run_id in RUNS]
    _write(root / LOG, "\n".join(["## Run r1", *rows]) + "\n")
    _git(root, "add", "--", *committed)
    _git(root, "commit", "-q", "-m", "harvest")
    harvest = _git(root, "rev-parse", "HEAD")
    if blobs:
        _git(root, "add", "-f", "--", *(f"state/warp/{run_id}/withheld-blobs" for run_id in RUNS))
        _git(root, "commit", "-q", "-m", "tracked blobs")
    _age(root)

    verdicts = run_clearable.clearable_runs(root)
    expected = run_clearable.UNREADABLE_JOURNAL if bad_line else run_clearable.UNCOMMITTED_EDIT
    assert verdicts[HELD].reason == expected, verdicts
    assert verdicts[CONTROL].clearable, verdicts
    return root, harvest


def _present(root: Path, run_id: str) -> list:
    return [item for item in KEPT_ITEMS if (_folder(root, run_id) / item).is_file()]


def _assert_held_intact_control_lost(root: Path, lost: "tuple[str, ...]" = KEPT_ITEMS) -> None:
    assert _present(root, HELD) == list(KEPT_ITEMS)
    assert _present(root, CONTROL) == [item for item in KEPT_ITEMS if item not in lost]


@pytest.mark.parametrize("bad_line", [False, True], ids=["uncommitted-edit", "bad-line"])
def test_run_prune_keeps_the_held_journal(tmp_path: Path, bad_line: bool) -> None:
    root, _ = _repo(tmp_path, bad_line=bad_line)

    result = repo_byproduct_prune.run_prune(root, now=time.time(), force=True, budget=5.0)

    assert result["ran"] is True, result
    _assert_held_intact_control_lost(root)


def test_retention_run_keeps_the_held_journal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _ = _repo(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(retention_run, "_home", lambda _h: home)
    monkeypatch.setattr(retention_run, "_transcripts", lambda *_a: (0, 0))
    monkeypatch.setattr(cache_caps, "apply_caps", lambda **_k: [])
    monkeypatch.setattr(prune_claude_temp, "prune", lambda *_a, **_k: None)

    result = retention_run.run_retention(
        live_session_ids=frozenset(), apply=True, force=True, repo_root=root
    )

    assert result["ran"] is True and "error" not in result, result
    _assert_held_intact_control_lost(root)


def test_state_run_prune_keeps_the_held_journal(tmp_path: Path) -> None:
    root, _ = _repo(tmp_path)

    state_run_prune.prune(root)

    _assert_held_intact_control_lost(root)


def test_consumed_cleanup_op_keeps_the_held_journal(tmp_path: Path) -> None:
    root, harvest = _repo(tmp_path)

    asyncio.run(get_op_handler("warp.consumed_cleanup")(
        {"harvest_committed_sha": harvest}, repo_root=root / ".git"
    ))

    _assert_held_intact_control_lost(root)


@pytest.mark.skipif(shutil.which("rg") is None, reason="distill.assemble_disposal_manifest needs rg")
def test_apply_disposal_keeps_the_held_journal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import coordinator_core.ops  # noqa: F401 -- eager registration

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "00000000-0000-4000-8000-000000000001")
    root, harvest = _repo(tmp_path)
    _write(
        root / HANDOFF,
        "---\nshipped_in: 68b27420\nstatus: consumed\ndeployment_state: shipped\n"
        "realized_by: inline\n---\nbody\n",
    )
    (root / "state" / "cross-repo-commitments").mkdir(parents=True)
    _git(root, "add", "--", HANDOFF)
    _git(root, "commit", "-q", "-m", "candidate")

    run_id = "2026-07-23-09h00"
    calls = [
        ("distill.assemble_disposal_manifest", {"run_id": run_id, "candidates": [HANDOFF]}),
        ("distill.stamp_disposal", {"run_id": run_id, "by": "pm", "at": "2026-07-23T10:00:00Z",
                                    "note": "approved, mass-throttle-ack (single-candidate fixture)"}),
        ("distill.apply_disposal", {"run_id": run_id, "harvest_committed_sha": harvest}),
    ]
    for i, (method, params) in enumerate(calls, start=1):
        reply = asyncio.run(dispatch_message(
            {"jsonrpc": "2.0", "id": i, "method": method, "params": params, "_origin_worktree": str(root)}
        ))
        assert "result" in reply, reply.get("error")

    _assert_held_intact_control_lost(root)


def test_sweep_warp_prompts_keeps_the_held_journal(tmp_path: Path) -> None:
    root, _ = _repo(tmp_path)

    cruft_sweep.sweep_warp_prompts(root, now=time.time(), dry_run=False, quiet=True)

    _assert_held_intact_control_lost(root, lost=("prompts/p.md",))


def test_sweep_warp_runs_keeps_the_held_journal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for env, name in ((run_scratch.SCRATCH_PIN_ENV, "box-scratch"), (run_scratch.BUILD_PIN_ENV, "box-build")):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(env, str(tmp_path / name))
    root, _ = _repo(tmp_path)

    cruft_sweep.sweep_warp_runs(root, now=time.time(), dry_run=False, quiet=True)

    _assert_held_intact_control_lost(root)


def test_runtime_ignore_apply_keeps_the_held_blob_tracked(tmp_path: Path) -> None:
    root, _ = _repo(tmp_path, blobs=True)

    result = apply_runtime_ignore(root)

    def tracked_blobs(run_id: str) -> list:
        return _git(root, "ls-files", "--", f"state/warp/{run_id}/withheld-blobs").splitlines()

    assert len(tracked_blobs(HELD)) == 1, result
    assert tracked_blobs(CONTROL) == [], result
    assert _present(root, HELD) == list(KEPT_ITEMS)
    assert list((_folder(root, HELD) / "withheld-blobs").iterdir())
