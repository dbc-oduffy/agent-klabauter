"""`run_token.session_records` answers one session's live tokens from the pointer file, with the rows `live_records` yields."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import run_pointers, run_token

SCRIPT = "scratch/warp/r.workflow.mjs"


@pytest.fixture(autouse=True)
def _fresh_pointers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    run_pointers._reconciled.clear()
    run_pointers._cache.clear()
    run_token._LEGACY_ONLY.clear()


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    return root


def _ids(rows) -> list:
    return [r["run_id"] for r in rows]


def _live_for(repo: Path, session: str) -> list:
    return [r for r in run_token.live_records(repo) if r.get("session_id") == session]


def test_it_returns_the_rows_live_records_returns_for_the_session(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    run_token.mint(repo, "r-b", SCRIPT, session_id="s1")
    run_token.mint(repo, "r-a", SCRIPT, session_id="s1")
    run_token.mint(repo, "r-c", SCRIPT, session_id="s2")
    run_token.mint(repo, "r-old", SCRIPT, session_id="s1")
    path = run_token._record_path(repo, "r-old")
    record = json.loads(path.read_text(encoding="utf-8"))
    record["minted_at"] = time.time() - run_token.TTL_SECONDS - 60
    path.write_text(json.dumps(record), encoding="utf-8")
    token = run_token.mint(repo, "r-claimed", SCRIPT, session_id="s1")
    assert run_token.redeem(repo, "r-claimed", token, SCRIPT)
    rows = run_token.session_records(repo, "s1")
    assert _ids(rows) == ["r-a", "r-b"]
    assert rows == _live_for(repo, "s1")
    assert _ids(run_token.session_records(repo, "s2")) == ["r-c"]
    assert run_token.session_records(repo, "nobody") == []


def test_a_legacy_only_record_follows_the_new_root_rows_and_a_shadowed_one_is_skipped(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    run_token.mint(repo, "r-new", SCRIPT, session_id="s1")
    legacy_dir = repo / ".git" / run_token._DIR
    legacy_dir.mkdir()
    for run_id in ("r-legacy", "r-new"):
        record = {"run_id": run_id, "session_id": "s1", "minted_at": time.time(), "script_path": SCRIPT}
        (legacy_dir / f"{run_id}.json").write_text(json.dumps(record), encoding="utf-8")
    rows = run_token.session_records(repo, "s1")
    assert _ids(rows) == ["r-new", "r-legacy"]
    assert rows == _live_for(repo, "s1")


def test_a_mint_a_claim_a_release_and_a_replace_are_each_seen_by_the_next_lookup(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    run_token.mint(repo, "r1", SCRIPT, session_id="s1")
    assert _ids(run_token.session_records(repo, "s1")) == ["r1"]
    token = run_token.mint(repo, "r2", SCRIPT, session_id="s1")
    assert _ids(run_token.session_records(repo, "s1")) == ["r1", "r2"]
    assert run_token.redeem(repo, "r2", token, SCRIPT)
    assert _ids(run_token.session_records(repo, "s1")) == ["r1"]
    assert run_token.release(repo, "r2", token, SCRIPT)
    assert _ids(run_token.session_records(repo, "s1")) == ["r1", "r2"]


def test_expiry_is_read_at_call_time_though_no_record_changed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path)
    run_token.mint(repo, "r1", SCRIPT, session_id="s1")
    assert _ids(run_token.session_records(repo, "s1")) == ["r1"]
    real = time.time
    monkeypatch.setattr(run_token.time, "time", lambda: real() + run_token.TTL_SECONDS + 60)
    assert run_token.session_records(repo, "s1") == []


def test_a_returned_row_is_a_copy_the_caller_may_mutate(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    run_token.mint(repo, "r1", SCRIPT, session_id="s1")
    run_token.session_records(repo, "s1")[0]["session_id"] = "mutated"
    assert _ids(run_token.session_records(repo, "s1")) == ["r1"]


def test_inside_a_listing_snapshot_the_snapshots_listing_is_filtered(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    run_token.mint(repo, "r1", SCRIPT, session_id="s1")
    with run_token.listing_snapshot():
        assert _ids(run_token.session_records(repo, "s1")) == ["r1"]
        run_token.mint(repo, "r2", SCRIPT, session_id="s1")
        assert _ids(run_token.session_records(repo, "s1")) == ["r1"]
    assert _ids(run_token.session_records(repo, "s1")) == ["r1", "r2"]


def test_a_repo_without_a_git_dir_has_no_rows(tmp_path: Path) -> None:
    assert run_token.session_records(tmp_path / "nowhere", "s1") == []
