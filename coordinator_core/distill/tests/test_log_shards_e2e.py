"""The append CLI over an oversize distillation log: shard, commit, and read back through consumers."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from coordinator_core.distill import log_append
from coordinator_core.testing import git_setup
from coordinator_core.distill.harvest_debt import compute_harvest_debt
from coordinator_core.distill.log_store import (
    CANONICAL_LOG_RELPATH,
    SHARD_DIR_RELPATH,
    read_log_text,
)
from coordinator_core.ops import distill_scope
from coordinator_core.ops.state_commit_policy import STATE_BLOB_MAX_BYTES, state_blob_violations
from coordinator_core.ops.warp_consumed_cleanup import plan_cleanup

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_CLI = Path(__file__).resolve().parents[3] / "coordinator" / "bin" / "distill-log-append.py"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_RUN = "2020-01-01-00h00"
_PLAN_DONE = "docs/plans/2020-01-01-done.md"
_PLAN_OPEN = "docs/plans/2020-01-02-open.md"


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "-c", "core.autocrlf=false", "-c", f"core.hooksPath={root / 'no-hooks'}", *args],
        check=True, capture_output=True, text=True, creationflags=_NO_WINDOW,
    ).stdout


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    stamp = time.time() - 3600
    os.utime(path, (stamp, stamp))
    return path


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    old_rows = "".join(
        f"- archive/specs/old-{i}.md -> SKIP, {'x' * 200} (run: {_RUN})\n" for i in range(1300)
    )
    _write(root, CANONICAL_LOG_RELPATH, f"## Run {_RUN}\n{old_rows}")
    assert (root / CANONICAL_LOG_RELPATH).stat().st_size > STATE_BLOB_MAX_BYTES
    for name in ("small", "big-last", "debt"):
        _write(root, f"archive/specs/{name}.md", "spec\n")
    for rel in (_PLAN_DONE, _PLAN_OPEN):
        _write(root, rel, "---\nstatus: implemented\n---\n")
    _write(root, "state/warp/warp-shard/run.json", "{}")
    _write(root, "state/warp/warp-shard/run-outcome.json", "{}")
    _write(root, "state/warp/warp-shard/run-stage.json", json.dumps({"stage": "landed"}))
    edit = {"path": "archive/specs/small.md", "kind": "write", "old": "", "new": "spec\n"}
    _write(root, "state/warp/warp-shard/own-edits.jsonl", json.dumps(edit) + "\n")
    _git(root, "init", "-q")
    edit = {"path": "archive/specs/small.md", "kind": "write", "old": "", "new": "spec\n"}
    _write(root, "state/warp/warp-shard/own-edits.jsonl", json.dumps(edit) + "\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "seed")
    return root


def _row(path: str, fate: str = "wiki", disposition: str = "DISTILLED") -> dict[str, str]:
    return {"path": path, "disposition": disposition, "fate": fate, "run_id": _RUN}


def _run_cli(root: Path, rows: list[dict[str, str]]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(_CLI), "--log-path", CANONICAL_LOG_RELPATH, "--batch", "-"],
        cwd=root, input="".join(json.dumps(r) + "\n" for r in rows),
        capture_output=True, text=True, creationflags=_NO_WINDOW,
    )


def _shards(root: Path) -> dict[str, bytes]:
    directory = root / SHARD_DIR_RELPATH
    if not directory.is_dir():
        return {}
    return {p.name: p.read_bytes() for p in directory.iterdir()}


def _head_size(root: Path, rel: str) -> int | None:
    if not _git(root, "ls-tree", "HEAD", "--", rel):
        return None
    return int(_git(root, "cat-file", "-s", f"HEAD:{rel}"))


def _append_and_commit(root: Path, rows: list[dict[str, str]]) -> list[str]:
    old = (root / CANONICAL_LOG_RELPATH).read_bytes()
    done = _run_cli(root, rows)
    assert done.returncode == 0, done.stdout + done.stderr
    written = json.loads(done.stdout)["written_paths"]
    assert written and all(p.startswith(f"{SHARD_DIR_RELPATH}/") for p in written)
    assert (root / CANONICAL_LOG_RELPATH).read_bytes() == old
    assert all(len(data) <= STATE_BLOB_MAX_BYTES for data in _shards(root).values())
    assert state_blob_violations(
        written, lambda p: (root / p).read_bytes(), lambda p: _head_size(root, p)
    ) == []
    _git(root, "add", "--", *written)
    _git(root, "commit", "-q", "-m", "harvest")
    assert _git(root, "status", "--porcelain", "--", "state") == ""
    return written


def test_oversize_log_takes_rows_into_shards_that_debt_cleanup_and_scope_see(repo: Path) -> None:
    _append_and_commit(repo, [_row("archive/specs/small.md")])

    big = [_row(f"archive/specs/big-{i}.md", "y" * 300) for i in range(1000)]
    big += [_row("archive/specs/big-last.md"), _row(_PLAN_DONE), _row("state/warp/warp-shard/", disposition="EPHEMERAL")]
    assert sum(len(json.dumps(r)) for r in big) > STATE_BLOB_MAX_BYTES
    assert len(_append_and_commit(repo, big)) > 1

    before = (_shards(repo), (repo / CANONICAL_LOG_RELPATH).read_bytes())
    refused = _run_cli(repo, [_row("archive/specs/debt.md", "z" * STATE_BLOB_MAX_BYTES)])
    assert refused.returncode == 1, refused.stdout + refused.stderr
    assert "error" in json.loads(refused.stdout)
    assert (_shards(repo), (repo / CANONICAL_LOG_RELPATH).read_bytes()) == before
    assert _git(repo, "status", "--porcelain", "--", "state") == ""

    debt = compute_harvest_debt(repo / "archive" / "specs", repo / CANONICAL_LOG_RELPATH)
    assert debt.harvest_debt == ["debt.md"]

    cleanup = plan_cleanup(repo)
    assert cleanup.blocked is None
    assert cleanup.removable == ["warp-shard"]

    cohorts = distill_scope.compute_scope(repo, run_id="2020-03-01-00h00").manifest["cohorts"]
    assert cohorts["plans"] == [_PLAN_OPEN]
    assert cohorts["warp_runs"] == []


def test_reader_between_two_replacements_sees_a_prefix(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log_path = repo / CANONICAL_LOG_RELPATH
    old_text = log_path.read_text(encoding="utf-8")
    rows = [_row(f"archive/specs/batch-{i:04d}.md", "y" * 300) for i in range(1000)]
    plan = log_append.plan_append(log_path, rows)
    assert len(plan.writes) > 1
    wanted = [r.row_text for r in plan.results]

    seen_between: list[str] = []
    real_write = log_append.atomic_write_bytes

    def observe(path: Path, data: bytes) -> None:
        real_write(path, data)
        if path.suffix == ".md" and not seen_between:
            seen_between.append(read_log_text(log_path) or "")

    monkeypatch.setattr(log_append, "atomic_write_bytes", observe)
    log_append.write_append(plan)

    def batch_rows(text: str) -> list[str]:
        return [line for line in text.splitlines() if "archive/specs/batch-" in line]

    partial = batch_rows(seen_between[0])
    assert 0 < len(partial) < len(wanted)
    assert partial == wanted[: len(partial)]
    assert seen_between[0].startswith(old_text)
    final = read_log_text(log_path) or ""
    assert final.startswith(old_text)
    assert batch_rows(final) == wanted
