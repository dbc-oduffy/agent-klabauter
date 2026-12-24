"""The background close writes one plan-completion ledger row per plan it flips, in its own close commit."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import coordinator_core
from coordinator_core import plan_completion_ledger as led
from coordinator_core.git.commit import CommitRefused
from coordinator_core.ops.ceremony import close_background as cb
from coordinator_core.ops.ceremony import wiki_candidates as wc
from coordinator_core.ops.ceremony.tests.test_close_background_land_run_legs import (
    BATON,
    PLAN,
    RUN,
    _build,
    _commit,
    _ctx,
    _fake_mint,
    _flip_ctx,
    _git,
    _job,
    _write,
)
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SECOND = "docs/plans/2026-08-28-second.md"


def _ledger_at_head(root: Path) -> list:
    return [json.loads(line) for line in _git(root, "show", f"HEAD:{led.LEDGER}").splitlines()]


def _commits_since(root: Path, base: str) -> list:
    return _git(root, "log", "--format=%s", f"{base}..HEAD").splitlines()


def _set_status(root: Path, rel: str, old: str, new: str, extra: str = "") -> None:
    path = root / rel
    text = path.read_text(encoding="utf-8")
    assert f"status: {old}\n" in text
    path.write_text(text.replace(f"status: {old}\n", f"status: {new}\n{extra}", 1), encoding="utf-8")


def _assert_row(root: Path, row: dict, plan: str, status: str, sha: str) -> None:
    assert (row["plan"], row["status"], row["completing_sha"]) == (plan, status, sha)
    assert row["plan_blob"] == _git(root, "rev-parse", f"HEAD:{plan}")


def test_implemented_flip_lands_its_row_in_the_one_close_commit(tmp_path):
    root = tmp_path / "repo"
    sha = _build(root)
    _fake_mint(root / PLAN, root)
    ctx = _flip_ctx(root, sha)
    assert cb._plan_flip(ctx).status == "ran"

    result = cb._close_commit(ctx)

    assert result.status == "ran", result
    (subject,) = _commits_since(root, sha)
    assert subject.startswith("close: ")
    (row,) = _ledger_at_head(root)
    _assert_row(root, row, PLAN, "implemented", sha)


def test_plan_landed_after_a_wiring_refusal_gets_a_row(tmp_path):
    root = tmp_path / "repo"
    sha = _build(root)
    _fake_mint(root / PLAN, root)
    _set_status(root, PLAN, "approved", "executing", "wiring:\n  - id: suite\n    status: not_built\n")
    ctx = _flip_ctx(root, sha)
    assert "stamped landed" in cb._plan_flip(ctx).detail

    assert cb._close_commit(ctx).status == "ran"

    (row,) = _ledger_at_head(root)
    _assert_row(root, row, PLAN, "landed", sha)


def test_plan_landed_through_the_coded_stamp_gets_a_row(tmp_path):
    root = tmp_path / "repo"
    sha = _build(root, spine=True, goal=False)
    ctx = _flip_ctx(root, sha, inputs={"credited_rows": ["C1", "C2"]})
    assert cb._coded_stamp(ctx).status == "ran"

    assert cb._close_commit(ctx).status == "ran"

    (row,) = _ledger_at_head(root)
    _assert_row(root, row, PLAN, "landed", sha)
    assert row["writes"] == ["src/a.py", "src/b.py"]


def test_two_plans_completed_in_one_close_get_two_rows_in_one_commit(tmp_path):
    root = tmp_path / "repo"
    sha = _build(root)
    _write(root, SECOND, "---\nstatus: executing\n---\n\n# second\n")
    base = _commit(root, "second", SECOND)
    _set_status(root, PLAN, "approved", "implemented")
    _set_status(root, SECOND, "executing", "closed")
    ctx = _flip_ctx(root, sha)
    cb._note_written(ctx, PLAN, SECOND)

    assert cb._close_commit(ctx).status == "ran"

    assert len(_commits_since(root, base)) == 1
    assert [(r["plan"], r["status"]) for r in _ledger_at_head(root)] == [(PLAN, "implemented"), (SECOND, "closed")]


def test_only_a_newly_completed_plan_gets_a_row(tmp_path):
    root = tmp_path / "repo"
    sha = _build(root)
    _write(root, SECOND, "---\nstatus: landed\n---\n\n# second\n")
    _commit(root, "second", SECOND)
    _write(root, SECOND, "---\nstatus: landed\n---\n\n# second, edited\n")
    _set_status(root, PLAN, "approved", "executing")
    _set_status(root, BATON, "open", "closed")
    ctx = _flip_ctx(root, sha)
    cb._note_written(ctx, PLAN, SECOND, BATON)

    assert cb._close_commit(ctx).status == "ran"

    assert not (root / led.LEDGER).exists()


def test_a_failed_append_still_lands_the_plan_and_fails_the_leg(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    sha = _build(root)
    _fake_mint(root / PLAN, root)

    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(led, "append_row", boom)
    _job(root, sha, ("plan-reconciliation", "close-commit"))

    outcome = cb.run_background(_ctx(root))["close-commit"]

    assert outcome.status == "failed" and PLAN in outcome.detail, outcome
    assert "status: implemented" in _git(root, "show", f"HEAD:{PLAN}")


def test_a_missing_terminal_sha_is_a_failed_leg(tmp_path):
    root = tmp_path / "repo"
    _build(root)
    _set_status(root, PLAN, "approved", "implemented")
    ctx = _ctx(root, record={"plan_rel": PLAN})
    cb._note_written(ctx, PLAN)

    outcome = cb._close_commit(ctx)

    assert outcome.status == "failed" and PLAN in outcome.detail
    assert not (root / led.LEDGER).exists()


def test_a_close_commit_retried_after_a_failure_appends_one_row(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    sha = _build(root)
    _set_status(root, PLAN, "approved", "implemented")
    ctx = _flip_ctx(root, sha)
    cb._note_written(ctx, PLAN)
    import coordinator_core.git.commit as commit_mod

    real = commit_mod.commit_paths
    calls = []

    def once(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise CommitRefused("refused once")
        return real(*args, **kwargs)

    monkeypatch.setattr(commit_mod, "commit_paths", once)

    assert cb._close_commit(ctx).status == "failed"
    assert cb._close_commit(ctx).status == "ran"
    assert len(_ledger_at_head(root)) == 1


def test_a_differently_staged_ledger_fails_the_leg(tmp_path):
    root = tmp_path / "repo"
    sha = _build(root)
    _write(root, led.LEDGER, "{}\n")
    _git(root, "add", led.LEDGER)
    _set_status(root, PLAN, "approved", "implemented")
    ctx = _flip_ctx(root, sha)
    cb._note_written(ctx, PLAN)

    outcome = cb._close_commit(ctx)

    assert outcome.status == "failed" and led.LEDGER in outcome.detail, outcome


def test_the_detached_job_makes_one_close_commit_holding_plan_and_row(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    sha = _build(root, spine=True)
    path = root / PLAN
    path.write_text(
        path.read_text(encoding="utf-8").replace("disposition: open", "disposition: voided"), encoding="utf-8"
    )
    _fake_mint(path, root)
    _write(root, "archive/.keep", "")  # the subprocess reads the real onboarding predicate
    base = _commit(root, "stamped", PLAN, "archive/.keep")
    _job(root, sha, ("plan-reconciliation", "close-commit"))
    engine = Path(coordinator_core.__file__).resolve().parents[1]

    done = subprocess.run(
        [sys.executable, str(Path(cb.__file__).resolve()), RUN, "--root", str(root)],
        cwd=str(root), env={**os.environ, "PYTHONPATH": str(engine)},
        capture_output=True, text=True, timeout=60, **no_console_creationflags(),
    )

    assert done.returncode == 0, done.stderr
    (subject,) = _commits_since(root, base)
    assert subject.startswith("close: "), subject
    committed = set(_git(root, "show", "--name-only", "--format=", "HEAD").splitlines())
    assert {PLAN, led.LEDGER} <= committed
    (row,) = _ledger_at_head(root)
    _assert_row(root, row, PLAN, "implemented", sha)

    _write(root, "docs/wiki/a.md", "# a\n\nSee `src/a.py`.\n")
    monkeypatch.setenv("MACHINE_LOCAL_PATHS_UPDATE_DOCS_WORKLIST_CACHE", str(tmp_path / "cache"))
    pages = wc.wiki_candidates(root)["pages"]
    assert [pl["path"] for pg in pages for pl in pg["plans"]] == [PLAN]
