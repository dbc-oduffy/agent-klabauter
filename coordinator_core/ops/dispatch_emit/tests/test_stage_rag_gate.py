"""dispatch.stage_rag_gate: per-run, per-agent example-retrieval-repo use read from agent transcripts, armed by tier."""

from __future__ import annotations

import json
import time

import pytest

from coordinator_core.ops.dispatch_emit import rag_use
from coordinator_core.ops.dispatch_emit import headless_transcript
from coordinator_core.ops.dispatch_emit import stage_rag_gate_op as gate

SESSION = "sess-stage"
RUN_ID = "ask-20261124T145236-b8a33e"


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
    assert out["halted_by"]["agents"] == [dict(agent_id="3", label="scout-zero",
                                              agent_type="coordinator:scout", rag_calls=0)]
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
    monkeypatch.setattr("coordinator_core.bash_guards._rag_serving.serves_repo",
                        lambda _cwd=None: state["serving"])
    wf = tmp_path / "projects" / "slug" / SESSION / "subagents" / "workflows" / "wf_one"
    wf.mkdir(parents=True)
    agents: list[tuple[str, str]] = []

    def add(agent_id, label, rag_calls, agent_type="coordinator:scout", names_run=True, tools=None,
            error_text=None):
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
    assert out["halted_by"]["halted"] == rag_use.HALT_PROJECT_RAG_UNUSED
    assert [a["agent_id"] for a in out["halted_by"]["agents"]] == ["a1"]
    assert out["halted_by"]["agents"][0]["rag_calls"] == 0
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
    assert out["halted_by"]["halted"] == rag_use.HALT_PROJECT_RAG_UNUSED


def test_tier_ue_unserved_halts_not_serving(env):
    env.add("a1", "scout-A", 3)
    env.state.update(tier="ue", serving=False)
    out = env()
    assert out["tier"] == "ue" and out["halted_by"]["halted"] == rag_use.HALT_PROJECT_RAG_NOT_SERVING


def test_tier_ue_serving_boundary_both_sides(env):
    env.add("a1", "scout-A", 3, tools=["mcp__project-rag__project_symbol", "Read", "Read"])
    env.state.update(tier="ue", serving=True)
    assert "halted_by" not in env()


def test_tier_ue_low_cadence_halts_and_tier_rag_does_not(env):
    env.add("a1", "scout-A", 1, tools=["mcp__project-rag__project_symbol"] + ["Read"] * 6)
    env.state["tier"] = "ue"
    out = env()
    assert out["halted_by"]["halted"] == rag_use.HALT_PROJECT_RAG_CADENCE
    assert out["halted_by"]["agents"][0]["agent_id"] == "a1"
    env.state["tier"] = "rag"
    assert "halted_by" not in env()


def test_missing_roles_file_gates_by_fallback_and_reports_it(env):
    env.add("a1", "scout-A", 0, agent_type="coordinator:research-scout")
    out = env(plugin_root=str(env.tmp / "no-such-plugin"))
    assert out["roles_source"] == "fallback" and out["roles_reason"]
    assert out["halted_by"]["halted"] == rag_use.HALT_PROJECT_RAG_UNUSED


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
    assert out["halted_by"]["halted"] == rag_use.HALT_PROJECT_RAG_UNUSED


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
    assert [a["agent_id"] for a in out["halted_by"]["agents"]] == ["f2"]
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


def test_op_is_registered_compute_only_common_dir():
    from coordinator_core.authz.classification import OpClass, OP_CLASSIFICATION
    from coordinator_core.op_scopes import OP_KEY_SCOPE
    from coordinator_core.ops._registry_map import OP_MODULE_MAP

    assert OP_CLASSIFICATION[gate.OP_NAME] is OpClass.COMPUTE_ONLY
    assert OP_KEY_SCOPE[gate.OP_NAME] == "common_dir"
    assert OP_MODULE_MAP[gate.OP_NAME] == gate.__name__
