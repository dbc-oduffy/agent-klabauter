"""Tests for warp.consumed_cleanup: refuses non-terminal/unconsumed runs, removes consumed ones."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path

import pytest

from coordinator_core.distill.run_shell import is_shell
from coordinator_core.distill.warp_record import RECORD_FILE, build_record
from coordinator_core.git.commit import CommitRefused
from coordinator_core.ops import distill_apply_disposal
from coordinator_core.ops import warp_consumed_cleanup as wcc
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_OUTCOME_FILE, RUN_STAGE_FILE
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.testing.links import link_dir

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

LOG = "state/distillation-log.md"
PAGE = "docs/wiki/p.md"


def _git(*args: str, cwd: Path) -> str:
    result = git_setup.run(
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
        (d / RUN_STAGE_FILE).write_text(json.dumps({"stage": "landed"}), encoding="utf-8")
    if halted is not None:
        (d / "halted.json").write_text(json.dumps({"halted": halted}), encoding="utf-8")
    elif terminal:
        # A halt record would void the outcome here; a journal whose edit is at HEAD does not.
        edit = {"path": "README.md", "kind": "write", "old": "", "new": "root\n"}
        (d / "own-edits.jsonl").write_text(json.dumps(edit) + "\n", encoding="utf-8")


def _record(root: Path, name: str) -> None:
    (root / "state/warp" / name / RECORD_FILE).write_text(build_record(root, name), encoding="utf-8")


def _log(rows: list[tuple[str, str]]) -> str:
    lines = ["## Run r1"]
    lines += [f"- {path} -> {disp}, {PAGE} (run: r1)" for path, disp in rows]
    return "\n".join(lines) + "\n"


def _build(tmp_path: Path, log_rows: list[tuple[str, str]]) -> str:
    """Repo with tracked runs: consumed-tracked, unlogged, live, preserved, parked; an untracked
    consumed run. Returns the harvest sha (a commit touching the canonical log)."""
    _git("init", "-q", "-b", "main", cwd=tmp_path)
    _git("config", "user.email", "t@example.com", cwd=tmp_path)
    _git("config", "user.name", "T", cwd=tmp_path)
    _git("config", "core.autocrlf", "false", cwd=tmp_path)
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
    (tmp_path / PAGE).parent.mkdir(parents=True)
    (tmp_path / PAGE).write_text("page\n", encoding="utf-8")
    _git("add", "--", "state/warp", LOG, PAGE, cwd=tmp_path)
    _git("commit", "-q", "-m", "harvest", cwd=tmp_path)
    harvest = _git("rev-parse", "HEAD", cwd=tmp_path)
    _mkrun(tmp_path, "ask-untracked")
    return harvest


_ROWS = [
    ("state/warp/ask-consumed/", "DISTILLED"),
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
    assert out["removed_paths"] == ["state/warp/ask-consumed/own-edits.jsonl",
                                    "state/warp/ask-consumed/run-outcome.json",
                                    "state/warp/ask-consumed/run-stage.json",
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
            (tmp_path / "state/warp" / run / name).write_text("x\n", encoding="utf-8", newline="\n")
        _record(tmp_path, run)
    tracked = [f"state/warp/ask-consumed/{n}" for n in permanent]
    _git("add", "--", *tracked, "state/warp/ask-untracked/requirements.md", cwd=tmp_path)
    _git("commit", "-q", "-m", "permanent", cwd=tmp_path)
    (tmp_path / "state/warp/ask-consumed/loose.txt").write_text("x", encoding="utf-8")

    out = _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=False, harvest_committed_sha=harvest))
    assert out["failed"] == []
    assert out["shelled"] == ["ask-consumed", "ask-untracked"]
    assert out["removed_tracked"] == ["ask-consumed"]
    assert out["removed_untracked"] == ["ask-untracked"]
    for run in ("ask-consumed", "ask-untracked"):
        run_dir = tmp_path / "state/warp" / run
        assert sorted(p.name for p in run_dir.iterdir()) == permanent
        assert is_shell((run_dir / "requirements.md").read_bytes())
        for name in permanent[:3]:
            assert (run_dir / name).read_bytes() == b"x\n"
    assert _git("ls-files", "state/warp/ask-consumed", cwd=tmp_path).split() == tracked
    assert _git("status", "--porcelain", "--", "state/records", *tracked, cwd=tmp_path) == ""

    head = _git("rev-parse", "HEAD", cwd=tmp_path)
    again = _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=False, harvest_committed_sha=harvest))
    assert again["already_deleted"] == ["ask-consumed", "ask-untracked"]
    assert again["removable"] == []
    assert _git("rev-parse", "HEAD", cwd=tmp_path) == head


def _commit_requirements(root: Path, run: str = "ask-consumed") -> Path:
    path = root / "state/warp" / run / "requirements.md"
    path.write_text("## R1 (pm)\n> words\n", encoding="utf-8")
    _git("add", "--", f"state/warp/{run}/requirements.md", cwd=root)
    _git("commit", "-q", "-m", "requirements", cwd=root)
    _record(root, run)
    return path


def test_uncommitted_requirements_keeps_the_whole_run_and_dry_run_writes_nothing(tmp_path: Path) -> None:
    harvest = _build(tmp_path, _ROWS)
    req = _commit_requirements(tmp_path)
    dry = _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=True))
    assert dry["would_shell"] == ["ask-consumed"]
    assert not (tmp_path / "state/records").exists()
    assert req.read_bytes().startswith(b"## R1")

    req.write_text("changed\n", encoding="utf-8")
    _record(tmp_path, "ask-consumed")
    out = _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=False, harvest_committed_sha=harvest))
    assert {"run": "ask-consumed", "reason": "requirements-uncommitted"} in out["kept"]
    assert out["shelled"] == [] and out["removed_tracked"] == []
    assert req.read_text(encoding="utf-8") == "changed\n"
    assert (tmp_path / "state/warp/ask-consumed/spine.md").exists()


def test_refused_commit_restores_shell_and_index_and_deletes_nothing_untracked(tmp_path: Path) -> None:
    harvest = _build(tmp_path, _ROWS)
    req = _commit_requirements(tmp_path)
    before = req.read_bytes()
    loose = tmp_path / "state/warp/ask-consumed/loose.txt"
    loose.write_text("record\n", encoding="utf-8")
    with open(tmp_path / ".git/index.lock", "wb"):  # held open: an unheld ownerless lock is reclaimed
        out = _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=False, harvest_committed_sha=harvest))

    assert out["failed"]
    assert out["shelled"] == [] and out["index_paths"] == [] and out["removed_paths"] == []
    assert out["removed_tracked"] == [] and out["removed_untracked"] == []
    assert req.read_bytes() == before
    assert loose.exists() and (tmp_path / "state/warp/ask-untracked/spine.md").exists()
    assert (tmp_path / "state/warp/ask-consumed/spine.md").exists()
    assert not list((tmp_path / "state/records").rglob("*.md"))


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
    (tmp_path / "state/warp/ask-untracked" / RUN_STAGE_FILE).unlink()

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
    real = wcc._write_chunk_records

    def swap(*args):
        written = real(*args)
        run_dir.rename(outside)
        link_dir(run_dir, outside)
        return written

    monkeypatch.setattr(wcc, "_write_chunk_records", swap)
    out = _run(wcc.cleanup_consumed_runs(repo, dry_run=False, harvest_committed_sha=harvest))

    assert (outside / "spine.md").exists()
    assert {"path": "state/warp/ask-untracked", "reason": "link-or-outside-repo"} in out["failed"]
    assert {"path": "state/warp/ask-consumed/", "reason": "chunk-abandoned"} in out["failed"]
    assert (repo / "state/warp/ask-consumed/spine.md").exists()
    assert _rows(repo) == []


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


def _rows(root: Path) -> list[dict]:
    log = root / ".coordinator-local" / "deletions.jsonl"
    return [json.loads(ln) for ln in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []


def test_rows_precede_each_deletion_and_a_dry_run_logs_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops import cruft_sweep, distill_apply_disposal
    from coordinator_core.ops.distill_apply_disposal import _cleanup_consumed_warp_runs

    harvest = _build(tmp_path, _ROWS)
    _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=True))
    assert _rows(tmp_path) == []

    batch, commit = cruft_sweep._delete_paths_batch, distill_apply_disposal._delete_tracked_and_append_log
    at_batch, at_commit = [], []

    def spy_batch(targets, **kw):
        at_batch.append({r["path"] for r in _rows(tmp_path)})
        return batch(targets, **kw)

    async def spy_commit(*args, **kw):
        at_commit.append({r["path"] for r in _rows(tmp_path)})
        return await commit(*args, **kw)

    monkeypatch.setattr(cruft_sweep, "_delete_paths_batch", spy_batch)
    monkeypatch.setattr(distill_apply_disposal, "_delete_tracked_and_append_log", spy_commit)
    _run(_cleanup_consumed_warp_runs(tmp_path, harvest))
    assert "state/warp/ask-untracked" in at_batch[0]
    assert "state/warp/ask-consumed/spine.md" in at_commit[0]
    rows = _rows(tmp_path)
    assert {r["trigger"] for r in rows} == {"distill.apply_disposal"}
    assert {r["event"] for r in rows} == {"deleting"}
    tracked = next(r for r in rows if r["path"] == "state/warp/ask-consumed/spine.md")
    assert tracked["tracked"] == ["state/warp/ask-consumed/spine.md"]


def test_a_refused_commit_logs_a_failed_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harvest = _build(tmp_path, _ROWS)

    def refuse(*_args, **_kwargs):
        raise CommitRefused("refused")

    monkeypatch.setattr(distill_apply_disposal, "commit_paths", refuse)
    _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=False, harvest_committed_sha=harvest))
    failed = {r["path"] for r in _rows(tmp_path) if r["event"] == "failed"}
    assert "state/warp/ask-consumed/spine.md" in failed
    assert (tmp_path / "state/warp/ask-consumed/spine.md").is_file()


def _reason(out: dict, run: str = "ask-consumed") -> str:
    return {k["run"]: k["reason"] for k in out["kept"]}.get(run, "")


def _dry(root: Path) -> dict:
    return _run(wcc.cleanup_consumed_runs(root, dry_run=True))


def test_only_a_record_or_run_dir_row_consumes_and_preserve_wins(tmp_path: Path) -> None:
    _build(tmp_path, [("state/warp/ask-consumed/spine.md", "DISTILLED"),
                      ("state/warp/ask-untracked/distill-record.md", "DISTILLED"),
                      ("state/warp/ask-untracked/notes.jsonl", "PRESERVE")])
    out = _dry(tmp_path)
    assert out["removable"] == []
    assert _reason(out) == "not-consumed" and _reason(out, "ask-untracked") == "preserved"


def test_revision_after_the_record_keeps_the_run(tmp_path: Path) -> None:
    harvest = _build(tmp_path, _ROWS)
    req = _commit_requirements(tmp_path)
    assert "ask-consumed" in _dry(tmp_path)["removable"]
    req.write_text(req.read_text(encoding="utf-8") + "\n## R2 (revision@t)\n> late\n", encoding="utf-8")
    _git("commit", "-q", "-m", "revision", "--", "state/warp/ask-consumed/requirements.md", cwd=tmp_path)
    out = _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=False, harvest_committed_sha=harvest))
    assert _reason(out) == "record-stale"
    assert "late" in req.read_text(encoding="utf-8")


def test_uncommitted_log_row_does_not_consume(tmp_path: Path) -> None:
    _build(tmp_path, _ROWS)
    with open(tmp_path / LOG, "a", encoding="utf-8") as fh:
        fh.write(f"- state/warp/ask-unlogged/ -> EPHEMERAL, x (run: r1)\n")
    assert _reason(_dry(tmp_path), "ask-unlogged") == "not-consumed"


@pytest.mark.parametrize("fate", ["folded into the guide", "docs/wiki/absent.md"])
def test_distilled_row_without_an_existing_page_keeps_the_run(tmp_path: Path, fate: str) -> None:
    _build(tmp_path, [])
    (tmp_path / LOG).write_text(f"## Run r1\n- state/warp/ask-consumed/ -> DISTILLED, {fate} (run: r1)\n",
                                encoding="utf-8")
    _git("commit", "-q", "-m", "log", "--", LOG, cwd=tmp_path)
    assert _reason(_dry(tmp_path)) == "no-wiki-page"


def test_rerun_after_a_crash_before_the_commit_commits_shell_and_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harvest = _build(tmp_path, _ROWS)
    _commit_requirements(tmp_path)
    import coordinator_core.ops.distill_apply_disposal as ada

    async def crash(*_a, **_k):
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(ada, "_delete_tracked_and_append_log", crash)
        with pytest.raises(KeyboardInterrupt):
            _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=False, harvest_committed_sha=harvest))
    req = "state/warp/ask-consumed/requirements.md"
    assert is_shell((tmp_path / req).read_bytes())

    out = _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=False, harvest_committed_sha=harvest))
    assert out["failed"] == []
    assert _git("status", "--porcelain", "--", "state/records", req, cwd=tmp_path) == ""


def test_restore_removes_only_its_own_index_rows(tmp_path: Path) -> None:
    index = tmp_path / "i.md"
    index.write_bytes(b"| mine |\n| theirs |\n")
    wcc._restore({index: None}, {index: ["| mine |\n"]})
    assert index.read_bytes() == b"| theirs |\n"


def test_cleanup_reports_a_held_index_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harvest = _build(tmp_path, _ROWS)

    def held(*_a, **_k):
        raise wcc.LockTimeout("held")

    monkeypatch.setattr(wcc, "held_lock", held)
    out = _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=False, harvest_committed_sha=harvest))
    assert out["failed"] and (tmp_path / "state/warp/ask-consumed/spine.md").exists()


def test_a_wiki_page_appended_but_not_committed_keeps_the_run(tmp_path: Path) -> None:
    harvest = _build(tmp_path, _ROWS)
    req = _commit_requirements(tmp_path)
    before = req.read_bytes()
    with open(tmp_path / PAGE, "ab") as fh:
        fh.write(b"absorbed words\n")
    out = _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=False, harvest_committed_sha=harvest))
    assert _reason(out) == "wiki-page-uncommitted"
    assert req.read_bytes() == before and (tmp_path / "state/warp/ask-consumed" / RECORD_FILE).exists()


def test_a_crlf_checkout_of_a_committed_page_does_not_hold(tmp_path: Path) -> None:
    _build(tmp_path, _ROWS)
    (tmp_path / PAGE).write_bytes(b"page\r\n")
    assert "ask-consumed" in _dry(tmp_path)["removable"]


@pytest.mark.parametrize("pointer", [False, True])
def test_notes_a_successor_reads_are_kept(tmp_path: Path, pointer: bool) -> None:
    harvest = _build(tmp_path, _ROWS)
    notes = tmp_path / "state/warp/ask-consumed/notes.jsonl"
    notes.write_text('{"note": "keep me", "at": "t"}\n', encoding="utf-8")
    _record(tmp_path, "ask-consumed")
    successor = tmp_path / "state/warp/ask-next"
    successor.mkdir()
    if pointer:
        (successor / "run-outcome.json").write_text("{}", encoding="utf-8")
        (successor / "requirements.md").write_text(
            "Full text: state/warp/ask-consumed/notes.jsonl N1\n", encoding="utf-8")
    else:
        (successor / "run.json").write_text('{"supersedes": "ask-consumed"}', encoding="utf-8")
    out = _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=False, harvest_committed_sha=harvest))
    assert _reason(out) == "successor-reads-notes"
    assert notes.exists()


def test_two_cleanups_at_once_both_keep_their_index_rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harvest = _build(tmp_path, _ROWS)
    real = wcc.atomic_write_bytes

    def slow(path, data, **kw):
        if "ask-index" in str(path):
            time.sleep(0.5)
        real(path, data, **kw)

    monkeypatch.setattr(wcc, "atomic_write_bytes", slow)
    outs: list[dict] = []

    def clean(name: str) -> None:
        outs.append(_run(wcc.cleanup_consumed_runs(
            tmp_path, dry_run=False, runs=[name], harvest_committed_sha=harvest)))

    threads = [threading.Thread(target=clean, args=(n,)) for n in ("ask-consumed", "ask-untracked")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(90)
    assert [o["failed"] for o in outs] == [[], []]
    index = "".join(p.read_text(encoding="utf-8") for p in (tmp_path / "state/records").rglob("*.md"))
    assert index.count("| ask-consumed |") == 1 and index.count("| ask-untracked |") == 1


def test_requirements_changed_during_cleanup_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harvest = _build(tmp_path, _ROWS)
    req = _commit_requirements(tmp_path)
    real = wcc._wiki_for

    def edit_then_answer(*args):
        req.write_text("late edit\n", encoding="utf-8")
        return real(*args)

    monkeypatch.setattr(wcc, "_wiki_for", edit_then_answer)
    out = _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=False, harvest_committed_sha=harvest))
    assert any("changed during cleanup" in f["reason"] for f in out["failed"])
    assert req.read_text(encoding="utf-8") == "late edit\n"
    assert not list((tmp_path / "state/records").rglob("*.md"))


def test_shell_and_index_are_written_atomically(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harvest = _build(tmp_path, _ROWS)
    _commit_requirements(tmp_path)
    real, written = wcc.atomic_write_bytes, []

    def seen(path, data, **kw):
        written.append(Path(path).name)
        real(path, data, **kw)

    monkeypatch.setattr(wcc, "atomic_write_bytes", seen)
    _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=False, harvest_committed_sha=harvest))
    assert "requirements.md" in written and "unknown.md" in written


def _one_run_per_chunk(monkeypatch: pytest.MonkeyPatch, on_last_commit) -> list[list[Path]]:
    """One commit per consumed run of ``_ROWS`` (two); returns each leftover deletion's targets."""
    import coordinator_core.ops.cruft_sweep as sweep
    import coordinator_core.ops.distill_apply_disposal as ada

    real_commit, real_delete = ada._delete_tracked_and_append_log, sweep._delete_paths_batch
    commits: list[int] = []
    deletes: list[list[Path]] = []

    async def commit(*args, **kwargs):
        commits.append(1)
        if len(commits) == 2:
            on_last_commit()
        return await real_commit(*args, **kwargs)

    def delete(targets, **kwargs):
        deletes.append(list(targets))
        return real_delete(targets, **kwargs)

    monkeypatch.setattr(wcc, "_PATHSPEC_BYTES_PER_COMMIT", 1)
    monkeypatch.setattr(ada, "_delete_tracked_and_append_log", commit)
    monkeypatch.setattr(sweep, "_delete_paths_batch", delete)
    return deletes


def test_leftovers_of_every_chunk_are_deleted_in_one_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harvest = _build(tmp_path, _ROWS)
    (tmp_path / "state/warp/ask-consumed/scratch.txt").write_text("x\n", encoding="utf-8")
    deletes = _one_run_per_chunk(monkeypatch, lambda: None)
    out = _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=False, harvest_committed_sha=harvest))
    assert len(deletes) == 1
    assert out["removed_tracked"] == ["ask-consumed"] and out["removed_untracked"] == ["ask-untracked"]
    assert out["failed"] == []
    assert not (tmp_path / "state/warp/ask-consumed").exists()
    assert not (tmp_path / "state/warp/ask-untracked").exists()


def test_a_revision_during_the_last_commit_keeps_its_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harvest = _build(tmp_path, _ROWS)
    run_dir = tmp_path / "state/warp/ask-consumed"
    (run_dir / "scratch.txt").write_text("x\n", encoding="utf-8")

    def revise() -> None:
        run_dir.mkdir(exist_ok=True)
        (run_dir / "requirements.md").write_text("late\n", encoding="utf-8")

    _one_run_per_chunk(monkeypatch, revise)
    _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=False, harvest_committed_sha=harvest))
    assert (run_dir / "requirements.md").is_file() and (run_dir / "scratch.txt").is_file()
    assert not (tmp_path / "state/warp/ask-untracked").exists()


def test_a_later_commit_raising_still_deletes_landed_leftovers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harvest = _build(tmp_path, _ROWS)
    (tmp_path / "state/warp/ask-consumed/scratch.txt").write_text("x\n", encoding="utf-8")

    def crash() -> None:
        raise RuntimeError("commit died")

    _one_run_per_chunk(monkeypatch, crash)
    with pytest.raises(RuntimeError):
        _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=False, harvest_committed_sha=harvest))
    assert not (tmp_path / "state/warp/ask-consumed").exists()
    assert (tmp_path / "state/warp/ask-untracked").is_dir()


def test_a_raising_commit_answers_each_deleting_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import coordinator_core.ops.distill_apply_disposal as ada

    harvest = _build(tmp_path, _ROWS)

    async def crash(*_a, **_k):
        raise RuntimeError("commit died")

    monkeypatch.setattr(ada, "_delete_tracked_and_append_log", crash)
    with pytest.raises(RuntimeError):
        _run(wcc.cleanup_consumed_runs(tmp_path, dry_run=False, harvest_committed_sha=harvest))
    rows = _rows(tmp_path)
    deleting = {r["path"] for r in rows if r["event"] == "deleting"}
    assert "state/warp/ask-consumed/spine.md" in deleting
    assert deleting == {r["path"] for r in rows if r["event"] == "failed"}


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


@pytest.mark.parametrize(
    "body, held",
    [('{"runs": ["sk-consumed"]}', ["ask-consumed"]), ("{", ["ask-consumed", "ask-untracked"])],
)
def test_the_run_list_keeps_listed_runs_even_when_named(tmp_path, monkeypatch, body, held):
    root = tmp_path / "repo"
    root.mkdir()
    harvest = _build(root, _ROWS)
    _run_list(root, monkeypatch, body)
    before = {p: p.read_bytes() for r in held for p in (root / "state/warp" / r).rglob("*") if p.is_file()}

    out = _run(wcc.cleanup_consumed_runs(
        root, dry_run=False, harvest_committed_sha=harvest, runs=["ask-consumed", "ask-untracked"]
    ))

    assert {p: p.read_bytes() for p in before} == before
    assert {k["run"] for k in out["refused"] if k["reason"] == "kept-by-run-list"} == set(held)
    for twin in {"ask-consumed", "ask-untracked"} - set(held):
        assert not (root / "state/warp" / twin / "spine.md").exists()
