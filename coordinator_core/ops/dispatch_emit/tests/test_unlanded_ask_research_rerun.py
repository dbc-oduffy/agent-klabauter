"""unlanded_ask: the re-run of a halted research run with no sizing, and the order candidates are examined in."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

from coordinator_core.ask_spool import record as spool
from coordinator_core.ops.dispatch_emit import (
    auto_resume_gate,
    failed_fire_halt,
    halted_run,
    pending_oracle,
    pipeline_run,
    research_resume,
    run_hold,
    unlanded_ask,
)
from coordinator_core.ops.dispatch_emit.tests.test_unlanded_ask import (  # noqa: F401 -- fixtures
    SIZING,
    _now,
    _refires,
    _run,
    _stamp,
    ended,
    gem,
    mail,
    repo,
)

pytestmark = [pytest.mark.complete, pytest.mark.auto_resume_live]


@pytest.fixture
def box(monkeypatch: pytest.MonkeyPatch) -> dict:
    """The publisher stub, plus the recompute and fire-record boundaries `test_research_resume` covers."""
    state: dict = {"published": [], "recomputed": [], "ran_here": True, "refuse": None}
    monkeypatch.setattr(auto_resume_gate, "since", lambda: 0.0)

    def publish(root, run_id, origin, *, reason, recovery_event) -> bool:
        state["published"].append((run_id, origin, reason, recovery_event))
        return True

    def recompute(root, run_id) -> dict:
        state["recomputed"].append(run_id)
        if state["refuse"]:
            raise research_resume.RerunRefused(state["refuse"])
        return {}

    monkeypatch.setattr(pending_oracle, "spool_research_rerun", publish, raising=False)
    monkeypatch.setattr(research_resume, "recompute", recompute)
    monkeypatch.setattr(research_resume, "ran_here", lambda root, run_id: state["ran_here"])
    return state


def _research(
    root: Path, now: float, *, kind: str = "scouts", age: float = 7200.0, tail: str = "aaaaaa",
    origin: str | None = None, reason: str = "no sources",
) -> str:
    """A halted research run (with `origin`, a re-run of it) as the engine records one."""
    prefix = "pipeline-scouts" if origin else "pipeline-research-topic"
    run_id = f"{prefix}-{_stamp(now - age, tail)}"
    base = root / "scratch" / "warp"
    base.mkdir(parents=True, exist_ok=True)
    (base / f"{run_id}.workflow.mjs").write_text("//\n", encoding="utf-8")
    (base / f"{run_id}.workflow.mjs.emitted.json").write_text(
        json.dumps({"brief": f"scratch/warp/{origin or run_id}/ask.md"}), encoding="utf-8"
    )
    os.utime(base / f"{run_id}.workflow.mjs.emitted.json", (now - age, now - age))
    folder = pipeline_run.state_run_dir(root, run_id)
    halted_run.write_halt_marker(
        folder, halted=kind, sizing_rel=None, reason=reason,
        next_action=failed_fire_halt._rerun_next_action(run_id, reason), marker_only=True,
    )
    os.utime(folder / "halted.json", (now - age, now - age))
    return run_id


def _state_path(root: Path) -> Path:
    return root / unlanded_ask.STATE_DIR / unlanded_ask._STATE_FILE


def _notices(root: Path) -> list:
    return list(json.loads(_state_path(root).read_text(encoding="utf-8"))["notified"].values())


def _causes(root: Path) -> list:
    return [entry["cause"] for entry in _notices(root)]


def test_a_passing_halt_is_published_once_over_two_ticks(repo, box, gem, ended) -> None:
    now = _now()
    run = _research(repo, now)

    acts = unlanded_ask.tick(repo, now)
    unlanded_ask.reset()
    unlanded_ask.tick(repo, now + 7200)

    assert [a["action"] for a in acts] == ["refire"]
    ((published, origin, reason, event),) = box["published"]
    assert published == origin == run and reason.startswith("unlanded-ask: scouts:")
    assert event == {
        "repo": str(repo.resolve()), "research_origin": run, "clearing_witness": {"kind": "run_ended", "ref": run},
    }
    assert not any("names no readable sizing" in text for text in gem)


@pytest.mark.parametrize("kind,cause", [("research_belt_failed", "research-needs-em"), ("usage_limit", "research-no-reset")])
def test_a_halt_the_engine_may_not_rerun_is_told_once(repo, box, gem, ended, kind, cause) -> None:
    now = _now()
    run = _research(repo, now, kind=kind)

    unlanded_ask.tick(repo, now)
    unlanded_ask.tick(repo, now + 7200)

    assert box["published"] == [] and box["recomputed"] == []
    assert _causes(repo) == [cause]
    assert "research.rerun_emit" in _notices(repo)[0]["call"] and run in _notices(repo)[0]["line"]


@pytest.mark.parametrize("offset,published", [(3600, 0), (-3600, 1)])
def test_a_usage_limit_halt_waits_for_its_recorded_reset(repo, box, gem, ended, offset, published) -> None:
    now = _now()
    reset = datetime.fromtimestamp(now + offset, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _research(repo, now, kind="usage_limit", reason=f"limit reached, resets {reset}")

    unlanded_ask.tick(repo, now)

    assert len(box["published"]) == published


def test_a_refused_recompute_is_told_once_and_retried_only_after_the_marker_changes(repo, box, gem, ended) -> None:
    now = _now()
    run = _research(repo, now)
    box["refuse"] = "the brief is gone"

    unlanded_ask.tick(repo, now)
    unlanded_ask.tick(repo, now + 120)

    assert box["published"] == [] and box["recomputed"] == [run]
    assert _causes(repo) == ["research-refused"] and "the brief is gone" in _notices(repo)[0]["line"]

    marker = pipeline_run.state_run_dir(repo, run) / "halted.json"
    os.utime(marker, (now + 200, now + 200))
    os.utime(marker.parent, None)
    box["refuse"] = None
    unlanded_ask.reset()
    unlanded_ask.tick(repo, now + 7200)

    assert len(box["published"]) == 1


@pytest.mark.parametrize("stop", ["checkout-hold", "held-run", "not-ran-here", "before-switch-on", "cooldown", "third-halt"])
def test_each_stop_publishes_nothing(repo, box, gem, ended, monkeypatch, stop) -> None:
    now = _now()
    run = _research(repo, now)
    ledger: dict = {}
    if stop == "checkout-hold":
        monkeypatch.setattr(auto_resume_gate, "held", lambda root, *ids: "automatic-recovery.hold")
    elif stop == "held-run":
        monkeypatch.setattr(
            unlanded_ask, "_hold_state",
            lambda root, run_id: run_hold.HoldState(run_hold.UNREADABLE, detail="bad held.json"),
        )
    elif stop == "not-ran-here":
        box["ran_here"] = False
    elif stop == "before-switch-on":
        monkeypatch.setattr(auto_resume_gate, "too_old", lambda *_: True)
    elif stop == "cooldown":
        ledger = {"last_refire_at": now}
    else:
        # The streak's signature is the engine's own; seed it from one evaluation that does not publish.
        box["ran_here"] = False
        unlanded_ask.tick(repo, now)
        box["ran_here"] = True
        saved = json.loads(_state_path(repo).read_text(encoding="utf-8"))
        streak = saved["sizings"][f"research:{run}"]["halt_streak"]
        ledger = {"halt_streak": {**streak, "count": 2, "run": "an-earlier-run"}}
        unlanded_ask.reset()
    if ledger:
        _state_path(repo).parent.mkdir(parents=True, exist_ok=True)
        _state_path(repo).write_text(json.dumps({"sizings": {f"research:{run}": ledger}}), encoding="utf-8")

    unlanded_ask.tick(repo, now + 1)

    assert box["published"] == []
    if stop == "third-halt":
        assert _causes(repo) == ["restart-capped"]
    if stop == "before-switch-on":
        assert _causes(repo) == [auto_resume_gate.OLD_CAUSE]
        assert "research.rerun_emit" in _notices(repo)[0]["line"]


def test_only_the_newest_halted_run_of_an_origin_is_published(repo, box, gem, ended) -> None:
    now = _now()
    origin = _research(repo, now, age=9000)
    rerun = _research(repo, now, origin=origin, tail="bbbbbb")

    unlanded_ask.tick(repo, now)

    assert [(p[0], p[1]) for p in box["published"]] == [(rerun, origin)]


def test_a_run_told_it_has_no_sizing_before_this_change_is_published(repo, box, gem, ended) -> None:
    now = _now()
    run = _research(repo, now)
    _state_path(repo).parent.mkdir(parents=True)
    _state_path(repo).write_text(json.dumps({"notified": {f"{run}|{run}|no-sizing": {
        "run": run, "cause": "no-sizing", "line": "names no readable sizing", "gem": now,
    }}}), encoding="utf-8")

    unlanded_ask.tick(repo, now)

    assert [p[0] for p in box["published"]] == [run]
    assert _causes(repo) == ["refired"]


def test_a_sized_run_is_refired_as_before(repo, box) -> None:
    now = _now()
    run = f"ask-{_stamp(now - 7200)}"
    _run(repo, run, now=now, stage="halted", marker={"status": "halted", "halted": "x"})

    unlanded_ask.tick(repo, now)

    assert _refires(repo) == [run] and box["published"] == []
    (sid,) = spool.list_pending(str(repo))
    _, payload = spool.read_entry(spool.entry_path(str(repo), sid))
    assert json.loads(payload)["tool_input"]["args"]["sizing"] == SIZING


def test_a_fresh_halt_is_examined_at_once_and_the_old_runs_keep_rotating(repo, box, gem, ended, monkeypatch) -> None:
    now = _now()
    old = [_research(repo, now, age=(5 - i) * 86400, tail=f"00000{i}") for i in range(3)]
    seen: list = []
    monkeypatch.setattr(unlanded_ask, "_fresh_stop", lambda root, run_id, summary: seen.append(run_id))
    monkeypatch.setattr(unlanded_ask, "EVAL_BUDGET", 2)
    monkeypatch.setattr(unlanded_ask, "TICK_CPU_BUDGET_S", 3600.0)
    unlanded_ask.tick(repo, now)
    assert seen == old[:2]

    first = _research(repo, now + 100, age=10, tail="bbbbbb")
    seen.clear()
    unlanded_ask.tick(repo, now + 100)
    assert seen == [old[2], first]

    second = _research(repo, now + 200, age=10, tail="cccccc")
    seen.clear()
    unlanded_ask.tick(repo, now + 200)
    assert seen == [old[0], second]


def test_new_halts_alone_start_with_the_oldest_and_none_is_left_out(repo, box, gem, ended, monkeypatch) -> None:
    now = _now()
    runs = [_research(repo, now, age=900.0 - i * 100, tail=f"00000{i}") for i in range(4)]
    seen: list = []
    monkeypatch.setattr(unlanded_ask, "_fresh_stop", lambda root, run_id, summary: seen.append(run_id))
    monkeypatch.setattr(unlanded_ask, "TICK_CPU_BUDGET_S", 3600.0)
    monkeypatch.setattr(unlanded_ask, "EVAL_BUDGET", 1)
    unlanded_ask.tick(repo, now)
    assert seen == runs[:1]
    for i in range(1, 6):
        unlanded_ask.tick(repo, now + i * 100)

    assert set(seen) == set(runs)


def test_the_cap_ignores_the_wording_of_a_research_halt(repo, box, gem, ended) -> None:
    now = _now()
    first = _research(repo, now, age=30000.0, reason="no sources")
    unlanded_ask.tick(repo, now)
    _research(repo, now, age=20000.0, tail="bbbbbb", origin=first, reason="the gate said no")
    unlanded_ask.reset()
    unlanded_ask.tick(repo, now + 7200)
    _research(repo, now, age=10000.0, tail="cccccc", origin=first, reason="nothing usable")
    unlanded_ask.reset()
    unlanded_ask.tick(repo, now + 14400)

    assert len(box["published"]) == 2
    assert _causes(repo).count("restart-capped") == 1


def test_a_publisher_refusal_is_told_once_and_not_recomputed(repo, box, gem, ended, monkeypatch) -> None:
    now = _now()
    run = _research(repo, now)
    monkeypatch.setattr(
        pending_oracle, "spool_research_rerun",
        lambda *args, **kwargs: pending_oracle.SpoolRefusal("the owner withdrew it"),
    )

    unlanded_ask.tick(repo, now)
    unlanded_ask.tick(repo, now + 120)

    assert box["recomputed"] == [run]
    assert _causes(repo) == ["research-refused"] and "the owner withdrew it" in _notices(repo)[0]["line"]


def test_a_passing_publisher_failure_is_retried_after_the_cooldown(repo, box, gem, ended, monkeypatch) -> None:
    now = _now()
    run = _research(repo, now)
    monkeypatch.setattr(pending_oracle, "spool_research_rerun", lambda *args, **kwargs: False)

    unlanded_ask.tick(repo, now)
    unlanded_ask.tick(repo, now + 120)
    assert box["recomputed"] == [run] and _causes(repo) == []

    unlanded_ask.reset()
    unlanded_ask.tick(repo, now + 7200)
    assert box["recomputed"] == [run, run]
