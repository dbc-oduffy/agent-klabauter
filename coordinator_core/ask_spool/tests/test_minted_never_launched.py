"""The drain's never-launched sweep: names, notifies, refires or closes an ask quiet at `minted` with no run."""

from __future__ import annotations

import json
import os
import time

import pytest

from coordinator_core.ask_spool import drain
from coordinator_core.group_em import gem_home
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT, write_run_stage_at

NOW = 1_800_000_000.0
OWNER = "owner-sess"
GEM = "gem-sess"
NOW_AGE_FAR = int(drain.MINTED_DISPATCH_DEADLINE_SECONDS) * 4


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    monkeypatch.setattr(gem_home, "gem_holder", lambda: {"session_id": GEM, "live": True})


class Fire:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def __call__(self, root, run_id):
        self.calls.append(run_id)
        if self.fail:
            raise RuntimeError("spawn refused")
        return {"fire_id": f"fire-{len(self.calls)}", "state": "running"}


def _ask(root, n=1, *, age=1000, stage="minted", script=True, session=OWNER, halted=None, sizing=None, kind="ask"):
    run_id = f"ask-20261120T10{n:04d}-{n:06x}" if kind == "ask" else f"warp-2026-12-04-thing-20261204T10{n:04d}-{n:06x}"
    rd = root / RECORD_DIR_ROOT / run_id
    rd.mkdir(parents=True, exist_ok=True)
    write_run_stage_at(rd, "minted", session_id=session)
    if session is None:
        path = rd / "run-stage.json"
        path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), "session_id": None}), encoding="utf-8")
    if sizing:
        (rd / "run.json").write_text(json.dumps({"sizing_rel": sizing}), encoding="utf-8")
    if halted:
        (rd / "halted.json").write_text(json.dumps({"status": "halted", "halted": halted}), encoding="utf-8")
        write_run_stage_at(rd, "halted")
    if script:
        path = root / RUN_DIR_ROOT / f"{run_id}.workflow.mjs"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("// script", encoding="utf-8")
    os.utime(rd, (NOW - age, NOW - age))
    return run_id


def _stage(root, run_id):
    return json.loads((root / RECORD_DIR_ROOT / run_id / "run-stage.json").read_text(encoding="utf-8"))


def _marker(root, run_id):
    path = root / RECORD_DIR_ROOT / run_id / "halted.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def _notices(root, session):
    path = root / ".coordinator-local" / "ask-spool" / "notices" / f"{session}.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _drain(root, fire, now=NOW):
    return drain.run(str(root), now=now, fire=fire)


def test_an_ask_minted_16_minutes_ago_is_noticed_to_owner_and_gem_and_refired(tmp_path):
    run_id = _ask(tmp_path, age=16 * 60)
    fire = Fire()
    result = _drain(tmp_path, fire)
    assert result["never_launched"] == 1 and result["refired"] == 1 and result["closed"] == 0
    assert fire.calls == [run_id]
    for session in (OWNER, GEM):
        (n,) = _notices(tmp_path, session)
        assert n["run_id"] == run_id and n["status"] == "never_launched" and n["action"] == "refired"
    assert _marker(tmp_path, run_id) is None


def _submission(root, run_id, **fields):
    path = root / RUN_DIR_ROOT / run_id / "submission.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"spool_id": "sp-1", **fields}), encoding="utf-8")


def test_a_stage_only_mint_past_the_bound_is_never_fired_or_noticed(tmp_path):
    run_id = _ask(tmp_path, age=NOW_AGE_FAR)
    _submission(tmp_path, run_id, stage_only=True)
    fire = Fire()
    result = _drain(tmp_path, fire)
    assert fire.calls == [] and "refired" not in result
    assert _notices(tmp_path, OWNER) == [] and _marker(tmp_path, run_id) is None


def test_a_fire_true_mint_with_a_submission_record_is_still_refired(tmp_path):
    run_id = _ask(tmp_path, age=NOW_AGE_FAR)
    _submission(tmp_path, run_id)
    fire = Fire()
    result = _drain(tmp_path, fire)
    assert fire.calls == [run_id] and result["refired"] == 1


@pytest.mark.parametrize("start,expected", [(False, True), (True, None)])
def test_the_mint_stamp_records_stage_only_only_for_a_start_false_submission(tmp_path, start, expected):
    run_id = _ask(tmp_path)
    _submission(tmp_path, run_id)
    drain._stamp(tmp_path, run_id, "sp-1", stage_only=start is False)
    data = json.loads((tmp_path / RUN_DIR_ROOT / run_id / "submission.json").read_text(encoding="utf-8"))
    assert data.get("stage_only") is expected


def test_the_same_ask_at_14_minutes_is_untouched(tmp_path):
    _ask(tmp_path, age=14 * 60)
    fire = Fire()
    result = _drain(tmp_path, fire)
    assert fire.calls == [] and "never_launched" not in result
    assert _notices(tmp_path, OWNER) == [] and _notices(tmp_path, GEM) == []


def test_a_refired_ask_is_not_refired_by_the_next_drain(tmp_path):
    _ask(tmp_path, age=1000)
    fire = Fire()
    _drain(tmp_path, fire)
    _drain(tmp_path, fire, now=NOW + 4000)
    assert len(fire.calls) == 1


def test_an_ask_with_a_warp_run_is_stamped_not_refired(tmp_path):
    run_id = _ask(tmp_path, age=1000, sizing="state/sizings/2026-11/2026-11-20-thing.yaml")
    warp = "warp-2026-11-20-thing-20261120T110000-abcdef"
    wd = tmp_path / RECORD_DIR_ROOT / warp
    wd.mkdir(parents=True)
    (wd / "run.json").write_text(json.dumps({"sizing_rel": "state/sizings/2026-11/2026-11-20-thing.yaml"}), encoding="utf-8")
    os.utime(tmp_path / RECORD_DIR_ROOT / run_id, (NOW - 1000, NOW - 1000))
    fire = Fire()
    result = _drain(tmp_path, fire)
    assert fire.calls == [] and "never_launched" not in result
    assert _stage(tmp_path, run_id)["warp_run"] == warp
    assert _notices(tmp_path, OWNER) == []


@pytest.mark.parametrize("kind", ["abandoned", "minted_without_dispatch"])
def test_a_child_halted_by_abandon_or_the_drains_own_halt_is_refired(tmp_path, kind):
    run_id = _ask(tmp_path, age=1000, halted=kind)
    fire = Fire()
    result = _drain(tmp_path, fire)
    assert result["refired"] == 1 and fire.calls == [run_id]


def test_a_run_halted_for_another_reason_is_left_alone(tmp_path):
    _ask(tmp_path, age=1000, halted="post_land_tripwire_red")
    fire = Fire()
    result = _drain(tmp_path, fire)
    assert fire.calls == [] and "never_launched" not in result


def test_an_ask_with_a_run_dir_is_left_alone(tmp_path):
    run_id = _ask(tmp_path, age=1000)
    run_dir = tmp_path / RUN_DIR_ROOT / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "briefs.md").write_text("x", encoding="utf-8")
    fire = Fire()
    result = _drain(tmp_path, fire)
    assert fire.calls == [] and "never_launched" not in result


def test_an_ask_holding_a_live_token_is_left_alone(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import abandoned_runs, run_token

    run_id = _ask(tmp_path, age=1000)
    monkeypatch.setattr(run_token, "held_records", lambda root: [{"run_id": run_id, "minted_at": NOW - 10}])
    monkeypatch.setattr(abandoned_runs, "_token_active", lambda root, rec, newest, now: True)
    fire = Fire()
    result = _drain(tmp_path, fire)
    assert fire.calls == [] and "never_launched" not in result


def test_an_ask_with_no_script_is_noticed_unrefirable_and_closed(tmp_path):
    run_id = _ask(tmp_path, age=1000, script=False)
    fire = Fire()
    result = _drain(tmp_path, fire)
    assert result["never_launched"] == 1 and result["closed"] == 1 and result["refired"] == 0
    assert fire.calls == []
    assert _marker(tmp_path, run_id)["halted"] == drain.MINTED_NEVER_LAUNCHED
    assert _stage(tmp_path, run_id)["stage"] == "halted"
    assert [n["action"] for n in _notices(tmp_path, OWNER)] == ["unrefirable"]
    assert [n["action"] for n in _notices(tmp_path, GEM)] == ["unrefirable"]


def test_no_live_gem_writes_the_owner_notice_only(tmp_path, monkeypatch):
    monkeypatch.setattr(gem_home, "gem_holder", lambda: None)
    _ask(tmp_path, age=1000)
    _drain(tmp_path, Fire())
    assert len(_notices(tmp_path, OWNER)) == 1 and _notices(tmp_path, GEM) == []


def test_a_gem_that_owns_the_ask_is_noticed_once(tmp_path):
    _ask(tmp_path, age=1000, session=GEM)
    _drain(tmp_path, Fire())
    assert len(_notices(tmp_path, GEM)) == 1


def test_a_missing_owner_still_notices_the_gem(tmp_path):
    _ask(tmp_path, age=1000, session=None)
    _drain(tmp_path, Fire())
    assert len(_notices(tmp_path, GEM)) == 1


def test_a_failing_fire_is_retried_on_its_backoff_and_noticed_held_once_never_closed(tmp_path):
    run_id = _ask(tmp_path, age=1000)
    fire = Fire(fail=True)
    now = NOW
    for attempt in range(1, 6):
        result = _drain(tmp_path, fire, now=now)
        assert result["never_launched"] == 1 and result["refired"] == 0 and len(fire.calls) == attempt
        assert _drain(tmp_path, fire, now=now + 1).get("closed", 0) == 0 and len(fire.calls) == attempt
        assert _marker(tmp_path, run_id) is None
        now += 3000
        os.utime(tmp_path / RECORD_DIR_ROOT / run_id, (now - 1000, now - 1000))
    assert [n["action"] for n in _notices(tmp_path, OWNER)] == ["held"]


def test_a_fire_that_exits_before_execution_counts_as_a_failed_attempt(tmp_path):
    run_id = _ask(tmp_path, age=1000)
    result = _drain(tmp_path, lambda root, rid: {"fire_id": "f", "state": "exited", "execution_started": False})
    assert result["never_launched"] == 1 and result["refired"] == 0
    state = json.loads((tmp_path / RECORD_DIR_ROOT / run_id / "never-launched.json").read_text(encoding="utf-8"))
    assert state["fire_attempts"] == 1 and "exited before execution" in state["fire_failed"] and "fired" not in state


def test_one_drain_refires_at_most_the_per_drain_bound(tmp_path):
    for n in range(1, drain.NEVER_LAUNCHED_FIRES_PER_DRAIN + 3):
        _ask(tmp_path, n=n)
    fire = Fire()
    result = _drain(tmp_path, fire)
    assert result["refired"] == drain.NEVER_LAUNCHED_FIRES_PER_DRAIN == len(fire.calls)


def test_a_minted_ask_past_the_lookback_is_closed_with_no_notice_and_no_fire(tmp_path):
    run_id = _ask(tmp_path, age=drain.MINTED_SWEEP_LOOKBACK_SECONDS + 100)
    fire = Fire()
    result = _drain(tmp_path, fire)
    assert result["closed"] == 1 and result.get("never_launched", 0) == 0
    assert fire.calls == []
    marker = _marker(tmp_path, run_id)
    assert marker["halted"] == drain.MINTED_NEVER_LAUNCHED and _stage(tmp_path, run_id)["stage"] == "halted"
    assert _notices(tmp_path, OWNER) == [] and _notices(tmp_path, GEM) == []


def test_a_done_cursor_makes_the_second_drain_write_nothing_and_skip_the_backlog(tmp_path, monkeypatch):
    run_id = _ask(tmp_path, age=drain.MINTED_SWEEP_LOOKBACK_SECONDS + 100)
    _drain(tmp_path, Fire())
    cursor = tmp_path / ".coordinator-local" / "ask-spool" / "never-launched-backlog.cursor"
    assert json.loads(cursor.read_text(encoding="utf-8"))["done"] is True
    late = _ask(tmp_path, n=2, age=drain.MINTED_SWEEP_LOOKBACK_SECONDS + 100)
    before = (tmp_path / RECORD_DIR_ROOT / run_id / "halted.json").read_bytes()
    reads = []
    from coordinator_core.ops.dispatch_emit import ask_contract

    real = ask_contract.read_run_stage
    monkeypatch.setattr(ask_contract, "read_run_stage", lambda root, rid: reads.append(rid) or real(root, rid))
    result = _drain(tmp_path, Fire())
    assert "closed" not in result and reads == []
    assert (tmp_path / RECORD_DIR_ROOT / run_id / "halted.json").read_bytes() == before
    assert _marker(tmp_path, late) is None


def test_the_backlog_is_closed_in_batches_from_the_cursor(tmp_path):
    n_asks = drain.NEVER_LAUNCHED_BACKLOG_BATCH + 5
    ids = [_ask(tmp_path, n=n, age=drain.MINTED_SWEEP_LOOKBACK_SECONDS + 100) for n in range(1, n_asks + 1)]
    first = _drain(tmp_path, Fire())
    assert first["closed"] == drain.NEVER_LAUNCHED_BACKLOG_BATCH
    cursor = tmp_path / ".coordinator-local" / "ask-spool" / "never-launched-backlog.cursor"
    assert json.loads(cursor.read_text(encoding="utf-8"))["done"] is False
    second = _drain(tmp_path, Fire())
    assert second["closed"] == 5
    assert all(_stage(tmp_path, rid)["stage"] == "halted" for rid in ids)
    assert json.loads(cursor.read_text(encoding="utf-8"))["done"] is True


def test_an_old_ask_that_launched_is_stamped_not_closed(tmp_path):
    sizing = "state/sizings/2026-11/2026-11-20-thing.yaml"
    run_id = _ask(tmp_path, age=drain.MINTED_SWEEP_LOOKBACK_SECONDS + 100, sizing=sizing)
    warp = "warp-2026-11-20-thing-20261120T110000-abcdef"
    wd = tmp_path / RECORD_DIR_ROOT / warp
    wd.mkdir(parents=True)
    (wd / "run.json").write_text(json.dumps({"sizing_rel": sizing}), encoding="utf-8")
    os.utime(tmp_path / RECORD_DIR_ROOT / run_id, (NOW - drain.MINTED_SWEEP_LOOKBACK_SECONDS - 100,) * 2)
    result = _drain(tmp_path, Fire())
    assert "closed" not in result
    assert _stage(tmp_path, run_id)["warp_run"] == warp and _stage(tmp_path, run_id)["stage"] == "minted"


def test_the_sweep_runs_at_default_arguments_against_the_wall_clock(tmp_path):
    run_id = _ask(tmp_path, age=0)
    old = time.time() - 1000
    os.utime(tmp_path / RECORD_DIR_ROOT / run_id, (old, old))
    fire = Fire()
    result = drain.run(str(tmp_path), fire=fire)
    assert result["refired"] == 1 and fire.calls == [run_id]


RESEARCH_SIZING = "state/sizings/2026-11/2026-11-20-research-thing.yaml"
RESEARCH_RUN = "pipeline-research-20261120T100142-032efc"


def _research_run(root, *, run=RESEARCH_RUN, brief=None, closed=False, pointer=None):
    """A research run emitted from a sizing: its receipt beside the script, its scratch dir, and when `closed` a trail."""
    base = root / RUN_DIR_ROOT
    (base / run).mkdir(parents=True, exist_ok=True)
    brief = brief if brief is not None else f"{root.as_posix()}/{RESEARCH_SIZING}"
    (base / f"{run}.workflow.mjs.emitted.json").write_text(json.dumps({"brief": brief, "run_id": run}), encoding="utf-8")
    if pointer:
        (base / run / "brief.md").write_text(f"The brief is `{pointer}`; read it first.\n", encoding="utf-8")
    if closed:
        trail = root / "docs" / "research" / "topic" / f"2026-11-20-{run}" / "trail.yaml"
        trail.parent.mkdir(parents=True)
        trail.write_text(f'run_id: "{run}"\nsizing: {RESEARCH_SIZING}\n', encoding="utf-8")


@pytest.mark.parametrize("closed", [False, True], ids=["live", "closed"])
@pytest.mark.parametrize("age", [1000, drain.MINTED_SWEEP_LOOKBACK_SECONDS + 100], ids=["in-window", "backlog"])
def test_an_ask_that_launched_as_a_research_run_is_neither_noticed_nor_refired(tmp_path, closed, age):
    run_id = _ask(tmp_path, age=age, sizing=RESEARCH_SIZING)
    _research_run(tmp_path, closed=closed)
    fire = Fire()
    result = _drain(tmp_path, fire)
    assert fire.calls == [] and "never_launched" not in result and "closed" not in result
    assert _stage(tmp_path, run_id)["warp_run"] == RESEARCH_RUN and _stage(tmp_path, run_id)["stage"] == "minted"
    assert _notices(tmp_path, OWNER) == [] and _notices(tmp_path, GEM) == []
    assert _marker(tmp_path, run_id) is None
    assert not (tmp_path / RECORD_DIR_ROOT / run_id / "never-launched.json").exists()


def test_a_research_run_emitted_with_context_files_is_found_through_its_brief_pointer(tmp_path):
    run_id = _ask(tmp_path, age=1000, sizing=RESEARCH_SIZING)
    _research_run(tmp_path, brief=f"{tmp_path.as_posix()}/{RUN_DIR_ROOT}/{RESEARCH_RUN}/brief.md", pointer=RESEARCH_SIZING)
    fire = Fire()
    _drain(tmp_path, fire)
    assert fire.calls == [] and _stage(tmp_path, run_id)["warp_run"] == RESEARCH_RUN


def test_a_research_run_of_another_sizing_or_older_than_the_ask_does_not_hide_a_never_launched_ask(tmp_path):
    run_id = _ask(tmp_path, age=1000, sizing=RESEARCH_SIZING)
    _research_run(tmp_path, run="pipeline-research-20261120T100142-aaaaaa", brief=f"{tmp_path.as_posix()}/state/sizings/other.yaml")
    _research_run(tmp_path, run="pipeline-research-20261119T235959-bbbbbb")
    fire = Fire()
    result = _drain(tmp_path, fire)
    assert fire.calls == [run_id] and result["refired"] == 1
    assert "warp_run" not in _stage(tmp_path, run_id)


def test_a_warp_run_minted_16_minutes_ago_is_noticed_and_refired(tmp_path):
    run_id = _ask(tmp_path, age=16 * 60, kind="warp")
    fire = Fire()
    result = _drain(tmp_path, fire)
    assert run_id.startswith("warp-") and fire.calls == [run_id]
    assert result["never_launched"] == 1 and result["refired"] == 1
    assert any(n["run_id"] == run_id for n in _notices(tmp_path, OWNER))


def test_a_warp_run_at_14_minutes_is_untouched(tmp_path):
    _ask(tmp_path, age=14 * 60, kind="warp")
    fire = Fire()
    assert "never_launched" not in _drain(tmp_path, fire) and fire.calls == []


def test_a_warp_run_holding_a_live_token_is_left_alone(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import abandoned_runs, run_token

    run_id = _ask(tmp_path, age=1000, kind="warp")
    monkeypatch.setattr(run_token, "held_records", lambda root: [{"run_id": run_id, "minted_at": NOW - 10}])
    monkeypatch.setattr(abandoned_runs, "_token_active", lambda root, rec, newest, now: True)
    fire = Fire()
    result = _drain(tmp_path, fire)
    assert fire.calls == [] and "never_launched" not in result


def test_a_warp_run_with_a_run_dir_is_left_alone(tmp_path):
    run_id = _ask(tmp_path, age=1000, kind="warp")
    run_dir = tmp_path / RUN_DIR_ROOT / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "briefs.md").write_text("x", encoding="utf-8")
    fire = Fire()
    result = _drain(tmp_path, fire)
    assert fire.calls == [] and "never_launched" not in result


def test_a_warp_run_with_no_script_is_closed_not_fired(tmp_path):
    run_id = _ask(tmp_path, age=1000, kind="warp", script=False)
    fire = Fire()
    result = _drain(tmp_path, fire)
    assert fire.calls == [] and result["closed"] == 1
    assert _marker(tmp_path, run_id)["halted"] == drain.MINTED_NEVER_LAUNCHED


def test_a_warp_run_past_the_lookback_is_closed_by_an_open_cursor_and_left_by_a_done_one(tmp_path):
    old = _ask(tmp_path, n=1, age=drain.MINTED_SWEEP_LOOKBACK_SECONDS + 100, kind="warp")
    result = _drain(tmp_path, Fire())
    assert result["closed"] == 1 and _stage(tmp_path, old)["stage"] == "halted"
    late = _ask(tmp_path, n=2, age=drain.MINTED_SWEEP_LOOKBACK_SECONDS + 100, kind="warp")
    _drain(tmp_path, Fire())
    assert _marker(tmp_path, late) is None  # the cursor is done: older warp dirs are left, not reaped


@pytest.mark.parametrize("live,basis", [(True, "process"), (False, "recency-window")])
def test_an_owner_that_may_be_there_is_told_once_and_nothing_starts(tmp_path, monkeypatch, live, basis):
    from coordinator_core.ops.dispatch_emit import handoff_start
    from coordinator_core.session import liveness

    told: list = []
    monkeypatch.setattr(liveness, "session_live_with_basis", lambda *a, **k: (live, basis))
    monkeypatch.setattr(handoff_start, "notify", lambda root, run, owner, key, text: told.append((run, owner, text)) or True)
    fire, run_id = Fire(), _ask(tmp_path)
    _drain(tmp_path, fire)
    _drain(tmp_path, fire, now=NOW + 60)
    assert fire.calls == []
    ((run, owner, text),) = told
    assert (run, owner) == (run_id, OWNER) and "does not start it" in text
    assert _marker(tmp_path, run_id) is None

    monkeypatch.setattr(liveness, "session_live_with_basis", lambda *a, **k: (False, "process"))
    _drain(tmp_path, fire, now=NOW + 120)
    assert fire.calls == [run_id]
