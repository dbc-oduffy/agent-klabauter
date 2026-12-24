"""unlanded_ask: a run whose resume record is a refusal is never announced as having a pending successor."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.ask_spool import record as spool
from coordinator_core.group_em import box_registry
from coordinator_core.ops.dispatch_emit import halt_pauses, halted_run, unlanded_ask
from coordinator_core.ops.dispatch_emit.tests._git_fixture import write_checkout_head

pytestmark = pytest.mark.complete

SIZING = "state/sizings/2026-11/2026-11-30-thing-aaaaaa.yaml"
PLAN = "docs/plans/2026-11/thing.md"
RUN = "ask-20261101T000000-aaaaaa"
NOW = 1_800_000_000.0


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    write_checkout_head(root)
    (root / SIZING).parent.mkdir(parents=True)
    (root / SIZING).write_text(f"status: routed\nplan: \"{PLAN}\"\n", encoding="utf-8")
    (root / PLAN).parent.mkdir(parents=True)
    (root / PLAN).write_text("# Plan\n", encoding="utf-8")
    from coordinator_core.session import liveness

    monkeypatch.setattr(liveness, "session_live_with_basis", lambda *a, **k: (False, "host-gone"))
    monkeypatch.setattr(liveness, "session_live", lambda sid, cwd=None: sid == "sess-1")
    unlanded_ask.reset()
    return root


@pytest.fixture
def mail(monkeypatch: pytest.MonkeyPatch) -> list:
    from coordinator_core.agent_pipe import bridge
    from coordinator_core.ops.workflow_fire import completion

    sent: list = []
    monkeypatch.setattr(bridge, "route", lambda msg: sent.append(msg.content) or SimpleNamespace(status="delivered"))
    monkeypatch.setattr(completion, "recipient_ended", lambda target: False)
    monkeypatch.setattr(unlanded_ask, "_chain_owner", lambda root, sizing: None)
    monkeypatch.setattr(unlanded_ask, "_live_repo_ems", lambda root: [])
    return sent


def _halted_room_run(root: Path, monkeypatch: pytest.MonkeyPatch, refusal_until: float | None) -> None:
    """A `room` halt (a human-answer kind) whose answer is recorded; `refusal_until` writes a SizingFireRefused
    resume record with that retry-not-before, None writes no record."""
    rd = root / "state" / "warp" / RUN
    rd.mkdir(parents=True)
    stamp = "2026-11-01T00:00:00Z"
    (rd / "run-stage.json").write_text(
        json.dumps({"stage": "halted", "last_activity_at": stamp, "started_at": stamp, "session_id": "sess-1",
                    "submitter_session_id": "sess-1"}),
        encoding="utf-8",
    )
    (rd / "run.json").write_text(json.dumps({"sizing_rel": SIZING}), encoding="utf-8")
    (rd / "halted.json").write_text(
        json.dumps({"sizing_rel": SIZING, "status": "halted", "halted": "room", "reason": "boom",
                    halted_run.HALT_WRITER_FIELD: box_registry.ensure_identity()}), encoding="utf-8"
    )
    if refusal_until is not None:
        record = {
            "schema": "halt-resume-record/1",
            "fingerprint": {},
            "gate_verdict": {"refused": ["needs the PM"], "halt": {"kind": "SizingFireRefused", "reason": "needs the PM"}},
            "retry_not_before": refusal_until,
        }
        (rd / "resume.json").write_text(json.dumps(record), encoding="utf-8")
    monkeypatch.setattr(halt_pauses, "halt_clearance", lambda *a, **k: {"kind": "run_ended", "ref": RUN})


def test_a_refused_run_reports_the_refusal_once_and_never_announces_a_successor(repo, mail, monkeypatch) -> None:
    _halted_room_run(repo, monkeypatch, refusal_until=NOW + 100_000)
    for tick in range(4):
        unlanded_ask.tick(repo, NOW + tick * 120)

    assert spool.list_pending(str(repo)) == []
    assert not any("successor fire is pending" in text for text in mail)
    assert not any("workflow.revise" in text and "successor" in text for text in mail)
    assert sum("was refused" in text for text in mail) == 1


def test_a_run_with_no_refusal_record_still_announces_its_pending_successor_without_revise(repo, mail, monkeypatch) -> None:
    _halted_room_run(repo, monkeypatch, refusal_until=None)
    unlanded_ask.tick(repo, NOW)

    assert len(spool.list_pending(str(repo))) == 1
    (text,) = [t for t in mail if "successor fire is pending" in t]
    assert "workflow.revise" not in text
    assert not any("was refused" in t for t in mail)


def test_a_refusal_past_its_backoff_is_a_genuine_refire(repo, mail, monkeypatch) -> None:
    _halted_room_run(repo, monkeypatch, refusal_until=NOW - 1)
    unlanded_ask.tick(repo, NOW)

    assert len(spool.list_pending(str(repo))) == 1
    assert any("successor fire is pending" in t for t in mail)
    assert not any("was refused" in t for t in mail)
