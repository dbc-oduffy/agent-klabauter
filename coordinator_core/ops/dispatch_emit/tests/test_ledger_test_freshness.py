"""Tests for ledger_test_freshness: stamp vs. last edit of a row's writes."""

from __future__ import annotations

import subprocess
import hashlib
import json
import os
from pathlib import Path
from datetime import datetime, timedelta, timezone

import pytest

from coordinator_core.git import commit
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.ledger_test_freshness import (
    STALE_TESTS_REASON,
    TESTS_RAN_AT_KEY,
    last_edit_at,
    stale_tests_refusal,
)

EDIT = datetime(2026, 11, 20, 12, 0, 0, tzinfo=timezone.utc)


def _touch(path, when=EDIT):
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text("x", encoding="utf-8")
    os.utime(path, (when.timestamp(), when.timestamp()))


def _item(stamp):
    return {TESTS_RAN_AT_KEY: stamp}


def test_last_edit_at_is_none_without_existing_paths(tmp_path):
    assert last_edit_at(tmp_path, ["missing.py"]) is None
    assert last_edit_at(tmp_path, []) is None


def test_last_edit_at_takes_max_over_existing(tmp_path):
    _touch(tmp_path / "a.py", EDIT)
    _touch(tmp_path / "b.py", EDIT + timedelta(hours=1))
    assert last_edit_at(tmp_path, ["a.py", "gone.py", "b.py"]) == EDIT + timedelta(hours=1)


def test_fresh_stamp_passes(tmp_path):
    _touch(tmp_path / "a.py")
    stamp = (EDIT + timedelta(minutes=1)).isoformat()
    assert stale_tests_refusal(tmp_path, ["a.py"], _item(stamp)) is None


def test_stamp_equal_to_edit_passes(tmp_path):
    _touch(tmp_path / "a.py")
    assert stale_tests_refusal(tmp_path, ["a.py"], _item(EDIT.isoformat())) is None


def test_z_suffix_stamp_parses(tmp_path):
    _touch(tmp_path / "a.py")
    assert stale_tests_refusal(tmp_path, ["a.py"], _item("2026-11-20T13:00:00Z")) is None


def test_stale_stamp_refused_with_path_and_times(tmp_path):
    _touch(tmp_path / "a.py")
    reason = stale_tests_refusal(tmp_path, ["a.py"], _item((EDIT - timedelta(minutes=1)).isoformat()))
    assert reason is not None and reason.startswith(STALE_TESTS_REASON)
    assert "a.py" in reason and EDIT.isoformat() in reason


def test_absent_stamp_refused(tmp_path):
    _touch(tmp_path / "a.py")
    reason = stale_tests_refusal(tmp_path, ["a.py"], {})
    assert reason is not None and reason.startswith(STALE_TESTS_REASON)


def test_unparseable_stamp_refused(tmp_path):
    _touch(tmp_path / "a.py")
    for bad in ("not a time", "", 12345, None):
        reason = stale_tests_refusal(tmp_path, ["a.py"], _item(bad))
        assert reason is not None and reason.startswith(STALE_TESTS_REASON)


def test_naive_stamp_refused_even_when_numerically_later(tmp_path):
    _touch(tmp_path / "a.py")
    reason = stale_tests_refusal(tmp_path, ["a.py"], _item("2030-01-01T00:00:00"))
    assert reason is not None and reason.startswith(STALE_TESTS_REASON)


def test_no_existing_writes_is_unaffected(tmp_path):
    assert stale_tests_refusal(tmp_path, ["missing.py"], {}) is None
    assert stale_tests_refusal(tmp_path, [], _item("garbage")) is None


def test_directory_write_counts_by_newest_file_beneath(tmp_path):
    _touch(tmp_path / "d" / "sub" / "f.py", EDIT + timedelta(hours=2))
    _touch(tmp_path / "d" / "g.py", EDIT)
    os.utime(tmp_path / "d", (EDIT.timestamp(), EDIT.timestamp()))
    assert last_edit_at(tmp_path, ["d"]) == EDIT + timedelta(hours=2)
    stale = (EDIT + timedelta(hours=1)).isoformat()
    reason = stale_tests_refusal(tmp_path, ["d"], _item(stale))
    assert reason is not None and "f.py" in reason
    assert stale_tests_refusal(tmp_path, ["d"], _item((EDIT + timedelta(hours=3)).isoformat())) is None


def test_empty_directory_write_contributes_nothing(tmp_path):
    (tmp_path / "empty").mkdir()
    assert last_edit_at(tmp_path, ["empty"]) is None
    assert stale_tests_refusal(tmp_path, ["empty"], {}) is None


RUN = "ask-20261120T000000-abc123"
LEG = EDIT + timedelta(minutes=10)


def _raw_blob(root, rel):
    data = (root / rel).read_bytes()
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


@pytest.fixture(autouse=True)
def _hash_without_git(monkeypatch):
    monkeypatch.setattr(commit, "checkin_blob_sha", _raw_blob)


def _record(tmp_path, *, leg=LEG, rev=("a.py",), rev_at=EDIT):
    """The run's `test-leg.json` (measured at `leg`) and a `measured-rev.json` naming `rev` at their current bytes."""
    run_dir = tmp_path / RECORD_DIR_ROOT / RUN
    run_dir.mkdir(parents=True, exist_ok=True)
    if leg is not None:
        (run_dir / "test-leg.json").write_text(json.dumps({"measured_at": leg.isoformat()}), encoding="utf-8")
    if rev is not None:
        blobs = {rel: _raw_blob(tmp_path, rel) for rel in rev}
        record = run_dir / "measured-rev.json"
        record.write_text(json.dumps({"blobs": blobs, "paths": list(rev)}), encoding="utf-8")
        os.utime(record, (rev_at.timestamp(), rev_at.timestamp()))


def test_a_fresh_test_leg_stands_in_for_an_absent_tests_ran_at(tmp_path):
    _touch(tmp_path / "a.py")
    _record(tmp_path)
    assert stale_tests_refusal(tmp_path, ["a.py"], {}, RUN) is None


def test_the_leg_of_another_run_or_no_run_id_is_not_consulted(tmp_path):
    _touch(tmp_path / "a.py")
    _record(tmp_path)
    for run_id in (None, "ask-20261120T000000-other1"):
        reason = stale_tests_refusal(tmp_path, ["a.py"], {}, run_id)
        assert reason is not None and reason.startswith(STALE_TESTS_REASON)


def test_a_peer_touch_after_the_leg_without_a_content_change_is_not_an_edit(tmp_path):
    _touch(tmp_path / "a.py")
    _record(tmp_path)
    _touch(tmp_path / "a.py", LEG + timedelta(hours=1))
    assert stale_tests_refusal(tmp_path, ["a.py"], {}, RUN) is None


def test_the_runs_own_content_change_after_the_leg_is_refused(tmp_path):
    _touch(tmp_path / "a.py")
    _record(tmp_path)
    (tmp_path / "a.py").write_text("changed\n", encoding="utf-8")
    _touch(tmp_path / "a.py", LEG + timedelta(hours=1))
    reason = stale_tests_refusal(tmp_path, ["a.py"], {}, RUN)
    assert reason is not None and reason.startswith(STALE_TESTS_REASON) and "a.py" in reason


def test_a_newer_write_the_measurement_does_not_name_is_refused(tmp_path):
    _touch(tmp_path / "a.py")
    _touch(tmp_path / "b.py")
    _record(tmp_path, rev=("a.py",))
    _touch(tmp_path / "b.py", LEG + timedelta(hours=1))
    reason = stale_tests_refusal(tmp_path, ["a.py", "b.py"], {}, RUN)
    assert reason is not None and "b.py" in reason


def test_a_measurement_rebuilt_after_the_leg_does_not_vouch_for_the_content(tmp_path):
    _touch(tmp_path / "a.py", LEG + timedelta(hours=1))
    _record(tmp_path, rev_at=LEG + timedelta(minutes=30))
    reason = stale_tests_refusal(tmp_path, ["a.py"], {}, RUN)
    assert reason is not None and reason.startswith(STALE_TESTS_REASON)


def test_no_measurement_record_leaves_a_newer_write_refused(tmp_path):
    _touch(tmp_path / "a.py", LEG + timedelta(hours=1))
    _record(tmp_path, rev=None)
    assert stale_tests_refusal(tmp_path, ["a.py"], {}, RUN) is not None


def test_a_directory_write_peer_touch_is_not_an_edit_but_a_changed_file_is(tmp_path):
    _touch(tmp_path / "d" / "f.py")
    _touch(tmp_path / "d" / "g.py")
    _record(tmp_path, rev=("d/f.py", "d/g.py"))
    _touch(tmp_path / "d" / "f.py", LEG + timedelta(hours=1))
    assert stale_tests_refusal(tmp_path, ["d"], {}, RUN) is None
    (tmp_path / "d" / "g.py").write_text("changed\n", encoding="utf-8")
    _touch(tmp_path / "d" / "g.py", LEG + timedelta(hours=1))
    reason = stale_tests_refusal(tmp_path, ["d"], {}, RUN)
    assert reason is not None and "d/g.py" in reason


def test_a_later_item_stamp_still_passes_over_an_older_leg(tmp_path):
    _touch(tmp_path / "a.py", LEG + timedelta(hours=1))
    _record(tmp_path)
    stamp = (LEG + timedelta(hours=2)).isoformat()
    assert stale_tests_refusal(tmp_path, ["a.py"], _item(stamp), RUN) is None


def test_halt_stamp_reads_the_record_dirs_manifest_for_the_own_diff_mtime_check(tmp_path, monkeypatch):
    from coordinator_core.git import git_state
    from coordinator_core.ops.dispatch_emit import test_leg_freshness as tlf

    head = "a" * 40
    monkeypatch.setattr(git_state, "head_sha", lambda root: head)
    run_dir = tmp_path / RECORD_DIR_ROOT / RUN
    run_dir.mkdir(parents=True)
    (run_dir / "test-leg.json").write_text(
        json.dumps({"measured_at": LEG.isoformat(), "head_sha": head}), encoding="utf-8"
    )
    (run_dir / "manifest.json").write_text(json.dumps({"own_diff_paths": ["a.py"]}), encoding="utf-8")
    _touch(tmp_path / "a.py", LEG - timedelta(minutes=1))
    assert tlf.halt_stamp(run_dir)["stale"] is False
    _touch(tmp_path / "a.py", LEG + timedelta(minutes=1))
    assert tlf.halt_stamp(run_dir)["stale"] is True


_JUDGE_PLAN = """---
title: "plan"
---

## Tasks

```yaml plan-tasks
- id: C1
  title: the work
  writes:
    - a.py
  register_rows: ["R1"]
  disposition: open
```
"""


def _judge_relayed(tmp_path, ran):
    """requirements_ledger.judge over a met verdict row as the emitted workflow relays it to the commit stage."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    ledger = rl.Ledger(
        items=(rl.Item("R1", "text R1", "pm", "2026-11-16T00:00:00Z", anchor="pm_verbatims"),), all_of_pm_ask=False,
    )
    row = {"id": "R1", "status": "met", "evidence": "verified", "essential": True, "wired": False, TESTS_RAN_AT_KEY: ran}
    return rl.judge(ledger, {"items": [row]}, repo_root=tmp_path, plan_text=_JUDGE_PLAN)


def test_judge_credits_a_relayed_item_stamp_after_the_last_write_without_a_leg(tmp_path):
    _touch(tmp_path / "a.py")
    out = _judge_relayed(tmp_path, (EDIT + timedelta(minutes=1)).isoformat())
    assert out["pass"] is True and out["failures"] == []


def test_judge_refuses_a_relayed_item_stamp_before_the_last_write(tmp_path):
    _touch(tmp_path / "a.py")
    out = _judge_relayed(tmp_path, (EDIT - timedelta(minutes=1)).isoformat())
    assert not out["pass"] and [f["reason"].startswith(STALE_TESTS_REASON) for f in out["failures"]] == [True]


def test_the_emitted_verdict_relay_forwards_the_items_tests_ran_at():
    from coordinator_core.ops.dispatch_emit import ask_compose

    fragment = ask_compose._tests_ran_at_relay_js()
    assert fragment == f"...(i.{TESTS_RAN_AT_KEY} ? {{ {TESTS_RAN_AT_KEY}: i.{TESTS_RAN_AT_KEY} }} : {{}})"
    source = Path(ask_compose.__file__).read_text(encoding="utf-8")
    assert '{_tests_ran_at_relay_js()}, "' in source


@pytest.mark.parametrize("red", ({"failing": ["t.py::test_x"]}, {"status_after": "fail"}, {"status": "error"}))
def test_a_leg_that_recorded_itself_red_is_not_credited_as_a_stamp(tmp_path, red):
    _touch(tmp_path / "a.py")
    _record(tmp_path)
    leg = tmp_path / RECORD_DIR_ROOT / RUN / "test-leg.json"
    leg.write_text(json.dumps({"measured_at": LEG.isoformat(), **red}), encoding="utf-8")
    reason = stale_tests_refusal(tmp_path, ["a.py"], {}, RUN)
    assert reason is not None and reason.startswith(STALE_TESTS_REASON)


def _unstamped_leg(tmp_path, body, *, at=LEG):
    leg = tmp_path / RECORD_DIR_ROOT / RUN / "test-leg.json"
    leg.write_text(json.dumps(body), encoding="utf-8")
    os.utime(leg, (at.timestamp(), at.timestamp()))


def test_a_green_leg_record_without_measured_at_vouches_by_its_file_mtime(tmp_path):
    _touch(tmp_path / "a.py")
    _record(tmp_path)
    _unstamped_leg(tmp_path, {"status": "pass", "tests_run": 267})
    assert stale_tests_refusal(tmp_path, ["a.py"], {}, RUN) is None
    _unstamped_leg(tmp_path, {"status": "pass", "tests_run": 267}, at=EDIT - timedelta(minutes=5))
    assert stale_tests_refusal(tmp_path, ["a.py"], {}, RUN) is not None


@pytest.mark.parametrize("body", (
    {"status": "pass", "tests_run": 0},
    {"status": "pass"},
    {"status": "fail", "tests_run": 267},
    {"status": "error", "tests_run": 267},
    {"status": "pass", "tests_run": 267, "failing": ["t.py::test_x"]},
    {"tests_run": 267},
))
def test_an_unstamped_red_or_zero_run_leg_record_never_vouches(tmp_path, body):
    _touch(tmp_path / "a.py")
    _record(tmp_path)
    _unstamped_leg(tmp_path, body)
    reason = stale_tests_refusal(tmp_path, ["a.py"], {}, RUN)
    assert reason is not None and "tests_ran_at absent" in reason


def _reverify(tmp_path, *, at, **fields):
    """An `inline_review` whose re-verify record names a sidecar file stamped `at`."""
    _touch(tmp_path / "rv.json", at)
    return {"reverify": {"status_after": "pass", "sidecar_path": "rv.json", **fields}}


def _stale_item():
    return _item((EDIT - timedelta(minutes=30)).isoformat())


def test_a_green_reverify_after_the_last_edit_stands_as_a_fresh_run(tmp_path):
    _touch(tmp_path / "a.py")
    review = _reverify(tmp_path, at=EDIT + timedelta(minutes=1))
    assert stale_tests_refusal(tmp_path, ["a.py"], _stale_item(), RUN) is not None
    assert stale_tests_refusal(tmp_path, ["a.py"], _stale_item(), RUN, review) is None


@pytest.mark.parametrize(
    "fields", ({"status_after": "fail"}, {"failing": ["t.py::test_x"]}, {"tests_run": 0}, {"reverify_error": "boom"}, {"sidecar_path": "gone.json"}),
)
def test_a_red_errored_or_unstamped_reverify_still_refuses(tmp_path, fields):
    _touch(tmp_path / "a.py")
    review = _reverify(tmp_path, at=EDIT + timedelta(minutes=1), **fields)
    reason = stale_tests_refusal(tmp_path, ["a.py"], _stale_item(), RUN, review)
    assert reason is not None and reason.startswith(STALE_TESTS_REASON)


def test_no_reverify_or_one_finished_before_the_edit_still_refuses(tmp_path):
    _touch(tmp_path / "a.py")
    early = _reverify(tmp_path, at=EDIT - timedelta(minutes=1))
    for review in (None, {}, early):
        reason = stale_tests_refusal(tmp_path, ["a.py"], _stale_item(), RUN, review)
        assert reason is not None and reason.startswith(STALE_TESTS_REASON)


def test_judge_meets_an_item_covered_by_a_later_green_reverify(tmp_path):
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    _touch(tmp_path / "a.py")
    ledger = rl.Ledger(
        items=(rl.Item("R1", "text R1", "pm", "2026-11-16T00:00:00Z", anchor="pm_verbatims"),), all_of_pm_ask=False,
    )
    row = {"id": "R1", "status": "met", "evidence": "verified", "essential": True, "wired": False,
           TESTS_RAN_AT_KEY: (EDIT - timedelta(minutes=30)).isoformat()}
    refused = rl.judge(ledger, {"items": [row]}, repo_root=tmp_path, plan_text=_JUDGE_PLAN)
    assert not refused["pass"]
    review = _reverify(tmp_path, at=EDIT + timedelta(minutes=1))
    met = rl.judge(ledger, {"items": [row]}, repo_root=tmp_path, plan_text=_JUDGE_PLAN, inline_review=review)
    assert met["pass"] is True and met["failures"] == []
    red = _reverify(tmp_path, at=EDIT + timedelta(minutes=1), status_after="fail")
    out = rl.judge(ledger, {"items": [row]}, repo_root=tmp_path, plan_text=_JUDGE_PLAN, inline_review=red)
    assert not out["pass"]


_GATE_RUN = "ask-20261120T000000-gate01"
_GATE_REL = "state/sizings/2026-11-20-gate.yaml"


def _gate_fixture(root):
    """A bound ledger-bearing run, its met verdict (every item stale-stamped) and a plan spine whose row writes `a.py`."""
    import yaml

    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    (root / ".git").mkdir()
    (root / "state" / "sizings").mkdir(parents=True)
    doc = {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "S", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "build the op"}],
    }
    (root / _GATE_REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    rl.start(root, _GATE_RUN, all_of_pm_ask=False)
    rl.bind(root, _GATE_RUN, _GATE_REL, ask_text="a raw ask")
    run_dir = root / RECORD_DIR_ROOT / _GATE_RUN
    ids = [i.id for i in rl.read_ledger(root, run_dir).items]
    stale = (EDIT - timedelta(minutes=30)).isoformat()
    verdict = {"items": [
        {"id": i, "status": "met", "evidence": "verified", "essential": True, "wired": False, TESTS_RAN_AT_KEY: stale}
        for i in ids
    ]}
    plan = _JUDGE_PLAN.replace('["R1"]', json.dumps(ids))
    return run_dir, verdict, plan


def _gate_calls(root, run_dir, verdict, plan, review):
    from coordinator_core.ops.dispatch_emit import land_run, terminal_commit_ledger

    return {
        "land_run": land_run._ledger_gate(root, run_dir, verdict, None, (), {}, plan, review, None, None)[0],
        "terminal_commit_ledger": terminal_commit_ledger._ledger_gate(
            root, run_dir, verdict, plan_text=plan, inline_review=review
        )[0],
    }


def test_the_commit_gates_meet_an_item_covered_by_a_later_green_reverify(tmp_path):
    _touch(tmp_path / "a.py")
    run_dir, verdict, plan = _gate_fixture(tmp_path)
    refused = _gate_calls(tmp_path, run_dir, verdict, plan, {})
    assert {k: (v or {}).get("refused") for k, v in refused.items()} == {
        "land_run": "ledger-unmet", "terminal_commit_ledger": "ledger-unmet",
    }
    green = _reverify(tmp_path, at=EDIT + timedelta(minutes=1))
    assert _gate_calls(tmp_path, run_dir, verdict, plan, green) == {"land_run": None, "terminal_commit_ledger": None}
    red = _reverify(tmp_path, at=EDIT + timedelta(minutes=1), status_after="fail")
    assert {k: (v or {}).get("refused") for k, v in _gate_calls(tmp_path, run_dir, verdict, plan, red).items()} == {
        "land_run": "ledger-unmet", "terminal_commit_ledger": "ledger-unmet",
    }


def test_a_green_leg_record_is_still_credited(tmp_path):
    _touch(tmp_path / "a.py")
    _record(tmp_path)
    leg = tmp_path / RECORD_DIR_ROOT / RUN / "test-leg.json"
    leg.write_text(json.dumps({"measured_at": LEG.isoformat(), "status_after": "pass", "failing": []}), encoding="utf-8")
    assert stale_tests_refusal(tmp_path, ["a.py"], {}, RUN) is None


CHILD = "warp-20261120T010000-child1"


def _resumed_child(tmp_path, parent=RUN):
    child_dir = tmp_path / RECORD_DIR_ROOT / CHILD
    child_dir.mkdir(parents=True, exist_ok=True)
    (child_dir / "run.json").write_text(json.dumps({"resumed_from": parent}), encoding="utf-8")


def test_a_resumed_run_is_credited_with_the_leg_of_the_run_it_resumed(tmp_path):
    _touch(tmp_path / "a.py")
    _record(tmp_path)
    _unstamped_leg(tmp_path, {"status": "pass", "tests_run": 218})
    _resumed_child(tmp_path)
    assert stale_tests_refusal(tmp_path, ["a.py"], {}, CHILD) is None
    _touch(tmp_path / "a.py", LEG + timedelta(hours=1))
    assert stale_tests_refusal(tmp_path, ["a.py"], {}, CHILD) is None
    (tmp_path / "a.py").write_text("changed\n", encoding="utf-8")
    _touch(tmp_path / "a.py", LEG + timedelta(hours=1))
    reason = stale_tests_refusal(tmp_path, ["a.py"], {}, CHILD)
    assert reason is not None and "a.py" in reason


@pytest.mark.parametrize("body", (
    {"status": "fail", "tests_run": 218},
    {"status": "pass", "tests_run": 0},
))
def test_a_resumed_run_is_refused_when_the_ancestor_leg_is_red_or_ran_nothing(tmp_path, body):
    _touch(tmp_path / "a.py")
    _record(tmp_path)
    _unstamped_leg(tmp_path, body)
    _resumed_child(tmp_path)
    assert stale_tests_refusal(tmp_path, ["a.py"], {}, CHILD) is not None


def test_a_resumed_run_with_no_leg_anywhere_in_its_chain_is_refused(tmp_path):
    _touch(tmp_path / "a.py")
    _record(tmp_path, leg=None)
    _resumed_child(tmp_path)
    assert stale_tests_refusal(tmp_path, ["a.py"], {}, CHILD) is not None


def _leg_file(tmp_path, name, body, run=RUN):
    run_dir = tmp_path / RECORD_DIR_ROOT / run
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / name).write_text(json.dumps(body), encoding="utf-8")


_GREEN = {"status_after": "pass", "tests_run": 12}


@pytest.mark.parametrize("name", ("halt-reverify-tests.json", "reverify-tests.json", "test-leg.json"))
def test_a_green_leg_record_stamped_after_the_edit_clears_without_a_sidecar_path(tmp_path, name):
    _touch(tmp_path / "a.py")
    _record(tmp_path, leg=None)
    _leg_file(tmp_path, name, {**_GREEN, TESTS_RAN_AT_KEY: LEG.isoformat()})
    assert stale_tests_refusal(tmp_path, ["a.py"], {}, RUN, {"reverify": {"status_after": "pass"}}) is None
    assert stale_tests_refusal(tmp_path, ["a.py"], {}, RUN) is None


def test_the_same_record_older_than_an_edit_is_refused(tmp_path):
    _touch(tmp_path / "a.py")
    _record(tmp_path, leg=None)
    _leg_file(tmp_path, "halt-reverify-tests.json", {**_GREEN, TESTS_RAN_AT_KEY: (EDIT - timedelta(minutes=5)).isoformat()})
    reason = stale_tests_refusal(tmp_path, ["a.py"], {}, RUN)
    assert reason is not None and STALE_TESTS_REASON in reason


@pytest.mark.parametrize("extra", (
    {"status_after": "fail"},
    {"tests_run": 0},
    {"failing": ["t.py::test_x"]},
    {"over_budget": True},
))
def test_a_red_empty_or_over_budget_leg_record_never_vouches(tmp_path, extra):
    _touch(tmp_path / "a.py")
    _record(tmp_path, leg=None)
    _leg_file(tmp_path, "reverify-tests.json", {**_GREEN, TESTS_RAN_AT_KEY: LEG.isoformat(), **extra})
    assert stale_tests_refusal(tmp_path, ["a.py"], {}, RUN) is not None


def test_the_newest_stamp_across_the_run_records_wins(tmp_path):
    _touch(tmp_path / "a.py", LEG + timedelta(minutes=30))
    _record(tmp_path, leg=None, rev_at=LEG + timedelta(minutes=30))
    _leg_file(tmp_path, "halt-reverify-tests.json", {**_GREEN, TESTS_RAN_AT_KEY: LEG.isoformat()})
    assert stale_tests_refusal(tmp_path, ["a.py"], {}, RUN) is not None
    _leg_file(tmp_path, "reverify-tests.json", {**_GREEN, TESTS_RAN_AT_KEY: (LEG + timedelta(hours=1)).isoformat()})
    assert stale_tests_refusal(tmp_path, ["a.py"], {}, RUN) is None


def test_a_stale_rerun_leg_after_the_last_edit_clears_the_refusal(tmp_path):
    _touch(tmp_path / "a.py")
    _record(tmp_path, leg=None)
    assert stale_tests_refusal(tmp_path, ["a.py"], {}, RUN) is not None
    _leg_file(tmp_path, "test-leg.json", {**_GREEN, "measured_at": LEG.isoformat()})
    assert stale_tests_refusal(tmp_path, ["a.py"], {}, RUN) is None


@pytest.mark.parametrize("wider, fresh", (
    (None, True),
    ({**_GREEN, "measured_at": (EDIT - timedelta(hours=1)).isoformat()}, True),
    ({"status_after": "fail", "tests_run": 12, "failing": ["t.py::x"]}, False),
))
def test_the_stale_rerun_record_counts_only_while_the_wider_leg_is_not_red(tmp_path, wider, fresh):
    _touch(tmp_path / "a.py")
    _record(tmp_path, leg=None)
    if wider is not None:
        _leg_file(tmp_path, "test-leg.json", wider)
    narrow = {**_GREEN, "measured_at": LEG.isoformat(), TESTS_RAN_AT_KEY: LEG.isoformat()}
    _leg_file(tmp_path, "stale-rerun-leg.json", narrow)
    assert (stale_tests_refusal(tmp_path, ["a.py"], {}, RUN) is None) is fresh


def test_other_evidence_keeps_its_weight_under_a_red_wider_leg(tmp_path):
    _touch(tmp_path / "a.py")
    _record(tmp_path, leg=None)
    _leg_file(tmp_path, "test-leg.json", {"status_after": "fail", "tests_run": 12, "failing": ["t.py::x"]})
    assert stale_tests_refusal(tmp_path, ["a.py"], _item(LEG.isoformat()), RUN) is None


def test_a_resumed_run_reads_the_ancestor_reverify_record(tmp_path):
    _touch(tmp_path / "a.py")
    _record(tmp_path, leg=None)
    _leg_file(tmp_path, "test-leg.json", {"status": "fail"})
    _leg_file(tmp_path, "reverify-tests.json", {**_GREEN, TESTS_RAN_AT_KEY: LEG.isoformat()})
    _resumed_child(tmp_path)
    assert stale_tests_refusal(tmp_path, ["a.py"], {}, CHILD) is None


def test_a_run_json_cycle_does_not_loop(tmp_path):
    _touch(tmp_path / "a.py")
    _resumed_child(tmp_path, parent=CHILD)
    assert stale_tests_refusal(tmp_path, ["a.py"], {}, CHILD) is not None


def _committed_repo(tmp_path):
    import subprocess

    git_setup.run(["git", "init", "-q", str(tmp_path)], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    (tmp_path / "a.py").write_bytes(b"x = 1\n")
    (tmp_path / "b.py").write_bytes(b"y = 1\n")
    git_setup.run(["git", "-C", str(tmp_path), "add", "a.py", "b.py"], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    git_setup.run(
        ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base"],
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def test_no_net_restore_to_head_bytes_does_not_gate(tmp_path):
    _committed_repo(tmp_path)
    (tmp_path / "a.py").write_bytes(b"x = 1\n")
    _touch(tmp_path / "a.py", EDIT + timedelta(hours=1))
    assert stale_tests_refusal(tmp_path, ["a.py"], _item(None)) is None


def test_no_net_write_beside_a_real_edit_still_gates_on_the_edit(tmp_path):
    _committed_repo(tmp_path)
    _touch(tmp_path / "a.py", EDIT + timedelta(hours=2))
    (tmp_path / "b.py").write_bytes(b"y = 2\n")
    _touch(tmp_path / "b.py", EDIT)
    reason = stale_tests_refusal(tmp_path, ["a.py", "b.py"], _item(None))
    assert reason is not None and "newest write b.py" in reason


def test_stamp_green_leg_stamps_a_green_record_with_the_tested_blobs(tmp_path):
    from coordinator_core.ops.dispatch_emit.ledger_test_freshness import stamp_green_leg

    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    out = stamp_green_leg({**_GREEN}, tmp_path, ["a.py", "a.py"])
    assert datetime.fromisoformat(out[TESTS_RAN_AT_KEY]).tzinfo is not None
    assert out["covered_writes"] == ["a.py"] and out["tested_blobs"] == {"a.py": _raw_blob(tmp_path, "a.py")}


_RED = {"status_after": "fail", "failing": ["t.py::a", "t.py::b"], "pre_existing": ["t.py::a", "t.py::b"]}


@pytest.mark.parametrize("extra, credited", (
    ({}, True),
    ({"failing": ["t.py::a"]}, True),
    ({"pre_existing": [{"nodeid": "t.py::a"}, {"nodeid": "t.py::b"}]}, True),
    ({"failing": ["t.py::a", "t.py::c"]}, False),
    ({"pre_existing": []}, False),
    ({"pre_existing": None}, False),
    ({"unverified_at_base": ["t.py::a"]}, False),
    ({"over_budget": True}, False),
    ({"tests_run": 0}, False),
    ({"status_after": "error"}, False),
))
def test_leg_credit_credits_a_red_record_only_when_every_failure_is_pre_existing(extra, credited):
    from coordinator_core.ops.dispatch_emit.ledger_test_freshness import leg_credit

    assert leg_credit({**_GREEN, **_RED, **extra}) is credited


def test_leg_credit_normalises_backslash_node_ids():
    from coordinator_core.ops.dispatch_emit.ledger_test_freshness import leg_credit

    assert leg_credit({**_GREEN, **_RED, "failing": ["pkg\\t.py::a"], "pre_existing": ["pkg/t.py::a"]}) is True


def test_stamp_green_leg_stamps_a_pre_existing_only_red_record_and_refuses_another_failure(tmp_path):
    from coordinator_core.ops.dispatch_emit.ledger_test_freshness import stamp_green_leg

    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    out = stamp_green_leg({**_GREEN, **_RED}, tmp_path, ["a.py"])
    assert out["covered_writes"] == ["a.py"] and TESTS_RAN_AT_KEY in out
    out = stamp_green_leg({**_GREEN, **_RED, "failing": ["t.py::a", "t.py::new"]}, tmp_path, ["a.py"])
    assert TESTS_RAN_AT_KEY not in out


def test_a_pre_existing_red_leg_clears_the_refusal_only_when_it_covered_the_newest_write(tmp_path):
    from coordinator_core.ops.dispatch_emit.ledger_test_freshness import stamp_green_leg

    _touch(tmp_path / "a.py", EDIT)
    _touch(tmp_path / "new_test.py", EDIT + timedelta(minutes=1))
    _record(tmp_path, leg=None, rev=("a.py", "new_test.py"), rev_at=EDIT + timedelta(minutes=1))
    writes = ["a.py", "new_test.py"]
    covers = stamp_green_leg({**_GREEN, **_RED}, tmp_path, writes)
    _leg_file(tmp_path, "test-leg.json", {**covers, TESTS_RAN_AT_KEY: (EDIT + timedelta(hours=1)).isoformat()})
    assert stale_tests_refusal(tmp_path, writes, {}, RUN) is None
    misses = stamp_green_leg({**_GREEN, **_RED}, tmp_path, ["a.py"])
    _leg_file(tmp_path, "test-leg.json", {**misses, TESTS_RAN_AT_KEY: (EDIT + timedelta(hours=1)).isoformat()})
    reason = stale_tests_refusal(tmp_path, writes, {}, RUN)
    assert reason is not None and STALE_TESTS_REASON in reason


def test_a_pre_existing_red_leg_left_under_scratch_is_read_when_the_record_dir_is_state(tmp_path):
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT
    from coordinator_core.ops.dispatch_emit.ledger_test_freshness import stamp_green_leg

    _touch(tmp_path / "new_test.py")
    _record(tmp_path, leg=None, rev=("new_test.py",))
    leg = stamp_green_leg({**_GREEN, **_RED}, tmp_path, ["new_test.py"])
    scratch = tmp_path / RUN_DIR_ROOT / RUN
    scratch.mkdir(parents=True)
    (scratch / "halt-reverify-tests.json").write_text(
        json.dumps({**leg, TESTS_RAN_AT_KEY: LEG.isoformat()}), encoding="utf-8"
    )
    assert stale_tests_refusal(tmp_path, ["new_test.py"], {}, RUN) is None


@pytest.mark.parametrize("extra, credited", (
    ({}, True),
    ({"failing": ["t.py::a", "t.py::c"]}, False),
))
def test_the_red_leg_gate_matches_the_stamp_for_a_sidecar_the_ledger_reads(tmp_path, extra, credited):
    from coordinator_core.ops.dispatch_emit.ledger_test_freshness import stamp_green_leg

    _touch(tmp_path / "new_test.py")
    _record(tmp_path, leg=None, rev=("new_test.py",))
    leg = stamp_green_leg({**_GREEN, **_RED, **extra}, tmp_path, ["new_test.py"])
    leg[TESTS_RAN_AT_KEY] = LEG.isoformat()
    _leg_file(tmp_path, "test-leg.json", leg)
    assert (stale_tests_refusal(tmp_path, ["new_test.py"], {}, RUN) is None) is credited


def _stamped_leg(tmp_path, paths=("a.py",), **extra):
    from coordinator_core.ops.dispatch_emit.ledger_test_freshness import stamp_green_leg

    leg = stamp_green_leg({**_GREEN, **extra}, tmp_path, list(paths))
    leg[TESTS_RAN_AT_KEY] = LEG.isoformat()
    _leg_file(tmp_path, "test-leg.json", leg)
    leg_path = tmp_path / RECORD_DIR_ROOT / RUN / "test-leg.json"
    os.utime(leg_path, (LEG.timestamp(), LEG.timestamp()))


def test_an_identical_bytes_rewrite_after_a_pre_existing_red_leg_with_no_measured_at_is_not_an_edit(tmp_path):
    _touch(tmp_path / "a.py")
    _stamped_leg(tmp_path, **_RED)
    (tmp_path / "a.py").write_bytes((tmp_path / "a.py").read_bytes())
    _touch(tmp_path / "a.py", LEG + timedelta(hours=1))
    assert stale_tests_refusal(tmp_path, ["a.py"], {}, RUN) is None
    (tmp_path / "a.py").write_text("changed\n", encoding="utf-8")
    _touch(tmp_path / "a.py", LEG + timedelta(hours=1))
    assert stale_tests_refusal(tmp_path, ["a.py"], {}, RUN) is not None


def test_an_identical_bytes_rewrite_after_the_leg_is_not_an_edit(tmp_path):
    _touch(tmp_path / "a.py")
    _stamped_leg(tmp_path)
    (tmp_path / "a.py").write_bytes((tmp_path / "a.py").read_bytes())
    _touch(tmp_path / "a.py", LEG + timedelta(hours=1))
    assert stale_tests_refusal(tmp_path, ["a.py"], {}, RUN) is None


def test_a_changed_byte_after_the_leg_is_refused_despite_tested_blobs(tmp_path):
    _touch(tmp_path / "a.py")
    _stamped_leg(tmp_path)
    (tmp_path / "a.py").write_text("changed\n", encoding="utf-8")
    _touch(tmp_path / "a.py", LEG + timedelta(hours=1))
    reason = stale_tests_refusal(tmp_path, ["a.py"], {}, RUN)
    assert reason is not None and reason.startswith(STALE_TESTS_REASON)


def test_a_newer_write_no_credited_leg_tested_is_refused(tmp_path):
    _touch(tmp_path / "a.py")
    _touch(tmp_path / "b.py")
    _stamped_leg(tmp_path, paths=("a.py",))
    _touch(tmp_path / "b.py", LEG + timedelta(hours=1))
    reason = stale_tests_refusal(tmp_path, ["a.py", "b.py"], {}, RUN)
    assert reason is not None and reason.startswith(STALE_TESTS_REASON)


def test_a_rewrite_identical_to_an_uncredited_legs_blobs_is_refused(tmp_path):
    _touch(tmp_path / "a.py")
    _stamped_leg(tmp_path)
    leg = json.loads((tmp_path / RECORD_DIR_ROOT / RUN / "test-leg.json").read_text(encoding="utf-8"))
    _leg_file(tmp_path, "test-leg.json", {**leg, "status_after": "fail", "failing": ["t.py::x"]})
    _touch(tmp_path / "a.py", LEG + timedelta(hours=1))
    assert stale_tests_refusal(tmp_path, ["a.py"], {}, RUN) is not None


def test_an_unreadable_hash_is_not_a_content_match(tmp_path, monkeypatch):
    _touch(tmp_path / "a.py")
    _stamped_leg(tmp_path)
    _touch(tmp_path / "a.py", LEG + timedelta(hours=1))
    monkeypatch.setattr(commit, "checkin_blob_sha", lambda root, rel: None)
    assert stale_tests_refusal(tmp_path, ["a.py"], {}, RUN) is not None


@pytest.mark.parametrize("extra", ({"status_after": "fail"}, {"tests_run": 0}, {"failing": ["t"]}, {"over_budget": True}))
def test_stamp_green_leg_leaves_a_non_green_record_unstamped(tmp_path, extra):
    from coordinator_core.ops.dispatch_emit.ledger_test_freshness import stamp_green_leg

    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    out = stamp_green_leg({**_GREEN, **extra}, tmp_path, ["a.py"])
    assert TESTS_RAN_AT_KEY not in out and "tested_blobs" not in out


_CATALOG = "coordinator_core/contract/op-catalog.json"
_PAST = _item((EDIT - timedelta(hours=1)).isoformat())


def test_generated_artifact_paths_are_the_emitter_outputs_posix_relative() -> None:
    from coordinator_core.ops.dispatch_emit.ledger_test_freshness import generated_artifact_paths

    assert generated_artifact_paths() == frozenset(
        {_CATALOG, "coordinator_core/contract/mcp-tools.json", "docs/reference/op-catalog.md"}
    )


@pytest.mark.parametrize(
    "write",
    (_CATALOG, "coordinator_core\\contract\\op-catalog.json", "./" + _CATALOG, "docs/reference/op-catalog.md"),
)
def test_a_generated_artifact_edited_after_the_stamp_is_not_an_edit(tmp_path, write) -> None:
    _touch(tmp_path / write.replace("\\", "/").removeprefix("./"))
    assert stale_tests_refusal(tmp_path, [write], _PAST) is None


def test_a_generated_artifact_beside_a_newer_py_refuses_naming_the_py(tmp_path) -> None:
    _touch(tmp_path / _CATALOG, EDIT + timedelta(hours=1))
    _touch(tmp_path / "a.py")
    reason = stale_tests_refusal(tmp_path, [_CATALOG, "a.py"], _PAST)
    assert reason is not None and "a.py" in reason and "op-catalog" not in reason


def test_a_non_emitter_json_under_the_contract_dir_still_refuses(tmp_path) -> None:
    _touch(tmp_path / "coordinator_core/contract/other.json")
    assert stale_tests_refusal(tmp_path, ["coordinator_core/contract/other.json"], _PAST) is not None


def test_an_unimportable_emitter_excludes_nothing(tmp_path, monkeypatch) -> None:
    import sys

    import coordinator_core.contract as contract
    from coordinator_core.ops.dispatch_emit import ledger_test_freshness as ltf

    monkeypatch.setitem(sys.modules, "coordinator_core.contract.emit_op_catalog", None)
    monkeypatch.delattr(contract, "emit_op_catalog", raising=False)
    ltf.generated_artifact_paths.cache_clear()
    try:
        assert ltf.generated_artifact_paths() == frozenset()
        _touch(tmp_path / _CATALOG)
        assert stale_tests_refusal(tmp_path, [_CATALOG], _PAST) is not None
    finally:
        monkeypatch.undo()
        ltf.generated_artifact_paths.cache_clear()
