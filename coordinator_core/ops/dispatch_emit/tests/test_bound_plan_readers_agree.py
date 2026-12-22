"""Every resume and stage reader of a run's plan answers the bound plan, and is unchanged without a bind."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops import dispatch_test_leg
from coordinator_core.ops.dispatch_emit import (
    closure_recovery, halt_resume_record, landing_integrity, measured_rev, run_write_set, stage_preview_op,
)

RUN = "warp-fixture-20260101T000000-aaaaaa"
SIZING = "state/sizings/2026-01/2026-01-01-fixture-aaaaaa.yaml"
OLD = "docs/plans/2026-01/old.md"
NEW = "docs/plans/2026-01/new-abc.md"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _plan(test_file: str) -> str:
    return (
        "---\ntitle: t\n---\n## Tasks\n\n```yaml plan-tasks\n- id: C1\n  title: t\n"
        f"  writes: [{test_file}]\n```\n"
    )


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    record = tmp_path / "state" / "warp" / RUN
    (tmp_path / ".git").mkdir()
    _write(tmp_path / OLD, _plan("tests/test_old.py"))
    _write(tmp_path / NEW, _plan("tests/test_new.py"))
    _write(tmp_path / SIZING, f"schema: sizing-object\nname: fixture\nplan: {OLD}\n")
    _write(record / "run.json", json.dumps({"sizing_rel": SIZING}))
    _write(record / "halted.json", json.dumps({"status": "halted", "sizing_rel": SIZING, "plan": OLD}))
    _write(record / "resume.json", json.dumps({"resume_plan_rel": OLD}))
    _write(record / "manifest.json", json.dumps({"plan_path": OLD}))
    return tmp_path


def _bind(root: Path) -> None:
    _write(root / "state" / "warp" / RUN / "plan-bind.json", json.dumps({
        "state": "bound", "bind_id": "b1", "plan_path": NEW, "plan_sha256": "a" * 64, "source_path": "/x/p.md",
        "scope_approval_id": None, "previous_plan_edge": OLD, "chain": [RUN], "carried": [],
    }))


def _answers(root: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """Each reader's answer for the run."""
    from coordinator_core.ops.dispatch_emit import hunk_provenance

    record = root / "state" / "warp" / RUN
    seen: list = []
    monkeypatch.setattr(hunk_provenance, "_other_writer", lambda r, run_id, path, own_plan: seen.append(own_plan))
    measured_rev._undetermined_writers(root, RUN, ["a.py"])
    return {
        "preview": stage_preview_op._plan_rel(root, RUN, {}),
        "fingerprint": halt_resume_record.resolve_fingerprint_plan(root, record, SIZING),
        "closure": closure_recovery._plan_rel(root, record),
        "measured": seen[0],
        "write_set": run_write_set._plan_rel(root, {"plan_path": OLD}, SIZING, record),
        "test_leg": dispatch_test_leg._plan_test_targets(record / "manifest.json", root),
        "landing": landing_integrity._run_plan_names(root, RUN, {}),
    }


def test_without_a_bind_each_reader_answers_the_old_plan(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _answers(repo, monkeypatch) == {
        "preview": OLD, "fingerprint": OLD, "closure": OLD, "measured": OLD, "write_set": OLD,
        "test_leg": ["tests/test_old.py"], "landing": frozenset({"old.md"}),
    }


def test_with_a_bind_each_reader_answers_the_bound_plan(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _bind(repo)
    assert _answers(repo, monkeypatch) == {
        "preview": NEW, "fingerprint": NEW, "closure": NEW, "measured": NEW, "write_set": NEW,
        "test_leg": ["tests/test_new.py"], "landing": frozenset({"old.md", "new-abc.md"}),
    }


def test_an_explicit_plan_path_still_wins_in_the_preview_reader(repo: Path) -> None:
    _bind(repo)
    assert stage_preview_op._plan_rel(repo, RUN, {"plan_path": OLD}) == OLD


def test_the_kept_resume_record_reads_stale_after_a_bind(repo: Path) -> None:
    record = repo / "state" / "warp" / RUN

    def fingerprint() -> dict:
        plan = halt_resume_record.resolve_fingerprint_plan(repo, record, SIZING)
        fp = halt_resume_record.fingerprint_of(repo, plan, SIZING, "0" * 40)
        return {**fp, "resume_plan_rel": plan, "revised_at": None}

    stored = {"fingerprint": fingerprint(), "resume_plan_rel": OLD}
    assert halt_resume_record.matches(stored, fingerprint())
    _bind(repo)
    assert not halt_resume_record.matches(stored, fingerprint())
