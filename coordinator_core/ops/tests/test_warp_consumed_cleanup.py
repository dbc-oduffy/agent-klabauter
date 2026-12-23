"""Tests for warp.consumed_cleanup: refuses non-terminal/unconsumed runs, removes consumed ones."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import warp_consumed_cleanup as wcc
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_OUTCOME_FILE
from coordinator_core.testing.links import link_dir
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

LOG = "state/distillation-log.md"


def _git(*args: str, cwd: Path) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
        **no_console_creationflags(),
    )
    return result.stdout.strip()


def _run(coro):
    return asyncio.run(coro)


def _mkrun(root: Path, name: str, *, terminal: bool = True, halted: str | None = None) -> None:
    d = root / "state" / "warp" / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "spine.md").write_text("spine\n", encoding="utf-8")
    if terminal:
        (d / RUN_OUTCOME_FILE).write_text("{}", encoding="utf-8")
        (d / "halted.json").write_text(json.dumps({"status": "landed"}), encoding="utf-8")
    if halted is not None:
        (d / "halted.json").write_text(json.dumps({"halted": halted}), encoding="utf-8")
    elif terminal:
        # A halt record would void the outcome here; a journal whose edit is at HEAD does not.
        edit = {"path": "README.md", "kind": "write", "old": "", "new": "root\n"}
        (d / "own-edits.jsonl").write_text(json.dumps(edit) + "\n", encoding="utf-8")


def _log(rows: list[tuple[str, str]]) -> str:
    lines = ["## Run r1"]
    lines += [f"- {path} -> {disp}, fate (run: r1)" for path, disp in rows]
    return "\n".join(lines) + "\n"


def _build(tmp_path: Path, log_rows: list[tuple[str, str]]) -> str:
    """Repo with tracked runs: consumed-tracked, unlogged, live, preserved, parked; an untracked
    consumed run. Returns the harvest sha (a commit touching the canonical log)."""
    _git("init", "-q", "-b", "main", cwd=tmp_path)
    _git("config", "user.email", "t@example.com", cwd=tmp_path)
    _git("config", "user.name", "T", cwd=tmp_path)
    (tmp_path / "README.md").write_text("root\n", encoding="utf-8")
    _git("add", "--", "README.md", cwd=tmp_path)
    _git("commit", "-q", "-m", "root", cwd=tmp_path)
    _mkrun(tmp_path, "ask-consumed")
    _mkrun(tmp_path, "ask-unlogged")
    _mkrun(tmp_path, "ask-live", terminal=False)
    _mkrun(tmp_path, "ask-preserved")
    _mkrun(tmp_path, "ask-parked", halted="parked")
    (tmp_path / "state").mkdir(exist_ok=True)
    (tmp_path / LOG).write_text(_log(log_rows), encoding="utf-8")
    _git("add", "--", "state/warp", LOG, cwd=tmp_path)
    _git("commit", "-q", "-m", "harvest", cwd=tmp_path)
    harvest = _git("rev-parse", "HEAD", cwd=tmp_path)
    _mkrun(tmp_path, "ask-untracked")
    return harvest


_ROWS = [
    ("state/warp/ask-consumed/spine.md", "DISTILLED"),
    ("state/warp/ask-untracked/", "EPHEMERAL"),
    ("state/warp/ask-preserved/", "PRESERVE"),
    ("state/warp/ask-live/", "DISTILLED"),
    ("state/warp/ask-parked/", "PROMOTE"),
]


def test_dry_run_lists_consumed_and_keeps_the_rest_with_reasons(tmp_path: Path) -> None:
    _build(tmp_path, _ROWS)
    out = _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=True))
    assert out["removable"] == ["ask-consumed", "ask-untracked"]
    kept = {k["run"]: k["reason"] for k in out["kept"]}
    assert kept == {
        "ask-live": "not-terminal",
        "ask-parked": "not-terminal",
        "ask-preserved": "preserved",
        "ask-unlogged": "not-consumed",
    }
    assert (tmp_path / "state/warp/ask-consumed/spine.md").exists()


def test_explicit_run_not_terminal_or_unconsumed_is_refused_with_reason(tmp_path: Path) -> None:
    harvest = _build(tmp_path, _ROWS)
    out = _run(wcc.cleanup_consumed_runs(
        tmp_path, dry_run=False, runs=["ask-live", "ask-unlogged", "../escape"],
        harvest_committed_sha=harvest,
    ))
    assert out["removable"] == []
    assert {k["run"]: k["reason"] for k in out["refused"]} == {
        "ask-live": "not-terminal",
        "ask-unlogged": "not-consumed",
        "../escape": "invalid-run-name",
    }
    assert (tmp_path / "state/warp/ask-live").is_dir()
    assert (tmp_path / "state/warp/ask-unlogged").is_dir()


def test_act_removes_consumed_tracked_in_one_commit_and_untracked_dir(tmp_path: Path) -> None:
    harvest = _build(tmp_path, _ROWS)
    before = _git("rev-list", "--count", "HEAD", cwd=tmp_path)
    out = _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=False, harvest_committed_sha=harvest))
    assert out["removed_tracked"] == ["ask-consumed"]
    assert out["removed_untracked"] == ["ask-untracked"]
    assert out["failed"] == []
    assert out["removed_paths"] == ["state/warp/ask-consumed/halted.json",
                                    "state/warp/ask-consumed/own-edits.jsonl",
                                    "state/warp/ask-consumed/run-outcome.json",
                                    "state/warp/ask-consumed/spine.md"]
    assert not (tmp_path / "state/warp/ask-consumed").exists()
    assert not (tmp_path / "state/warp/ask-untracked").exists()
    for kept in ("ask-unlogged", "ask-live", "ask-preserved", "ask-parked"):
        assert (tmp_path / "state/warp" / kept).is_dir()
    assert int(_git("rev-list", "--count", "HEAD", cwd=tmp_path)) == int(before) + 1
    tracked = _git("ls-files", "state/warp", cwd=tmp_path)
    assert "ask-consumed" not in tracked and "ask-unlogged" in tracked


def test_second_run_is_idempotent_and_names_gone_run_already_deleted(tmp_path: Path) -> None:
    harvest = _build(tmp_path, _ROWS)
    _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=False, harvest_committed_sha=harvest))
    head = _git("rev-parse", "HEAD", cwd=tmp_path)
    again = _run(wcc.cleanup_consumed_runs(
        tmp_path, dry_run=False, runs=["ask-consumed"], harvest_committed_sha=harvest))
    assert again["already_deleted"] == ["ask-consumed"]
    assert again["removed_tracked"] == [] and again["removed_untracked"] == []
    assert _git("rev-parse", "HEAD", cwd=tmp_path) == head


def test_permanent_files_stay_on_disk_and_in_git_and_a_repeat_commits_nothing(tmp_path: Path) -> None:
    permanent = ["ask.md", "pm-intent.md", "relayed-ask.md", "requirements.md"]
    harvest = _build(tmp_path, _ROWS)
    for run in ("ask-consumed", "ask-untracked"):
        for name in permanent:
            (tmp_path / "state/warp" / run / name).write_text("x\n", encoding="utf-8")
    tracked = [f"state/warp/ask-consumed/{n}" for n in permanent]
    _git("add", "--", *tracked, cwd=tmp_path)
    _git("commit", "-q", "-m", "permanent", cwd=tmp_path)
    (tmp_path / "state/warp/ask-consumed/loose.txt").write_text("x", encoding="utf-8")

    out = _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=False, harvest_committed_sha=harvest))
    assert out["failed"] == []
    assert out["removed_tracked"] == ["ask-consumed"]
    assert out["removed_untracked"] == ["ask-untracked"]
    for run in ("ask-consumed", "ask-untracked"):
        assert sorted(p.name for p in (tmp_path / "state/warp" / run).iterdir()) == permanent
    assert _git("ls-files", "state/warp/ask-consumed", cwd=tmp_path).split() == tracked

    head = _git("rev-parse", "HEAD", cwd=tmp_path)
    again = _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=False, harvest_committed_sha=harvest))
    assert again["already_deleted"] == ["ask-consumed", "ask-untracked"]
    assert again["removable"] == []
    assert _git("rev-parse", "HEAD", cwd=tmp_path) == head


def test_non_dry_run_requires_harvest_sha_and_a_log_touching_ancestor(tmp_path: Path) -> None:
    _build(tmp_path, _ROWS)
    with pytest.raises(ValueError, match="harvest_committed_sha"):
        _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=False))
    root = _git("rev-list", "--max-parents=0", "HEAD", cwd=tmp_path)
    with pytest.raises(ValueError, match="neither"):
        _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=False, harvest_committed_sha=root))
    with pytest.raises(ValueError, match="not an ancestor"):
        _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=False, harvest_committed_sha="0" * 40))
    assert (tmp_path / "state/warp/ask-consumed").is_dir()


def test_unreadable_log_deletes_nothing(tmp_path: Path) -> None:
    harvest = _build(tmp_path, _ROWS)
    (tmp_path / LOG).write_bytes(b"\xff\xfe\x00bad")
    out = _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=False, harvest_committed_sha=harvest))
    assert out["blocked"] and "unreadable" in out["blocked"]
    assert out["removable"] == []
    assert (tmp_path / "state/warp/ask-consumed").is_dir()
    assert (tmp_path / "state/warp/ask-untracked").is_dir()


def _commit_shard(root: Path, name: str, rows: list[tuple[str, str]]) -> str:
    """Commit a shard holding `rows`; returns the shard-only commit's sha."""
    rel = f"state/distillation-log/{name}"
    (root / rel).parent.mkdir(exist_ok=True)
    (root / rel).write_text(_log(rows), encoding="utf-8")
    _git("add", "--", rel, cwd=root)
    _git("commit", "-q", "-m", name, cwd=root)
    return _git("rev-parse", "HEAD", cwd=root)


def test_runs_named_across_the_old_file_and_two_shards_are_all_removed(tmp_path: Path) -> None:
    _build(tmp_path, [("state/warp/ask-consumed/", "DISTILLED")])
    _commit_shard(tmp_path, "2026-01.md", [("state/warp/ask-unlogged/", "EPHEMERAL")])
    sha = _commit_shard(tmp_path, "2026-02.md", [("state/warp/ask-untracked/", "PROMOTE")])

    out = _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=False, harvest_committed_sha=sha))

    assert out["removable"] == ["ask-consumed", "ask-unlogged", "ask-untracked"]
    assert out["failed"] == []
    for run in out["removable"]:
        assert not (tmp_path / "state/warp" / run).exists()


def test_run_preserved_only_in_a_shard_is_kept(tmp_path: Path) -> None:
    _build(tmp_path, [])
    _commit_shard(tmp_path, "2026-01.md", [("state/warp/ask-preserved/", "PRESERVE")])

    out = _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=True))

    assert {"run": "ask-preserved", "reason": "preserved"} in out["kept"]
    assert out["removable"] == []


def test_undecodable_shard_deletes_nothing(tmp_path: Path) -> None:
    harvest = _build(tmp_path, _ROWS)
    (tmp_path / "state/distillation-log").mkdir()
    (tmp_path / "state/distillation-log/2026-01.md").write_bytes(b"\xff\xfe")

    out = _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=False, harvest_committed_sha=harvest))

    assert out["blocked"] and "unreadable" in out["blocked"]
    assert out["removable"] == []
    assert (tmp_path / "state/warp/ask-consumed").is_dir()
    assert (tmp_path / "state/warp/ask-untracked").is_dir()


def test_unreadable_index_deletes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harvest = _build(tmp_path, _ROWS)
    import coordinator_core.ops.cruft_sweep as cs

    monkeypatch.setattr(cs, "_tracked_warp_run_names", lambda _root: None)
    out = _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=False, harvest_committed_sha=harvest))
    assert out["blocked"] and "index" in out["blocked"]
    assert (tmp_path / "state/warp/ask-consumed").is_dir()
    assert (tmp_path / "state/warp/ask-untracked").is_dir()


def test_run_demoted_between_plan_and_act_is_kept(tmp_path: Path) -> None:
    harvest = _build(tmp_path, _ROWS)
    (tmp_path / "state/warp/ask-consumed" / RUN_OUTCOME_FILE).unlink()
    out = _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=False, harvest_committed_sha=harvest))
    assert "ask-consumed" not in out["removed_tracked"]
    assert (tmp_path / "state/warp/ask-consumed/spine.md").exists()


def test_a_consumed_run_holding_evicted_work_is_kept(tmp_path: Path) -> None:
    harvest = _build(tmp_path, _ROWS)
    sha = "a" * 40
    run = tmp_path / "state/warp/ask-untracked"
    (run / "evicted.json").write_text(json.dumps({"src/x.py": {"blob": sha}}), encoding="utf-8")
    (run / "withheld-blobs").mkdir()
    (run / "withheld-blobs" / sha).write_text("held\n", encoding="utf-8")

    out = _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=False, harvest_committed_sha=harvest))

    assert {"run": "ask-untracked", "reason": "holds-unlanded-work"} in out["kept"]
    assert out["removed_tracked"] == ["ask-consumed"]
    assert (run / "withheld-blobs" / sha).exists()


def test_a_consumed_run_that_has_not_ended_is_kept(tmp_path: Path) -> None:
    _build(tmp_path, _ROWS)
    (tmp_path / "state/warp/ask-untracked/halted.json").unlink()

    out = _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=True))

    assert {"run": "ask-untracked", "reason": "not-ended"} in out["kept"]
    assert out["removable"] == ["ask-consumed"]


def test_a_failing_clearable_check_deletes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import run_clearable

    harvest = _build(tmp_path, _ROWS)

    def boom(root, run_ids=None):
        raise RuntimeError("check failed")

    monkeypatch.setattr(run_clearable, "clearable_runs", boom)
    out = _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=False, harvest_committed_sha=harvest))

    assert out["blocked"] and out["removable"] == []
    assert (tmp_path / "state/warp/ask-consumed").is_dir()
    assert (tmp_path / "state/warp/ask-untracked").is_dir()


def test_handler_refuses_without_repo_root_and_runs_dry(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="repo_root is None"):
        _run(wcc._handler({"dry_run": True}, None))
    _build(tmp_path, _ROWS)
    out = _run(wcc._handler({"dry_run": True}, tmp_path / ".git"))
    assert out["removable"] == ["ask-consumed", "ask-untracked"]
    with pytest.raises(ValueError, match="list of run"):
        _run(wcc._handler({"dry_run": True, "runs": "ask-live"}, tmp_path / ".git"))


@pytest.mark.parametrize("where", ["run", "home", "nested"])
def test_a_link_or_junction_is_refused_and_named_and_nothing_outside_is_deleted(
    tmp_path: Path, where: str
) -> None:
    repo, outside = tmp_path / "repo", tmp_path / "outside"
    repo.mkdir()
    harvest = _build(repo, _ROWS)
    home = repo / "state/warp"
    if where == "home":
        home.rename(outside)
        link_dir(home, outside)
        victim, named = outside / "ask-untracked/spine.md", "state/warp"
    elif where == "run":
        (home / "ask-untracked").rename(outside)
        (outside / "ask.md").write_text("ask\n", encoding="utf-8")
        link_dir(home / "ask-untracked", outside)
        victim, named = outside / "spine.md", "state/warp/ask-untracked"
    else:
        outside.mkdir()
        (outside / "victim").write_text("v\n", encoding="utf-8")
        link_dir(home / "ask-untracked/deeper", outside)
        victim, named = outside / "victim", "state/warp/ask-untracked/deeper"

    out = _run(wcc.cleanup_consumed_runs(repo, dry_run=False, harvest_committed_sha=harvest))

    assert victim.exists()
    if where == "home":
        assert named in out["blocked"] and out["removable"] == []
    else:
        assert {"run": "ask-untracked", "reason": "link-or-outside-repo", "path": named} in out["kept"]


def test_a_run_folder_linked_after_planning_is_not_deleted_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, outside = tmp_path / "repo", tmp_path / "outside"
    repo.mkdir()
    harvest = _build(repo, _ROWS)
    run_dir = repo / "state/warp/ask-untracked"
    real = wcc._tracked_files_by_run

    def swap(*args):
        found = real(*args)
        run_dir.rename(outside)
        link_dir(run_dir, outside)
        return found

    monkeypatch.setattr(wcc, "_tracked_files_by_run", swap)
    out = _run(wcc.cleanup_consumed_runs(repo, dry_run=False, harvest_committed_sha=harvest))

    assert (outside / "spine.md").exists()
    assert {"path": "state/warp/ask-untracked", "reason": "link-or-outside-repo"} in out["failed"]
    assert out["removed_tracked"] == ["ask-consumed"]


@pytest.mark.parametrize("status, box, kept", [
    ("halted", "box-elsewhere", "foreign-box"), ("halted", None, ""), ("landed", "box-elsewhere", "")])
def test_only_an_unlanded_halt_of_another_box_is_held(tmp_path: Path, status: str, box: str | None, kept: str) -> None:
    (tmp_path / "halted.json").write_text(json.dumps({"status": status, "writer_box": box}), encoding="utf-8")
    assert (wcc._box_hold(tmp_path) or "") == kept


def test_a_finished_run_of_another_box_is_removed(tmp_path: Path) -> None:
    harvest = _build(tmp_path, _ROWS)
    (tmp_path / "state/warp/ask-untracked/run.json").write_text('{"box_id": "box-elsewhere"}', encoding="utf-8")
    out = _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=False, harvest_committed_sha=harvest))
    assert "ask-untracked" in out["removable"] and out["checks"] == ["containment", "box"]
    assert not (tmp_path / "state/warp/ask-untracked/spine.md").exists()
