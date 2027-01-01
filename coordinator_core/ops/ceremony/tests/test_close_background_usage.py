"""close.background writes the run's token figures into the warp usage.json, keeping as_of."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from coordinator_core.ops.ceremony import close_background as cb
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

RUN = "warp-usage-20261113T000000-abc123"
SID = "11111111-2222-3333-4444-555555555555"


def _transcript_line(run_id: str) -> str:
    return json.dumps({"message": {"content": f"x scratch/warp/{run_id}/terminal-commit-params.json"}}) + "\n"


def _assistant(tokens_in: int) -> str:
    usage = {"input_tokens": tokens_in, "output_tokens": 5, "cache_read_input_tokens": 0,
             "cache_creation_input_tokens": 0}
    return json.dumps({"type": "assistant", "message": {"model": "claude-sonnet-5-5", "usage": usage}}) + "\n"


def _session(tmp_path: Path, monkeypatch, *, settled: bool) -> Path:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    wf = tmp_path / "cfg" / "projects" / "slug" / SID / "subagents" / "workflows" / "wf_1"
    wf.mkdir(parents=True)
    events = [{"type": "started", "agentId": "a1", "label": "commit"}]
    if settled:
        events.append({"type": "result", "agentId": "a1"})
    (wf / "journal.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    (wf / "agent-a1.meta.json").write_text(json.dumps({"description": "commit"}), encoding="utf-8")
    (wf / "agent-a1.jsonl").write_text(_transcript_line(RUN) + _assistant(1000), encoding="utf-8")
    return wf


def _ctx(tmp_path: Path, record_dir: bool = True) -> cb.JobContext:
    root = tmp_path / "repo"
    if record_dir:
        d = root / RECORD_DIR_ROOT / RUN
        d.mkdir(parents=True)
        (d / "usage.json").write_text(json.dumps({"as_of": "terminal-commit", "unsettled": []}), encoding="utf-8")
    else:
        root.mkdir()
    return cb.JobContext(root, root / ".git", RUN, (), None, record={"session_id": SID})


def _usage(ctx: cb.JobContext) -> dict:
    return json.loads((ctx.root / RECORD_DIR_ROOT / RUN / "usage.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("settled", [False, True])
def test_usage_json_gains_figures_and_keeps_as_of(tmp_path, monkeypatch, settled):
    _session(tmp_path, monkeypatch, settled=settled)
    ctx = _ctx(tmp_path)
    cb._record_usage(ctx)
    body = _usage(ctx)
    assert body["as_of"] == "terminal-commit"
    assert body["run_total"]["total_tokens"] > 0
    assert body["by_role"] and len(body["agents"]) == 1
    assert f"{RECORD_DIR_ROOT}/{RUN}/usage.json" in ctx.written
    spend = [p for p in ctx.written if p.startswith("state/spend/")]
    assert len(spend) == 1
    row = json.loads((ctx.root / spend[0]).read_text(encoding="utf-8"))
    assert row["ceremony"] == "emit" and row["agents"] == 1 and row["tokens"] == body["run_total"]["total_tokens"]


def test_unlocated_dir_records_reason_and_keeps_as_of(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    ctx = _ctx(tmp_path)
    cb._record_usage(ctx)
    body = _usage(ctx)
    assert body["as_of"] == "terminal-commit"
    assert "run_total" not in body and body["usage_reason"]
    assert not [p for p in ctx.written if p.startswith("state/spend/")]


def test_second_run_does_not_rescan(tmp_path, monkeypatch):
    _session(tmp_path, monkeypatch, settled=False)
    ctx = _ctx(tmp_path)
    cb._record_usage(ctx)
    first = _usage(ctx)
    monkeypatch.setattr("coordinator_core.usage.agent_usage.scan_own", lambda *_a: pytest.fail("rescanned"))
    cb._record_usage(ctx)
    assert _usage(ctx) == first


def test_run_without_record_dir_writes_nothing(tmp_path, monkeypatch):
    _session(tmp_path, monkeypatch, settled=False)
    ctx = _ctx(tmp_path, record_dir=False)
    note = cb._record_usage(ctx)
    assert ctx.written == []
    assert note == "usage not recorded: run record dir absent"


def test_absent_record_dir_is_named_in_the_close_commit_detail(tmp_path, monkeypatch):
    _session(tmp_path, monkeypatch, settled=False)
    ctx = _ctx(tmp_path, record_dir=False)
    result = cb._close_commit(ctx)
    assert "run record dir absent" in result.detail


def test_populated_usage_adds_nothing_to_the_close_commit_detail(tmp_path, monkeypatch):
    _session(tmp_path, monkeypatch, settled=True)
    ctx = _ctx(tmp_path)
    assert cb._record_usage(ctx) == ""
    detail = cb._close_commit(ctx).detail
    assert "usage not recorded" not in detail and "usage scan failed" not in detail


def test_recorder_that_raises_is_named_in_the_note(tmp_path, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr("coordinator_core.usage.run_record.record", boom)
    assert cb._record_usage(_ctx(tmp_path)) == "usage scan failed: RuntimeError"


def test_close_replaces_halt_figures(tmp_path, monkeypatch):
    _session(tmp_path, monkeypatch, settled=True)
    ctx = _ctx(tmp_path)
    cb._record_usage(ctx)
    path = ctx.root / RECORD_DIR_ROOT / RUN / "usage.json"
    body = _usage(ctx)
    path.write_text(json.dumps({**body, "figures_as_of": "halt", "run_total": {**body["run_total"], "usd": 99}}),
                    encoding="utf-8")
    cb._record_usage(ctx)
    assert _usage(ctx)["figures_as_of"] == "close" and _usage(ctx)["run_total"] == body["run_total"]


def test_other_runs_transcript_is_not_matched(tmp_path, monkeypatch):
    wf = _session(tmp_path, monkeypatch, settled=True)
    (wf / "agent-a1.jsonl").write_text(_transcript_line("warp-other-run"), encoding="utf-8")
    ctx = _ctx(tmp_path)
    cb._record_usage(ctx)
    assert "run_total" not in _usage(ctx)


def _ledger(tmp_path: Path, monkeypatch, records: list) -> None:
    from coordinator_core.usage import host_usage

    home = tmp_path / "home"
    (home / "state" / "codex-usage").mkdir(parents=True)
    (home / "state" / "codex-usage" / f"{SID}.jsonl").write_text(
        "\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    monkeypatch.setattr(host_usage, "settings_home", lambda: home)


def _rec(child: str, provider: str, request: str, uncached: int = 700, cached: int = 300,
         run_id: str = RUN) -> dict:
    return {"type": "coordinator_usage", "timestamp": "2026-11-14T12:00:00+00:00", "payload": {
        "session_id": child, "parent_session_id": SID, "request_id": request, "provider": provider,
        **({"run_id": run_id} if run_id else {}),
        "model": "gpt-5.5", "usage_format": "coordinator-canonical-v1",
        "usage": {"input_tokens": uncached, "output_tokens": 50, "cache_read_input_tokens": cached,
                  "cache_creation_input_tokens": 0}}}


def test_claude_written_usage_has_no_defects(tmp_path, monkeypatch):
    from coordinator_core.usage.usage_record import defects

    _session(tmp_path, monkeypatch, settled=True)
    ctx = _ctx(tmp_path)
    cb._record_usage(ctx)
    body = _usage(ctx)
    assert defects(body) == [] and "usage_reason" not in body


def test_codex_ledger_fills_usage_without_a_claude_dir(tmp_path, monkeypatch):
    from coordinator_core.usage.usage_record import defects

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    _ledger(tmp_path, monkeypatch, [_rec("c-1", "codex", "r1")])
    ctx = _ctx(tmp_path)
    cb._record_usage(ctx)
    body = _usage(ctx)
    assert defects(body) == [] and "usage_reason" not in body
    assert body["as_of"] == "terminal-commit"
    assert body["run_total"]["input_tokens"] == 700 and body["run_total"]["cache_read_input_tokens"] == 300


def test_claude_worker_in_both_sources_counts_once(tmp_path, monkeypatch):
    _session(tmp_path, monkeypatch, settled=True)
    _ledger(tmp_path, monkeypatch, [_rec("a1", "claude", "r1", uncached=1000, cached=0), _rec("c-1", "muse", "r2")])
    ctx = _ctx(tmp_path)
    cb._record_usage(ctx)
    body = _usage(ctx)
    assert len(body["agents"]) == 2
    assert body["run_total"]["input_tokens"] == 1000 + 700
    assert sorted(a["agent_id"] for a in body["agents"]) == ["a1", "c-1"]


def test_ledger_record_without_a_run_id_is_not_counted(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    _ledger(tmp_path, monkeypatch, [_rec("c-1", "codex", "r1"), _rec("c-2", "codex", "r2", run_id="")])
    ctx = _ctx(tmp_path)
    cb._record_usage(ctx)
    body = _usage(ctx)
    assert [a["agent_id"] for a in body["agents"]] == ["c-1"] and body["unattributed_agents"] == 1


def test_workflow_suffixed_run_id_reaches_the_bare_run_dir(tmp_path, monkeypatch):
    _session(tmp_path, monkeypatch, settled=True)
    ctx = _ctx(tmp_path)
    ctx = cb.JobContext(ctx.root, ctx.common_dir, RUN + ".workflow", (), None, record={"session_id": SID})
    cb._record_usage(ctx)
    assert _usage(ctx)["run_total"]["total_tokens"] > 0
    assert f"{RECORD_DIR_ROOT}/{RUN}/usage.json" in ctx.written


def test_injected_scan_exception_records_reason(tmp_path, monkeypatch):
    _session(tmp_path, monkeypatch, settled=True)
    ctx = _ctx(tmp_path)

    def boom(*_a):
        raise RuntimeError("scan blew up")

    monkeypatch.setattr("coordinator_core.usage.agent_usage.scan_own", boom)
    cb._record_usage(ctx)
    body = _usage(ctx)
    assert body["usage_reason"].startswith("usage scan failed")
    assert body["as_of"] == "terminal-commit" and "run_total" not in body


def test_missing_session_id_keeps_its_reason(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    ctx = dataclasses.replace(_ctx(tmp_path), record={})
    cb._record_usage(ctx)
    assert _usage(ctx)["usage_reason"] == "close record carries no session_id"


def test_stale_empty_run_total_is_rewritten(tmp_path, monkeypatch):
    from coordinator_core.usage.usage_record import defects

    _session(tmp_path, monkeypatch, settled=True)
    ctx = _ctx(tmp_path)
    path = ctx.root / RECORD_DIR_ROOT / RUN / "usage.json"
    path.write_text(json.dumps({"as_of": "terminal-commit", "unsettled": [], "run_total": {}}), encoding="utf-8")
    cb._record_usage(ctx)
    assert defects(_usage(ctx)) == []
    assert _usage(ctx)["figures_as_of"] == "close"


def test_empty_figures_after_merge_record_a_reason(tmp_path, monkeypatch):
    wf = _session(tmp_path, monkeypatch, settled=True)
    (wf / "agent-a1.jsonl").write_text(_transcript_line(RUN), encoding="utf-8")
    ctx = _ctx(tmp_path)
    cb._record_usage(ctx)
    body = _usage(ctx)
    assert body["usage_reason"].startswith("usage empty:")
