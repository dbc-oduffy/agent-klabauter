"""ledger_scan: codex-usage ledger records in scan_run shape, satisfying usage_record.defects."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.usage import host_usage
from coordinator_core.usage.usage_record import defects

PARENT = "11111111-1111-1111-1111-111111111111"
CHILD_A = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
CHILD_B = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"


def _rec(child, provider, model, usage, request, stamp="2026-12-10T10:00:00+00:00", kind="coordinator_usage",
         run_id="r"):
    payload = {
        "session_id": child, "parent_session_id": PARENT, "request_id": request, "provider": provider,
        "model": model, "usage_format": "coordinator-canonical-v1", "usage": usage,
    }
    if run_id:
        payload["run_id"] = run_id
    return {"type": kind, "timestamp": stamp, "payload": payload}


def _ledger(tmp_path: Path, records, raw_lines=()) -> Path:
    base = tmp_path / "codex-usage"
    base.mkdir()
    lines = [json.dumps(r) for r in records] + list(raw_lines)
    (base / f"{PARENT}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return base


def _usage(uncached, out, read, write=0):
    return {"input_tokens": uncached, "output_tokens": out, "cache_read_input_tokens": read, "cache_creation_input_tokens": write}


@pytest.mark.parametrize(
    "provider,model",
    [("codex", "gpt-5.5"), ("muse", "muse-1"), ("grok", "grok-4")],
)
def test_each_backend_yields_a_populated_record(tmp_path, provider, model):
    base = _ledger(tmp_path, [_rec(CHILD_A, provider, model, _usage(700, 50, 300), "fire:1")])
    scan = host_usage.ledger_scan(PARENT, "r", ledger_dir=base)
    assert scan is not None
    assert defects(scan) == []
    (agent,) = scan["agents"]
    assert agent["agent_id"] == CHILD_A and agent["model"] == model and agent["label"] == provider
    assert scan["run_total"]["input_tokens"] == 700
    assert scan["run_total"]["cache_read_input_tokens"] == 300
    assert scan["by_model"][model]["agents"] == 1


def test_input_excludes_cache_reads_so_prompt_is_not_double_counted(tmp_path):
    total_prompt, cached = 1000, 300
    base = _ledger(tmp_path, [_rec(CHILD_A, "muse", "muse-1", _usage(total_prompt - cached, 20, cached), "fire:1")])
    total = host_usage.ledger_scan(PARENT, "r", ledger_dir=base)["run_total"]
    assert total["input_tokens"] + total["cache_read_input_tokens"] == total_prompt
    assert total["total_tokens"] == total_prompt + 20


def test_one_agent_per_child_with_summed_requests_and_run_total(tmp_path):
    records = [
        _rec(CHILD_A, "codex", "gpt-5.5", _usage(10, 1, 5), "f:1"),
        _rec(CHILD_A, "codex", "gpt-5.5", _usage(20, 2, 6), "f:2"),
        _rec(CHILD_B, "grok", "grok-4", _usage(30, 3, 7), "f:3"),
    ]
    scan = host_usage.ledger_scan(PARENT, "r", ledger_dir=_ledger(tmp_path, records))
    by_id = {a["agent_id"]: a for a in scan["agents"]}
    assert by_id[CHILD_A]["input_tokens"] == 30 and by_id[CHILD_A]["cache_read_input_tokens"] == 11
    assert scan["run_total"]["input_tokens"] == 60
    assert scan["run_total"]["output_tokens"] == 6
    assert defects(scan) == []


def test_a_request_id_seen_twice_counts_once(tmp_path):
    rec = _rec(CHILD_A, "codex", "gpt-5.5", _usage(10, 1, 5), "f:1")
    scan = host_usage.ledger_scan(PARENT, "r", ledger_dir=_ledger(tmp_path, [rec, rec]))
    assert scan["run_total"]["input_tokens"] == 10


def test_exclude_providers_drops_claude_records_and_is_empty_when_only_claude(tmp_path):
    records = [
        _rec(CHILD_A, "claude", "claude-sonnet-5-5", _usage(100, 10, 50), "f:1"),
        _rec(CHILD_B, "muse", "muse-1", _usage(30, 3, 7), "f:2"),
    ]
    base = _ledger(tmp_path, records)
    scan = host_usage.ledger_scan(PARENT, "r", exclude_providers=("claude",), ledger_dir=base)
    assert [a["agent_id"] for a in scan["agents"]] == [CHILD_B]
    assert scan["run_total"]["input_tokens"] == 30
    kept = host_usage.ledger_scan(PARENT, "r", ledger_dir=base)
    assert {a["agent_id"] for a in kept["agents"]} == {CHILD_A, CHILD_B}
    sub = tmp_path / "only-claude"
    sub.mkdir()
    only = _ledger(sub, [records[0]])
    assert host_usage.ledger_scan(PARENT, "r", exclude_providers=("claude",), ledger_dir=only) is None


def test_window_bounds_the_record_timestamp(tmp_path):
    records = [
        _rec(CHILD_A, "codex", "gpt-5.5", _usage(10, 1, 0), "f:1", stamp="2026-12-10T09:00:00+00:00"),
        _rec(CHILD_B, "codex", "gpt-5.5", _usage(20, 1, 0), "f:2", stamp="2026-12-10T11:00:00+00:00"),
    ]
    base = _ledger(tmp_path, records)
    scan = host_usage.ledger_scan(PARENT, "r", window=("2026-12-10T10:00:00Z", "2026-12-10T12:00:00Z"), ledger_dir=base)
    assert [a["agent_id"] for a in scan["agents"]] == [CHILD_B]
    assert host_usage.ledger_scan(PARENT, "r", window=(None, "2026-12-10T08:00:00+00:00"), ledger_dir=base) is None


def test_execution_records_malformed_lines_and_bad_counters_are_skipped(tmp_path):
    records = [
        _rec(CHILD_A, "codex", "gpt-5.5", _usage(10, 1, 0), "f:1", kind="coordinator_execution"),
        _rec(CHILD_A, "codex", "gpt-5.5", {"input_tokens": 5}, "f:2"),
        _rec(CHILD_B, "muse", "muse-1", _usage(8, 2, 1), "f:3"),
    ]
    base = _ledger(tmp_path, records, raw_lines=["{not json coordinator_usage"])
    scan = host_usage.ledger_scan(PARENT, "r", ledger_dir=base)
    assert [a["agent_id"] for a in scan["agents"]] == [CHILD_B]


def test_unknown_model_is_labelled_and_counted_unpriced(tmp_path):
    base = _ledger(tmp_path, [_rec(CHILD_A, "codex", None, _usage(10, 1, 0), "f:1")])
    scan = host_usage.ledger_scan(PARENT, "r", ledger_dir=base)
    assert defects(scan) == []
    assert scan["agents"][0]["model"] == "unknown" and scan["agents"][0]["usd"] is None
    assert scan["run_total"]["unpriced_tokens"] == 11


def test_only_this_runs_records_count_and_unkeyed_are_unattributed(tmp_path):
    records = [
        _rec(CHILD_A, "codex", "gpt-5.5", _usage(10, 1, 0), "f:1"),
        _rec(CHILD_B, "codex", "gpt-5.5", _usage(20, 1, 0), "f:2", run_id="other"),
        _rec("cccccccc", "muse", "muse-1", _usage(30, 1, 0), "f:3", run_id=None),
    ]
    scan = host_usage.ledger_scan(PARENT, "r", ledger_dir=_ledger(tmp_path, records))
    assert [a["agent_id"] for a in scan["agents"]] == [CHILD_A]
    assert scan["run_total"]["input_tokens"] == 10
    assert scan["unattributed_agents"] == 1


def test_only_unkeyed_records_give_an_empty_scan_not_none(tmp_path):
    records = [_rec(CHILD_A, "codex", "gpt-5.5", _usage(10, 1, 0), "f:1", run_id=None)]
    scan = host_usage.ledger_scan(PARENT, "r", ledger_dir=_ledger(tmp_path, records))
    assert scan["agents"] == [] and scan["unattributed_agents"] == 1
    assert scan["run_total"]["total_tokens"] == 0


def test_unpriced_only_model_totals_null_not_zero(tmp_path):
    base = _ledger(tmp_path, [_rec(CHILD_A, "muse", "muse-nope", _usage(10, 1, 0), "f:1")])
    scan = host_usage.ledger_scan(PARENT, "r", ledger_dir=base)
    assert scan["by_model"]["muse-nope"]["usd"] is None and scan["run_total"]["usd"] is None


def test_missing_ledger_and_unsafe_parent_return_none(tmp_path):
    assert host_usage.ledger_scan(PARENT, "r", ledger_dir=tmp_path) is None
    assert host_usage.ledger_scan("../escape", "r", ledger_dir=tmp_path) is None
    assert host_usage.ledger_scan("", "r", ledger_dir=tmp_path) is None


def test_default_ledger_dir_is_settings_home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    ledger = tmp_path / "state" / "codex-usage"
    ledger.mkdir(parents=True)
    (ledger / f"{PARENT}.jsonl").write_text(
        json.dumps(_rec(CHILD_A, "muse", "muse-1", _usage(4, 1, 2), "f:1")) + "\n", encoding="utf-8"
    )
    scan = host_usage.ledger_scan(PARENT, "r")
    assert scan is not None and scan["run_total"]["input_tokens"] == 4


def test_claude_one_hour_cache_writes_price_above_five_minute_writes(tmp_path):
    model = "claude-opus-5-6"
    short = _usage(0, 0, 0, write=1_000_000)
    long = {**short, "cache_creation": {"ephemeral_1h_input_tokens": 1_000_000}}
    base = _ledger(tmp_path, [
        _rec(CHILD_A, "claude", model, short, "f:1"),
        _rec(CHILD_B, "claude", model, long, "f:2"),
    ])
    scan = host_usage.ledger_scan(PARENT, "r", ledger_dir=base)
    by_id = {a["agent_id"]: a for a in scan["agents"]}
    assert by_id[CHILD_A]["usd"] == pytest.approx(4 * 1.25)
    assert by_id[CHILD_B]["usd"] == pytest.approx(4 * 2.0)
