from __future__ import annotations

import json

from coordinator_core.session import external_registry
from coordinator_core.tui_status import agy, fields
from pathlib import Path
import pytest

WF_ID = "abcdef01-2345-4678-89ab-cdef01234567"


def peers(tmp_path, monkeypatch, rows) -> None:
    import os

    path = tmp_path / "peers.json"
    path.write_text(json.dumps({"peers": rows}), encoding="utf-8")
    (tmp_path / "router").mkdir()
    routes = {"agy": {row["target"]: row["name"] for row in rows}}
    (tmp_path / "router" / "footer-routes.json").write_text(json.dumps(routes), encoding="utf-8")
    monkeypatch.setattr(fields, "peers_path", lambda: path)
    monkeypatch.setattr(external_registry, "lookup", lambda sid: None)
    monkeypatch.setattr(external_registry, "adopt_idle_agy_session", lambda *a, **k: None)
    monkeypatch.setattr(agy, "terminal_columns", lambda: int(os.environ["COLUMNS"]) if os.environ.get("COLUMNS") else None)


def test_name_by_session_or_conversation_id_cost_from_cost(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peers(tmp_path, monkeypatch, [{"vendor": "agy", "target": "conv1", "name": "agy-one"}])
    out = agy.line({"session_id": "s1", "conversation_id": "conv1", "cost": 0.5})
    assert out == "agy-one · unknown · ~$0.50 · wf idle"


def test_window_figures_render_context_gauge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peers(tmp_path, monkeypatch, [])
    out = agy.line({"context_window_size": 1000, "used_percentage": 10, "remaining_percentage": 90})
    assert out == "▱▱▱▱▱ 10% win · unknown · wf idle"
    assert agy.line({"context_window": {"used_percentage": 20, "auto_compact_threshold_percent": 80}}) == (
        "▰▱▱▱▱ 25% ctx · unknown · wf idle"
    )
    assert agy.line({"context_window": {"used_percentage": 100, "auto_compact_threshold_percent": 80}}) == (
        "▰▰▰▰▰ 125% ctx · unknown · wf idle"
    )


def test_native_footer_keeps_route_and_telemetry_at_60_and_80_columns(tmp_path, monkeypatch):
    name = "agy-a-complete-routable-name"
    peers(tmp_path, monkeypatch, [{"vendor": "agy", "target": "c1", "name": name}])
    payload = {"conversation_id": "c1", "cost": 0.50, "context_window": {
        "used_percentage": 20, "auto_compact_threshold_percent": 80}}
    for columns in (60, 80):
        monkeypatch.setenv("COLUMNS", str(columns))
        shown = agy.line(payload)
        assert shown.split(" · ")[:3] == [name, "▰▱▱▱▱ 25% ctx", "~$0.50"]
        assert len(shown) <= columns and len(shown.splitlines()) == 1


def test_nonfinite_usage_keeps_before_compaction_context_unknown(tmp_path, monkeypatch):
    peers(tmp_path, monkeypatch, [])
    for used in (float("nan"), float("inf"), -float("inf")):
        payload = {"context_window": {"used_percentage": used, "auto_compact_threshold_percent": 80}}
        assert agy.line(payload) == "unknown · unknown · wf idle"


def test_missing_zero_or_bool_cost_is_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peers(tmp_path, monkeypatch, [])
    for cost in (None, 0, 0.0, True, "1.0", {}):
        assert agy.line({"cost": cost}).endswith("unknown · wf idle")


def test_leg_record_prints_roster_name_and_unknown_id_stays_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peers(tmp_path, monkeypatch, [])
    legs = tmp_path / "agy-legs"
    legs.mkdir()
    conv = "11111111-2222-3333-4444-555555555555"
    (legs / f"{conv}.json").write_text(json.dumps({"conversation": conv, "pid": 1, "cwd": str(tmp_path)}),
                                       encoding="utf-8")
    out = agy.line({"session_id": "s1", "conversation_id": conv, "cost": 0.5})
    assert out == "unknown · ~$0.50 · wf idle"
    (tmp_path / "router" / "footer-routes.json").write_text(
        json.dumps({"agy": {conv: "agy-one"}}), encoding="utf-8")
    assert agy.line({"conversation_id": conv, "cost": 0.5}) == "agy-one · unknown · ~$0.50 · wf idle"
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


def test_probe_payload_prices_lifetime_tokens_partial_and_reads_live_tokens_against_the_checkpointer_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peers(tmp_path, monkeypatch, [{"vendor": "agy", "target": "c1", "name": "agy-one"}])
    assert agy.line(PROBE) == (
        "agy-one · Gemini 3.8 Flash · medium · ▱▱▱▱▱ 3% ctx · ~$0.01+ [coverage incomplete] · wf idle")


def test_gauge_reads_live_tokens_against_the_threshold_not_cumulative_used_percentage() -> None:
    window = {"context_window_size": 1000000, "total_input_tokens": 900000, "used_percentage": 90,
              "remaining_percentage": 10, "auto_compact_threshold_percent": 40,
              "current_usage": {"input_tokens": 1, "cache_creation_input_tokens": 1802,
                                "cache_read_input_tokens": 122306, "output_tokens": 8}}
    pct, basis = agy.context_pct({"context_window": window})
    assert basis == "compaction" and pct == pytest.approx(124109 / 400000 * 100)
    stale, _ = agy.context_pct({"context_window": {k: v for k, v in window.items() if k != "current_usage"}})
    assert stale > 100


def test_gauge_never_reads_over_100_before_compaction_on_a_400k_window() -> None:
    window = {"context_window_size": 400000, "used_percentage": 31, "remaining_percentage": 69,
              "auto_compact_threshold_percent": 100,
              "current_usage": {"input_tokens": 1, "cache_read_input_tokens": 124116}}
    pct, basis = agy.context_pct({"context_window": window})
    assert basis == "compaction" and 30 <= pct <= 32


def test_unpriced_model_shows_token_total_and_zero_tokens_stay_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peers(tmp_path, monkeypatch, [])
    other = {**PROBE, "model": {"id": "Gemini 4 Mystery"}}
    no_model = {k: v for k, v in PROBE.items() if k != "model"}
    assert agy.line(other) == "Gemini 4 Mystery · ▱▱▱▱▱ 3% ctx · unknown · wf idle · 19.5k tok"
    assert agy.line(no_model) == "▱▱▱▱▱ 3% ctx · unknown · wf idle · 19.5k tok"
    zero = {**PROBE, "context_window": {"total_input_tokens": 0, "total_output_tokens": 0}}
    for payload in (zero, {**PROBE, "context_window": None}):
        assert "unknown · unknown · wf idle" in agy.line(payload) and "$" not in agy.line(payload)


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
    assert agy.line(payload) == "unknown · ~$0.50 · wf idle"
    for run, expected in (
        (SessionRun(WF_ID, "staged"), f"wf {WF_ID} staged"),
        (SessionRun(WF_ID, "running"), f"wf {WF_ID} running"),
        (SessionRun(WF_ID, "landed", "landed"), f"wf {WF_ID} landed"),
        (SessionRun(WF_ID, "halted", "failed", "f1", 1), f"wf {WF_ID} failed exit 1"),
    ):
        store.publish(owners[CONV], run=run)
        assert agy.line(payload) == f"unknown · ~$0.50 · {expected}"
    owners[CONV] = _owner(CONV, "g2")
    store.publish(owners[CONV])
    assert "wf idle" in agy.line(payload) and WF_ID not in agy.line(payload)


def test_workflow_token_is_only_the_exact_registered_native_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.workflow_fire.session_runs import SessionRun

    peers(tmp_path, monkeypatch, [])
    owners = {CONV: _owner(CONV), OTHER: _owner(OTHER)}
    store = _store(tmp_path, monkeypatch, owners)
    store.publish(owners[OTHER], run=SessionRun(WF_ID, "running"))
    assert agy.line({"conversation_id": CONV, "cost": 0.5}).endswith(" · wf idle")
    store.publish(owners[CONV])
    assert "running" not in agy.line({"conversation_id": CONV, "cost": 0.5})
    assert agy.line({"conversation_id": OTHER, "cost": 0.5}) == f"unknown · ~$0.50 · wf {WF_ID} running"
    for payload in ({"conversation_id": "c1", "session_id": CONV}, {"session_id": "s1"}, {}):
        assert agy.workflow_run(payload) is None
    unregistered = {"conversation_id": "99999999-aaaa-4bbb-8ccc-dddddddddddd"}
    assert agy.workflow_run(unregistered) is None


def test_failed_status_read_leaves_the_line_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peers(tmp_path, monkeypatch, [])

    def boom():
        raise OSError("store unreadable")

    monkeypatch.setattr(agy, "_status_store", boom)
    assert agy.line({"conversation_id": CONV, "cost": 0.5}) == "unknown · ~$0.50 · wf idle"


def test_cost_dict_total_usd_renders_and_total_cost_usd_still_does(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peers(tmp_path, monkeypatch, [])
    assert " · ~$0.75 · wf idle" in agy.line({**PROBE, "cost": {"total_usd": 0.75}})
    assert " · ~$0.50 · wf idle" in agy.line({**PROBE, "cost": {"total_cost_usd": 0.5}})
    assert " · ~$0.75 · wf idle" in agy.line({**PROBE, "cost": {"total_usd": 0.75, "total_cost_usd": 0.5}})
    assert agy.line({"cost": {"total_usd": 0}}).endswith("unknown · wf idle")


def test_payload_cost_still_wins_unmarked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peers(tmp_path, monkeypatch, [])
    assert " · ~$0.50 · wf idle" in agy.line({**PROBE, "cost": 0.5})


def test_to_model_carries_native_facts_and_reference_round_trips(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.tui_status.model import REFERENCE, StatusModel

    peers(tmp_path, monkeypatch, [])
    status = agy.to_model({"context_window": {"used_percentage": 20, "auto_compact_threshold_percent": 80},
                           "cost": 0.5, "model": "gemini", "effort": "low"})
    assert status == StatusModel(name=None, context_pct=25.0, context_basis="compaction", usd=0.5,
                                 model="gemini", effort="low")
    assert agy.reference_model() == REFERENCE


def test_wide_named_payload_consolidates_onto_two_lines_when_single_line_overflows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    name = "agy-agent-klabauter-fa1523c15d-on-machine-b"
    peers(tmp_path, monkeypatch, [{"vendor": "agy", "target": "c1", "name": name}])
    monkeypatch.setenv("COLUMNS", "120")
    shown = agy.line(PROBE)
    lines = shown.splitlines()
    assert len(lines) == 2
    assert lines[0] == f"{name} · Gemini 3.8 Flash · medium"
    assert lines[1] == "▱▱▱▱▱ 3% ctx · ~$0.01+ [coverage incomplete] · wf idle"


def _transcript(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rows: list, conv: str = CONV) -> None:
    logs = tmp_path / "brain" / conv / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    (logs / "transcript.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "brain"))
    monkeypatch.delenv("AGY_AUTO_COMPACT_WINDOW", raising=False)


def _planner(input_tokens: int, cache_read: int, model: str = "gemini-4-carbon-medium") -> dict:
    return {"source": "MODEL", "type": "PLANNER_RESPONSE", "model": model, "input_tokens": input_tokens,
            "cache_read_tokens": cache_read, "output_tokens": 9}


def test_transcript_tail_supplies_live_tokens_model_and_effort_when_stdin_omits_them(tmp_path, monkeypatch) -> None:
    peers(tmp_path, monkeypatch, [])
    _transcript(tmp_path, monkeypatch, [_planner(1, 1), {"type": "USER_INPUT"}, _planner(2669, 253331)])
    pct, basis = agy.context_pct({"conversation_id": CONV})
    assert basis == "compaction" and pct == pytest.approx(256000 / 512000 * 100)
    status = agy.to_model({"conversation_id": CONV})
    assert (status.model, status.effort, status.context_basis) == ("Gemini 4 Carbon", "medium", "compaction")
    assert status.context_pct == pytest.approx(50.0)
    assert agy.line({"conversation_id": CONV}).startswith("Gemini 4 Carbon · medium · ▰▰▱▱▱ 50% ctx")


def test_transcript_checkpoint_row_counts_and_a_truncated_tail_line_is_skipped(tmp_path, monkeypatch) -> None:
    peers(tmp_path, monkeypatch, [])
    big = {"type": "PLANNER_RESPONSE", "input_tokens": 1, "content": "x" * agy.TRANSCRIPT_TAIL_BYTES}
    rows = [big, {"type": "CHECKPOINT", "model": "gemini-4-carbon-high", "input_tokens": 128000, "cache_read_tokens": 0}]
    _transcript(tmp_path, monkeypatch, rows)
    assert agy.context_pct({"conversation_id": CONV})[0] == pytest.approx(25.0)
    assert agy.context_pct({"conversation_id": "not-a-uuid"}) == (None, "compaction")


def test_stdin_current_usage_wins_over_the_transcript_and_a_missing_transcript_is_unknown(tmp_path, monkeypatch) -> None:
    peers(tmp_path, monkeypatch, [])
    _transcript(tmp_path, monkeypatch, [_planner(500000, 0)])
    payload = {"conversation_id": CONV, "context_window": {
        "context_window_size": 1048576, "current_usage": {"input_tokens": 51200}}}
    assert agy.context_pct(payload)[0] == pytest.approx(10.0)
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "empty"))
    assert agy.context_pct({"conversation_id": CONV}) == (None, "compaction")
    assert agy.line({"conversation_id": CONV}) == "unknown · unknown · wf idle"


def test_threshold_branches_1m_window_256k_window_and_env_override(tmp_path, monkeypatch) -> None:
    peers(tmp_path, monkeypatch, [])
    monkeypatch.delenv("AGY_AUTO_COMPACT_WINDOW", raising=False)

    def used(size: int, tokens: int) -> float:
        return agy.context_pct({"context_window": {
            "context_window_size": size, "current_usage": {"input_tokens": tokens}}})[0]

    assert used(1_048_576, 256_000) == pytest.approx(50.0)
    assert used(1_048_576 + 65_536, 256_000) == pytest.approx(50.0)
    assert used(1_048_576 + 65_537, 256_000) == pytest.approx(256_000 / ((1_048_576 + 65_537) * 0.5) * 100)
    assert used(256_000, 64_000) == pytest.approx(50.0)
    assert used(128_000, 32_000) == pytest.approx(50.0)
    monkeypatch.setenv("AGY_AUTO_COMPACT_WINDOW", "200000")
    assert used(1_048_576, 100_000) == pytest.approx(50.0)
    monkeypatch.setenv("AGY_AUTO_COMPACT_WINDOW", "junk")
    assert used(1_048_576, 256_000) == pytest.approx(50.0)


def test_an_explicit_payload_threshold_still_outranks_the_derived_one() -> None:
    window = {"context_window_size": 1_000_000, "auto_compact_threshold_percent": 40,
              "current_usage": {"input_tokens": 200_000}}
    assert agy.context_pct({"context_window": window}) == (pytest.approx(50.0), "compaction")


def test_bare_percentage_stays_window_basis_and_nothing_observed_is_unknown() -> None:
    assert agy.context_pct({"context_window": {"used_percentage": 10}}) == (10.0, "window")
    assert agy.context_pct({"context_window": {"context_window_size": 1000, "remaining_percentage": 90}}) == (10.0, "window")
    assert agy.context_pct({}) == (None, "compaction")


def test_model_display_name_loses_its_effort_suffix_and_dict_effort_is_read(tmp_path, monkeypatch) -> None:
    peers(tmp_path, monkeypatch, [])
    for model in ("Gemini 4 Carbon (Medium)", "Gemini 4 Carbon (High)", "Gemini 4 Carbon (Low)"):
        status = agy.to_model({"model": {"id": "gemini-4-carbon", "display_name": model}})
        assert status.model == "Gemini 4 Carbon" and status.effort == model.split("(")[1][:-1].lower()
    status = agy.to_model({"model": "Gemini 4 Carbon (Medium)", "effort": {"level": "high"}})
    assert (status.model, status.effort) == ("Gemini 4 Carbon", "high")
    status = agy.to_model({"model": {"display_name": "Gemini 4 Carbon (High)"}, "effort": {"level": "high"}})
    assert (status.model, status.effort) == ("Gemini 4 Carbon", "high")
    assert agy.line({"model": {"display_name": "Gemini 4 Carbon (Medium)", "effort": "medium"}}).startswith(
        "Gemini 4 Carbon · medium · ")


def test_idle_pre_turn_payload_without_ids_enrolls_and_renders_fleet_address(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    import psutil
    from coordinator_core.session import core

    settings = tmp_path / "settings"
    agy_root = tmp_path / "agy-root"
    (agy_root / "presence").mkdir(parents=True)
    lock = agy_root / "presence" / f"{CONV}.lock"
    lock.write_bytes(b"")
    repo = tmp_path / "experiments"
    repo.mkdir()

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    monkeypatch.setenv("ANTIGRAVITY_APP_DATA_DIR", str(agy_root))
    for var in ("COORDINATOR_AGENT_WORKER", "COORDINATOR_AGENT_ROLE", "COORDINATOR_PARENT_SESSION_ID",
                "COORDINATOR_JOB_MODE", "ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_ROOT_CONVERSATION_ID"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(core, "stable_pid_alive", lambda *a, **k: True)
    monkeypatch.setattr(core, "ensure_session", lambda *a, **k: None)
    monkeypatch.setattr(external_registry.socket, "gethostname", lambda: "Machine-b.local")
    monkeypatch.setattr(fields, "peers_path", lambda: settings / "unimatrix" / "peers.json")
    monkeypatch.setattr(agy, "terminal_columns", lambda: None)

    host = SimpleNamespace(
        pid=901,
        name=lambda: "agy",
        cmdline=lambda: ["agy"],
        create_time=lambda: 789,
        open_files=lambda: [SimpleNamespace(path=str(lock))],
        cwd=lambda: str(repo),
    )
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(parents=lambda: [host]))

    line = agy.line({"workspace": {"project_dir": str(repo)}, "model": {"display_name": "Gemini 4 Carbon (Medium)"}})
    assert line.startswith("experiments-agy-01-machine-b · Gemini 4 Carbon · medium · ")
    enrolled = json.loads((settings / "host-sessions" / "agy" / f"{CONV}.json").read_text(encoding="utf-8"))
    assert enrolled["role"] == "em"
    assert enrolled["address_version"] == 1
    assert enrolled["name"] == "experiments-agy-01-machine-b"

    # Subsequent SessionStart retains the exact same fleet address.
    external_registry.register_current({
        "session_id": CONV, "cwd": str(repo), "provider": "agy",
        "hook_event_name": "SessionStart", "source": "startup",
    }, host_process=host)
    after = agy.line({"conversation_id": CONV, "model": {"display_name": "Gemini 4 Carbon (Medium)"}})
    assert after.startswith("experiments-agy-01-machine-b · Gemini 4 Carbon · medium · ")


def test_idle_payload_under_headless_host_omits_name_and_writes_no_row(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    import psutil

    settings = tmp_path / "settings"
    agy_root = tmp_path / "agy-root"
    (agy_root / "presence").mkdir(parents=True)
    lock = agy_root / "presence" / f"{CONV}.lock"
    lock.write_bytes(b"")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    monkeypatch.setenv("ANTIGRAVITY_APP_DATA_DIR", str(agy_root))
    for var in ("COORDINATOR_AGENT_WORKER", "COORDINATOR_AGENT_ROLE", "COORDINATOR_PARENT_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(fields, "peers_path", lambda: settings / "unimatrix" / "peers.json")
    monkeypatch.setattr(agy, "terminal_columns", lambda: None)
    headless = SimpleNamespace(
        pid=902,
        name=lambda: "agy",
        cmdline=lambda: ["agy", "-p", "do work"],
        create_time=lambda: 789,
        open_files=lambda: [SimpleNamespace(path=str(lock))],
        cwd=lambda: str(tmp_path),
    )
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(parents=lambda: [headless]))
    assert agy.line({"model": "Gemini 4 Carbon"}) == "Gemini 4 Carbon · unknown · unknown · wf idle"
    assert not (settings / "host-sessions" / "agy" / f"{CONV}.json").exists()
