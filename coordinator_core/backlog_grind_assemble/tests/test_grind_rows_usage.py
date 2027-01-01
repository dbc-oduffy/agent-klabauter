"""run-record merges a `usage` block (scan_own shape, as_of run-record) beside `spend`."""
from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.backlog_grind_assemble import grind_rows
from coordinator_core.usage import run_locate
import pytest

RUN_ID = "20261017T000000Z"
OTHER_RUN_ID = "20261017T000001Z"
SID = "11111111-2222-3333-4444-555555555555"
USAGE = {"input_tokens": 10, "output_tokens": 20,
         "cache_read_input_tokens": 30, "cache_creation_input_tokens": 40}


def _record() -> dict:
    return {"profile": "bug", "run_id": "r", "counts": {}, "spend": {"output_tokens": 1},
            "handed_back": [], "halted": False}


def _run(tmp_path: Path, monkeypatch, record: dict) -> dict:
    rec = tmp_path / "record.json"
    rec.write_text(json.dumps(record), encoding="utf-8")
    code = grind_rows.main([
        "run-record", "--profile", "bug", "--run-id", RUN_ID,
        "--record-file", str(rec), "--repo-root", str(tmp_path),
    ])
    assert code == grind_rows.EXIT_OK
    target = tmp_path / "state" / "queue-grind" / "bug" / "runs" / f"{RUN_ID}.json"
    return json.loads(target.read_text(encoding="utf-8"))


def _patch_session(monkeypatch, sid) -> None:
    from coordinator_core.session import core
    monkeypatch.setattr(core, "resolve_session_id", lambda *_a, **_k: sid)


def _patch_session_dir(monkeypatch, session_dir: Path) -> None:
    _patch_session(monkeypatch, SID)
    monkeypatch.setattr(run_locate, "session_dir_for", lambda sid, root=None: session_dir)


def _transcript(path: Path, run_id: str, usage: dict) -> None:
    lines = [
        {"type": "user", "message": {"role": "user", "content": f"see scratch/warp/{run_id}/briefs/C1.md"}},
        {"type": "assistant", "requestId": "rq1",
         "message": {"id": f"m-{path.stem}", "model": "claude-sonnet-5-5", "role": "assistant", "usage": usage}},
    ]
    path.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")


def _wf(session_dir: Path, name: str, agents: list, *, settled: bool = True) -> Path:
    """A wf dir whose journal holds `agents`: (agent_id, label, run_id, phase) tuples."""
    wf = session_dir / "subagents" / "workflows" / name
    wf.mkdir(parents=True)
    events = []
    for agent_id, label, run_id, phase in agents:
        events.append({"type": "started", "agentId": agent_id, "label": label, "phase": phase})
        if settled:
            events.append({"type": "result", "agentId": agent_id})
        _transcript(wf / f"agent-{agent_id}.jsonl", run_id, USAGE)
    (wf / "journal.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    return wf


def _ids(usage: dict) -> list:
    return sorted(a["agent_id"] for a in usage["agents"])


def test_shared_journal_counts_only_the_runs_own_agents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_session_dir(monkeypatch, tmp_path)
    _wf(tmp_path, "wf_1", [
        ("a1", "work:C1", RUN_ID, "\u25b8 grind #1"),
        ("a2", "ledger-sweep", RUN_ID, "\u25b8 grind #1"),
        ("b1", "work:C1", OTHER_RUN_ID, "\u25b8 warp-ask #2"),
    ])
    usage = grind_rows._run_usage(tmp_path, RUN_ID)
    assert _ids(usage) == ["a1", "a2"]
    assert usage["run_total"]["input_tokens"] == 2 * USAGE["input_tokens"]
    assert usage["as_of"] == "run-record" and usage["unsettled"] == []


def test_usage_merges_beside_spend_and_lists_unsettled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_session_dir(monkeypatch, tmp_path)
    _wf(tmp_path, "wf_1", [("a1", "ledger-sweep", RUN_ID, "")], settled=False)
    out = _run(tmp_path, monkeypatch, _record())
    assert out["spend"] == {"output_tokens": 1}
    assert out["usage"]["as_of"] == "run-record"
    assert out["usage"]["unsettled"] == ["a1"]
    assert _ids(out["usage"]) == ["a1"]
    assert "run_total" in out["usage"] and "by_model" in out["usage"]
    assert "usage_reason" not in out


def test_every_wf_dir_of_the_run_is_summed_into_one_spend_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_session_dir(monkeypatch, tmp_path)
    _wf(tmp_path, "wf_1", [("a1", "work:C1", RUN_ID, "")])
    _wf(tmp_path, "wf_2", [("a2", "work:C2", RUN_ID, "")])
    _wf(tmp_path, "wf_other", [("a3", "work:C1", OTHER_RUN_ID, "")])
    out = _run(tmp_path, monkeypatch, _record())
    total = out["usage"]["run_total"]
    assert (total["input_tokens"], total["output_tokens"],
            total["cache_read_input_tokens"], total["cache_creation_input_tokens"]) == (20, 40, 60, 80)
    assert _ids(out["usage"]) == ["a1", "a2"]
    rows = list((tmp_path / "state" / "spend").rglob(f"{RUN_ID}.json"))
    assert len(rows) == 1
    row = json.loads(rows[0].read_text(encoding="utf-8"))
    assert row["ceremony"] == "backlog-grind"
    assert row["agents"] == 2
    assert {"tokens", "usd", "by_role"} <= set(row)


def test_no_agent_of_the_run_records_null_with_reason_and_no_spend_row(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_session_dir(monkeypatch, tmp_path)
    _wf(tmp_path, "wf_other", [("a3", "ledger-sweep", OTHER_RUN_ID, "")])
    out = _run(tmp_path, monkeypatch, _record())
    assert out["usage"] is None
    assert "not located" in out["usage_reason"]
    assert out["spend"] == {"output_tokens": 1}
    assert not (tmp_path / "state" / "spend").exists()


def test_scan_failure_never_fails_the_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_session_dir(monkeypatch, tmp_path)

    def boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(run_locate, "run_dirs", boom)
    out = _run(tmp_path, monkeypatch, _record())
    assert out["usage"] is None and "RuntimeError" in out["usage_reason"]


def test_no_session_leaves_record_untouched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_session(monkeypatch, None)
    assert _run(tmp_path, monkeypatch, _record()) == _record()


def test_caller_supplied_usage_is_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_session(monkeypatch, SID)
    out = _run(tmp_path, monkeypatch, {**_record(), "usage": {"mine": 1}})
    assert out["usage"] == {"mine": 1}


def test_prewrite_commit_params_is_in_the_verb_usage_and_requires_its_flags(capsys: pytest.CaptureFixture[str]) -> None:
    assert grind_rows.main([]) == grind_rows.EXIT_USAGE
    assert "prewrite-commit-params" in capsys.readouterr().err
    assert grind_rows.main(["prewrite-commit-params", "--repo-root", "r"]) == grind_rows.EXIT_USAGE
