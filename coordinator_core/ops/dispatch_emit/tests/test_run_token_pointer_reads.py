"""run_token answers live, held and session reads from the run pointer file: no directory listing after the root's
first read, a pointer for every token on disk after every writer, legacy-home records found at reconcile."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from coordinator_core.benchmarks.bash_guard_call_cost import CallCounter
from coordinator_core.ops.dispatch_emit import release_run_token, restore_retired_mint, run_pointers, run_token

SCRIPT = "scratch/warp/r.workflow.mjs"
SIZING = "state/sizings/s.yaml"
ASK = "b" * 64


@pytest.fixture(autouse=True)
def _fresh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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


def _seed_foreign(repo: Path, count: int) -> None:
    """`count` live foreign records written straight to disk, as an older engine leaves them."""
    directory = run_token._record_home(repo) / run_token._DIR
    directory.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        record = {"run_id": f"foreign-{i:04d}", "sha256": f"{i:064x}", "script_path": SCRIPT, "minted_at": time.time(),
                  "session_id": f"other-{i}", "kind": "ask"}
        (directory / f"foreign-{i:04d}.json").write_text(json.dumps(record), encoding="utf-8")


def _reads(repo: Path) -> list:
    return [
        _ids(run_token.live_records(repo)),
        _ids(run_token.held_records(repo)),
        _ids(run_token.session_records(repo, "mine")),
    ]


@pytest.mark.parametrize("foreign", [1, 500])
def test_reads_after_the_first_list_nothing_a_mint_between_two_reads_included(tmp_path: Path, foreign: int) -> None:
    repo = _repo(tmp_path)
    _seed_foreign(repo, foreign)
    assert len(_ids(run_token.live_records(repo))) == foreign  # the first read of the root lists once
    run_token.mint(repo, "r-warm", SCRIPT, session_id="mine")
    _reads(repo)  # the lazy imports a first read makes list the import path, not a token directory
    run_token.discard(repo, "r-warm")
    listings = 0

    def counted_reads() -> list:
        nonlocal listings
        with CallCounter() as counter:
            rows = _reads(repo)
        listings += counter.counts["listings"]
        return rows

    before = counted_reads()
    run_token.mint(repo, "r-mine", SCRIPT, session_id="mine")
    run_token.mint(repo, "r-marker", SCRIPT, session_id="mine", marker=True)
    after = counted_reads()
    run_token.discard(repo, "r-marker")
    token = run_token.mint(repo, "r-claim", SCRIPT, session_id="mine")
    assert run_token.redeem(repo, "r-claim", token, SCRIPT)
    claimed = counted_reads()
    assert listings == 0
    assert "r-mine" not in before[0] and "r-mine" in after[0] and "r-marker" in after[0]
    assert after[2] == ["r-marker", "r-mine"]
    assert "r-claim" in claimed[1] and "r-claim" not in claimed[0] and claimed[2] == ["r-mine"]


def _on_disk(repo: Path) -> set:
    directory = run_token._record_home(repo) / run_token._DIR
    found = set()
    for state, sub in (("live", directory), ("claimed", directory / "claimed"), ("spent", directory / "spent")):
        if sub.is_dir():
            found |= {(state, p.stem) for p in sub.glob("*.json")}
    return found


def _pointed(repo: Path) -> set:
    entries = run_pointers._read_file(run_pointers.pointer_path(repo)) or {}
    return {(state, run_id) for state, runs in entries.items() for run_id in runs}


def _assert_pointer_per_token(repo: Path) -> None:
    missing = _on_disk(repo) - _pointed(repo)
    assert not missing, f"token with no pointer: {missing}"


def _mint(repo: Path, run_id: str, **kw) -> str:
    kw.setdefault("session_id", "mine")
    kw.setdefault("sizing_rel", SIZING)
    kw.setdefault("ask_sha256", ASK)
    return run_token.mint(repo, run_id, f"scratch/warp/{run_id}.workflow.mjs", **kw)


def test_every_writer_leaves_a_pointer_for_each_token_on_disk(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    script = "scratch/warp/w1.workflow.mjs"
    _mint(repo, "w0", marker=True)
    _assert_pointer_per_token(repo)
    token = _mint(repo, "w1")
    _assert_pointer_per_token(repo)
    assert run_token.bind_sizing(repo, "w1", "state/sizings/other.yaml")
    _assert_pointer_per_token(repo)
    assert {p["sizing_rel"] for p in run_pointers.held(repo, ["live"]) if p["run_id"] == "w1"} == {"state/sizings/other.yaml"}
    assert run_token.redeem_claim(repo, "w1", token, script) is not None
    _assert_pointer_per_token(repo)
    assert ("live", "w1") not in _pointed(repo) and ("claimed", "w1") in _pointed(repo)
    assert run_token.release(repo, "w1", token, script)
    _assert_pointer_per_token(repo)
    assert ("claimed", "w1") not in _pointed(repo) and ("live", "w1") in _pointed(repo)
    assert run_token.redeem(repo, "w1", token, script)
    run_token.consume(repo, "w1", landed={"sha": "abc"})
    _assert_pointer_per_token(repo)
    assert _on_disk(repo) >= {("spent", "w1")} and ("spent", "w1") in _pointed(repo)
    assert ("live", "w1") not in _pointed(repo) and ("claimed", "w1") not in _pointed(repo)
    token2 = _mint(repo, "w2")
    held = run_token.discard(repo, "w2")
    _assert_pointer_per_token(repo)
    assert ("live", "w2") not in _pointed(repo)
    from coordinator_core.ops.dispatch_emit import minted_run

    assert minted_run._restore_token(repo, "w2", held, None)
    _assert_pointer_per_token(repo)
    assert ("live", "w2") in _pointed(repo)
    assert token2


def test_readmit_and_restore_retired_mint_leave_a_pointer(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    token = _mint(repo, "ask-1")
    assert release_run_token._handler({"run_id": "ask-1"}, repo_root=repo)["released"] is True
    assert ("live", "ask-1") not in _pointed(repo)
    reply = restore_retired_mint._handler({"run_id": "ask-1"}, repo_root=repo)
    assert reply["ok"] is True, reply
    _assert_pointer_per_token(repo)
    assert ("live", "ask-1") in _pointed(repo)
    run_token.discard(repo, "ask-1")
    assert run_token.readmit_reviewed(repo, "ask-1", token, "scratch/warp/ask-1.workflow.mjs")
    _assert_pointer_per_token(repo)
    assert ("live", "ask-1") in _pointed(repo)


def test_a_failed_claim_leaves_no_pointer_for_a_claim_that_does_not_exist(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    token = _mint(repo, "w1")
    script = "scratch/warp/w1.workflow.mjs"
    assert run_token.redeem(repo, "w1", token, script)
    assert not run_token.redeem(repo, "w1", token, script)
    assert ("claimed", "w1") in _pointed(repo)
    run_token.consume(repo, "w1")
    assert not run_token.redeem(repo, "w1", token, script)
    assert ("claimed", "w1") not in _pointed(repo)


def test_a_record_with_no_pointer_is_found_after_a_failed_put_leaves_the_dirty_marker(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _mint(repo, "w1")
    assert _ids(run_token.live_records(repo)) == ["w1"]
    _seed_foreign(repo, 1)
    assert _ids(run_token.live_records(repo)) == ["w1"]  # written without a pointer, not seen until reconciled
    run_pointers._mark_dirty(run_pointers.pointer_path(repo))
    assert _ids(run_token.live_records(repo)) == ["foreign-0000", "w1"]


def test_a_first_read_with_nothing_missing_writes_no_pointer_file_and_still_finds_an_unpointed_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    _mint(repo, "w1")
    writes: list = []
    real = run_pointers._write_file
    monkeypatch.setattr(run_pointers, "_write_file", lambda *a: (writes.append(a), real(*a)))
    run_pointers._reconciled.clear()  # a fresh process
    assert _ids(run_token.session_records(repo, "mine")) == ["w1"]
    assert writes == []
    spent = run_token._record_home(repo) / run_token._DIR / "spent"
    spent.mkdir(exist_ok=True)
    old = {"run_id": "aged", "minted_at": time.time() - run_token.RETENTION_SECONDS - 60}
    (spent / "aged.json").write_text(json.dumps(old), encoding="utf-8")
    run_pointers._reconciled.clear()
    assert _ids(run_token.session_records(repo, "mine")) == ["w1"]
    assert writes == []
    _seed_foreign(repo, 1)
    run_pointers._reconciled.clear()
    assert _ids(run_token.live_records(repo)) == ["foreign-0000", "w1"]
    assert len(writes) == 1


def test_legacy_home_records_come_in_at_reconcile_and_keep_their_order(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _mint(repo, "r-new")
    legacy_dir = repo / ".git" / run_token._DIR
    (legacy_dir / "claimed").mkdir(parents=True)
    for run_id in ("r-legacy", "r-new"):
        record = {"run_id": run_id, "session_id": "mine", "minted_at": time.time(), "script_path": SCRIPT}
        (legacy_dir / f"{run_id}.json").write_text(json.dumps(record), encoding="utf-8")
    claimed = {"run_id": "r-legacy-claimed", "session_id": "mine", "minted_at": time.time(), "script_path": SCRIPT}
    (legacy_dir / "claimed" / "r-legacy-claimed.json").write_text(json.dumps(claimed), encoding="utf-8")
    assert _ids(run_token.live_records(repo)) == ["r-new", "r-legacy"]
    assert _ids(run_token.held_records(repo)) == ["r-new", "r-legacy", "r-legacy-claimed"]
    with CallCounter() as counter:
        assert _ids(run_token.live_records(repo)) == ["r-new", "r-legacy"]
    assert counter.counts["listings"] == 0


def test_strict_held_records_still_lists(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _mint(repo, "w1")
    run_token.live_records(repo)
    with CallCounter() as counter:
        assert _ids(run_token.held_records(repo, strict=True)) == ["w1"]
    assert counter.counts["listings"] > 0


def test_the_sweep_unlinks_expired_live_records_and_their_pointers(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _mint(repo, "old")
    _mint(repo, "new")
    old = run_token._record_path(repo, "old")
    stale = time.time() - run_token.TTL_SECONDS - 60
    os.utime(old, (stale, stale))
    assert run_token.sweep_expired_receipts(repo) == 1
    assert not old.exists()
    assert ("live", "old") not in _pointed(repo) and ("live", "new") in _pointed(repo)
    assert _ids(run_token.live_records(repo)) == ["new"]
