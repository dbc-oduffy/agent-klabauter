"""Tests for coordinator_core.ops.state_run_prune."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ops import state_run_prune
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.state_commit_policy import STATE_RUN_RETENTION_SECONDS
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process]

NOW = 2_000_000_000.0
OLD = NOW - STATE_RUN_RETENTION_SECONDS - 3600
FRESH = NOW - 3600
RUN = "ask-20261101T000001-aaaaaa"


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


def _put(root: Path, run: str, rel: str, mtime: float, text: str = "x\n") -> Path:
    path = root / RECORD_DIR_ROOT / run / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    os.utime(path, (mtime, mtime))
    return path


def _ended(root: Path, run: str, mtime: float = OLD) -> None:
    _put(root, run, "halted.json", mtime, json.dumps({"status": "landed"}))


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "commit.gpgsign", "false")
    (root / "README.md").write_text("seed\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "seed")
    monkeypatch.setattr(state_run_prune, "_live_starts", lambda r: {})
    return root


def test_aged_ended_run_loses_untracked_files_and_keeps_tracked_and_cross_box(repo) -> None:
    _ended(repo, RUN)
    tracked = _put(repo, RUN, "run.json", OLD)
    _git(repo, "add", "-f", str(tracked.relative_to(repo)))
    gone = [_put(repo, RUN, "prompts/p.md", OLD), _put(repo, RUN, "withheld-blobs/ab/blob", OLD)]

    out = state_run_prune.prune(repo, now=NOW)

    assert out == {"files": 2, "runs": 1}
    assert all(not p.exists() for p in gone)
    assert tracked.exists()
    assert (repo / RECORD_DIR_ROOT / RUN / "halted.json").exists()
    assert not (repo / RECORD_DIR_ROOT / RUN / "prompts").exists()


def test_fresh_run_is_kept(repo) -> None:
    _ended(repo, RUN)
    fresh = _put(repo, RUN, "prompts/p.md", FRESH)

    assert state_run_prune.prune(repo, now=NOW)["files"] == 0
    assert fresh.exists()


def test_a_run_in_the_live_index_is_kept_even_when_old(repo, monkeypatch) -> None:
    live = "ask-20261101T000002-bbbbbb"
    old = _put(repo, live, "prompts/p.md", OLD)
    monkeypatch.setattr(state_run_prune, "_live_starts", lambda r: {live: NOW - 10})

    assert state_run_prune.prune(repo, now=NOW)["files"] == 0
    assert old.exists()


def test_a_run_with_kept_json_is_skipped(repo) -> None:
    _ended(repo, RUN)
    _put(repo, RUN, "kept.json", OLD)
    work = _put(repo, RUN, "withheld-blobs/ab/blob", OLD)

    assert state_run_prune.prune(repo, now=NOW)["files"] == 0
    assert work.exists()


def test_a_run_with_withheld_own_delta_is_skipped(repo) -> None:
    from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE

    assert state_run_prune.WITHHELD_OWN_DELTA_NAME == WITHHELD_OWN_DELTA_FILE
    _ended(repo, RUN)
    delta = _put(repo, RUN, WITHHELD_OWN_DELTA_FILE, OLD)
    work = _put(repo, RUN, "withheld-blobs/ab/blob", OLD)

    assert state_run_prune.prune(repo, now=NOW)["files"] == 0
    assert delta.exists() and work.exists()


def test_a_cited_run_is_kept_and_an_uncited_one_is_pruned(repo) -> None:
    cited = "ask-20261101T000003-dddddd"
    for run in (RUN, cited):
        _ended(repo, run)
    kept = _put(repo, cited, "prompts/p.md", OLD)
    gone = _put(repo, RUN, "prompts/p.md", OLD)
    doc = repo / "docs" / "plans" / "plan.md"
    doc.parent.mkdir(parents=True)
    doc.write_text(f"landed in {cited}\n", encoding="utf-8")

    assert state_run_prune.prune(repo, now=NOW) == {"files": 1, "runs": 1}
    assert kept.exists() and not gone.exists()


def _harvest_log(root: Path, run: str) -> None:
    log = root / "state" / "distillation-log.md"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(
        f"## Run d1\n- state/warp/{run}/run-outcome.json -> DISTILLED, harvested (run: d1)\n", encoding="utf-8"
    )


def test_an_unharvested_terminal_run_is_kept_and_a_harvested_one_is_pruned(repo) -> None:
    harvested = "ask-20261101T000004-eeeeee"
    for run in (RUN, harvested):
        _ended(repo, run)
        _put(repo, run, "run-outcome.json", OLD, "{}")
    kept = _put(repo, RUN, "prompts/p.md", OLD)
    gone = _put(repo, harvested, "prompts/p.md", OLD)
    _harvest_log(repo, harvested)

    assert state_run_prune.prune(repo, now=NOW) == {"files": 2, "runs": 1}
    assert kept.exists() and not gone.exists()


def test_an_unreadable_distillation_log_keeps_everything(repo, monkeypatch) -> None:
    _ended(repo, RUN)
    target = _put(repo, RUN, "prompts/p.md", OLD)
    (repo / "state").mkdir(exist_ok=True)
    (repo / "state" / "distillation-log.md").write_bytes(b"\xff\xfe\x00bad")

    assert state_run_prune.prune(repo, now=NOW)["files"] == 0
    assert target.exists()


def test_an_unfinished_citation_scan_keeps_everything(repo, monkeypatch) -> None:
    _ended(repo, RUN)
    target = _put(repo, RUN, "prompts/p.md", OLD)
    monkeypatch.setattr(state_run_prune, "_cited", lambda root, names: None)

    assert state_run_prune.prune(repo, now=NOW)["files"] == 0
    assert target.exists()


def test_apply_false_deletes_nothing_and_counts(repo) -> None:
    _ended(repo, RUN)
    keep = _put(repo, RUN, "prompts/p.md", OLD)

    assert state_run_prune.prune(repo, now=NOW, apply=False)["files"] == 1
    assert keep.exists()


def test_file_touched_after_scan_is_kept(repo, monkeypatch) -> None:
    _ended(repo, RUN)
    target = _put(repo, RUN, "prompts/p.md", OLD)
    real_walk = state_run_prune._walk

    def walk_then_touch(run_dir):
        got = real_walk(run_dir)
        os.utime(target, (NOW, NOW))
        return got

    monkeypatch.setattr(state_run_prune, "_walk", walk_then_touch)

    assert state_run_prune.prune(repo, now=NOW)["files"] == 0
    assert target.exists()


def test_git_failure_keeps_everything(repo, monkeypatch) -> None:
    _ended(repo, RUN)
    target = _put(repo, RUN, "prompts/p.md", OLD)
    monkeypatch.setattr(state_run_prune, "_tracked", lambda root, prefix: None)

    assert state_run_prune.prune(repo, now=NOW)["files"] == 0
    assert target.exists()


def test_missing_record_root_is_a_no_op(repo) -> None:
    assert state_run_prune.prune(repo, now=NOW) == {"files": 0, "runs": 0}


def test_dir_cap_bounds_one_pass(repo, monkeypatch) -> None:
    monkeypatch.setattr(state_run_prune, "STATE_RUN_PRUNE_MAX_DIRS", 1)
    for i in range(3):
        run = f"ask-20261101T00001{i}-cccccc"
        _ended(repo, run)
        _put(repo, run, "prompts/p.md", OLD)

    assert state_run_prune.prune(repo, now=NOW)["runs"] == 1


THIN_AGE = NOW - state_run_prune.TERMINAL_THIN_SECONDS - 3600


def test_terminal_run_past_thin_age_keeps_only_its_record(repo) -> None:
    _put(repo, RUN, "halted.json", THIN_AGE, json.dumps({"status": "landed"}))
    kept = [
        _put(repo, RUN, name, THIN_AGE)
        for name in ("run.json", "requirements.md", "pm-intent.md", "ask.md", "relayed-ask.md", "run-outcome.json")
    ]
    gone = [
        _put(repo, RUN, "prompts/p.md", THIN_AGE),
        _put(repo, RUN, "agent.log", THIN_AGE),
        _put(repo, RUN, "stages/s1/dirt", THIN_AGE),
    ]
    _harvest_log(repo, RUN)

    out = state_run_prune.prune(repo, now=NOW)

    assert out == {"files": 3, "runs": 1}
    assert all(p.exists() for p in kept) and (repo / RECORD_DIR_ROOT / RUN / "halted.json").exists()
    assert all(not p.exists() for p in gone)
    assert not (repo / RECORD_DIR_ROOT / RUN / "prompts").exists()
    assert state_run_prune.prune(repo, now=NOW) == {"files": 0, "runs": 0}


def test_thinning_keeps_every_record_the_state_warp_ignore_block_reincludes(repo) -> None:
    from coordinator_core.install.runtime_ignore_apply import STATE_WARP_RECORD_FILES

    _put(repo, RUN, "halted.json", THIN_AGE, json.dumps({"status": "landed"}))
    records = [
        _put(repo, RUN, name.replace("*", "-x.json") if name.endswith("*") else name, THIN_AGE)
        for name in STATE_WARP_RECORD_FILES
        if name not in state_run_prune._KEEP_MARKERS
    ]
    scratch = _put(repo, RUN, "prompts/p.md", THIN_AGE)
    _harvest_log(repo, RUN)

    assert state_run_prune.prune(repo, now=NOW) == {"files": 1, "runs": 1}
    assert all(p.exists() for p in records)
    assert not scratch.exists()


def test_terminal_run_inside_thin_age_and_non_terminal_run_are_not_thinned(repo, monkeypatch) -> None:
    young = "ask-20261101T000020-111111"
    live = "ask-20261101T000021-222222"
    _put(repo, young, "halted.json", FRESH, json.dumps({"status": "landed"}))
    keep_young = _put(repo, young, "prompts/p.md", FRESH)
    keep_live = _put(repo, live, "prompts/p.md", THIN_AGE)
    monkeypatch.setattr(state_run_prune, "_live_starts", lambda r: {live: NOW - 10})

    assert state_run_prune.prune(repo, now=NOW)["files"] == 0
    assert keep_young.exists() and keep_live.exists()


def test_thinning_still_honours_the_unharvested_guard(repo) -> None:
    _put(repo, RUN, "halted.json", THIN_AGE, json.dumps({"status": "landed"}))
    _put(repo, RUN, "run-outcome.json", THIN_AGE, "{}")
    scratch = _put(repo, RUN, "prompts/p.md", THIN_AGE)

    assert state_run_prune.prune(repo, now=NOW)["files"] == 0
    assert scratch.exists()


def test_a_settled_run_does_not_spend_the_dir_cap(repo, monkeypatch) -> None:
    monkeypatch.setattr(state_run_prune, "STATE_RUN_PRUNE_MAX_DIRS", 1)
    settled = "ask-20261101T000030-333333"
    _put(repo, settled, "halted.json", THIN_AGE, json.dumps({"status": "landed"}))
    _put(repo, settled, "run.json", THIN_AGE)
    _put(repo, RUN, "halted.json", THIN_AGE, json.dumps({"status": "landed"}))
    gone = _put(repo, RUN, "prompts/p.md", THIN_AGE)
    for run in (settled, RUN):
        _put(repo, run, "run-outcome.json", THIN_AGE, "{}")
    (repo / "state").mkdir(exist_ok=True)
    (repo / "state" / "distillation-log.md").write_text(
        "".join(f"## Run d{i}\n- state/warp/{r}/run-outcome.json -> DISTILLED, harvested (run: d{i})\n"
                for i, r in enumerate((settled, RUN))),
        encoding="utf-8",
    )

    assert state_run_prune.prune(repo, now=NOW) == {"files": 1, "runs": 1}
    assert not gone.exists()


def test_drain_bounds_are_the_large_ones() -> None:
    assert state_run_prune.STATE_RUN_PRUNE_MAX_DIRS >= 2000 and state_run_prune.BUDGET_SECONDS >= 30.0


def test_caller_bounds_bound_one_pass(repo) -> None:
    _ended(repo, RUN)
    target = _put(repo, RUN, "prompts/p.md", OLD)

    out = state_run_prune.prune(repo, now=NOW, max_dirs=0, budget_seconds=0.4)

    assert out == {"files": 0, "runs": 0} and target.exists()


def test_census_counts_untracked_files_bytes_and_runs_and_skips_tracked(repo) -> None:
    tracked = _put(repo, RUN, "run.json", OLD, "abc")
    _git(repo, "add", "-f", str(tracked.relative_to(repo)))
    _put(repo, RUN, "prompts/p.md", OLD, "12345")
    _put(repo, "ask-20261101T000040-555555", "x.log", OLD, "123")

    out = state_run_prune.census(repo)

    assert out == {"repo_root": str(repo), "runs": 2, "untracked_files": 2, "untracked_bytes": 8}


def test_census_of_a_missing_record_root_is_zero_and_never_raises(repo, tmp_path) -> None:
    assert state_run_prune.census(repo)["untracked_files"] == 0
    assert state_run_prune.census(tmp_path / "nope")["untracked_files"] == 0


def test_census_reports_an_error_when_git_cannot_answer(repo, monkeypatch) -> None:
    _put(repo, RUN, "a.log", OLD)
    monkeypatch.setattr(state_run_prune, "_tracked", lambda root, prefix: None)

    out = state_run_prune.census(repo)

    assert out["untracked_files"] == 0 and "error" in out


def test_file_cap_keeps_an_oversize_run_whole(repo, monkeypatch) -> None:
    monkeypatch.setattr(state_run_prune, "MAX_FILES_PER_RUN", 2)
    _ended(repo, RUN)
    kept = [_put(repo, RUN, f"prompts/p{i}.md", OLD) for i in range(3)]

    assert state_run_prune.prune(repo, now=NOW) == {"files": 0, "runs": 0}
    assert all(p.exists() for p in kept)


def test_time_budget_bounds_one_pass(repo, monkeypatch) -> None:
    monkeypatch.setattr(state_run_prune, "BUDGET_SECONDS", -1.0)
    _ended(repo, RUN)
    target = _put(repo, RUN, "prompts/p.md", OLD)

    assert state_run_prune.prune(repo, now=NOW) == {"files": 0, "runs": 0}
    assert target.exists()
