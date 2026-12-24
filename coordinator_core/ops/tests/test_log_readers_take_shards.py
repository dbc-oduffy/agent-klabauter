"""Each status and debt reader takes rows from the old distillation log and its shards."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from coordinator_core.distill import curation_status, harvest_debt, warp_consumed
from coordinator_core.distill.log_store import CANONICAL_LOG_RELPATH, SHARD_DIR_RELPATH
from coordinator_core.ops import (
    check_harvest_debt,
    distill_curation_status,
    updatedocs_gates,
)
from coordinator_core.ops.ceremony import update_docs_worklist

_OLD = "2020-01-01-00h00"
_SHARD_A = "2020-02-01-00h00"
_SHARD_B = "2020-03-01-00h00"


def _block(run_id: str, path: str) -> str:
    return f"## Run {run_id}\n\n- {path} -> DISTILLED, wiki (run: {run_id})\n"


def _put(root: Path, rel: str, text: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _spec(n: str) -> str:
    return f"archive/specs/{n}.md"


@pytest.fixture(params=["old_and_two_shards", "shard_alone"])
def repo(request, tmp_path: Path) -> tuple[Path, list[str]]:
    """A repo and the spec stems its log records, in append order."""
    for name in ("old", "a", "b"):
        _put(tmp_path, _spec(name), "x\n")
    if request.param == "shard_alone":
        _put(tmp_path, f"{SHARD_DIR_RELPATH}/2020-03.md", _block(_SHARD_B, _spec("b")))
        return tmp_path, ["b"]
    _put(tmp_path, CANONICAL_LOG_RELPATH, _block(_OLD, _spec("old")))
    _put(tmp_path, f"{SHARD_DIR_RELPATH}/2020-02.md", _block(_SHARD_A, _spec("a")))
    _put(tmp_path, f"{SHARD_DIR_RELPATH}/2020-03.md", _block(_SHARD_B, _spec("b")))
    return tmp_path, ["old", "a", "b"]


def test_compute_harvest_debt(repo) -> None:
    root, logged = repo
    result = harvest_debt.compute_harvest_debt(root / "archive" / "specs", root / CANONICAL_LOG_RELPATH)
    assert set(result.harvest_debt) == {f"{n}.md" for n in ("old", "a", "b") if n not in logged}


def test_compute_curation_status(repo) -> None:
    root, logged = repo
    _put(root, "docs/plans/p.md", "---\nstatus: complete\n---\n")
    path = root / CANONICAL_LOG_RELPATH
    last = sorted((root / SHARD_DIR_RELPATH).glob("*.md"))[-1]
    row = f"- docs/plans/p.md -> DISTILLED, wiki (run: {_SHARD_B})\n"
    last.write_text(last.read_text(encoding="utf-8") + row, encoding="utf-8")
    result = curation_status.compute_curation_status(root, log_path=path)
    assert all(result.artifacts[_spec(n)].harvested for n in logged)
    assert result.artifacts["docs/plans/p.md"].harvested


def test_check_harvest_debt_main(repo, capsys, monkeypatch) -> None:
    root, logged = repo
    monkeypatch.setattr(check_harvest_debt, "_NUDGE_THRESHOLD", 0)
    assert check_harvest_debt.main(["--root", str(root)]) == 0
    out = capsys.readouterr().out
    if len(logged) == 3:
        assert out == ""
    else:
        assert out.startswith("2 un-harvested")


def test_last_distill_run_comes_from_newest_shard(repo) -> None:
    root, _ = repo
    assert distill_curation_status._last_distill_run(root)[0] == _SHARD_B


def test_run_prune_filter_reads_shard_rows(repo) -> None:
    root, logged = repo
    last = sorted((root / SHARD_DIR_RELPATH).glob("*.md"))[-1]
    row = f"- state/warp/run-in-shard/ -> EPHEMERAL, harvested (run: {_SHARD_B})\n"
    last.write_text(last.read_text(encoding="utf-8") + row, encoding="utf-8")
    assert [r.path for r in warp_consumed.read_log_rows(root)][: len(logged)] == [_spec(n) for n in logged]
    assert warp_consumed.distill_read_runs(root) == {"run-in-shard"}


def test_last_distillation_days_ago(repo) -> None:
    root, _ = repo
    days = updatedocs_gates._last_distillation_days_ago(root / CANONICAL_LOG_RELPATH)
    newest = datetime(2020, 3, 1, tzinfo=timezone.utc)
    assert days == (datetime.now(timezone.utc) - newest).days


def test_harvested_paths(repo) -> None:
    root, logged = repo
    assert update_docs_worklist._harvested_paths(root, {}) == {_spec(n) for n in logged}


def test_harvested_paths_cache_invalidated_by_a_new_shard(repo) -> None:
    root, logged = repo
    cache: dict = {}
    update_docs_worklist._harvested_paths(root, cache)
    _put(root, f"{SHARD_DIR_RELPATH}/2020-04.md", _block("2020-04-01-00h00", _spec("new")))
    assert update_docs_worklist._harvested_paths(root, cache) == {_spec(n) for n in logged} | {_spec("new")}


def test_undecodable_shard_prunes_nothing(repo) -> None:
    root, _ = repo
    (root / SHARD_DIR_RELPATH / "2020-05.md").write_bytes(b"\xff\xfe\x00bad")
    assert warp_consumed.distill_read_runs(root) is None


def test_absent_log_keeps_each_readers_answer(tmp_path: Path, capsys) -> None:
    _put(tmp_path, _spec("a"), "x\n")
    log = tmp_path / CANONICAL_LOG_RELPATH
    with pytest.raises(harvest_debt.DistillationLogMissingError):
        harvest_debt.compute_harvest_debt(tmp_path / "archive" / "specs", log)
    _put(tmp_path, "docs/plans/p.md", "---\nstatus: complete\n---\n")
    status = curation_status.compute_curation_status(tmp_path, specs_dir=tmp_path / "none", log_path=log)
    assert not status.artifacts["docs/plans/p.md"].harvested
    assert check_harvest_debt.main(["--root", str(tmp_path)]) == 1
    assert "canonical log absent" in capsys.readouterr().err
    assert distill_curation_status._last_distill_run(tmp_path) == (None, None)
    assert warp_consumed.distill_read_runs(tmp_path) == set()
    assert updatedocs_gates._last_distillation_days_ago(log) is None
    assert update_docs_worklist._harvested_paths(tmp_path, {}) == set()
