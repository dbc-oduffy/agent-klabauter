"""A product landing whose deadline fires at or before the commit leg with nothing committed queues a
land-resume entry; the same params then land exactly once. After the commit phase began, or past the
entry's bounds, the halt is unchanged.

Drives the real `land_run._handler` over a git repo; only `land_deadline.check` is made to raise.
"""

from __future__ import annotations

import time

import pytest

from coordinator_core.ops.dispatch_emit.tests._git_fixture import head_before_record_commits
from coordinator_core.ops.dispatch_emit import land_deadline, land_intent, land_leg_record, land_resume, land_run
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, record_dir
from coordinator_core.ops.dispatch_emit.tests.test_land_run_product import (  # noqa: F401
    RUN,
    SELF,
    _author,
    _declare,
    _dirty,
    _git,
    _land,
    _record_dir,
    _tree,
    repo,
)
from coordinator_core.warm import dispatch_fence
from pathlib import Path

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

#: script_read is retried once in the same call, so its stall must fire on both attempts.
# invariant: one overrun re-runs once (stall retry or reviewed overrun), so a halt needs two.
_FIRES = {"land_run.script_read": 2, "land_run.integrity": 1, "land_run.commit": 2}


@pytest.fixture
def queue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    qdir = tmp_path / "land-resume-queue"
    monkeypatch.setattr(land_resume, "queue_dir", lambda root=None: qdir)
    return qdir


def _stall_at(monkeypatch, leg: str, times: int) -> None:
    real, left = land_deadline.check, [times]

    def check(name) -> None:
        if name == leg and left[0] > 0:
            left[0] -= 1
            raise land_deadline.LandDeadlineExceeded(leg, [], land_deadline.BOUND_BUDGET)
        real(name)

    monkeypatch.setattr(land_deadline, "check", check)


def _prepare(repo):
    _author(repo, "src/a.py", "a = 1\n")
    _declare(repo, "src/a.py")
    listed = _record_dir(repo)
    kept = f"{RECORD_DIR_ROOT}/{RUN}/kept.json"
    (repo / kept).write_text("{}\n", encoding="utf-8", newline="\n")
    return [*listed, kept], _git(["rev-parse", "HEAD"], repo).strip()


@pytest.mark.parametrize("leg", sorted(_FIRES))
def test_a_deadline_before_the_commit_queues_and_the_resume_lands_exactly_once(repo, queue, monkeypatch: pytest.MonkeyPatch, leg) -> None:
    record, head = _prepare(repo)
    _stall_at(monkeypatch, leg, _FIRES[leg])

    halted = _land(repo)

    assert halted["refused"] == land_deadline.REFUSED and halted["leg"] == leg
    assert halted["committed"] is False
    assert halted["queued_for_resume"] is True
    entry = land_resume.load(None, RUN)
    assert entry is not None and entry["last_leg"] == leg and entry["attempts"] == 1
    assert _git(["rev-parse", "HEAD"], repo).strip() == head
    legs_file = record_dir(repo, RUN) / land_leg_record.FILE_NAME
    assert '"outcome": "land-deadline"' in legs_file.read_text(encoding="utf-8")

    resumed = _land(repo)

    assert resumed["committed"] is True, resumed
    landed = head_before_record_commits(repo)
    assert _git(["rev-parse", f"{landed}~1"], repo).strip() == head
    assert _tree(repo, landed) == sorted(["src/a.py", *record])
    assert _git(["rev-list", "--count", f"{head}..{landed}"], repo).strip() == "1"
    assert '"outcome": "landed"' in legs_file.read_text(encoding="utf-8")
    assert not [p for p in _dirty(repo) if "receipt" in p]


def test_a_deadline_after_the_commit_phase_began_enqueues_nothing(repo, queue, monkeypatch: pytest.MonkeyPatch) -> None:
    def committing(mode, root, repo_root, params):
        land_intent._held = (None, "k", {"phase": land_intent.PHASE_COMMITTING})
        raise land_deadline.LandDeadlineExceeded("land_run.commit", [], land_deadline.BOUND_BUDGET)

    monkeypatch.setattr(land_run, "_dispatch_mode", committing)
    monkeypatch.setattr(land_intent, "_held", None)
    monkeypatch.setattr(dispatch_fence, "_holder", ("claims", "k"))

    out = _land(repo)

    assert out["refused"] == land_deadline.REFUSED
    assert "queued_for_resume" not in out
    assert land_resume.load(None, RUN) is None


def test_an_unreadable_entry_halts_as_before(repo, queue, monkeypatch: pytest.MonkeyPatch) -> None:
    _prepare(repo)
    assert land_resume.enqueue(None, RUN, {"run_id": RUN}, "land_run.commit")
    entry = land_resume.load(None, RUN)
    entry["attempts"] = "unreadable"
    land_resume._write(land_resume._path(None, RUN, land_resume.PENDING_SUFFIX), entry)
    monkeypatch.setattr(land_resume, "enqueue", lambda *a, **k: True)
    _stall_at(monkeypatch, "land_run.commit", 2)

    out = _land(repo)

    assert out["refused"] == land_deadline.REFUSED and out["leg"] == "land_run.commit"
    assert "queued_for_resume" not in out


def test_an_old_many_attempt_entry_stays_queued(repo, queue, monkeypatch: pytest.MonkeyPatch) -> None:
    _prepare(repo)
    for _ in range(9):
        assert land_resume.enqueue(None, RUN, {"run_id": RUN}, "land_run.commit")
    entry = land_resume.load(None, RUN)
    monkeypatch.setattr(time, "time", lambda: entry["enqueued_at"] + 10 * 86400.0)
    _stall_at(monkeypatch, "land_run.commit", 2)

    out = _land(repo)

    assert out.get("queued_for_resume")


def test_a_halted_mode_deadline_enqueues_nothing(repo, queue, monkeypatch: pytest.MonkeyPatch) -> None:
    def deadline(mode, root, repo_root, params):
        raise land_deadline.LandDeadlineExceeded("land_run_halt._land.commit", [], land_deadline.BOUND_BUDGET)

    monkeypatch.setattr(land_run, "_dispatch_mode", deadline)
    monkeypatch.setattr(land_run.contract, "mode_of", lambda params: "halted")

    out = _land(repo)

    assert out["refused"] == land_deadline.REFUSED
    assert "queued_for_resume" not in out
    assert land_resume.load(None, RUN) is None


def test_a_parked_land_checkpoints_its_reach_result_and_only_a_matching_key_reuses_it(repo, queue, monkeypatch: pytest.MonkeyPatch) -> None:
    _prepare(repo)
    key = land_run._reach_checkpoint_key("note", ["a.py"], [], {}, "h1")
    summary = {"claims": 3}
    land_run._REACH_DONE[RUN] = {"key": key, "summary": summary}
    _stall_at(monkeypatch, "land_run.commit", 2)

    halted = land_run._queue_for_resume(
        "product", repo, {"run_id": RUN}, land_deadline.LandDeadlineExceeded("land_run.commit", [], land_deadline.BOUND_BUDGET),
    )

    assert halted is True
    assert land_resume.load(None, RUN)["completed_legs"][land_run.REACH_LEG] == {"key": key, "summary": summary}
    assert RUN not in land_run._REACH_DONE
    assert land_run._reused_reach(RUN, key) == summary
    for changed in (
        land_run._reach_checkpoint_key("note2", ["a.py"], [], {}, "h1"),
        land_run._reach_checkpoint_key("note", ["a.py", "b.py"], [], {}, "h1"),
        land_run._reach_checkpoint_key("note", ["a.py"], ["d.py"], {}, "h1"),
        land_run._reach_checkpoint_key("note", ["a.py"], [], {"w.py": "x"}, "h1"),
        land_run._reach_checkpoint_key("note", ["a.py"], [], {}, "h2"),
    ):
        assert land_run._reused_reach(RUN, changed) is None
    assert land_run._reused_reach("other-run", key) is None


def test_the_reach_key_changes_when_a_landing_path_content_changes(tmp_path) -> None:
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    before = land_run._reach_checkpoint_key("note", ["a.py"], [], {}, "h1", tmp_path)
    assert before == land_run._reach_checkpoint_key("note", ["a.py"], [], {}, "h1", tmp_path)
    (tmp_path / "a.py").write_text("x = 2\n", encoding="utf-8")
    assert land_run._reach_checkpoint_key("note", ["a.py"], [], {}, "h1", tmp_path) != before


def test_a_land_that_ends_leaves_no_reach_checkpoint_in_the_process(repo, queue, monkeypatch: pytest.MonkeyPatch) -> None:
    _prepare(repo)
    land_run._REACH_DONE[RUN] = {"key": "k", "summary": {"claims": 1}}

    out = _land(repo)

    assert out["committed"] is True, out
    assert RUN not in land_run._REACH_DONE


def test_only_a_fully_judged_passing_reach_result_is_checkpointed() -> None:
    land_run._REACH_DONE.pop(RUN, None)
    land_run._checkpoint_reach(RUN, "k", None, {"owed": ["grep"]})
    assert RUN not in land_run._REACH_DONE
    land_run._checkpoint_reach(RUN, "k", "refused", {"claims": 1})
    assert RUN not in land_run._REACH_DONE
    land_run._checkpoint_reach(RUN, "k", None, {"claims": 1})
    assert land_run._REACH_DONE[RUN] == {"key": "k", "summary": {"claims": 1}}
    land_run._checkpoint_reach(RUN, "k2", None, {"owed": ["grep"]})
    assert RUN not in land_run._REACH_DONE
