from __future__ import annotations

import json

from coordinator_core.session import external_registry
from coordinator_core.tui_status import agy, fields
from pathlib import Path
import pytest

WF_ID = "abcdef01-2345-4678-89ab-cdef01234567"


def peers(tmp_path, monkeypatch, rows) -> None:
    path = tmp_path / "peers.json"
    path.write_text(json.dumps({"peers": rows}), encoding="utf-8")
    monkeypatch.setattr(fields, "peers_path", lambda: path)
    monkeypatch.setattr(external_registry, "lookup", lambda sid: None)


def test_name_by_session_or_conversation_id_cost_from_cost(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peers(tmp_path, monkeypatch, [{"vendor": "agy", "target": "conv1", "name": "agy-one"}])
    out = agy.line({"session_id": "s1", "conversation_id": "conv1", "cost": 0.5})
    assert out == "agy-one · unknown · unknown · ▱▱▱▱▱ – · ~$0.50"


def test_window_figures_without_a_threshold_render_context_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peers(tmp_path, monkeypatch, [])
    out = agy.line({"context_window_size": 1000, "used_percentage": 10, "remaining_percentage": 90})
    assert out == "unknown · unknown · unknown · ▱▱▱▱▱ – · unknown"


def test_a_reported_threshold_renders_the_rising_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peers(tmp_path, monkeypatch, [])
    out = agy.line({"context_window": {"remaining_percentage": 60, "auto_compact_threshold_percent": 80}})
    assert out == "unknown · unknown · unknown · ▰▰▱▱▱ 50% · unknown"


def test_missing_zero_or_bool_cost_is_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peers(tmp_path, monkeypatch, [])
    for cost in (None, 0, 0.0, True, "1.0", {}):
        assert agy.line({"cost": cost}).endswith("unknown")


def test_leg_record_prints_roster_name_and_unknown_id_stays_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peers(tmp_path, monkeypatch, [])
    legs = tmp_path / "agy-legs"
    legs.mkdir()
    conv = "11111111-2222-3333-4444-555555555555"
    (legs / f"{conv}.json").write_text(json.dumps({"conversation": conv, "pid": 1, "cwd": str(tmp_path)}),
                                       encoding="utf-8")
    out = agy.line({"session_id": "s1", "conversation_id": conv, "cost": 0.5})
    assert out.startswith(f"agy-{tmp_path.name}-") and out.endswith("unknown · unknown · ▱▱▱▱▱ – · ~$0.50")
    assert agy.line({"conversation_id": "22222222-2222-3333-4444-555555555555"}).startswith("unknown")


def test_ambiguous_match_prints_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peers(tmp_path, monkeypatch, [{"vendor": "agy", "target": "s1", "name": "a"},
                                  {"vendor": "agy", "target": "c1", "name": "b"}])
    assert agy.line({"session_id": "s1", "conversation_id": "c1"}).startswith("unknown")


PROBE = {
    "session_id": "s1", "conversation_id": "c1",
    "model": {"id": "Gemini 3.8 Flash (Medium)", "display_name": "Gemini 3.8 Flash (Medium)", "effort": "medium"},
    "context_window": {"total_input_tokens": 19482, "total_output_tokens": 33, "context_window_size": 1048576,
                       "used_percentage": 1.86, "remaining_percentage": 98.14,
                       "current_usage": {"input_tokens": 14555, "output_tokens": 33,
                                         "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}},
}


def test_probe_payload_prices_lifetime_tokens_partial_and_renders_context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peers(tmp_path, monkeypatch, [{"vendor": "agy", "target": "c1", "name": "agy-one"}])
    assert agy.line(PROBE) == "agy-one · Gemini 3.8 Flash (Medium) · medium · ▱▱▱▱▱ – · ~$0.01+"


def test_unpriced_model_and_zero_tokens_leave_spend_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peers(tmp_path, monkeypatch, [])
    other = {**PROBE, "model": {"id": "Gemini 4 Mystery"}}
    no_model = {k: v for k, v in PROBE.items() if k != "model"}
    assert agy.line(other) == "unknown · Gemini 4 Mystery · unknown · ▱▱▱▱▱ – · unknown"
    assert agy.line(no_model) == "unknown · unknown · unknown · ▱▱▱▱▱ – · unknown"
    zero = {**PROBE, "context_window": {"total_input_tokens": 0, "total_output_tokens": 0}}
    for payload in (zero, {**PROBE, "context_window": None}):
        assert agy.line(payload).endswith(" · unknown") and "$" not in agy.line(payload)


CONV = "11111111-2222-4333-8444-555555555555"
OTHER = "66666666-7777-4888-9999-000000000000"


def _store(tmp_path, monkeypatch, owners):
    from coordinator_core.tui_status.session_status import SessionStatusStore

    store = SessionStatusStore(tmp_path / "status", resolve_owner=lambda sid: owners.get(sid))
    monkeypatch.setattr(agy, "_status_store", lambda: store)
    return store


def _owner(sid, generation="g1"):
    from coordinator_core.tui_status.session_status import SessionOwner

    return SessionOwner(sid, generation)


def test_workflow_token_follows_idle_start_progress_completion_failure_and_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.workflow_fire.session_runs import SessionRun

    peers(tmp_path, monkeypatch, [])
    owners = {CONV: _owner(CONV)}
    store = _store(tmp_path, monkeypatch, owners)
    payload = {"conversation_id": CONV, "session_id": "s1", "cost": 0.5}
    store.publish(owners[CONV])
    assert agy.line(payload) == "unknown · unknown · unknown · ▱▱▱▱▱ – · ~$0.50"
    for run, expected in (
        (SessionRun(WF_ID, "staged"), f"wf {WF_ID} staged"),
        (SessionRun(WF_ID, "running"), f"wf {WF_ID} running"),
        (SessionRun(WF_ID, "landed", "landed"), f"wf {WF_ID} landed"),
        (SessionRun(WF_ID, "halted", "failed", "f1", 1), f"wf {WF_ID} failed exit 1"),
    ):
        store.publish(owners[CONV], run=run)
        assert agy.line(payload) == f"unknown · unknown · unknown · ▱▱▱▱▱ – · ~$0.50 · {expected}"
    owners[CONV] = _owner(CONV, "g2")
    store.publish(owners[CONV])
    assert "wf " not in agy.line(payload) and WF_ID not in agy.line(payload)


def test_workflow_token_is_only_the_exact_registered_native_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.workflow_fire.session_runs import SessionRun

    peers(tmp_path, monkeypatch, [])
    owners = {CONV: _owner(CONV), OTHER: _owner(OTHER)}
    store = _store(tmp_path, monkeypatch, owners)
    store.publish(owners[OTHER], run=SessionRun(WF_ID, "running"))
    assert "wf" not in agy.line({"conversation_id": CONV, "cost": 0.5})
    store.publish(owners[CONV])
    assert f"wf {WF_ID}" not in agy.line({"conversation_id": CONV, "cost": 0.5})
    assert agy.line({"conversation_id": OTHER, "cost": 0.5}) == f"unknown · unknown · unknown · ▱▱▱▱▱ – · ~$0.50 · wf {WF_ID} running"
    for payload in ({"conversation_id": "c1", "session_id": CONV}, {"session_id": "s1"}, {}):
        assert agy.workflow_token(payload) is None
    unregistered = {"conversation_id": "99999999-aaaa-4bbb-8ccc-dddddddddddd"}
    assert agy.workflow_token(unregistered) is None


def test_failed_status_read_leaves_the_line_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peers(tmp_path, monkeypatch, [])

    def boom():
        raise OSError("store unreadable")

    monkeypatch.setattr(agy, "_status_store", boom)
    assert agy.line({"conversation_id": CONV, "cost": 0.5}) == "unknown · unknown · unknown · ▱▱▱▱▱ – · ~$0.50"


def test_payload_cost_still_wins_unmarked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peers(tmp_path, monkeypatch, [])
    assert agy.line({**PROBE, "cost": 0.5}).endswith("~$0.50")
