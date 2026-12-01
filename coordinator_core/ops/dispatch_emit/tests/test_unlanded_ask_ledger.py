"""open_asks reads the unlanded-ask ledger: newest run per sizing, settled dropped, bad file empty."""

import json

from coordinator_core.ops.dispatch_emit import unlanded_ask_ledger as ledger


def _write(root, state):
    d = root / ledger.STATE_DIR
    d.mkdir(parents=True)
    (d / ledger.STATE_FILE).write_text(json.dumps(state), encoding="utf-8")


def _n(run, ended, cause="halted", **extra):
    return {"run": run, "cause": cause, "ended": ended, "call": f"call-{run}", **extra}


def test_one_entry_per_stem_newest_run(tmp_path):
    _write(tmp_path, {"notified": {
        "a|run-a1|halted": _n("run-a1", 10.0),
        "a|run-a2|refired": _n("run-a2", 30.0, cause="refired", ses="s1", own="s2"),
        "b|run-b1|halted": _n("run-b1", 20.0),
    }, "settled": {}})
    got = ledger.open_asks(tmp_path)
    assert [e["stem"] for e in got] == ["b", "a"]
    a = got[1]
    assert (a["run"], a["cause"], a["ended"], a["call"], a["ses"], a["own"]) == (
        "run-a2", "refired", 30.0, "call-run-a2", "s1", "s2")


def test_settled_run_dropped_and_older_run_does_not_resurface(tmp_path):
    _write(tmp_path, {"notified": {
        "a|run-a1|halted": _n("run-a1", 10.0),
        "a|run-a2|halted": _n("run-a2", 30.0),
        "b|run-b1|halted": _n("run-b1", 20.0),
    }, "settled": {"run-a2": "landed"}})
    assert [e["stem"] for e in ledger.open_asks(tmp_path)] == ["b"]


def test_unsettled_ask_still_listed(tmp_path):
    _write(tmp_path, {"notified": {"a|run-a1|halted": _n("run-a1", 10.0)}, "settled": {"other": "landed"}})
    assert [e["run"] for e in ledger.open_asks(tmp_path)] == ["run-a1"]


def test_missing_unreadable_or_malformed_ledger_is_empty(tmp_path):
    assert ledger.open_asks(tmp_path) == []
    d = tmp_path / ledger.STATE_DIR
    d.mkdir(parents=True)
    (d / ledger.STATE_FILE).write_text("{not json", encoding="utf-8")
    assert ledger.open_asks(tmp_path) == []
    (d / ledger.STATE_FILE).write_text("[1]", encoding="utf-8")
    assert ledger.open_asks(tmp_path) == []
    (d / ledger.STATE_FILE).write_text(json.dumps({"notified": {"a|r|c": "x", "b|r|c": {"run": "r"}}}), encoding="utf-8")
    assert ledger.open_asks(tmp_path) == []


def test_landed_stem_is_dropped_whatever_its_run(tmp_path):
    _write(tmp_path, {"notified": {
        "a-aaaaa1|run-a1|halted": _n("run-a1", 10.0),
        "b-bbbbb2|run-b1|halted": _n("run-b1", 20.0),
    }, "settled": {}, "landed": {"a-aaaaa1": "abc123def456"}})
    assert [e["stem"] for e in ledger.open_asks(tmp_path)] == ["b-bbbbb2"]


def test_a_malformed_landed_map_drops_nothing(tmp_path):
    _write(tmp_path, {"notified": {"a-aaaaa1|run-a1|halted": _n("run-a1", 10.0)}, "settled": {}, "landed": ["a-aaaaa1"]})
    assert [e["stem"] for e in ledger.open_asks(tmp_path)] == ["a-aaaaa1"]
