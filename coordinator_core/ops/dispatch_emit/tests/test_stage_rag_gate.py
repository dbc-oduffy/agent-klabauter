"""dispatch.stage_rag_gate: per-run, per-agent example-retrieval-repo use read from agent transcripts, armed by tier.

A Codex caller absent from the Claude projects root has its gate evaluated. An unreadable transcript is `gate_evaluated: false`.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import rag_use
from coordinator_core.ops.dispatch_emit import headless_transcript
from coordinator_core.ops.dispatch_emit import stage_rag_gate_op as gate

SESSION = "sess-stage"
RUN_ID = "ask-20261124T145236-b8a33e"


def _flagged(out):
    """Agent ids the gate flags as `fail`; a flag never carries a halted_by."""
    assert "halted_by" not in out
    return [w["agent_id"] for w in out["per_worker"] if w["verdict"] == "fail"]


def test_headless_stage_preserves_unknown_workers_and_judges_known_zero(env, monkeypatch):
    rows = (
        dict(agent_id="1", label="scout-read", agent_type="coordinator:scout", rag_calls=2),
        dict(agent_id="2", label="scout-missing", agent_type="coordinator:scout", rag_calls=None,
             reason="missing transcript"),
        dict(agent_id="3", label="scout-zero", agent_type="coordinator:scout", rag_calls=0),
        dict(agent_id="4", label="relay", agent_type="coordinator:op-relay", rag_calls=5),
    )
    monkeypatch.setattr(headless_transcript, "read_headless_evidence", lambda root, run_id, **kw:
                        headless_transcript.HeadlessEvidence("fire", "codex", rows))
    out = env(labels=["scout-read", "scout-missing"])
    assert out["verdict"] == rag_use.TRANSCRIPT_UNREADABLE
    assert out["rag_calls"] is None and out["rag_calls_partial"] == 2
    assert "halted_by" not in out
    assert out["per_worker"][1]["reason"] == "missing transcript"
    out = env(session_id="missing")
    assert out["verdict"] == rag_use.RAG_NOT_USED
    assert _flagged(out) == ["3"]
    assert [r["label"] for r in out["per_worker"]] == ["scout-read", "scout-zero", "scout-missing"]


def _tool_use(msg_id, name):
    return json.dumps({"requestId": f"r-{msg_id}", "message": {
        "id": msg_id, "model": "claude-sonnet-5-5", "role": "assistant",
        "usage": {"input_tokens": 1, "output_tokens": 1},
        "content": [{"type": "tool_use", "id": f"t-{msg_id}", "name": name, "input": {}}]}})


def _roles_file(plugin_root, **over):
    data = {"gated": ["*scout*", "*reviewer*"], "exempt": ["*executor*"],
            "ue_cadence": {"window_tool_calls": 3, "min_rag_calls": 1}}
    data.update(over)
    path = plugin_root / rag_use.GATED_ROLES_RELPATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return plugin_root


@pytest.fixture
def env(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    state = {"tier": "rag", "serving": True}
    monkeypatch.setattr(rag_use, "rag_tier", lambda _root, **_kw: state["tier"])
    monkeypatch.setattr("coordinator_core.bash_guards._rag_serving.serving_state",
                        lambda _cwd=None: state["serving"])
    wf = tmp_path / "projects" / "slug" / SESSION / "subagents" / "workflows" / "wf_one"
    wf.mkdir(parents=True)
    agents: list[tuple[str, str]] = []

    def add(agent_id, label, rag_calls, agent_type="coordinator:scout", names_run=True, tools=None,
            error_text=None, closing=None):
        agents.append((agent_id, label))
        (wf / "journal.jsonl").write_text(
            "\n".join(json.dumps({"type": "started", "agentId": a, "label": l}) for a, l in agents) + "\n",
            encoding="utf-8")
        lines = [f"scratch/warp/{RUN_ID}" if names_run else "unrelated"]
        if tools is None:
            tools = ["mcp__project-rag__project_symbol"] * rag_calls + ["Read"]
        for i, name in enumerate(tools):
            lines.append(_tool_use(f"{agent_id}-{i}", name))
            if error_text is not None and name.startswith("mcp__project-rag__"):
                lines.append(json.dumps({"type": "user", "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": f"t-{agent_id}-{i}", "is_error": True,
                     "content": error_text}]}}))
        if closing is not None:
            lines.append(json.dumps({"message": {"id": f"{agent_id}-end", "role": "assistant",
                                                 "content": [{"type": "text", "text": closing}]}}))
        (wf / f"agent-{agent_id}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
        (wf / f"agent-{agent_id}.meta.json").write_text(json.dumps({"agentType": agent_type}), encoding="utf-8")

    def call(**over):
        params = {"repo_root": str(repo), "run_id": RUN_ID, "session_id": SESSION,
                  "plugin_root": str(_roles_file(tmp_path / "plugin"))}
        params.update(over)
        return gate._handler(params)

    call.add = add
    call.state = state
    call.tmp = tmp_path
    return call


def test_gated_agent_with_zero_calls_halts_even_when_a_peer_used_rag(env):
    env.add("a1", "scout-A", 0)
    env.add("a3", "scout-D", 1)
    out = env()
    assert out["verdict"] == rag_use.RAG_NOT_USED and out["rag_calls"] == 1
    assert out["tier"] == "rag" and out["roles_source"] == "file"
    assert _flagged(out) == ["a1"]
    rows = {w["label"]: w for w in out["per_worker"]}
    assert rows["scout-A"]["verdict"] == "fail" and rows["scout-D"]["verdict"] == "pass"
    assert rows["scout-D"]["agent_type"] == "coordinator:scout" and rows["scout-D"]["gated"] is True


def test_every_gated_agent_calling_is_ok_and_does_not_halt(env):
    env.add("a1", "scout-A", 1)
    env.add("a2", "scout-B", 4)
    out = env()
    assert out["verdict"] == "ok" and "halted_by" not in out and out["rag_calls"] == 5
    assert {w["label"]: w["rag_calls"] for w in out["per_worker"]} == {"scout-A": 1, "scout-B": 4}


def test_claude_stage_success_serialization(env):
    env.add("a1", "scout-A", 1)
    assert json.dumps(env(), separators=(",", ":")) == (
        '{"verdict":"ok","rag_calls":1,"per_worker":[{"label":"scout-A","agent_id":"a1",'
        '"agent_type":"coordinator:scout","gated":true,"rag_calls":1,"rag_failed":0,"rag_errors":0,'
        '"grep_calls":0,"verdict":"pass"}],"roles_source":"file","tier":"rag"}'
    )


def test_backpressured_calls_count_as_attempts_and_record_search_degraded(env):
    env.add("a1", "scout-A", 2, error_text="backpressure: call_deadline, all lanes cut")
    out = env()
    assert out["rag_calls"] == 2 and out["verdict"] == rag_use.DEGRADED
    assert out[rag_use.SEARCH_DEGRADED_KEY] is True
    assert not (out.get("halted_by") or {}).get("halted") == rag_use.HALT_PROJECT_RAG_UNUSED
    assert out["per_worker"][0]["rag_calls"] == 2 and out["per_worker"][0]["verdict"] == "pass"


def test_non_timeout_errors_and_partial_success_do_not_set_search_degraded(env):
    env.add("a1", "scout-A", 2, error_text="boom: index corrupt")
    out = env()
    assert out["verdict"] == rag_use.DEGRADED and rag_use.SEARCH_DEGRADED_KEY not in out
    env.add("a2", "scout-B", 1)
    out = env()
    assert out["verdict"] == "ok" and rag_use.SEARCH_DEGRADED_KEY not in out


def test_exempt_executor_with_zero_calls_neither_halts_nor_fails(env):
    env.add("a1", "scout-A", 2)
    env.add("x1", "exec-1", 0, agent_type="coordinator:executor")
    out = env()
    assert out["verdict"] == "ok" and "halted_by" not in out
    exec_row = next(w for w in out["per_worker"] if w["label"] == "exec-1")
    assert exec_row["gated"] is False and exec_row["verdict"] == "exempt" and "rag_errors" in exec_row


def test_relay_and_close_agents_are_not_workers(env):
    env.add("a1", "scout-A", 0)
    env.add("r1", "research-close", 5)
    env.add("r2", "deferred-emit", 5, agent_type="coordinator:op-relay")
    out = env()
    assert out["verdict"] == rag_use.RAG_NOT_USED
    assert [w["label"] for w in out["per_worker"]] == ["scout-A"]


def test_labels_param_narrows_the_workers_counted(env):
    env.add("a1", "scout-A", 0)
    env.add("a2", "scout-D", 3)
    out = env(labels=["scout-A"])
    assert out["verdict"] == rag_use.RAG_NOT_USED


def test_tier_none_is_not_applicable_and_never_halts(env):
    env.add("a1", "scout-A", 0)
    env.state["tier"] = "none"
    out = env()
    assert out["verdict"] == "not_applicable" and out["tier"] == "none" and "halted_by" not in out


def test_unserved_repo_still_arms_tier_rag(env):
    env.add("a1", "scout-A", 0)
    env.state["serving"] = False
    out = env()
    assert out["verdict"] == rag_use.RAG_NOT_USED
    assert _flagged(out) == ["a1"]


def test_tier_ue_unserved_halts_not_serving(env):
    env.add("a1", "scout-A", 0)
    env.state.update(tier="ue", serving=False)
    out = env()
    assert out["tier"] == "ue" and out["halted_by"]["halted"] == rag_use.HALT_PROJECT_RAG_NOT_SERVING


def test_tier_ue_unserved_zero_call_stage_with_output_is_flagged_not_halted(env):
    env.add("a1", "scout-A", 0, closing="sizing written")
    env.state.update(tier="ue", serving=False)
    out = env(stage="sizing")
    assert "halted_by" not in out
    assert out["not_serving_flag"] == {"flag": rag_use.HALT_PROJECT_RAG_NOT_SERVING, "layer": "project-rag"}
    env.state["serving"] = True
    assert "not_serving_flag" not in env(stage="sizing")


def test_tier_ue_unserved_blank_closing_message_still_halts(env):
    env.add("a1", "scout-A", 0, closing="   ")
    env.state.update(tier="ue", serving=False)
    assert env()["halted_by"]["halted"] == rag_use.HALT_PROJECT_RAG_NOT_SERVING


def test_tier_ue_serving_boundary_both_sides(env):
    env.add("a1", "scout-A", 3, tools=["mcp__project-rag__project_symbol", "Read", "Read"])
    env.state.update(tier="ue", serving=True)
    assert "halted_by" not in env()


def test_tier_ue_low_cadence_is_flagged_and_tier_rag_does_not(env):
    env.add("a1", "scout-A", 1, tools=["mcp__project-rag__project_symbol"] + ["Read"] * 6)
    env.state["tier"] = "ue"
    out = env()
    assert _flagged(out) == ["a1"]
    env.state["tier"] = "rag"
    assert _flagged(env()) == []


def test_missing_roles_file_gates_by_fallback_and_reports_it(env):
    env.add("a1", "scout-A", 0, agent_type="coordinator:research-scout")
    out = env(plugin_root=str(env.tmp / "no-such-plugin"))
    assert out["roles_source"] == "fallback" and out["roles_reason"]
    assert _flagged(out) == ["a1"]


def test_stage_param_is_echoed(env):
    env.add("a1", "scout-A", 1)
    assert env(stage="sizing")["stage"] == "sizing"


def test_unknown_is_transcript_unreadable_never_zero_and_never_halts(env):
    out = env()
    assert out["verdict"] == rag_use.TRANSCRIPT_UNREADABLE and out["reason"] and "halted_by" not in out
    env.add("a1", "scout-A", 0, names_run=False)
    assert env()["verdict"] == rag_use.TRANSCRIPT_UNREADABLE
    assert env(session_id="no-such-session")["verdict"] == rag_use.TRANSCRIPT_UNREADABLE
    assert env(run_id="")["verdict"] == rag_use.TRANSCRIPT_UNREADABLE


def test_ten_agent_run_is_judged_under_200ms_process_time(env):
    for i in range(10):
        env.add(f"a{i}", f"scout-{i}", 2)
    env()
    start = time.process_time()
    out = env()
    assert time.process_time() - start < 0.2
    assert out["verdict"] == "ok" and len(out["per_worker"]) == 10


@pytest.mark.parametrize("repo_tier", ["rag", "ue"])
def test_web_only_research_is_not_applicable_whatever_the_repo_tier(env, repo_tier):
    env.state["tier"] = repo_tier
    env.add("a1", "scout-A", 0)
    out = env(stage="research", web_only=True)
    assert out["verdict"] == "not_applicable" and out["tier"] == rag_use.TIER_NONE
    assert "halted_by" not in out


@pytest.mark.parametrize("over", [{"stage": "research"}, {"stage": "research", "web_only": False},
                                  {"stage": "plan", "web_only": True}, {"web_only": True}])
def test_web_only_arms_nothing_but_a_research_stage_flagged_true(env, over):
    env.state["tier"] = "ue"
    env.add("a1", "scout-A", 0)
    out = env(**over)
    assert out["tier"] == "ue" and out["verdict"] == rag_use.RAG_NOT_USED
    assert _flagged(out) == ["a1"]


PINNED_FIRE = "5" * 32


def _fire_reader(monkeypatch, evidence):
    calls: list[dict] = []

    def read(root, run_id, **kw):
        calls.append({"run": run_id, **kw})
        return evidence

    monkeypatch.setattr(headless_transcript, "read_headless_evidence", read)
    return calls


def _fire_worker(agent_id, calls):
    return dict(agent_id=agent_id, label=f"scout-{agent_id}", agent_type="coordinator:scout", rag_calls=calls)


def test_explicit_fire_reads_only_that_fire_despite_a_same_run_legacy_dir(env, monkeypatch):
    env.add("legacy1", "scout-legacy", 3)
    calls = _fire_reader(monkeypatch, headless_transcript.HeadlessEvidence(
        PINNED_FIRE, "codex", (_fire_worker("f1", 1),)))

    out = env(headless_fire_id=PINNED_FIRE)

    assert calls == [{"run": RUN_ID, "expected_fire": PINNED_FIRE}]
    assert [w["agent_id"] for w in out["per_worker"]] == ["f1"]
    assert out["rag_calls"] == 1 and out["fire_id"] == PINNED_FIRE


def test_unavailable_explicit_fire_is_typed_and_carries_no_legacy_rows(env, monkeypatch):
    env.add("legacy1", "scout-legacy", 3)
    calls = _fire_reader(monkeypatch, headless_transcript.HeadlessEvidence(None, None, (), "no such fire record"))

    out = env(headless_fire_id=PINNED_FIRE)

    assert calls == [{"run": RUN_ID, "expected_fire": PINNED_FIRE}]
    assert out["verdict"] == rag_use.TRANSCRIPT_UNREADABLE
    assert out["unavailable_reason"] == gate.FIRE_UNAVAILABLE and out["headless_fire_id"] == PINNED_FIRE
    assert PINNED_FIRE in out["reason"] and "no such fire record" in out["reason"]
    assert out["per_worker"] == [] and "legacy1" not in json.dumps(out)


def test_pinned_fire_with_no_readable_workers_is_typed_unavailable(env, monkeypatch):
    env.add("legacy1", "scout-legacy", 3)
    _fire_reader(monkeypatch, headless_transcript.HeadlessEvidence(PINNED_FIRE, "codex", (), "journal unreadable"))

    out = env(headless_fire_id=PINNED_FIRE)

    assert out["verdict"] == rag_use.TRANSCRIPT_UNREADABLE
    assert out["unavailable_reason"] == gate.FIRE_UNAVAILABLE
    assert "legacy1" not in json.dumps(out)


def test_pinned_fire_judges_its_own_counts_not_the_legacy_directory(env, monkeypatch):
    env.add("legacy1", "scout-legacy", 3)
    _fire_reader(monkeypatch, headless_transcript.HeadlessEvidence(
        PINNED_FIRE, "codex", (_fire_worker("f1", 2), _fire_worker("f2", 0))))

    out = env(headless_fire_id=PINNED_FIRE)

    assert out["verdict"] == rag_use.RAG_NOT_USED and out["rag_calls"] == 2
    assert _flagged(out) == ["f2"]
    assert "unavailable_reason" not in out


def test_unpinned_call_still_reads_the_legacy_directory_first(env, monkeypatch):
    env.add("legacy1", "scout-legacy", 3)
    calls = _fire_reader(monkeypatch, None)

    out = env()

    assert calls == []
    assert [w["agent_id"] for w in out["per_worker"]] == ["legacy1"] and out["rag_calls"] == 3


def _same_run_registry(env, readable, unread=None, *, unread_kind="oversized"):
    registry = env.tmp / "repo" / ".coordinator-local" / "coordinator-sessions" / "workflow-fires"
    lane = registry / "owners" / "session-1" / "_legacy"
    lane.mkdir(parents=True, exist_ok=True)
    for fire in readable:
        (registry / f"{fire}.json").write_text(json.dumps({"run_id": RUN_ID}), encoding="utf-8")
    for fire in unread or ():
        body = "{changed" if unread_kind == "changed" else json.dumps(
            {"run_id": RUN_ID, "pad": "x" * (headless_transcript._RECORD_BYTES + 1)})
        (registry / f"{fire}.json").write_text(body, encoding="utf-8")
        (lane / fire).write_text(json.dumps({"fire_id": fire, "run_id": RUN_ID}), encoding="utf-8")


def test_unpinned_ambiguous_same_run_records_are_unreadable_never_a_judged_fire(env, monkeypatch):
    _same_run_registry(env, ["a" * 32, "b" * 32])
    seen = []
    real = headless_transcript.read_headless_evidence
    monkeypatch.setattr(headless_transcript, "read_headless_evidence",
                        lambda *a, **kw: seen.append(real(*a, **kw)) or seen[-1])

    out = env()

    assert seen[0].fire_id is None and seen[0].reason == "multiple matching headless fires"
    assert out["verdict"] == rag_use.TRANSCRIPT_UNREADABLE and out["per_worker"] == []


@pytest.mark.parametrize("kind", ["oversized", "changed"])
def test_unpinned_readable_record_beside_an_unreadable_same_run_record_is_unproven_not_selected(env, monkeypatch, kind):
    _same_run_registry(env, ["a" * 32], ["e" * 32], unread_kind=kind)
    seen = []
    real = headless_transcript.read_headless_evidence
    monkeypatch.setattr(headless_transcript, "read_headless_evidence",
                        lambda *a, **kw: seen.append(real(*a, **kw)) or seen[-1])

    out = env()

    assert seen[0].fire_id is None
    assert "ownership unproven" in seen[0].reason and "multiple" not in seen[0].reason
    assert out["verdict"] == rag_use.TRANSCRIPT_UNREADABLE and "fire_id" not in out


def test_a_gitfile_root_is_read_as_the_checkout_and_a_plain_dir_is_not(env, monkeypatch):
    repo = env.tmp / "repo"
    gitfile = repo / ".git"
    gitfile.write_text("gitdir: /unused\n", encoding="utf-8")
    seen = []
    monkeypatch.setattr(
        headless_transcript, "read_headless_evidence",
        lambda root, run_id, **kw: seen.append(Path(root)) or headless_transcript.HeadlessEvidence(reason="absent"),
    )
    env(repo_root=str(gitfile), session_id="missing-session")
    assert seen == [repo.resolve()]
    common = env.tmp / "common-repo"
    common.mkdir()
    git_dir = common / ".git"
    git_dir.mkdir()
    seen.clear()
    env(repo_root=str(git_dir), session_id="missing-session")
    assert seen == [common.resolve()]
    plain = env.tmp / "plain"
    plain.mkdir()
    seen.clear()
    env(repo_root=str(plain), session_id="missing-session")
    assert seen == [plain.resolve()]


def test_op_is_registered_compute_only_common_dir():
    from coordinator_core.authz.classification import OpClass, OP_CLASSIFICATION
    from coordinator_core.op_scopes import OP_KEY_SCOPE
    from coordinator_core.ops._registry_map import OP_MODULE_MAP

    assert OP_CLASSIFICATION[gate.OP_NAME] is OpClass.COMPUTE_ONLY
    assert OP_KEY_SCOPE[gate.OP_NAME] == "common_dir"
    assert OP_MODULE_MAP[gate.OP_NAME] == gate.__name__


START_MS = 1_796_000_000_500


def v7_session(ms: int = START_MS) -> str:
    """A UUIDv7 session id whose first 48 bits are `ms`."""
    h = f"{ms:012x}"
    return f"{h[:8]}-{h[8:12]}-7abc-8def-0123456789ab"


CODEX_SESSION = v7_session()


def rollout_rel(session_id: str, delta_s: int = 0, utc_offset_s=None) -> str:
    """Rollout path under sessions/ for `session_id`: local time (or the fixed UTC offset) of its start second plus `delta_s`."""
    from datetime import datetime, timezone

    sec = int(session_id.replace("-", "")[:12], 16) // 1000 + delta_s
    stamp = datetime.fromtimestamp(sec) if utc_offset_s is None else datetime.fromtimestamp(sec + utc_offset_s, tz=timezone.utc)
    return f"{stamp:%Y/%m/%d}/rollout-{stamp:%Y-%m-%dT%H-%M-%S}-{session_id}.jsonl"


def _codex_store(tmp_path, monkeypatch, session_id=CODEX_SESSION, delta_s=0, utc_offset_s=None, text="{}\n"):
    """A Codex session store under tmp_path that holds one rollout for `session_id`, selected by CODEX_HOME."""
    home = tmp_path / "codex-home"
    path = home / "sessions" / rollout_rel(session_id, delta_s, utc_offset_s)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(home))
    return home


def test_codex_caller_absent_from_the_claude_projects_has_its_gate_evaluated(env, monkeypatch):
    _codex_store(env.tmp, monkeypatch)
    _fire_reader(monkeypatch, headless_transcript.HeadlessEvidence(
        PINNED_FIRE, "codex", (_fire_worker("f1", 2), _fire_worker("f2", 1))))

    out = env(session_id=CODEX_SESSION)

    assert out["verdict"] == "ok" and out["rag_calls"] == 3 and out["fire_id"] == PINNED_FIRE
    assert out["caller_store"] == "codex" and "gate_evaluated" not in out


def test_codex_caller_with_no_fire_evidence_is_gate_not_evaluated_and_says_it_is_codex(env, monkeypatch):
    _codex_store(env.tmp, monkeypatch)
    _fire_reader(monkeypatch, headless_transcript.HeadlessEvidence(None, None, (), "no matching headless fire"))

    out = env(session_id=CODEX_SESSION)

    assert out["verdict"] == rag_use.TRANSCRIPT_UNREADABLE and out["gate_evaluated"] is False
    assert "Codex session" in out["reason"] and "halted_by" not in out


def test_a_session_in_neither_store_is_not_evaluated_and_names_both_stores(env, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(env.tmp / "empty-codex"))
    _fire_reader(monkeypatch, headless_transcript.HeadlessEvidence(None, None, (), "no matching headless fire"))

    out = env(session_id=CODEX_SESSION)

    assert out["gate_evaluated"] is False and "Codex session store" in out["reason"]
    assert "caller_store" not in out


@pytest.mark.parametrize("delta_s", [-1, 0, 1, 2])
def test_codex_session_file_matches_the_start_second_and_its_neighbours(tmp_path, monkeypatch, delta_s):
    _codex_store(tmp_path, monkeypatch, delta_s=delta_s)

    found = gate._codex_session_file(CODEX_SESSION)

    assert found is not None and found.name.endswith(f"-{CODEX_SESSION}.jsonl")


def test_codex_session_file_two_seconds_late_is_not_matched(tmp_path, monkeypatch):
    _codex_store(tmp_path, monkeypatch, delta_s=3)

    assert gate._codex_session_file(CODEX_SESSION) is None


@pytest.mark.parametrize("offset_s", [-12 * 3600, -(3 * 3600 + 1800), 5 * 3600 + 45 * 60, 14 * 3600])
def test_codex_session_file_matches_another_utc_offset(tmp_path, monkeypatch, offset_s):
    _codex_store(tmp_path, monkeypatch, utc_offset_s=offset_s)

    assert gate._codex_session_file(CODEX_SESSION) is not None


def test_codex_session_file_for_a_version_4_id_is_none_without_touching_the_store(tmp_path, monkeypatch):
    v4 = "01a262fb-3c4d-4e5f-8a9b-0c1d2e3f4a5b"
    home = _codex_store(tmp_path, monkeypatch, session_id=v4)
    monkeypatch.setattr(Path, "is_file", lambda self: pytest.fail("a non-v7 id touched the file system"))

    assert gate._codex_session_file(v4) is None
    assert home.is_dir()


def test_codex_session_file_with_two_matches_is_none(tmp_path, monkeypatch):
    _codex_store(tmp_path, monkeypatch, delta_s=0)
    _codex_store(tmp_path, monkeypatch, delta_s=1)

    assert gate._codex_session_file(CODEX_SESSION) is None


def test_codex_session_file_never_lists_the_store(tmp_path, monkeypatch):
    _codex_store(tmp_path, monkeypatch)
    for name in ("glob", "rglob", "iterdir"):
        monkeypatch.setattr(Path, name, lambda *a, **k: pytest.fail("the store was listed"))

    assert gate._codex_session_file(CODEX_SESSION) is not None


def _rollout(session_id, execs=(), calls=(), role=None, fail=()):
    """Codex rollout lines: one exec call per source in `execs`, one function call per name in `calls`."""
    item = lambda payload: {"timestamp": "t", "type": "response_item", "payload": payload}
    spawn = {"agent_nickname": "Nick", "agent_role": role}
    lines = [{"type": "session_meta", "payload": {"id": session_id, "source": {"subagent": {"thread_spawn": spawn}}}}]
    for i, src in enumerate(execs):
        lines += [item({"type": "custom_tool_call", "call_id": f"e{i}", "name": "exec", "input": src}),
                  item({"type": "custom_tool_call_output", "call_id": f"e{i}",
                        "output": '{"isError": true}' if i in fail else "{}"})]
    for i, name in enumerate(calls):
        lines += [item({"type": "function_call", "call_id": f"f{i}", "name": name, "arguments": "{}"}),
                  item({"type": "function_call_output", "call_id": f"f{i}", "output": "ok"})]
    return "".join(json.dumps(x) + "\n" for x in lines)


def _write_rollout(env, monkeypatch, text, session_id=CODEX_SESSION):
    _codex_store(env.tmp, monkeypatch, session_id, text=text)
    _fire_reader(monkeypatch, headless_transcript.HeadlessEvidence(None, None, (), "no matching headless fire"))


# Split so the publish transform leaves the tool name the rollout reader matches unrewritten.
RAG_EXEC = "const r = await tools.mcp__project" + "_rag__project_symbol({symbol_name:'X'});"


def test_codex_rollout_with_example_retrieval_repo_calls_is_ok_without_a_fire(env, monkeypatch):
    _write_rollout(env, monkeypatch, _rollout(CODEX_SESSION, execs=[RAG_EXEC + RAG_EXEC, "ls"],
                                              calls=["mcp__project-rag__project_file", "shell"]))

    out = env(session_id=CODEX_SESSION)

    assert out["verdict"] == "ok" and out["rag_calls"] == 3 and "gate_evaluated" not in out
    assert out["caller_store"] == "codex" and out["per_worker"][0]["agent_id"] == CODEX_SESSION


def test_codex_rollout_with_zero_example_retrieval_repo_calls_is_rag_not_used(env, monkeypatch):
    _write_rollout(env, monkeypatch, _rollout(CODEX_SESSION, execs=["ls"], calls=["shell"]))

    out = env(session_id=CODEX_SESSION)

    assert out["verdict"] == rag_use.RAG_NOT_USED and out["rag_calls"] == 0
    assert _flagged(out) == [CODEX_SESSION]


def test_codex_rollout_naming_an_exempt_role_is_not_gated(env, monkeypatch):
    _write_rollout(env, monkeypatch, _rollout(CODEX_SESSION, execs=["ls"], role="executor"))

    out = env(session_id=CODEX_SESSION)

    assert out["verdict"] == "ok" and out["per_worker"][0]["verdict"] == "exempt"


def test_codex_rollout_whose_every_call_errored_is_degraded(env, monkeypatch):
    _write_rollout(env, monkeypatch, _rollout(CODEX_SESSION, execs=[RAG_EXEC, RAG_EXEC], fail={0, 1}))

    assert env(session_id=CODEX_SESSION)["verdict"] == rag_use.DEGRADED


@pytest.mark.parametrize("text", [
    "{}\n", "not json\n", "",
    json.dumps({"type": "session_meta", "payload": {"id": "someone-else"}}) + "\n",
])
def test_unreadable_codex_rollout_is_never_zero_calls(env, monkeypatch, text):
    _write_rollout(env, monkeypatch, text)

    out = env(session_id=CODEX_SESSION)

    assert out["verdict"] == rag_use.TRANSCRIPT_UNREADABLE and out["gate_evaluated"] is False
    assert "Codex rollout unreadable" in out["reason"] and "halted_by" not in out


def test_codex_rollout_over_the_byte_bound_is_unreadable_never_zero_calls(env, monkeypatch):
    _write_rollout(env, monkeypatch, _rollout(CODEX_SESSION, execs=[RAG_EXEC]))
    monkeypatch.setattr(headless_transcript, "_ROLLOUT_BYTES", 16)

    out = env(session_id=CODEX_SESSION)

    assert out["verdict"] == rag_use.TRANSCRIPT_UNREADABLE and out["gate_evaluated"] is False
    assert "evidence byte bound" in out["reason"] and "halted_by" not in out


def test_a_linked_worktree_private_gitdir_resolves_to_its_checkout(tmp_path):
    checkout = tmp_path / "wt"
    checkout.mkdir()
    (checkout / ".git").write_text("gitdir: x\n", encoding="utf-8")
    private = tmp_path / "main" / ".git" / "worktrees" / "wt"
    private.mkdir(parents=True)
    (private / "HEAD").write_text("ref: refs/heads/x\n", encoding="utf-8")
    (private / "gitdir").write_text(str(checkout / ".git"), encoding="utf-8")

    assert headless_transcript.checkout_root(private) == checkout.resolve()

    (private / "gitdir").write_text(str(checkout / "elsewhere"), encoding="utf-8")
    assert headless_transcript.checkout_root(private) == private.resolve()

    bare = tmp_path / "notgit"
    bare.mkdir()
    (bare / "gitdir").write_text(str(checkout / ".git"), encoding="utf-8")
    assert headless_transcript.checkout_root(bare) == bare.resolve()


def test_a_file_that_changes_once_during_the_read_is_re_read_then_refused_when_it_changes_again(tmp_path):
    target = tmp_path / "f.jsonl"
    target.write_bytes(b"abc")
    budget = headless_transcript._ReadBudget(100)
    outcomes = iter([None, b"abc"])
    budget._read_once = lambda path, limit: next(outcomes)
    assert budget.read(target, 10) == b"abc"

    always_changing = headless_transcript._ReadBudget(100)
    calls = []
    always_changing._read_once = lambda path, limit: calls.append(1)
    with pytest.raises(headless_transcript._Unreadable, match="changed during the read"):
        always_changing.read(target, 10)
    assert len(calls) == 2


def test_readable_fire_evidence_wins_over_the_codex_rollout(env, monkeypatch):
    _write_rollout(env, monkeypatch, _rollout(CODEX_SESSION, execs=["ls"]))
    _fire_reader(monkeypatch, headless_transcript.HeadlessEvidence(
        PINNED_FIRE, "codex", (_fire_worker("f1", 2),)))

    out = env(session_id=CODEX_SESSION)

    assert out["verdict"] == "ok" and out["fire_id"] == PINNED_FIRE and out["rag_calls"] == 2


def test_a_content_verdict_never_carries_gate_not_evaluated(env):
    env.add("a1", "scout-A", 0)

    out = env()

    assert out["verdict"] == rag_use.RAG_NOT_USED and "gate_evaluated" not in out


def _live_fire(tmp_path, stdout_lines, journal_tail=b'{"at": 9, "type": "ev'):
    """A codex fire still running: a journal with a half-written last line and no agent-complete, one worker transcript."""
    fire = "e" * 32
    registry = tmp_path / ".coordinator-local" / "coordinator-sessions" / "workflow-fires"
    directory = registry / "headless" / fire
    (directory / "agents" / "1").mkdir(parents=True)
    (registry / f"{fire}.json").write_text(json.dumps(
        {"run_id": "live-run", "backend": "codex", "artifact_dir": str(directory), "fire_id": fire}), encoding="utf-8")
    journal = [{"type": "event", "event": "agent-start", "label": "scout-A", "phase": "p"},
               {"type": "agent", "id": "1", "options": {"label": "scout-A", "phase": "p", "agentType": "coordinator:scout"}}]
    (directory / "journal.jsonl").write_bytes(
        b"".join(json.dumps(e).encode() + b"\n" for e in journal) + journal_tail)
    (directory / "agents" / "1" / "stdout.jsonl").write_bytes(
        b"".join(json.dumps(e).encode() + b"\n" for e in stdout_lines) + b'{"type": "item.sta')
    return fire


def _rag_item(i, status="completed", is_error=False):
    return {"type": "item.completed", "item": {
        "type": "mcp_tool_call", "id": f"m{i}", "server": "project-rag", "tool": "project_symbol",
        "arguments": {}, "status": status, "result": {"isError": is_error, "content": []}}}


def test_a_running_fires_partial_journal_counts_its_completed_rag_calls(tmp_path):
    _live_fire(tmp_path, [{"type": "turn.started"}, _rag_item(1), _rag_item(2), _rag_item(3, is_error=True)])

    evidence = headless_transcript.read_headless_evidence(tmp_path, "live-run")

    (row,) = evidence.rows
    assert evidence.fire_id and row["rag_calls"] == 2 and row["partial"] is True and "reason" not in row


def test_a_running_fire_with_no_completed_rag_call_stays_unknown_never_zero(tmp_path):
    _live_fire(tmp_path, [{"type": "turn.started"}, _rag_item(1, is_error=True)])

    (row,) = headless_transcript.read_headless_evidence(tmp_path, "live-run").rows

    assert row["rag_calls"] is None and "unverified" in row["reason"]


def test_an_unreadable_gate_reply_is_unverified_with_unknown_calls(env, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(env.tmp / "empty-codex"))
    _fire_reader(monkeypatch, headless_transcript.HeadlessEvidence(None, None, (), "no matching headless fire"))

    out = env(session_id=CODEX_SESSION)

    assert out["gate_verdict"] == gate.GATE_UNVERIFIED and out["rag_calls"] is None


def test_a_content_verdict_is_not_marked_unverified(env):
    env.add("a1", "scout-A", 1)

    assert "gate_verdict" not in env()


def _assistant(content) -> str:
    return json.dumps({"message": {"role": "assistant", "content": content}})


def test_has_closing_message_reads_the_last_assistant_turn(tmp_path):
    done = tmp_path / "done.jsonl"
    done.write_text(_assistant([{"type": "text", "text": "sized"}]) + "\n", encoding="utf-8")
    assert gate._has_closing_message(done) is True
    midcall = tmp_path / "midcall.jsonl"
    midcall.write_text(_assistant([{"type": "text", "text": "x"}]) + "\n"
                       + _assistant([{"type": "tool_use", "name": "t"}]) + "\n", encoding="utf-8")
    assert gate._has_closing_message(midcall) is False
    blank = tmp_path / "blank.jsonl"
    blank.write_text(_assistant([{"type": "text", "text": "  "}]) + "\n", encoding="utf-8")
    assert gate._has_closing_message(blank) is False


def test_an_oversize_last_message_does_not_fall_back_to_an_earlier_one(tmp_path):
    big = tmp_path / "big.jsonl"
    big.write_text(_assistant("early closing text") + "\n"
                   + _assistant([{"type": "text", "text": "y" * (gate._TAIL_BYTES + 10)}]) + "\n", encoding="utf-8")
    assert gate._has_closing_message(big) is False
