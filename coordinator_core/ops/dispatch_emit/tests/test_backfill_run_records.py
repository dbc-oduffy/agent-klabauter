"""dispatch.backfill_run_records: ended runs' untracked run dirs commit in scoped batches; a live run waits."""

from __future__ import annotations

import json
import math
import os
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import backfill_run_records as brr
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process]

ENDED = ("ask-20261128T000001-aaaaaa", "ask-20261128T000002-bbbbbb", "warp-x-20261128T000003-cccccc")
LIVE = "ask-20261128T000004-dddddd"
ORPHAN_AFTER_LIVE = "ask-20261128T000005-eeeeee"
RECORD = "state/run-evidence/e1.md"
UNPRINTED = "state/run-evidence/e2.md"


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _untracked(root: Path) -> set:
    return set(_git(root, "ls-files", "--others", "--exclude-standard").split())


def _commits(root: Path) -> int:
    return int(_git(root, "rev-list", "--count", "HEAD").strip())


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "commit.gpgsign", "false")
    _write(root, ".gitignore", ".coordinator-local/\n")
    _write(root, "README.md", "seed\n")
    _write(root, "docs/wiki/note.md", "seed\n")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "seed")
    for run in ENDED:
        _write(root, f"{RECORD_DIR_ROOT}/{run}/halted.json", json.dumps({"status": "landed"}))
        _write(root, f"{RECORD_DIR_ROOT}/{run}/prompts/p.md", f"{run}\n")
    _write(root, f"{RECORD_DIR_ROOT}/{LIVE}/prompts/p.md", "live\n")
    monkeypatch.setattr(brr, "_live_starts", lambda r: {LIVE: time.time() - 3600})
    monkeypatch.setattr(brr, "_cursor_path", lambda r: tmp_path / "engine-record" / brr.CURSOR_FILE)
    monkeypatch.setattr(
        "coordinator_core.session.claims.list_claims_by_session_checked", lambda sid, cwd=None, classes=None: ([], [])
    )
    return root


def _unrecordable(root: Path) -> set:
    """Files no commit takes: the live run's, and each ended run's nested prompt (only top-level records land)."""
    return {f"{RECORD_DIR_ROOT}/{r}/prompts/p.md" for r in (*ENDED, LIVE)}


def _drop_unrecordable_files(root: Path) -> None:
    """Leave each ended run only its allowlisted record, so a committed run owes nothing further."""
    for run in ENDED:
        (root / RECORD_DIR_ROOT / run / "prompts" / "p.md").unlink()


def test_ended_runs_commit_in_ceil_batches_and_the_live_run_stays_untracked(repo) -> None:
    before = _commits(repo)

    out = brr._handler({"repo_root": str(repo), "max_batches": 5})

    assert out["ok"] is True, out
    assert len(out["committed"]) == math.ceil(len(ENDED) / brr.BATCH_RUNS)
    assert _commits(repo) - before == len(out["committed"])
    assert sorted(r for c in out["committed"] for r in c["runs"]) == sorted(ENDED)
    assert out["remaining"] == 0
    assert out["complete"] is False
    assert _untracked(repo) == _unrecordable(repo)


def test_a_second_call_is_a_no_op_reply_and_complete(repo) -> None:
    _drop_unrecordable_files(repo)
    brr._handler({"repo_root": str(repo), "max_batches": 5})
    before = _commits(repo)

    out = brr._handler({"repo_root": str(repo), "max_batches": 5})

    assert out == {"ok": True, "committed": [], "remaining": 0, "complete": True, "unattributed": []}
    assert _commits(repo) == before


def test_complete_stays_false_while_the_scan_has_not_covered_every_run_dir(repo, monkeypatch) -> None:
    monkeypatch.setattr(brr, "WINDOW_RUNS", 1)
    monkeypatch.setattr(brr, "MAX_WINDOWS", 2)
    replies = [brr._handler({"repo_root": str(repo), "max_batches": 5}) for _ in range(4)]

    assert sorted(run for r in replies for c in r["committed"] for run in c["runs"]) == sorted(ENDED)
    assert [r["complete"] for r in replies] == [False, False, False, True]


def test_max_batches_bounds_a_call_and_reports_what_remains(repo, monkeypatch) -> None:
    _drop_unrecordable_files(repo)
    monkeypatch.setattr(brr, "BATCH_RUNS", 1)

    first = brr._handler({"repo_root": str(repo), "max_batches": 2})
    second = brr._handler({"repo_root": str(repo), "max_batches": 2})

    assert len(first["committed"]) == 2 and first["remaining"] == 1
    assert len(second["committed"]) == 1 and second["remaining"] == 0
    assert _untracked(repo) == {f"{RECORD_DIR_ROOT}/{LIVE}/prompts/p.md"}


def test_an_orphan_written_after_a_live_run_started_waits(repo) -> None:
    _write(repo, f"{RECORD_DIR_ROOT}/{ORPHAN_AFTER_LIVE}/prompts/p.md", "orphan\n")
    old = time.time() - 7200
    for run in ENDED:
        for p in (repo / RECORD_DIR_ROOT / run).rglob("*"):
            os.utime(p, (old, old))

    out = brr._handler({"repo_root": str(repo), "max_batches": 5})

    assert ORPHAN_AFTER_LIVE not in {r for c in out["committed"] for r in c["runs"]}
    assert f"{RECORD_DIR_ROOT}/{ORPHAN_AFTER_LIVE}/prompts/p.md" in _untracked(repo)


@pytest.mark.parametrize("days, holds", [(30, False), (1, True)])
def test_an_indexed_run_untouched_past_the_stale_horizon_holds_no_floor(repo, monkeypatch, days, holds) -> None:
    then = time.time() - days * 86_400
    monkeypatch.setattr(brr, "_live_starts", lambda r: {LIVE: then})
    for p in (repo / RECORD_DIR_ROOT / LIVE).rglob("*"):
        os.utime(p, (then, then))

    assert (brr._floor(repo, {LIVE: then}) == then) is holds


def test_an_old_indexed_run_with_a_fresh_file_still_holds_the_floor(repo) -> None:
    then = time.time() - 30 * 86_400

    assert brr._floor(repo, {LIVE: then}) == then


def test_an_orphan_older_than_every_live_run_is_committed(repo) -> None:
    old = time.time() - 7200
    orphan = repo / RECORD_DIR_ROOT / ORPHAN_AFTER_LIVE
    _write(repo, f"{RECORD_DIR_ROOT}/{ORPHAN_AFTER_LIVE}/kept.json", "{}\n")
    os.utime(orphan / "kept.json", (old, old))

    out = brr._handler({"repo_root": str(repo), "max_batches": 5})

    assert ORPHAN_AFTER_LIVE in {r for c in out["committed"] for r in c["runs"]}


def test_dirty_tracked_files_and_unprinted_record_writes_are_never_committed(repo) -> None:
    run = ENDED[0]
    _write(repo, f"{RECORD_DIR_ROOT}/{run}/manifest.json", json.dumps({"review_declared_paths": [RECORD, "docs/wiki/note.md"]}))
    _write(repo, RECORD, "new\n")
    _write(repo, "docs/wiki/note.md", "edited by the run\n")

    out = brr._handler({"repo_root": str(repo), "max_batches": 5})

    committed = {p for c in out["committed"] for p in c["paths"]}
    assert "docs/wiki/note.md" not in committed and RECORD not in committed
    assert RECORD in out["unattributed"]
    assert "docs/wiki/note.md" in _git(repo, "diff", "--name-only")
    assert RECORD in _untracked(repo)


def test_a_batch_is_bounded_by_files_and_an_oversized_run_rides_alone() -> None:
    sets = [("a", ["a1", "a2"]), ("b", [f"b{i}" for i in range(brr.BATCH_FILES + 1)]), ("c", ["c1"])]

    got = brr._batches(sets)

    assert [[r for r, _ in b] for b in got] == [["a"], ["b"], ["c"]]


def test_an_oversized_run_commits_in_capped_units_across_calls(repo, monkeypatch) -> None:
    monkeypatch.setattr(brr, "BATCH_FILES", 1)
    run = ENDED[0]
    for name in ("kept.json", "returns.json"):
        _write(repo, f"{RECORD_DIR_ROOT}/{run}/{name}", "{}\n")

    first = brr._handler({"repo_root": str(repo), "max_batches": 1})

    assert len(first["committed"][0]["paths"]) <= 1
    assert first["remaining"] >= 1
    while True:
        out = brr._handler({"repo_root": str(repo), "max_batches": 1})
        assert all(len(c["paths"]) <= 1 for c in out["committed"])
        if out["complete"]:
            break
    assert _untracked(repo) == _unrecordable(repo)


def test_a_max_batches_above_the_cap_is_clamped(repo, monkeypatch) -> None:
    _drop_unrecordable_files(repo)
    monkeypatch.setattr(brr, "BATCH_RUNS", 1)
    monkeypatch.setattr(brr, "MAX_BATCHES", 2)

    out = brr._handler({"repo_root": str(repo), "max_batches": 99})

    assert len(out["committed"]) == 2 and out["remaining"] == 1


def test_record_dir_resolves_once_per_run_id_within_one_call(repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import ask_contract

    seen: list = []
    real = ask_contract._record_dir

    def counting(repo_root, run_id):
        seen.append(run_id)
        return real(repo_root, run_id)

    monkeypatch.setattr(ask_contract, "_record_dir", counting)

    out = brr._handler({"repo_root": str(repo), "max_batches": 1})

    assert out["ok"] is True and out["committed"]
    assert seen
    # one memo per scope: the call scope plus one nested scope per batch
    assert max(seen.count(r) for r in set(seen)) <= 1 + len(out["committed"]), seen


def test_remaining_falls_across_consecutive_single_batch_calls(repo, monkeypatch) -> None:
    _drop_unrecordable_files(repo)
    monkeypatch.setattr(brr, "BATCH_RUNS", 1)
    monkeypatch.setattr(brr, "WINDOW_RUNS", 1)

    first = brr._handler({"repo_root": str(repo), "max_batches": 1})
    second = brr._handler({"repo_root": str(repo), "max_batches": 1})

    assert first["committed"] and second["committed"]
    assert second["remaining"] < first["remaining"]


def test_a_scan_past_the_deadline_stops_after_one_window_and_still_commits(repo, monkeypatch) -> None:
    monkeypatch.setattr(brr, "WINDOW_RUNS", 1)
    monkeypatch.setattr(brr, "BATCH_RUNS", 1)
    ticks = iter([0.0] + [brr.SCAN_DEADLINE_S + 1.0] * 50)
    monkeypatch.setattr(brr, "_now", lambda: next(ticks))
    windows: list = []
    real_ended = brr._ended

    def spy(root, run_id, starts, floor):
        windows.append(run_id)
        return real_ended(root, run_id, starts, floor)

    monkeypatch.setattr(brr, "_ended", spy)

    out = brr._handler({"repo_root": str(repo), "max_batches": 1})

    assert out["ok"] is True and len(out["committed"]) == 1
    assert len(set(windows)) == 1


def test_an_interrupted_call_resumes_without_skipping_a_run(repo, monkeypatch) -> None:
    monkeypatch.setattr(brr, "BATCH_RUNS", 1)
    from coordinator_core.ops.ceremony import commit_v2

    real = commit_v2._handler
    calls = {"n": 0}

    def flaky(params, repo_root=None):
        calls["n"] += 1
        return {"committed": False, "error": "boom"} if calls["n"] == 2 else real(params, repo_root=repo_root)

    monkeypatch.setattr(commit_v2, "_handler", flaky)

    broken = brr._handler({"repo_root": str(repo), "max_batches": 3})
    assert broken["ok"] is False and len(broken["committed"]) == 1 and broken["remaining"] == 2
    while not (out := brr._handler({"repo_root": str(repo), "max_batches": 3}))["complete"]:
        assert out["ok"] is True

    assert _untracked(repo) == _unrecordable(repo)


@pytest.mark.parametrize("max_batches", [1, 3])
def test_a_batch_held_whole_by_peer_edits_never_blocks_the_runs_behind_it(repo, monkeypatch, max_batches) -> None:
    from types import SimpleNamespace

    from coordinator_core.git import checkpoint_hunks
    from coordinator_core.ops.dispatch_emit import run_record_set as rrs

    monkeypatch.setattr(brr, "BATCH_RUNS", 1)
    shared, held_run = "docs/wiki/note.md", ENDED[0]
    real = rrs.run_record_set

    def owed(root, run_id):
        if run_id != held_run:
            return real(root, run_id)
        return SimpleNamespace(dirty_tracked=[shared], untracked=[], withheld=[], incomplete=False)

    monkeypatch.setattr(rrs, "run_record_set", owed)
    monkeypatch.setattr(checkpoint_hunks, "checkpoint_own_blobs", lambda root, rid, paths, message: ({}, list(paths)))
    _write(repo, shared, "a peer's edit\n")

    outs = [brr._handler({"repo_root": str(repo), "max_batches": max_batches}) for _ in range(3)]

    assert all(o["ok"] is True and "error" not in o and o["complete"] is False for o in outs), outs
    assert shared in outs[0]["unattributed"] and outs[0]["remaining"] >= 1
    assert {r for o in outs for c in o["committed"] for r in c["runs"]} == set(ENDED[1:])
    assert shared in _git(repo, "diff", "--name-only")


def test_a_deeply_nested_file_is_never_committed_but_the_run_record_is(repo) -> None:
    deep = "/".join(f"d{i}" for i in range(5))
    leaf = f"{RECORD_DIR_ROOT}/{ENDED[0]}/{deep}/leaf.md"
    _write(repo, leaf, "leaf\n")

    out = brr._handler({"repo_root": str(repo), "max_batches": 5})

    paths = {p for c in out["committed"] for p in c["paths"]}
    assert leaf not in paths and leaf in _untracked(repo)
    assert f"{RECORD_DIR_ROOT}/{ENDED[0]}/halted.json" in paths


def test_a_failed_listing_marks_every_run_a_hit_so_nothing_is_skipped(repo, monkeypatch) -> None:
    from coordinator_core.git import run as git_run

    class _Failed:
        returncode = 1
        stdout_bytes = b""

    monkeypatch.setattr(git_run, "run_git", lambda *a, **k: _Failed())

    assert brr._window_hits(repo, ["a", "b"]) == {"a", "b"}


def test_a_cut_listing_cannot_prove_an_orphan_inactive(repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import run_record_set as rrs

    old = time.time() - 7200
    _write(repo, f"{RECORD_DIR_ROOT}/{ORPHAN_AFTER_LIVE}/a/p.md", "o\n")
    _write(repo, f"{RECORD_DIR_ROOT}/{ORPHAN_AFTER_LIVE}/z/new.md", "peer write\n")
    os.utime(repo / RECORD_DIR_ROOT / ORPHAN_AFTER_LIVE / "a" / "p.md", (old, old))
    monkeypatch.setattr(rrs, "RUN_DIR_MAX_FILES", 1)

    out = brr._handler({"repo_root": str(repo), "max_batches": 5})

    assert ORPHAN_AFTER_LIVE not in {r for c in out["committed"] for r in c["runs"]}
    assert f"{RECORD_DIR_ROOT}/{ORPHAN_AFTER_LIVE}/z/new.md" in _untracked(repo)


def test_a_run_going_live_before_its_batch_commits_is_dropped(repo, monkeypatch) -> None:
    calls = {"n": 0}
    real = brr._live_starts

    def late(root):
        calls["n"] += 1
        got = dict(real(root))
        if calls["n"] > 1:
            got[ENDED[0]] = time.time()
        return got

    monkeypatch.setattr(brr, "_terminal", lambda r, rid: False if rid == ENDED[0] and calls["n"] > 1 else rid in ENDED)
    monkeypatch.setattr(brr, "_live_starts", late)

    out = brr._handler({"repo_root": str(repo), "max_batches": 5})

    assert ENDED[0] not in {r for c in out["committed"] for r in c["runs"]}
    assert f"{RECORD_DIR_ROOT}/{ENDED[0]}/prompts/p.md" in _untracked(repo)


def test_a_dirty_tracked_record_the_run_printed_lands_its_own_hunks(repo) -> None:
    run = ENDED[0]
    seed = _git(repo, "rev-parse", "HEAD:docs/wiki/note.md").strip()
    _write(
        repo, f"{RECORD_DIR_ROOT}/{run}/manifest.json",
        json.dumps({"review_declared_paths": ["docs/wiki/note.md"], "write_baseline": {"docs/wiki/note.md": seed}}),
    )
    _write(repo, "docs/wiki/note.md", "edited by the run\n")
    sha =_git(repo, "hash-object", "-w", "docs/wiki/note.md").strip()
    _write(repo, f"{RECORD_DIR_ROOT}/{run}/write_prints.json", json.dumps({"docs/wiki/note.md": sha}))

    out = brr._handler({"repo_root": str(repo), "max_batches": 5})

    assert "docs/wiki/note.md" in {p for c in out["committed"] for p in c["paths"]}, out["unattributed"]
    assert "docs/wiki/note.md" not in _git(repo, "diff", "--name-only")


def test_a_missing_repo_root_and_a_bad_max_batches_are_refused(repo) -> None:
    assert brr._handler({})["ok"] is False
    assert brr._handler({"repo_root": str(repo), "max_batches": 0})["ok"] is False
    assert brr._handler({"repo_root": str(repo.parent)})["ok"] is False


def test_a_dry_run_names_the_batch_and_commits_nothing(repo) -> None:
    before, owed = _commits(repo), _untracked(repo)
    dry = brr._handler({"repo_root": str(repo), "max_batches": 5, "dry_run": True})
    assert dry["ok"] is True and dry["dry_run"] is True and dry["committed"] == []
    assert {r for b in dry["would_commit"] for r in b["runs"]} == set(ENDED)
    assert _commits(repo) == before and _untracked(repo) == owed
    assert not brr._cursor_path(repo).exists()
    real = brr._handler({"repo_root": str(repo), "max_batches": 5})
    assert {r for c in real["committed"] for r in c["runs"]} == set(ENDED)


@pytest.mark.parametrize("extra", [{"dryrun": True}, {"dry_run": "true"}])
def test_an_unknown_or_malformed_param_is_refused_before_any_commit(repo, extra) -> None:
    before = _commits(repo)
    out = brr._handler({"repo_root": str(repo), **extra})
    assert out["ok"] is False and next(iter(extra)) in out["error"]
    assert _commits(repo) == before
