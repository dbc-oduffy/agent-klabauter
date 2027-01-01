"""distill.scope takes harvested rows from the old distillation log and its shards."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from coordinator_core.distill.log_store import CANONICAL_LOG_RELPATH, SHARD_DIR_RELPATH
from coordinator_core.ops import distill_scope as ds
from coordinator_core.ops.dispatch_emit.own_edit_journal import JOURNAL_FILE

_RUN = "2020-01-01-00h00"


def _write(root: Path, rel: str, text: str, *, age: float = 3600.0) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    stamp = time.time() - age
    os.utime(path, (stamp, stamp))
    return path


def _log(*paths: str) -> str:
    rows = "".join(f"- {p} -> DISTILLED, wiki (run: {_RUN})\n" for p in paths)
    return f"## Run {_RUN}\n\n{rows}"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    _write(root, "docs/plans/2020-01-01-done.md", "---\nstatus: implemented\n---\n")
    _write(root, "docs/plans/2020-01-02-open.md", "---\nstatus: implemented\n---\n")
    _write(root, CANONICAL_LOG_RELPATH, _log("archive/specs/other.md"))
    _write(root, "state/warp/warp-open/run.json", "{}")
    _write(root, "state/warp/warp-open/run-outcome.json", "{}")
    _write(root, f"state/warp/warp-open/{JOURNAL_FILE}", "")
    return root


def _cohorts(root: Path, run_id: str) -> dict:
    return ds.compute_scope(root, run_id=run_id).manifest["cohorts"]


def test_shard_only_harvest_is_absent_from_a_cold_scope(repo: Path) -> None:
    _write(repo, f"{SHARD_DIR_RELPATH}/2020-02.md", _log("docs/plans/2020-01-01-done.md", "state/warp/warp-open/"))
    cohorts = _cohorts(repo, "2020-03-01-00h00")
    assert cohorts["plans"] == ["docs/plans/2020-01-02-open.md"]
    assert cohorts["warp_runs"] == []


def test_warm_cache_sees_a_shard_added_after_it_was_saved(repo: Path) -> None:
    before = _cohorts(repo, "2020-03-01-00h00")
    assert "docs/plans/2020-01-01-done.md" in before["plans"]
    assert before["warp_runs"] == ["state/warp/warp-open/distill-record.md"]

    _write(repo, f"{SHARD_DIR_RELPATH}/2020-02.md", _log("docs/plans/2020-01-01-done.md", "state/warp/warp-open/"))
    after = _cohorts(repo, "2020-03-01-01h00")
    assert "docs/plans/2020-01-01-done.md" not in after["plans"]
    assert after["warp_runs"] == []


def test_log_facts_cache_is_reused_until_a_log_file_changes(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shard = _write(repo, f"{SHARD_DIR_RELPATH}/2020-02.md", _log("docs/plans/2020-01-01-done.md"))
    cache = ds._ScopeCache(repo)
    log_path = repo / CANONICAL_LOG_RELPATH
    first = cache.log_facts(log_path)
    cache.save()

    def refuse(*_args, **_kwargs):
        raise AssertionError("log re-read on an unchanged signature")

    monkeypatch.setattr(ds._log_store, "read_log_text", refuse)
    assert ds._ScopeCache(repo).log_facts(log_path) == first
    shard.write_text(_log("docs/plans/2020-01-01-done.md", "docs/plans/x.md"), encoding="utf-8")
    with pytest.raises(AssertionError):
        ds._ScopeCache(repo).log_facts(log_path)


def test_undecodable_shard_offers_no_runs(repo: Path) -> None:
    assert ds._warp_runs_to_offer(repo, CANONICAL_LOG_RELPATH) == {"warp-open"}
    shard = repo / SHARD_DIR_RELPATH / "2020-02.md"
    shard.parent.mkdir(parents=True, exist_ok=True)
    shard.write_bytes(b"\xff\xfe\x00bad")
    assert ds._warp_runs_to_offer(repo, CANONICAL_LOG_RELPATH) == set()
