"""unlanded_ask: a sizing that halts for the same reason `SAME_HALT_REFIRE_CAP` runs in a row is not refired again."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.ask_spool import record as spool
from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.ops.dispatch_emit import halt_pauses, halt_resume_record, unlanded_ask
from coordinator_core.ops.dispatch_emit.tests._git_fixture import write_checkout_head

pytestmark = pytest.mark.complete

SIZING = "state/sizings/2026-11/2026-11-30-thing-aaaaaa.yaml"
PLAN = "docs/plans/2026-11/thing.md"
NOW = 1_800_000_000.0
STEP = 2000.0
OVER_CAP = "_OverCap: composed ask script is over the cap: {n} bytes"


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
    monkeypatch.setattr(halt_pauses, "halt_clearance", lambda root, run, kind: {"kind": "run_ended", "ref": run})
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


def _own_box() -> str:
    from coordinator_core.group_em import box_registry

    return box_registry.ensure_identity()


def _halted_run(root: Path, n: int, reason: str, kind: str = "run_failed") -> str:
    run = f"ask-2026110{n}T000000-aaaaa{n}"
    rd = root / "state" / "warp" / run
    rd.mkdir(parents=True)
    stamp = f"2026-11-0{n}T00:00:00Z"
    (rd / "run-stage.json").write_text(
        json.dumps({"stage": "halted", "last_activity_at": stamp, "started_at": stamp, "session_id": "sess-1",
                    "submitter_session_id": "sess-1"}),
        encoding="utf-8",
    )
    (rd / "run.json").write_text(json.dumps({"sizing_rel": SIZING}), encoding="utf-8")
    (rd / "halted.json").write_text(
        json.dumps({"sizing_rel": SIZING, "status": "halted", "halted": kind, "reason": reason,
                    "writer_box": _own_box()}), encoding="utf-8"
    )
    return run


def _drain_spool(root: Path) -> int:
    pending = spool.list_pending(str(root))
    for sid in [p["spool_id"] if isinstance(p, dict) else p for p in pending]:
        spool.withdraw(str(root), sid, "test: refire consumed", by="em")
    return len(pending)


def _round(root: Path, n: int, reason: str, at: float) -> int:
    _halted_run(root, n, reason)
    unlanded_ask.tick(root, at)
    return _drain_spool(root)


def test_the_third_same_reason_halt_is_not_refired_and_its_owner_is_told_once(repo, mail) -> None:
    refires = [_round(repo, n, OVER_CAP.format(n=500000 + n), NOW + n * STEP) for n in (1, 2, 3)]
    assert refires == [1, 1, 0]
    unlanded_ask.tick(repo, NOW + 9 * STEP)
    assert _drain_spool(repo) == 0
    assert sum("stops restarting it" in text for text in mail) == 1
    state = json.loads((repo / ".coordinator-local" / "unlanded-ask" / "state.json").read_text(encoding="utf-8"))
    (status,) = [e["status"] for e in state["notified"].values() if e.get("cause") == unlanded_ask.RESTART_CAPPED_CAUSE]
    assert "restart cap" in status["cause"]


def test_halts_for_different_reasons_are_never_capped(repo, mail) -> None:
    refires = [_round(repo, n, f"failure kind {'x' * n}", NOW + n * STEP) for n in (1, 2, 3)]
    assert refires == [1, 1, 1]


def test_a_limit_halt_waits_for_its_recorded_reset(repo, mail) -> None:
    reason = '{"quotaLimits":{"status":"rejected","resetsAt":%d}}' % int(NOW + 10 * STEP)
    assert _round(repo, 1, reason, NOW + STEP) == 0
    unlanded_ask.tick(repo, NOW + 11 * STEP)
    assert _drain_spool(repo) == 1


def test_test_halts_are_capped_by_kind_when_their_reasons_name_different_tests(repo, mail) -> None:
    refires = []
    for n in (1, 2, 3):
        _halted_run(repo, n, f"tests/test_{'x' * n}.py::test_a failed", kind="targeted-tests-failed")
        unlanded_ask.tick(repo, NOW + n * STEP)
        refires.append(_drain_spool(repo))
    assert refires == [1, 1, 0]


def test_test_halts_are_capped_when_their_kinds_alternate(repo, mail) -> None:
    refires = []
    for n, kind in enumerate(("tests_not_run", "targeted-tests-failed", "tests_not_run"), start=1):
        _halted_run(repo, n, "any", kind=kind)
        unlanded_ask.tick(repo, NOW + n * STEP)
        refires.append(_drain_spool(repo))
    assert refires == [1, 1, 0]


def test_the_first_sweep_stamps_the_restart_cut_off_once(repo, mail) -> None:
    from coordinator_core.ops.dispatch_emit import pause_resume

    unlanded_ask.tick(repo, NOW - STEP)
    assert not (repo / pause_resume.RETEST_SINCE_FILE).exists()
    _halted_run(repo, 1, "any")
    unlanded_ask.tick(repo, NOW)
    unlanded_ask.reset()
    unlanded_ask.tick(repo, NOW + STEP)
    assert json.loads((repo / pause_resume.RETEST_SINCE_FILE).read_text(encoding="utf-8")) == {"since": NOW}


def test_halts_that_differ_only_in_the_run_they_name_are_capped(repo, mail) -> None:
    refires = [_round(repo, n, f"minted ask-20261225T00000{n}-ab{n}cde without dispatch", NOW + n * STEP) for n in (1, 2, 3)]
    assert refires == [1, 1, 0]


def test_a_run_that_halts_again_after_its_automatic_resume_is_not_resumed_twice_and_its_owner_is_told_once(repo, mail) -> None:
    run = _halted_run(repo, 1, "died in chunk 3")
    marker = repo / "state" / "warp" / run / "halted.json"
    os.utime(marker, (NOW, NOW))
    unlanded_ask.tick(repo, NOW + STEP)
    assert _drain_spool(repo) == 1
    assert not any("does not resume it a second time" in text for text in mail)
    halt_resume_record.write_refire_record(marker.parent, "resume.workflow.mjs", "launcher", None, NOW + STEP + 60)
    atomic_write_bytes(marker, marker.read_bytes())  # a halt replaces the file, which is what the sweep watches the directory for
    os.utime(marker, (NOW + 2 * STEP, NOW + 2 * STEP))
    os.utime(marker.parent, (NOW + 2 * STEP, NOW + 2 * STEP))
    for n in (3, 4, 9):
        unlanded_ask.tick(repo, NOW + n * STEP)
        assert _drain_spool(repo) == 0
    assert sum("does not resume it a second time" in text for text in mail) == 1
