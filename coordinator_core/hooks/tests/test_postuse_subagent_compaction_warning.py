"""Behaviour and HOOK_PORT budget tests for hooks.postuse_subagent_compaction_warning."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from coordinator_core.benchmarks.budget import resolve_budget  # noqa: E402
from coordinator_core.benchmarks.process_time import in_process_time_ms  # noqa: E402
from coordinator_core.hooks import postuse_subagent_compaction_warning as mod  # noqa: E402

OP = "hooks.postuse_subagent_compaction_warning"
AGENT = "agent-abc123"


@pytest.fixture
def sh(tmp_path, monkeypatch):
    home = tmp_path / "settings-home"
    home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    return home


def _transcript(tmp_path, tokens, filler=0):
    path = tmp_path / "t.jsonl"
    row = {"message": {"model": "claude-x", "usage": {"input_tokens": tokens}}}
    pad = json.dumps({"type": "filler", "text": "x" * 200}) + "\n"
    path.write_text(pad * filler + json.dumps(row) + "\n", encoding="utf-8")
    return path


def _payload(transcript, env=None, agent_id=AGENT):
    p = {"agent_transcript_path": str(transcript), "env": {"CLAUDE_HOME": "/nonexistent-home"}}
    if agent_id is not None:
        p["agent_id"] = agent_id
    if env:
        p["env"].update(env)
    return p


def _text(result):
    return result.get("hookSpecificOutput", {}).get("additionalContext", "")


# 200k window, no pct: threshold 167000. 75% = 125250, 90% = 150300.
def test_no_agent_id_is_silent(sh, tmp_path):
    t = _transcript(tmp_path, 180000)
    assert not _text(mod._handler(_payload(t, agent_id=None)))


def test_below_band_is_silent(sh, tmp_path):
    t = _transcript(tmp_path, 100000)
    assert not _text(mod._handler(_payload(t)))


def test_75_band_fires_once(sh, tmp_path):
    t = _transcript(tmp_path, 150000)
    assert _text(mod._handler(_payload(t))) == (
        "Compaction near (~90%, ~150k tokens). Write your forward log now: decisions, files touched, what remains."
    )
    assert not _text(mod._handler(_payload(t)))


def _parent_and_own(tmp_path, parent_tokens, own_tokens):
    parent = tmp_path / "sess.jsonl"
    own = tmp_path / "sess" / "subagents" / f"agent-{AGENT}.jsonl"
    own.parent.mkdir(parents=True)
    for path, tokens in ((parent, parent_tokens), (own, own_tokens)):
        row = {"message": {"model": "claude-x", "usage": {"input_tokens": tokens}}}
        path.write_text(json.dumps(row) + "\n", encoding="utf-8")
    return {"agent_id": AGENT, "transcript_path": str(parent), "env": {"CLAUDE_HOME": "/nonexistent-home"}}


def test_small_own_transcript_beats_large_parent(sh, tmp_path):
    assert mod._handler(_parent_and_own(tmp_path, 180000, 1000)) == {}


def test_large_own_transcript_gives_the_message(sh, tmp_path):
    assert _text(mod._handler(_parent_and_own(tmp_path, 1000, 150000))).startswith("Compaction near (~90%")


def test_missing_own_transcript_is_silent(sh, tmp_path):
    parent = _transcript(tmp_path, 180000)
    payload = {"agent_id": AGENT, "transcript_path": str(parent), "env": {"CLAUDE_HOME": "/nonexistent-home"}}
    assert mod._handler(payload) == {}


def test_percentage_never_exceeds_100(sh, tmp_path):
    assert "(~100%," in _text(mod._handler(_payload(_transcript(tmp_path, 195000))))


def test_websearch_appends_one_row_and_main_session_gets_no_warning(sh, tmp_path):
    t = _transcript(tmp_path, 180000)
    payload = {**_payload(t, agent_id=None), "tool_name": "WebSearch", "session_id": "s1", "cwd": "."}
    assert mod._handler(payload) == {}
    rows = (sh / "state" / "websearch-ledger.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(rows) == 1
    row = json.loads(rows[0])
    assert list(row) == ["v", "ts", "session_id", "agent_id", "outcome", "cwd"]
    assert (row["outcome"], row["session_id"], row["agent_id"]) == ("ok", "s1", None)


def test_90_band_fires_after_75(sh, tmp_path):
    assert _text(mod._handler(_payload(_transcript(tmp_path, 150000))))
    assert _text(mod._handler(_payload(_transcript(tmp_path, 175000))))
    assert (sh / "state" / "compaction-warned" / f"{AGENT}.2").exists()


def test_pct_in_payload_env_lowers_threshold(sh, tmp_path):
    t = _transcript(tmp_path, 100000)
    assert not _text(mod._handler(_payload(t)))
    assert _text(mod._handler(_payload(t, env={"CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": "40"})))


def test_pct_in_settings_json_env_lowers_threshold(sh, tmp_path):
    claude_home = tmp_path / "ch"
    (claude_home / ".claude").mkdir(parents=True)
    (claude_home / ".claude" / "settings.json").write_text(
        json.dumps({"env": {"CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": "40"}}), encoding="utf-8"
    )
    t = _transcript(tmp_path, 100000)
    assert _text(mod._handler(_payload(t, env={"CLAUDE_HOME": str(claude_home)})))


def test_unreadable_transcript_is_silent(sh, tmp_path):
    assert not _text(mod._handler(_payload(tmp_path / "missing.jsonl")))


def test_process_environ_is_ignored(sh, tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_AUTOCOMPACT_PCT_OVERRIDE", "10")
    monkeypatch.setenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "1000")
    assert not _text(mod._handler(_payload(_transcript(tmp_path, 100000))))


def _with_meta(transcript, agent_type):
    meta = transcript.with_name(transcript.stem + ".meta.json")
    meta.write_text(json.dumps({"agentType": agent_type}), encoding="utf-8")


def test_executor_over_ceiling_gets_checkpoint_order_once(sh, tmp_path):
    t = _transcript(tmp_path, 310000)
    env = {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "400000"}
    _with_meta(t, "coordinator:executor")
    first = _text(mod._handler(_payload(t, env=env)))
    assert "300000-token ceiling" in first and "CHECKPOINT" in first
    assert (sh / "state" / "compaction-warned" / f"{AGENT}.ceiling").exists()
    second = _text(mod._handler(_payload(t, env=env)))
    assert "ceiling" not in second  # band 1 still fires on its own marker
    assert "Compaction near" in second
    assert not _text(mod._handler(_payload(t, env=env)))


def test_executor_under_ceiling_gets_no_ceiling_order(sh, tmp_path):
    t = _transcript(tmp_path, 299999)
    _with_meta(t, "coordinator:executor")
    assert "ceiling" not in _text(mod._handler(_payload(t)))
    assert not (sh / "state" / "compaction-warned" / f"{AGENT}.ceiling").exists()


def test_non_executor_over_ceiling_unchanged(sh, tmp_path):
    t = _transcript(tmp_path, 310000)
    _with_meta(t, "coordinator:reviewer")
    assert "Compaction near" in _text(mod._handler(_payload(t, env={"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "400000"})))
    assert not (sh / "state" / "compaction-warned" / f"{AGENT}.ceiling").exists()


def test_missing_meta_is_not_an_executor(sh, tmp_path):
    t = _transcript(tmp_path, 310000)
    assert "CHECKPOINT" not in _text(mod._handler(_payload(t)))


def test_hook_port_budget(sh, tmp_path):
    t = _transcript(tmp_path, 150000, filler=1500)
    assert t.stat().st_size > mod._TAIL_BYTES
    payload = _payload(t)
    assert _text(mod._handler(payload))  # writes the marker; later calls are the steady state
    assert not _text(mod._handler(payload))
    budget = resolve_budget(OP, "HOOK_PORT")
    limit = budget["target_ms"] * (1 + budget["tolerance"]["value"])
    measured = in_process_time_ms(lambda: mod._handler(payload))["process_time_ms"]
    assert measured <= limit, (measured, limit)
