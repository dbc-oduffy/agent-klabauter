"""run_agent meters every provider process it starts; only the native CLI edge is replaced."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.codex_runner import workflow as agents
from coordinator_core.ops.workflow_fire.budget_ledger import BudgetLedger


@pytest.fixture
def cli(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "codex-home").mkdir()
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "01a1b63b-acfb-78d1-86f2-a74ad6ca4572")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("COORDINATOR_LOCK_ROOT", str(tmp_path / "locks"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    monkeypatch.delenv("COORDINATOR_PROVIDER_EVIDENCE_DIR", raising=False)
    host = SimpleNamespace(admission_file=lambda: "unused", read_recorded_peak=lambda *_a: None)
    monkeypatch.setattr(agents.capacity, "_load_box_memory_host", lambda: host)
    monkeypatch.setattr(agents.capacity, "admit_before_spawn",
                        lambda key, peak, **_kw: SimpleNamespace(admitted=True, peak_gib=peak, reason="ok"))
    monkeypatch.setattr(agents.capacity, "release_spawn", lambda *a, **kw: None)
    monkeypatch.setattr(agents.slot_grant, "check_slot_grant", lambda *a, **kw: (False, None))
    monkeypatch.setattr(agents.admission_post, "post", lambda *a, **kw: {"delivered": True})
    monkeypatch.setattr(agents.admission_post, "record_undelivered", lambda *a, **kw: None)
    monkeypatch.setattr(agents, "preflight_auth", lambda **_kw: None)
    monkeypatch.setattr(agents, "_STALL_POLL_S", 0.05)
    monkeypatch.setattr(agents, "_STALL_BACKOFF_BASE_S", 0.01)
    monkeypatch.setattr(agents, "_STALL_BACKOFF_CEILING_S", 0.02)

    def install(*attempts: str) -> None:
        """Each attempt is the python body one spawned CLI runs; the last one repeats."""
        marker = tmp_path / "count"
        script = tmp_path / "cli.py"
        script.write_text(
            "import sys,time,json,pathlib\n"
            f"m=pathlib.Path({str(marker)!r})\n"
            "n=int(m.read_text()) if m.exists() else 0\n"
            "m.write_text(str(n+1))\n"
            "args=sys.argv[1:]\n"
            "def reply(text):\n"
            "    open(args[args.index('-o')+1],'w',encoding='utf-8').write(text)\n"
            "def event(**e):\n"
            "    print(json.dumps(e),flush=True)\n"
            "sys.stdin.read()\n"
            f"bodies={list(attempts)!r}\n"
            "exec(bodies[min(n,len(bodies)-1)])\n", encoding="utf-8")
        monkeypatch.setattr(agents, "resolve_codex", lambda **_kw: [sys.executable, str(script)])
        monkeypatch.setattr(agents, "resolve_grok", lambda: [sys.executable, str(script)])

    return install


def _usage(tokens) -> str:
    return f"event(type='turn.completed',usage={{'input_tokens':1,'output_tokens':{tokens!r}}})\n"


_OK = "reply('{\"ok\":true}')\n" + _usage(7)


def _run(tmp_path: Path, meter: BudgetLedger, options=None, **kwargs):
    return agents.run_agent("x", options or {}, repo_root=tmp_path, artifact_dir=tmp_path / "agent",
                            usage_meter=meter, **kwargs)


def test_success_is_counted(tmp_path, cli) -> None:
    cli(_OK)
    meter = BudgetLedger()
    _run(tmp_path, meter)
    assert meter.snapshot() == {"spent": 7, "known_output_tokens": 7, "unknown": []}


def test_stalled_attempt_without_usage_then_successful_retry_is_unknown(tmp_path, cli) -> None:
    cli("time.sleep(60)\n", _OK)
    meter = BudgetLedger()
    _run(tmp_path, meter, {"stallWindowS": 1.0})
    snapshot = meter.snapshot()
    assert snapshot["spent"] is None and snapshot["known_output_tokens"] == 7
    assert len(snapshot["unknown"]) == 1


def test_timeout_is_unknown(tmp_path, cli) -> None:
    cli("time.sleep(60)\n")
    meter = BudgetLedger()
    with pytest.raises(agents.AgentFailed):
        _run(tmp_path, meter, timeout_s=3.0)
    assert meter.snapshot()["spent"] is None


def test_nonzero_exit_that_reported_usage_is_counted(tmp_path, cli) -> None:
    cli(_usage(4) + "sys.exit(1)\n")
    meter = BudgetLedger()
    with pytest.raises(agents.AgentFailed):
        _run(tmp_path, meter)
    assert meter.snapshot() == {"spent": 4, "known_output_tokens": 4, "unknown": []}


def test_reask_counts_both_processes(tmp_path, cli) -> None:
    schema = {"type": "object", "properties": {"a": {"type": "integer"}}, "required": ["a"]}
    cli("reply('')\n" + _usage(2), "reply('{\"a\":1}')\n" + _usage(3))
    meter = BudgetLedger()
    assert _run(tmp_path, meter, {"schema": schema}) == {"a": 1}
    assert meter.snapshot() == {"spent": 5, "known_output_tokens": 5, "unknown": []}


def test_unparsable_reply_repair_counts_both_processes(tmp_path, cli) -> None:
    schema = {"type": "object", "properties": {"a": {"type": "integer"}}, "required": ["a"]}
    cli("reply('{\"a\":1')\n" + _usage(2), "reply('{\"a\":1}')\n" + _usage(3))
    meter = BudgetLedger()
    assert _run(tmp_path, meter, {"schema": schema}) == {"a": 1}
    assert meter.snapshot() == {"spent": 5, "known_output_tokens": 5, "unknown": []}


def test_refusal_before_spawn_costs_zero_and_opens_no_entry(tmp_path, cli, monkeypatch) -> None:
    cli(_OK)
    monkeypatch.setattr(agents.capacity, "admit_before_spawn",
                        lambda *a, **kw: SimpleNamespace(admitted=False, peak_gib=0, reason="full"))
    meter = BudgetLedger()
    with pytest.raises(agents.AgentFailed):
        _run(tmp_path, meter)
    meter.close()
    assert meter.snapshot() == {"spent": 0, "known_output_tokens": 0, "unknown": []}


def test_failed_receipt_is_unknown_and_names_the_reason(tmp_path, cli, monkeypatch) -> None:
    cli(_OK)

    def broken(*_a, **_kw):
        raise ValueError("disk gone")

    monkeypatch.setattr(agents, "_save_process", broken)
    meter = BudgetLedger()
    with pytest.raises(ValueError):
        _run(tmp_path, meter)
    assert "disk gone" in meter.snapshot()["unknown"][0]["reason"]


def test_parallel_in_flight_entries_leave_the_snapshot_known(tmp_path, cli) -> None:
    cli(_OK)
    meter = BudgetLedger()
    meter.spawned("sibling")
    _run(tmp_path, meter)
    assert meter.snapshot() == {"spent": 7, "known_output_tokens": 7, "unknown": []}


def test_malformed_muse_usage_row_is_unknown(tmp_path) -> None:
    good = {"input_tokens": 1, "cached_tokens": 0, "output_tokens": 4}
    path = tmp_path / "stdout.jsonl"
    path.write_text(json.dumps({"payload_type": "run.usage",
                                "payload": {"models": [good, {**good, "output_tokens": None}]}}), encoding="utf-8")
    observed = agents._event_provenance(path, "muse")
    assert observed["usage_incomplete"] is True
    assert agents.budget_ledger.output_tokens({**observed, "backend": "muse"}) is None


def test_malformed_agy_transcript_row_is_unknown(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("ANTIGRAVITY_APP_DATA_DIR", str(tmp_path / "app"))
    conv = "00000000-0000-4000-8000-000000000003"
    transcript = agents._agy_transcript_path(conv)
    transcript.parent.mkdir(parents=True)
    row = {"type": "PLANNER_RESPONSE", "input_tokens": 1, "output_tokens": 4}
    transcript.write_text(json.dumps(row) + "\n" + json.dumps({**row, "output_tokens": "4"}), encoding="utf-8")
    path = tmp_path / "stdout.jsonl"
    path.write_text(json.dumps({"conversation_id": conv}), encoding="utf-8")
    observed = agents._event_provenance(path, "agy")
    assert observed["usage_incomplete"] is True and len(observed["usage_events"]) == 1


def _grok_reply(envelope: dict) -> str:
    return f"print(json.dumps({envelope!r},indent=2),flush=True)\n"


def test_grok_multiline_envelope_usage_is_counted_without_usage_events(tmp_path, cli) -> None:
    cli(_grok_reply({"text": "done", "stopReason": "end_turn", "usage": {"output_tokens": 13}}))
    meter = BudgetLedger()
    _run(tmp_path, meter, backend="grok")
    assert meter.snapshot() == {"spent": 13, "known_output_tokens": 13, "unknown": []}
    receipt = json.loads((tmp_path / "agent" / "process.json").read_text(encoding="utf-8"))
    assert receipt["envelope_output_tokens"] == 13 and "usage_events" not in receipt


def test_grok_reply_without_end_event_is_unknown(tmp_path, cli) -> None:
    cli("event(type='text',data='partial')\n")
    meter = BudgetLedger()
    with pytest.raises(agents.AgentFailed):
        _run(tmp_path, meter, backend="grok")
    assert meter.snapshot()["spent"] is None
