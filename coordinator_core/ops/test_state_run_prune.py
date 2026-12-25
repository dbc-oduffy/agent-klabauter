"""Tests for coordinator_core.ops.state_run_prune."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.distill.run_shell import SHELL_MARK
from coordinator_core.distill.warp_consumed import removal_targets, source_digest_line
from coordinator_core.ops import state_run_prune
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.state_commit_policy import PERMANENT_RUN_FILES, STATE_RUN_RETENTION_SECONDS
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process]

NOW = 2_000_000_000.0
OLD = NOW - STATE_RUN_RETENTION_SECONDS - 3600
FRESH = NOW - 3600
RUN = "ask-20261101T000001-aaaaaa"


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


def _landed(root: Path) -> str:
    """A `halted.json` body carrying landing evidence: a landed marker whose sha HEAD contains."""
    return json.dumps({"status": "landed", "sha": _git(root, "rev-parse", "HEAD").strip()})


def _harvest_log(root: Path, run: str, disposition: str = "DISTILLED") -> None:
    """Append a distillation-log row for `run`."""
    log = root / "state" / "distillation-log.md"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as fh:
        fh.write(f"## Run d1\n- state/warp/{run}/ -> {disposition}, docs/wiki/p.md (run: d1)\n")
    page = root / "docs" / "wiki" / "p.md"
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text("page\n", encoding="utf-8")
    _git(root, "add", "--", "state/distillation-log.md", "docs/wiki/p.md")
    _git(root, "commit", "-q", "-m", "harvest", "--", "state/distillation-log.md", "docs/wiki/p.md")


def _put(root: Path, run: str, rel: str, mtime: float, text: str = "x\n", read: bool = True) -> Path:
    """Write a run file; `read` also records the run as distill-read."""
    if read:
        _harvest_log(root, run)
    if rel == "requirements.md":
        text = SHELL_MARK + "\n"  # an unshelled one with no record holds the run
    path = root / RECORD_DIR_ROOT / run / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    os.utime(path, (mtime, mtime))
    return path


def _ended(root: Path, run: str, mtime: float = OLD, read: bool = True) -> None:
    _put(root, run, "halted.json", mtime, _landed(root), read=read)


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
    sha = _git(repo, "rev-parse", "HEAD:README.md").strip()
    gone = [
        _put(repo, RUN, "prompts/p.md", OLD),
        _put(repo, RUN, f"withheld-blobs/{sha}", OLD),
        _put(repo, RUN, "evicted.json", OLD, json.dumps({"README.md": {"blob": sha}})),
    ]

    out = state_run_prune.prune(repo, now=NOW)

    assert out == {"files": 3, "runs": 1}
    assert all(not p.exists() for p in gone)
    assert tracked.exists()
    assert (repo / RECORD_DIR_ROOT / RUN / "halted.json").exists()
    assert not (repo / RECORD_DIR_ROOT / RUN / "prompts").exists()


@pytest.mark.parametrize("parts", [("evicted.json", "blob"), ("evicted.json",), ("blob",)])
def test_an_aged_run_holding_unlanded_work_is_kept(repo, parts) -> None:
    _ended(repo, RUN)
    sha = "a" * 40
    held = []
    if "evicted.json" in parts:
        held.append(_put(repo, RUN, "evicted.json", OLD, json.dumps({"src/x.py": {"blob": sha}})))
    if "blob" in parts:
        held.append(_put(repo, RUN, f"withheld-blobs/{sha}", OLD))

    assert state_run_prune.prune(repo, now=NOW) == {"files": 0, "runs": 0}
    assert all(p.exists() for p in held)


def test_a_failing_clearable_check_deletes_nothing(repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import run_clearable

    def boom(root, run_ids=None):
        raise RuntimeError("check failed")

    _ended(repo, RUN)
    target = _put(repo, RUN, "prompts/p.md", OLD)
    monkeypatch.setattr(run_clearable, "clearable_runs", boom)

    assert state_run_prune.prune(repo, now=NOW) == {"files": 0, "runs": 0}
    assert target.exists()


@pytest.mark.parametrize(
    "marker",
    [
        None,
        {"status": "halted", "halted": "misaligned"},
        {"status": "landed", "run_artifacts": {"withheld": ["src/x.py"]}},
    ],
    ids=["no-ending-record", "driver-unknown", "withheld-without-blob"],
)
def test_a_run_not_clearable_and_holding_no_guarded_folder_keeps_every_file(repo, marker) -> None:
    unsafe = "ask-20261101T000050-777777"
    kept = [_put(repo, unsafe, "agent.log", OLD), _put(repo, unsafe, "stages/s1/dirt", OLD)]
    if marker is not None:
        kept.append(_put(repo, unsafe, "halted.json", OLD, json.dumps(marker)))
    _ended(repo, RUN)
    gone = _put(repo, RUN, "agent.log", OLD)

    assert state_run_prune.prune(repo, now=NOW) == {"files": 1, "runs": 1}
    assert all(p.exists() for p in kept) and not gone.exists()


def _ended_logs(repo, count: int) -> list:
    logs = []
    for i in range(count):
        run = f"ask-20261101T00006{i}-888888"
        _ended(repo, run)
        logs.append(_put(repo, run, "agent.log", OLD))
    return logs


def test_a_check_failing_after_some_answers_deletes_nothing(repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import run_clearable

    real = run_clearable.clearable_runs
    calls = []

    def second_fails(root, run_ids=None):
        calls.append(run_ids)
        if len(calls) > 1:
            raise RuntimeError("check failed")
        return real(root, run_ids)

    logs = _ended_logs(repo, 3)
    monkeypatch.setattr(state_run_prune, "CHECK_BATCH", 1)
    monkeypatch.setattr(run_clearable, "clearable_runs", second_fails)

    assert state_run_prune.prune(repo, now=NOW) == {"files": 0, "runs": 0}
    assert len(calls) == 2 and all(p.exists() for p in logs)


def test_a_run_absent_from_the_reply_is_kept(repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import run_clearable

    real = run_clearable.clearable_runs
    logs = _ended_logs(repo, 2)
    omitted = logs[0].parent.name
    monkeypatch.setattr(
        run_clearable,
        "clearable_runs",
        lambda root, run_ids=None: {n: v for n, v in real(root, run_ids).items() if n != omitted},
    )

    assert state_run_prune.prune(repo, now=NOW) == {"files": 1, "runs": 1}
    assert logs[0].exists() and not logs[1].exists()


@pytest.mark.parametrize("delay, pruned", [(0.6, 1), (2.5, 0)], ids=["cut-off", "over-budget"])
def test_a_slow_check_keeps_unanswered_runs_and_stops_asking(repo, monkeypatch, delay, pruned) -> None:
    from coordinator_core.ops.dispatch_emit import run_clearable

    real = run_clearable.clearable_runs
    calls = []

    def slow(root, run_ids=None):
        calls.append(run_ids)
        time.sleep(delay)
        return real(root, run_ids)

    logs = _ended_logs(repo, 4)
    monkeypatch.setattr(state_run_prune, "CHECK_BATCH", 1)
    monkeypatch.setattr(run_clearable, "clearable_runs", slow)

    out = state_run_prune.prune(repo, now=NOW, budget_seconds=2.0)

    assert out == {"files": pruned, "runs": pruned}
    assert len(calls) == 1
    assert sum(p.exists() for p in logs) == len(logs) - pruned


def test_held_can_be_wrapped_by_its_three_arguments(repo, monkeypatch) -> None:
    real = state_run_prune._held
    asked = []

    def wrapper(root, record_root, names):
        asked.append(names)
        return real(root, record_root, names)

    _ended(repo, RUN)
    _put(repo, RUN, "agent.log", OLD)
    monkeypatch.setattr(state_run_prune, "_held", wrapper)

    assert state_run_prune.prune(repo, now=NOW) == {"files": 1, "runs": 1}
    assert asked == [[RUN]]


def test_kept_runs_at_the_front_do_not_starve_a_clearable_run(repo) -> None:
    unsafe = "ask-20261101T000070-999999"
    kept = _put(repo, unsafe, "agent.log", OLD)
    os.utime(repo / RECORD_DIR_ROOT / unsafe, (1000, 1000))
    _ended(repo, RUN)
    gone = _put(repo, RUN, "agent.log", OLD)

    for _ in range(200):
        state_run_prune.prune(repo, now=NOW, max_dirs=1)
        if not gone.exists():
            break

    assert not gone.exists() and kept.exists()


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


def test_an_unread_terminal_run_is_kept_and_a_read_one_is_pruned(repo) -> None:
    read = "ask-20261101T000004-eeeeee"
    for run, was_read in ((RUN, False), (read, True)):
        _ended(repo, run, read=was_read)
        _put(repo, run, "run-outcome.json", OLD, "{}", read=was_read)
    kept = _put(repo, RUN, "prompts/p.md", OLD, read=False)
    gone = _put(repo, read, "prompts/p.md", OLD)

    assert state_run_prune.prune(repo, now=NOW) == {"files": 1, "runs": 1}
    assert kept.exists() and not gone.exists()


@pytest.mark.parametrize("disposition", [None, "PRESERVE", "SKIP"])
def test_a_run_ended_without_an_outcome_is_kept_until_distill_reads_it(repo, disposition) -> None:
    _ended(repo, RUN, read=False)
    target = _put(repo, RUN, "prompts/p.md", OLD, read=False)
    if disposition:
        _harvest_log(repo, RUN, disposition)

    assert state_run_prune.prune(repo, now=NOW) == {"files": 0, "runs": 0}
    assert target.exists()

    _harvest_log(repo, RUN)

    pruned = disposition != "PRESERVE"
    assert state_run_prune.prune(repo, now=NOW) == {"files": int(pruned), "runs": int(pruned)}
    assert target.exists() is not pruned


def test_a_read_run_with_no_ending_record_keeps_its_prompts(repo) -> None:
    target = _put(repo, RUN, "prompts/p.md", OLD)

    assert state_run_prune.prune(repo, now=NOW) == {"files": 0, "runs": 0}
    assert target.exists()


def test_the_full_pass_on_a_read_run_keeps_every_permanent_file(repo) -> None:
    _ended(repo, RUN)
    permanent = [_put(repo, RUN, name, OLD) for name in sorted(PERMANENT_RUN_FILES)]
    nested = _put(repo, RUN, "stages/ask.md", OLD)
    stale = _put(repo, RUN, "halted.json.pre-ruling", OLD)

    assert len(permanent) == 4
    assert state_run_prune.prune(repo, now=NOW) == {"files": 2, "runs": 1}
    assert all(p.exists() for p in permanent)
    assert not nested.exists() and not stale.exists()


def test_unread_runs_do_not_spend_the_dir_cap(repo, monkeypatch) -> None:
    monkeypatch.setattr(state_run_prune, "STATE_RUN_PRUNE_MAX_DIRS", 1)
    unread = "ask-20261101T000005-ffffff"
    _put(repo, unread, "prompts/p.md", OLD - 100, read=False)
    os.utime(repo / RECORD_DIR_ROOT / unread, (OLD - 100, OLD - 100))
    _ended(repo, RUN)
    gone = _put(repo, RUN, "prompts/p.md", OLD)

    assert state_run_prune.prune(repo, now=NOW) == {"files": 1, "runs": 1}
    assert not gone.exists()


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
    _put(repo, RUN, "halted.json", THIN_AGE, _landed(repo))
    kept = [
        _put(repo, RUN, name, THIN_AGE)
        for name in ("run.json", "requirements.md", "pm-intent.md", "ask.md", "relayed-ask.md", "run-outcome.json")
    ]
    gone = [
        _put(repo, RUN, "prompts/p.md", THIN_AGE),
        _put(repo, RUN, "agent.log", THIN_AGE),
        _put(repo, RUN, "stages/s1/dirt", THIN_AGE),
    ]

    out = state_run_prune.prune(repo, now=NOW)

    assert out == {"files": 3, "runs": 1}
    assert all(p.exists() for p in kept) and (repo / RECORD_DIR_ROOT / RUN / "halted.json").exists()
    assert all(not p.exists() for p in gone)
    assert not (repo / RECORD_DIR_ROOT / RUN / "prompts").exists()
    assert state_run_prune.prune(repo, now=NOW) == {"files": 0, "runs": 0}


def test_thinning_keeps_every_record_the_state_warp_ignore_block_reincludes(repo) -> None:
    from coordinator_core.install.runtime_ignore_apply import STATE_WARP_RECORD_FILES

    _put(repo, RUN, "halted.json", THIN_AGE, _landed(repo))
    records = [
        _put(repo, RUN, name, THIN_AGE)
        for name in STATE_WARP_RECORD_FILES
        if name not in state_run_prune._KEEP_MARKERS and name != "halted.json"
    ]
    scratch = _put(repo, RUN, "prompts/p.md", THIN_AGE)

    assert state_run_prune.prune(repo, now=NOW) == {"files": 1, "runs": 1}
    assert all(p.exists() for p in records)
    assert not scratch.exists()


def test_terminal_run_inside_thin_age_and_non_terminal_run_are_not_thinned(repo, monkeypatch) -> None:
    young = "ask-20261101T000020-111111"
    live = "ask-20261101T000021-222222"
    _put(repo, young, "halted.json", FRESH, _landed(repo))
    keep_young = _put(repo, young, "prompts/p.md", FRESH)
    keep_live = _put(repo, live, "prompts/p.md", THIN_AGE)
    monkeypatch.setattr(state_run_prune, "_live_starts", lambda r: {live: NOW - 10})

    assert state_run_prune.prune(repo, now=NOW)["files"] == 0
    assert keep_young.exists() and keep_live.exists()


def test_thinning_still_honours_the_distill_read_guard(repo) -> None:
    _put(repo, RUN, "halted.json", THIN_AGE, _landed(repo), read=False)
    _put(repo, RUN, "run-outcome.json", THIN_AGE, "{}", read=False)
    scratch = _put(repo, RUN, "prompts/p.md", THIN_AGE, read=False)

    assert state_run_prune.prune(repo, now=NOW)["files"] == 0
    assert scratch.exists()


def test_a_settled_run_does_not_spend_the_dir_cap(repo, monkeypatch) -> None:
    monkeypatch.setattr(state_run_prune, "STATE_RUN_PRUNE_MAX_DIRS", 1)
    settled = "ask-20261101T000030-333333"
    _put(repo, settled, "halted.json", THIN_AGE, _landed(repo))
    _put(repo, settled, "run.json", THIN_AGE)
    _put(repo, RUN, "halted.json", THIN_AGE, _landed(repo))
    gone = _put(repo, RUN, "prompts/p.md", THIN_AGE)
    for run in (settled, RUN):
        _put(repo, run, "run-outcome.json", THIN_AGE, "{}")
    (repo / "state").mkdir(exist_ok=True)
    (repo / "state" / "distillation-log.md").write_text(
        "".join(f"## Run d{i}\n- state/warp/{r}/ -> DISTILLED, docs/wiki/p.md (run: d{i})\n"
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


def test_a_run_folder_is_logged_before_its_first_unlink_and_a_dry_run_logs_none(repo, monkeypatch) -> None:
    _ended(repo, RUN)
    target = _put(repo, RUN, "prompts/p.md", OLD)
    log = repo / ".coordinator-local" / "deletions.jsonl"
    state_run_prune.prune(repo, now=NOW, apply=False)
    assert not log.exists()

    real, seen = os.unlink, []

    def spy(path, *a, **k):
        if Path(path) == target:
            seen.extend(json.loads(ln) for ln in log.read_text(encoding="utf-8").splitlines())
        return real(path, *a, **k)

    monkeypatch.setattr(os, "unlink", spy)
    state_run_prune.prune(repo, now=NOW)
    assert [(r["path"], r["deleter"], r["event"]) for r in seen] == [
        (f"{RECORD_DIR_ROOT}/{RUN}", "state_run_prune", "deleting")
    ]
    assert seen[0]["bytes"] == 2


def test_the_record_outlives_pruning_until_requirements_is_shelled(repo) -> None:
    _ended(repo, RUN)
    run_dir = repo / RECORD_DIR_ROOT / RUN
    record = _put(repo, RUN, "distill-record.md", OLD)
    requirements = run_dir / "requirements.md"
    requirements.write_text("## R1 (pm)\n> words\n", encoding="utf-8")
    os.utime(requirements, (OLD, OLD))
    digest = source_digest_line(run_dir)
    record.write_text(digest + "\n", encoding="utf-8")
    os.utime(record, (OLD, OLD))
    scratch = _put(repo, RUN, "prompts/p.md", OLD)

    assert record not in removal_targets(run_dir)
    state_run_prune.prune(repo, now=NOW)
    assert not scratch.exists()
    assert record.exists()

    requirements.write_text(SHELL_MARK + "\n", encoding="utf-8")
    assert record in removal_targets(run_dir)


_KEPT_ID = "ask-20261101T000001-keptaa"
_GONE_ID = "ask-20261101T000001-goneaa"


def _run_list(root, monkeypatch, body=None) -> None:
    home = root.parent / (root.name + "-home")
    home.mkdir(exist_ok=True)
    for name in ("HOME", "USERPROFILE", "CLAUDE_HOME", "COORDINATOR_SETTINGS_HOME", "TEMP", "TMP"):
        monkeypatch.setenv(name, str(home))
    target = root / ".coordinator-local" / "kept-runs.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text('{"runs": ["keptaa", "nomatch-zz"]}' if body is None else body, encoding="utf-8")


def test_a_listed_run_keeps_every_byte_and_its_twin_goes(repo, monkeypatch) -> None:
    for run in (_KEPT_ID, _GONE_ID):
        _ended(repo, run)
        _put(repo, run, "prompts/p.md", OLD)
    _run_list(repo, monkeypatch)
    before = {p: p.read_bytes() for p in (repo / RECORD_DIR_ROOT / _KEPT_ID).rglob("*") if p.is_file()}

    out = state_run_prune.prune(repo, now=NOW)

    assert {p: p.read_bytes() for p in before} == before
    assert not (repo / RECORD_DIR_ROOT / _GONE_ID / "prompts" / "p.md").exists()
    assert out["runs"] == 1 and out["kept_runs_unmatched"] == ["nomatch-zz"]


def test_a_malformed_run_list_keeps_everything(repo, monkeypatch) -> None:
    _ended(repo, _GONE_ID)
    gone = _put(repo, _GONE_ID, "prompts/p.md", OLD)
    _run_list(repo, monkeypatch, "{")
    assert state_run_prune.prune(repo, now=NOW)["files"] == 0
    assert gone.exists()
