"""dispatch.checkpoint_candidate: a row candidate from a retained checkout lands as a checkpoint of its own hunks only."""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import checkpoint_candidate as cc
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import run_token

_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
SESSION = "11111111-2222-4333-8444-555555555555"
RUN = "ask-20261212T000000-aaaaaa"
PLAN = "docs/plans/p.md"
SIZING = "state/sizings/s.yaml"
GATE = "pkg/gate.py"
SCORER = "pkg/scorer.py"
TEST = "pkg/tests/test_gate.py"
GATE_BASE = "".join(f"line{i}\n" for i in range(1, 21))
SCORER_BASE = "".join(f"s{i}\n" for i in range(1, 6))


def _plan(c3_disposition: str = "open") -> str:
    return (
        "# p\n\n## Tasks\n\n```yaml plan-tasks\n"
        f"- id: C3\n  title: gate\n  writes: [{GATE}, {TEST}]\n  disposition: {c3_disposition}\n"
        f"- id: C11\n  title: scorer\n  writes: [{GATE}, {SCORER}]\n  disposition: open\n```\n"
    )


def _git(cwd: Path, *args: str) -> str:
    done = git_setup.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
        env={**os.environ, **_ENV}, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return done.stdout.strip()


def _write(root: Path, rel: str, text: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="")


class Fixture:
    def __init__(self, tmp_path: Path, plan: str | None = None) -> None:
        self.main = tmp_path / "main"
        self.main.mkdir()
        _git(self.main, "init", "-q", "-b", "landing")
        _write(self.main, PLAN, plan or _plan())
        _write(self.main, GATE, GATE_BASE)
        _write(self.main, SCORER, SCORER_BASE)
        _git(self.main, "add", "-A")
        _git(self.main, "commit", "-q", "-m", "base")
        self.base = _git(self.main, "rev-parse", "HEAD")
        _write(self.main, SIZING, f"plan: {PLAN}\n")
        run_token.mint(self.main, RUN, "scratch/warp/run.workflow.mjs", session_id=SESSION, sizing_rel=SIZING)
        iso = tmp_path / "isolated"
        _git(self.main, "worktree", "add", "-q", str(iso), "-b", "iso")
        _write(iso, GATE, GATE_BASE.replace("line2\n", "line2 c3\n"))
        _write(iso, TEST, "def test_gate():\n    assert True\n")
        _git(iso, "add", "-A")
        _git(iso, "commit", "-q", "-m", "c3 candidate")
        self.candidate = _git(iso, "rev-parse", "HEAD")
        self.gate_blob = _git(iso, "rev-parse", f"HEAD:{GATE}")
        self.receipt = tmp_path / "receipt.md"
        self.receipt.write_text(f"C3 hand-off: 59 passed at {self.candidate[:12]}\n", encoding="utf-8")
        _write(self.main, GATE, GATE_BASE.replace("line19\n", "line19 c11\n"))
        _write(self.main, SCORER, SCORER_BASE.replace("s1\n", "s1 c11\n"))

    def params(self, **over: object) -> dict:
        base = {
            "run_id": RUN, "plan_path": PLAN, "rows": ["C3"], "candidate": self.candidate,
            "receipt": str(self.receipt),
        }
        return {**base, **over}

    def call(self, **over: object) -> dict:
        return cc._handler(self.params(**over), repo_root=self.main / ".git")


@pytest.fixture()
def fx(tmp_path: Path) -> Fixture:
    return Fixture(tmp_path)


def test_a_shared_file_lands_only_the_candidate_rows_hunks_and_the_other_rows_hunks_stay_in_the_worktree(fx: Fixture) -> None:
    worktree_before = {p: (fx.main / p).read_bytes() for p in (GATE, SCORER)}
    start = time.thread_time()
    out = fx.call()
    elapsed = time.thread_time() - start
    assert out["ok"] is True, out
    assert out["rows"] == ["C3"] and sorted(out["paths"]) == [GATE, TEST]
    assert _git(fx.main, "show", f"{out['commit']}:{GATE}") == GATE_BASE.replace("line2\n", "line2 c3\n").rstrip("\n")
    assert _git(fx.main, "show", f"{out['commit']}:{SCORER}") == SCORER_BASE.rstrip("\n")
    assert _git(fx.main, "diff", "--name-only", f"{out['commit']}~1", out["commit"]).splitlines() == [GATE, TEST]
    assert (fx.main / SCORER).read_bytes() == worktree_before[SCORER]
    assert (fx.main / GATE).read_text(encoding="utf-8") == (
        GATE_BASE.replace("line2\n", "line2 c3\n").replace("line19\n", "line19 c11\n")
    )
    assert _git(fx.main, "diff", "HEAD", "--numstat", "--", GATE) == f"1\t1\t{GATE}"
    assert "Checkpoint-Plan: " + PLAN in _git(fx.main, "log", "-1", "--format=%B", out["commit"])
    assert elapsed < 0.5, f"op process time {elapsed:.3f}s"


def test_an_unknown_run_refuses_naming_it(fx: Fixture) -> None:
    out = fx.call(run_id="ask-20261212T000000-ffffff")
    assert out["ok"] is False and "unknown run ask-20261212T000000-ffffff" in out["error"]


def test_a_run_of_another_plan_is_foreign(fx: Fixture) -> None:
    _write(fx.main, "docs/plans/other.md", _plan())
    out = fx.call(plan_path="docs/plans/other.md")
    assert out["ok"] is False and "foreign run" in out["error"]


def test_a_session_resolves_to_its_run_and_a_mismatched_run_id_is_foreign(fx: Fixture) -> None:
    ok = fx.call(run_id=None, session_id=SESSION)
    assert ok["ok"] is True and ok["run_id"] == RUN
    clash = fx.call(session_id="99999999-2222-4333-8444-555555555555")
    assert clash["ok"] is False


def test_a_session_with_no_live_run_refuses(fx: Fixture) -> None:
    out = fx.call(run_id=None, session_id="99999999-2222-4333-8444-555555555555")
    assert out["ok"] is False and "no single live run of session" in out["error"]


def test_a_receipt_not_naming_the_candidate_refuses(fx: Fixture) -> None:
    fx.receipt.write_text("59 passed at deadbeefcafe\n", encoding="utf-8")
    out = fx.call()
    assert out["ok"] is False and "names neither candidate" in out["error"]


def test_a_receipt_naming_a_candidate_blob_is_accepted(fx: Fixture) -> None:
    fx.receipt.write_text(f"blobs {fx.gate_blob[:10]}\n", encoding="utf-8")
    assert fx.call()["ok"] is True


def test_a_candidate_hunk_overlapping_a_foreign_worktree_hunk_refuses_naming_it(fx: Fixture) -> None:
    _write(fx.main, GATE, GATE_BASE.replace("line2\n", "line2 foreign\n"))
    before = (fx.main / GATE).read_bytes()
    out = fx.call()
    assert out["ok"] is False and GATE in out["error"] and "overlap worktree lines 2-2" in out["error"]
    assert (fx.main / GATE).read_bytes() == before
    assert _git(fx.main, "rev-parse", "HEAD") == fx.base


def test_a_refused_path_withholds_the_whole_row_tests_included(fx: Fixture) -> None:
    _write(fx.main, GATE, GATE_BASE.replace("line2\n", "line2 foreign\n"))
    out = fx.call()
    assert out["ok"] is False and "land whole or not at all" in out["error"]
    assert _git(fx.main, "rev-parse", "HEAD") == fx.base
    assert TEST not in _git(fx.main, "ls-tree", "-r", "--name-only", "HEAD").splitlines()


def test_a_closed_row_refuses_through_the_checkpoint_guard(tmp_path: Path) -> None:
    fx = Fixture(tmp_path, plan=_plan(c3_disposition="done"))
    out = fx.call()
    assert out["ok"] is False and "closed on the spine: C3" in out["error"]
    assert _git(fx.main, "rev-parse", "HEAD") == fx.base


def test_a_candidate_not_in_the_object_store_refuses(fx: Fixture) -> None:
    out = fx.call(candidate="0" * 40)
    assert out["ok"] is False and "not a non-root commit" in out["error"]


def test_a_row_the_plan_lacks_refuses(fx: Fixture) -> None:
    out = fx.call(rows=["C99"])
    assert out["ok"] is False and "no row C99" in out["error"]


def test_a_moved_head_takes_the_candidate_hunks_shifted_past_them(fx: Fixture) -> None:
    moved = GATE_BASE.replace("line10\n", "line10\nextra-a\nextra-b\n")
    saved = {p: (fx.main / p).read_text(encoding="utf-8") for p in (GATE, SCORER)}
    _write(fx.main, GATE, moved)
    _git(fx.main, "add", GATE)
    _git(fx.main, "commit", "-q", "-m", "checkpoint(wave 1): 1 row — C11")
    _write(fx.main, GATE, saved[GATE])
    out = fx.call()
    expected = moved.replace("line2\n", "line2 c3\n")
    assert out["ok"] is True, out
    assert _git(fx.main, "show", f"{out['commit']}:{GATE}") == expected.rstrip("\n")


def test_a_session_refusal_names_the_failed_condition_and_the_live_runs(fx: Fixture) -> None:
    out = fx.call(run_id=None, session_id="99999999-2222-4333-8444-555555555555")
    assert "no single live run of session" in out["error"]
    assert "run unresolved: no live run is owned by this session" in out["error"]
    assert f"candidate runs: {RUN}" in out["error"]


def test_the_unknown_run_refusals_name_the_live_run_ids(fx: Fixture) -> None:
    unknown = fx.call(run_id="ask-20261212T000000-ffffff")
    assert f"candidate runs: {RUN}" in unknown["error"]
    _write(fx.main, "docs/plans/other.md", _plan())
    foreign = fx.call(plan_path="docs/plans/other.md")
    assert "foreign run" in foreign["error"] and f"candidate runs: {RUN}" in foreign["error"]
