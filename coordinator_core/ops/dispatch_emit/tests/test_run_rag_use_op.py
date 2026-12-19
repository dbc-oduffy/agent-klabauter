"""dispatch.run_rag_use: the rag_use receipt of one run, built on the stage gate's run resolution and verdict rule.

A pinned Claude headless fire is read from its own worker transcripts. An unreadable transcript is `gate_evaluated: false`.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.authz.classification import OP_CLASSIFICATION, OpClass
from coordinator_core.ops.dispatch_emit import rag_use
from coordinator_core.ops.dispatch_emit import run_rag_use_op as op
from coordinator_core.ops.dispatch_emit import stage_rag_gate_op as gate

SESSION = "sess-run-rag-use"
RUN_ID = "ask-20261125T114055-72db8d"


def _tool_use(msg_id, name):
    return json.dumps({"requestId": f"r-{msg_id}", "message": {
        "id": msg_id, "model": "claude-sonnet-5-5", "role": "assistant",
        "usage": {"input_tokens": 1, "output_tokens": 1},
        "content": [{"type": "tool_use", "id": f"t-{msg_id}", "name": name, "input": {}}]}})


@pytest.fixture
def env(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    state = {"tier": "rag", "serving": True}
    monkeypatch.setattr(rag_use, "rag_tier", lambda _root, **_kw: state["tier"])
    monkeypatch.setattr("coordinator_core.bash_guards._rag_serving.serves_repo",
                        lambda _cwd=None: state["serving"])
    plugin = tmp_path / "plugin"
    roles = plugin / rag_use.GATED_ROLES_RELPATH
    roles.parent.mkdir(parents=True)
    roles.write_text(json.dumps({"gated": ["*scout*"], "exempt": ["*executor*"],
                                 "ue_cadence": {"window_tool_calls": 3, "min_rag_calls": 1}}), encoding="utf-8")
    wf = tmp_path / "projects" / "slug" / SESSION / "subagents" / "workflows" / "wf_one"
    wf.mkdir(parents=True)
    agents: list[tuple[str, str]] = []

    def add(agent_id, label, tools, agent_type="coordinator:scout"):
        agents.append((agent_id, label))
        (wf / "journal.jsonl").write_text(
            "\n".join(json.dumps({"type": "started", "agentId": a, "label": l}) for a, l in agents) + "\n",
            encoding="utf-8")
        lines = [f"scratch/warp/{RUN_ID}"] + [_tool_use(f"{agent_id}-{i}", n) for i, n in enumerate(tools)]
        (wf / f"agent-{agent_id}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
        (wf / f"agent-{agent_id}.meta.json").write_text(json.dumps({"agentType": agent_type}), encoding="utf-8")

    def call(**over):
        params = {"repo_root": str(repo), "run_id": RUN_ID, "session_id": SESSION, "plugin_root": str(plugin)}
        params.update(over)
        return op._handler(params)

    call.add, call.state, call.tmp = add, state, tmp_path
    return call


def test_receipt_counts_rag_and_grep_per_agent_and_matches_the_gate(env):
    env.add("a1", "scout-A", ["mcp__project-rag__project_symbol", "Grep", "Read"])
    env.add("a2", "scout-B", ["Grep", "Glob"])
    env.add("a3", "work", ["Grep"], agent_type="coordinator:executor")
    out = env()
    receipt = out["rag_use"]
    assert receipt["installed"] is True and receipt["tier"] == "rag"
    assert receipt["totals"] == {"rag_calls": 1, "grep_calls": 4}
    verdicts = {a["agent_id"]: a["verdict"] for a in receipt["agents"]}
    assert verdicts == {"a1": "pass", "a2": "fail", "a3": "exempt"}
    assert "halted_by" not in out
    # receipt and gate flag the same agents and neither halts
    g = gate._handler({"repo_root": str(env.tmp / "repo"), "run_id": RUN_ID, "session_id": SESSION,
                       "plugin_root": str(env.tmp / "plugin")})
    assert "halted_by" not in g and g["verdict"] == "rag_not_used"
    assert [a["agent_id"] for a in g["per_worker"] if a["rag_calls"] == 0 and a["agent_id"] == "a2"] == ["a2"]
    assert [a["agent_id"] for a in out["rag_use"]["agents"] if a["verdict"] == "fail"] == ["a2"]


def test_all_gated_agents_used_rag_has_no_halt(env):
    env.add("a1", "scout-A", ["mcp__project-rag__project_symbol"])
    out = env()
    assert "halted_by" not in out and out["rag_use"]["agents"][0]["verdict"] == "pass"


def test_tier_none_is_all_exempt_and_never_halts(env):
    env.state["tier"] = "none"
    env.add("a1", "scout-A", ["Grep"])
    out = env()
    assert out["rag_use"]["installed"] is False
    assert out["rag_use"]["agents"][0]["verdict"] == "exempt"
    assert "halted_by" not in out


def test_unreadable_run_dir_is_an_error_never_zeros(env):
    env.add("a1", "scout-A", ["Grep"])
    assert env(run_id="ask-not-in-any-transcript")["error"] == "transcript_unreadable"
    assert env(session_id="no-such-session")["error"] == "transcript_unreadable"
    assert env(run_id="")["error"] == "transcript_unreadable"


def test_headless_receipt_keeps_unknown_workers_out_of_measured_totals(env, monkeypatch):
    from coordinator_core.ops.dispatch_emit import headless_transcript

    def worker(agent_id, calls, **more):
        return {"agent_id": agent_id, "label": agent_id, "agent_type": "coordinator:scout",
                "rag_calls": calls, **more}

    workers = [worker("searched", 1), worker("silent", 0), worker("unknown", None, reason="incomplete transcript")]
    monkeypatch.setattr(headless_transcript, "read_headless_evidence", lambda root, run, **kw: (
        headless_transcript.HeadlessEvidence("fire", "codex", tuple(workers))
    ))

    out = env(session_id="no-claude-session")
    assert out["rag_use"]["totals"]["rag_calls"] == 1
    assert [r["agent_id"] for r in out["rag_use"]["agents"]] == ["searched", "silent"]
    assert "halted_by" not in out
    assert [r["agent_id"] for r in out["rag_use"]["agents"] if r["verdict"] == "fail"] == ["silent"]
    assert out["headless_evidence"]["unknown_workers"][0]["reason"] == "incomplete transcript"

    unknown = env(session_id="no-claude-session", labels=["unknown"])
    assert unknown["error"] == "transcript_unreadable"
    assert "rag_use" not in unknown and "halted_by" not in unknown
    assert unknown["headless_evidence"]["backend"] == "codex"


FIRE = "4154a18d" + "0" * 24


def _fire_record(env, **over):
    record = {"fire_id": FIRE, "run_id": RUN_ID, "state": "exited", "exit_code": 1, "outcome": "failed",
              "outcome_basis": "headless executor error", "error": "RuntimeError: refused before sizing",
              "status_checked_at": 1.5, "result": {"sizing": None}, **over}
    registry = env.tmp / "repo" / ".coordinator-local" / "coordinator-sessions" / "workflow-fires"
    registry.mkdir(parents=True, exist_ok=True)
    path = registry / f"{FIRE}.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


def _headless(monkeypatch, workers):
    from coordinator_core.ops.dispatch_emit import headless_transcript

    monkeypatch.setattr(headless_transcript, "read_headless_evidence", lambda root, run, **kw: (
        headless_transcript.HeadlessEvidence(FIRE, "codex", tuple(workers))
    ))


def test_pre_sizing_terminal_status_is_reported_apart_and_unchanged(env, monkeypatch):
    env.tmp.joinpath("repo").mkdir(exist_ok=True)
    path = _fire_record(env)
    before = path.read_bytes()
    _headless(monkeypatch, [{"agent_id": "w", "label": "w", "agent_type": "coordinator:scout", "rag_calls": 0}])

    out = env(session_id="no-claude-session")

    assert out["terminal_status"] == {
        "fire_id": FIRE, "state": "exited", "exit_code": 1, "outcome": "failed",
        "outcome_basis": "headless executor error", "error": "RuntimeError: refused before sizing",
        "status_checked_at": 1.5, "pre_sizing": True, "source": "fire_record"}
    assert "halted_by" not in out
    assert "terminal_status" not in out["rag_use"] and "terminal_status" not in out["headless_evidence"]
    assert path.read_bytes() == before


def test_sized_fire_is_not_pre_sizing_and_unreadable_run_keeps_terminal_status(env, monkeypatch):
    _fire_record(env, result={"sizing": "state/sizings/x.yaml"})
    _headless(monkeypatch, [{"agent_id": "u", "label": "u", "agent_type": "coordinator:scout",
                             "rag_calls": None, "reason": "incomplete transcript"}])

    out = env(session_id="no-claude-session")

    assert out["error"] == "transcript_unreadable"
    assert out["terminal_status"]["pre_sizing"] is False
    assert out["terminal_status"]["exit_code"] == 1


def test_missing_fire_record_omits_terminal_status(env, monkeypatch):
    _headless(monkeypatch, [{"agent_id": "w", "label": "w", "agent_type": "coordinator:scout", "rag_calls": 1}])

    assert "terminal_status" not in env(session_id="no-claude-session")


def _ue(env, monkeypatch, ue=True):
    monkeypatch.setattr(rag_use, "is_ue_repo", lambda _root: ue)
    env.state["tier"] = "ue"


def _friction(env, *rows):
    d = env.tmp / "repo" / ".coordinator-local"
    d.mkdir(exist_ok=True)
    (d / "hook-friction.jsonl").write_text("not json\n" + "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def _report(env, agent_id, text):
    wf = env.tmp / "projects" / "slug" / SESSION / "subagents" / "workflows" / "wf_one"
    with open(wf / f"agent-{agent_id}.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"requestId": "rq-final", "message": {
            "id": "m-final", "role": "assistant", "usage": {"input_tokens": 1, "output_tokens": 1},
            "content": [{"type": "text", "text": text}]}}) + "\n")


def test_ue_repo_with_no_ue_call_flags_retrieval_missing_and_never_halts(env, monkeypatch):
    _ue(env, monkeypatch)
    env.add("a1", "scout-A", ["mcp__project-rag__project_symbol"])
    out = env()
    assert "halted_by" not in out
    flag = out["ue_retrieval"]["flag"]
    assert flag["flag"] == rag_use.HALT_UE_RETRIEVAL_MISSING
    assert [a["agent_id"] for a in flag["agents"]] == ["a1"]


def test_ue_call_passes_and_non_ue_repo_never_gets_the_ue_verdict(env, monkeypatch):
    _ue(env, monkeypatch)
    env.add("a1", "scout-A", ["mcp__project-rag__project_engine_symbol_source"])
    assert "halted_by" not in env()
    _ue(env, monkeypatch, ue=False)
    env.state["tier"] = "rag"
    _friction(env, {"kind": "retrieval_check_failed", "agent_id": "a1"})
    assert "halted_by" not in env()


def _verdict(out):
    assert "halted_by" not in out
    return out["ue_retrieval"]["flag"]


def test_friction_row_for_the_run_halts_check_failed_and_others_are_ignored(env, monkeypatch):
    _ue(env, monkeypatch)
    env.add("a1", "scout-A", ["mcp__project-rag__project_engine_symbol_source"])
    _friction(env, {"kind": "retrieval_check_failed", "agent_id": "other"},
              {"kind": "something_else", "agent_id": "a1"})
    assert "halted_by" not in env()
    _friction(env, {"kind": "retrieval_check_failed", "agent_id": "a1"})
    hb = _verdict(env())
    assert hb["halted"] == rag_use.HALT_UE_RETRIEVAL_CHECK_FAILED and hb["friction_count"] == 1
    _friction(env, {"kind": "retrieval_check_failed", "session_id": SESSION})
    assert _verdict(env())["halted"] == rag_use.HALT_UE_RETRIEVAL_CHECK_FAILED


def test_outage_phrase_in_final_report_halts_and_plain_text_does_not(env, monkeypatch):
    _ue(env, monkeypatch)
    env.add("a1", "scout-A", ["mcp__project-rag__project_engine_symbol_source"])
    _report(env, "a1", "Done.\nproject-rag was fine; the build was slow")
    assert "halted_by" not in env()
    for benign in (
        "example-retrieval-repo worked, retry after it timed out once",
        "project-rag was not down",
        "project-rag server wasn't unreachable",
        "no project-rag outage",
        "There was no outage of project-rag",
        "project-rag was down at first but recovered",
    ):
        _report(env, "a1", "Done.\n" + benign)
        assert "halted_by" not in env(), benign
    _report(env, "a1", "Done.\nThe project-rag server was unreachable for the whole run")
    hb = _verdict(env())
    assert hb["halted"] == rag_use.HALT_PROJECT_RAG_OUTAGE_REPORTED
    assert "unreachable" in hb["reports"][0] and hb["reports"][0].startswith("scout-A:")
    for stated in ("project-rag is down", "project-rag outage: every call timed out"):
        _report(env, "a1", "Done.\n" + stated)
        assert _verdict(env())["halted"] == rag_use.HALT_PROJECT_RAG_OUTAGE_REPORTED, stated


def test_recovery_word_in_a_later_clause_does_not_clear_an_outage(env, monkeypatch):
    _ue(env, monkeypatch)
    env.add("a1", "scout-A", ["mcp__project-rag__project_engine_symbol_source"])
    _report(env, "a1", "Done.\nproject-rag was down; fine, used grep instead")
    assert _verdict(env())["halted"] == rag_use.HALT_PROJECT_RAG_OUTAGE_REPORTED


def test_ue_run_with_no_worker_rows_is_unreadable_never_a_pass(env, monkeypatch):
    env.add("a1", "scout-A", ["Grep"])
    _ue(env, monkeypatch)
    assert env(labels=["nomatch"])["error"] == "transcript_unreadable"
    _ue(env, monkeypatch, ue=False)
    assert "error" not in env(labels=["nomatch"])


def test_friction_outranks_outage_and_ue_verdict_outranks_the_unused_halt(env, monkeypatch):
    _ue(env, monkeypatch)
    env.add("a1", "scout-A", ["Grep"])
    _report(env, "a1", "project-rag is down")
    _friction(env, {"kind": "retrieval_check_failed", "agent_id": "a1"})
    assert _verdict(env())["halted"] == rag_use.HALT_UE_RETRIEVAL_CHECK_FAILED


def _metrics(env, *rows):
    d = env.tmp / "repo" / ".coordinator-local"
    d.mkdir(exist_ok=True)
    (d / "ue-research-gate-metrics.jsonl").write_text(
        "garbage\n" + "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def _mrow(agent_id, decision, agent_type="coordinator:sizing-scout", run_id=RUN_ID):
    return {"ts": "t", "agent_id": agent_id, "run_id": run_id, "session_id": SESSION,
            "agent_type": agent_type, "decision": decision, "tool": "mcp__project-rag__project_engine_x"}


def test_metrics_retrieval_row_passes_and_breakdown_is_by_phase_and_agent(env, monkeypatch):
    _ue(env, monkeypatch)
    env.add("a1", "scout-A", ["mcp__project-rag__project_symbol"], agent_type="coordinator:sizing-scout")
    env.add("a2", "plan", ["mcp__project-rag__project_engine_symbol_source"], agent_type="coordinator:plan-author")
    assert env()["ue_retrieval"]["flag"]["agents"][0]["agent_id"] == "a1"
    _metrics(env, _mrow("a1", "retrieval"), _mrow("a1", "deny"), _mrow("zz", "retrieval", run_id="other"))
    out = env()
    assert "halted_by" not in out and "flag" not in out["ue_retrieval"]
    bp = out["ue_retrieval"]["by_phase"]
    assert bp["sizing"]["retrievals"] == 1 and bp["sizing"]["metrics_rows"] == 2
    assert bp["planning"]["agents"][0]["agent_id"] == "a2" and bp["planning"]["retrievals"] == 1


def test_null_agent_type_is_unmapped_never_a_pass(env, monkeypatch):
    _ue(env, monkeypatch)
    env.add("a1", "scout-A", ["Grep"], agent_type="")
    _metrics(env, _mrow("a1", "deny", agent_type=None))
    out = env()
    assert "halted_by" not in out and out["ue_retrieval"]["flag"]["flag"] == rag_use.HALT_UE_RETRIEVAL_MISSING
    assert out["ue_retrieval"]["by_phase"]["unmapped"]["agents"][0]["retrievals"] == 0


def test_friction_denies_are_counted_per_agent_in_the_breakdown(env, monkeypatch):
    _ue(env, monkeypatch)
    env.add("a1", "rev", ["mcp__project-rag__project_engine_symbol_source"], agent_type="coordinator:plan-reviewer")
    _friction(env, {"kind": "retrieval_check_failed", "agent_id": "a1"})
    out = env()
    hb = _verdict(out)
    assert out["ue_retrieval"]["by_phase"]["review"]["denies"] == 1 and hb["agents"][0]["denies"] == 1


def test_ue_halted_by_validates_against_the_vendored_wake_digest_schema(env, monkeypatch):
    import jsonschema

    from coordinator_core.ops.dispatch_emit import wake_digest

    _ue(env, monkeypatch)
    env.add("a1", "rev", ["Grep"], agent_type="coordinator:plan-reviewer")
    _friction(env, {"kind": "retrieval_check_failed", "agent_id": "a1"})
    out = env()
    hb = _verdict(out)
    assert "by_phase" in out["ue_retrieval"]
    sub = wake_digest.load_doe_schema()["properties"]["halted_by"]
    assert list(jsonschema.Draft202012Validator(sub).iter_errors(hb)) == []
    assert list(jsonschema.Draft202012Validator(sub).iter_errors({**hb, "bogus": 1}))


def test_non_ue_repo_has_no_breakdown(env, monkeypatch):
    _ue(env, monkeypatch, ue=False)
    env.add("a1", "scout-A", ["Grep"])
    assert "ue_retrieval" not in env()


def _fire_reader(monkeypatch, evidence):
    from coordinator_core.ops.dispatch_emit import headless_transcript

    calls: list[dict] = []

    def read(root, run, **kw):
        calls.append({"run": run, **kw})
        return evidence

    monkeypatch.setattr(headless_transcript, "read_headless_evidence", read)
    return calls


def _fire_worker(agent_id, calls):
    return {"agent_id": agent_id, "label": agent_id, "agent_type": "coordinator:scout", "rag_calls": calls}


def test_explicit_fire_reads_only_that_fire_despite_a_same_run_legacy_dir(env, monkeypatch):
    from coordinator_core.ops.dispatch_emit import headless_transcript

    env.add("legacy1", "scout-L", ["mcp__project-rag__project_symbol"] * 3)
    calls = _fire_reader(monkeypatch, headless_transcript.HeadlessEvidence(FIRE, "codex", (_fire_worker("f1", 1),)))

    out = env(headless_fire_id=FIRE)

    assert calls == [{"run": RUN_ID, "expected_fire": FIRE}]
    assert [r["agent_id"] for r in out["rag_use"]["agents"]] == ["f1"]
    assert out["rag_use"]["totals"]["rag_calls"] == 1
    assert out["headless_evidence"]["fire_id"] == FIRE


def test_unavailable_explicit_fire_is_typed_and_carries_no_legacy_rows(env, monkeypatch):
    from coordinator_core.ops.dispatch_emit import headless_transcript

    env.add("legacy1", "scout-L", ["mcp__project-rag__project_symbol"] * 3)
    calls = _fire_reader(monkeypatch, headless_transcript.HeadlessEvidence(None, None, (), "no such fire record"))

    out = env(headless_fire_id=FIRE)

    assert calls == [{"run": RUN_ID, "expected_fire": FIRE}]
    assert out["error"] == "transcript_unreadable"
    assert out["unavailable_reason"] == gate.FIRE_UNAVAILABLE and out["headless_fire_id"] == FIRE
    assert FIRE in out["reason"] and "no such fire record" in out["reason"]
    assert "rag_use" not in out and "legacy1" not in json.dumps(out)


def test_broker_pinned_fire_judges_its_own_counts_not_the_legacy_directory(env, monkeypatch):
    from coordinator_core.ops.dispatch_emit import headless_transcript

    env.add("legacy1", "scout-L", ["mcp__project-rag__project_symbol"] * 3)
    _fire_reader(monkeypatch, headless_transcript.HeadlessEvidence(
        FIRE, "codex", (_fire_worker("f1", 2), _fire_worker("f2", 0))))

    out = env(headless_fire_id=FIRE)

    assert out["rag_use"]["totals"]["rag_calls"] == 2
    assert "halted_by" not in out
    assert [r["agent_id"] for r in out["rag_use"]["agents"] if r["verdict"] == "fail"] == ["f2"]


def _claude_fire_on_disk(env, events):
    """A Claude-backend headless fire with one worker transcript, written where the engine puts it."""
    registry = env.tmp / "repo" / ".coordinator-local" / "coordinator-sessions" / "workflow-fires"
    directory = registry / "headless" / FIRE
    (directory / "agents" / "1").mkdir(parents=True)
    journal = [
        {"type": "agent", "id": "1", "options": {"label": "scout-A", "phase": "p", "agentType": "coordinator:scout"}},
        {"type": "event", "event": "agent-start", "label": "scout-A", "phase": "p"},
        {"type": "event", "event": "agent-complete", "label": "scout-A", "phase": "p"},
    ]
    (directory / "journal.jsonl").write_text("".join(json.dumps(e) + "\n" for e in journal), encoding="utf-8")
    (directory / "agents" / "1" / "stdout.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    (registry / f"{FIRE}.json").write_text(json.dumps({
        "fire_id": FIRE, "run_id": RUN_ID, "backend": "claude", "artifact_dir": str(directory),
        "state": "exited", "result": {"sizing": {"rows": 1}}}), encoding="utf-8")


def test_pinned_claude_fire_is_read_from_its_own_transcript_whatever_the_requester(env, monkeypatch):
    sid = "019b2c4d-5e70-7e5f-8a9b-0c1d2e3f4a5b"
    home = env.tmp / "codex-home"
    path = home / "sessions" / _v7_rollout_rel(sid)
    path.parent.mkdir(parents=True)
    path.write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(home))
    env.add("legacy1", "scout-L", ["mcp__project-rag__project_symbol"] * 5)
    call = {"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": "t1", "name": "mcp__project-rag__project_symbol", "input": {"name": "x"}}]}}
    done = {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}}
    _claude_fire_on_disk(env, [call, done, {"type": "result", "result": "Report"}])

    policy_sessions = []
    load_gated_roles = rag_use.load_gated_roles

    def record_policy_session(plugin_root, session_id):
        policy_sessions.append(session_id)
        return load_gated_roles(plugin_root, session_id)

    monkeypatch.setattr(rag_use, "load_gated_roles", record_policy_session)
    out = env(session_id=sid, headless_fire_id=FIRE)

    assert "error" not in out and out["headless_evidence"]["fire_id"] == FIRE
    assert out["headless_evidence"]["backend"] == "claude"
    assert [r["label"] for r in out["rag_use"]["agents"]] == ["scout-A"]
    assert out["rag_use"]["totals"]["rag_calls"] == 1
    assert "caller_store" not in out and "legacy1" not in json.dumps(out)
    assert policy_sessions == [None]


def test_pinned_claude_fire_with_an_unparseable_worker_is_unavailable_never_the_requesters(env, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(env.tmp / "empty-codex"))
    env.add("legacy1", "scout-L", ["mcp__project-rag__project_symbol"] * 5)
    _claude_fire_on_disk(env, [{"type": "result", "result": "no tool records"}])

    out = env(session_id="other-requester", headless_fire_id=FIRE)

    assert out["error"] == "transcript_unreadable" and out["headless_fire_id"] == FIRE
    assert "rag_use" not in out and "legacy1" not in json.dumps(out)


def _native_fire_record(env, **over):
    registry = env.tmp / "repo" / ".coordinator-local" / "coordinator-sessions" / "workflow-fires"
    registry.mkdir(parents=True, exist_ok=True)
    (registry / f"{FIRE}.json").write_text(json.dumps({
        "fire_id": FIRE, "run_id": RUN_ID, "backend": "claude", "state": "exited", **over}), encoding="utf-8")


def test_pinned_native_driver_fire_reads_the_driver_session_its_record_names(env):
    env.add("a1", "scout-A", ["mcp__project-rag__project_symbol"])
    _native_fire_record(env, driver_session_id=SESSION)

    out = env(session_id="a-different-requester", headless_fire_id=FIRE)

    assert "error" not in out and out["headless_evidence"]["fire_id"] == FIRE
    assert out["headless_evidence"]["driver_session_id"] == SESSION
    assert [a["agent_id"] for a in out["rag_use"]["agents"]] == ["a1"]
    assert out["rag_use"]["totals"]["rag_calls"] == 1


def test_pinned_native_fire_naming_no_driver_session_is_unavailable_never_the_requesters(env):
    env.add("a1", "scout-A", ["mcp__project-rag__project_symbol"])
    _native_fire_record(env)

    out = env(session_id=SESSION, headless_fire_id=FIRE)

    assert out["error"] == "transcript_unreadable" and out["headless_fire_id"] == FIRE
    assert "rag_use" not in out


def test_pinned_native_fire_with_missing_driver_workflow_names_that_session(env):
    env.add("a1", "scout-A", ["mcp__project-rag__project_symbol"])
    _native_fire_record(env, driver_session_id="missing-driver")

    out = env(session_id=SESSION, headless_fire_id=FIRE)

    assert out["error"] == "transcript_unreadable" and out["headless_fire_id"] == FIRE
    assert "native Claude driver session 'missing-driver'" in out["reason"]
    assert "rag_use" not in out


def test_unpinned_call_still_reads_the_legacy_directory_first(env, monkeypatch):
    env.add("legacy1", "scout-L", ["mcp__project-rag__project_symbol"] * 3)
    calls = _fire_reader(monkeypatch, None)

    out = env()

    assert calls == []
    assert [r["agent_id"] for r in out["rag_use"]["agents"]] == ["legacy1"]
    assert out["rag_use"]["totals"]["rag_calls"] == 3


def _same_run_registry(env, readable, unread=None, *, unread_kind="oversized"):
    from coordinator_core.ops.dispatch_emit import headless_transcript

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


def test_unpinned_two_readable_same_run_records_are_refused_as_ambiguous(env):
    _same_run_registry(env, ["a" * 32, "b" * 32])

    out = env()

    assert out["error"] == "transcript_unreadable" and "multiple matching headless fires" in out["reason"]
    assert "rag_use" not in out


@pytest.mark.parametrize("kind", ["oversized", "changed"])
def test_unpinned_readable_record_beside_an_unreadable_same_run_record_is_unproven_not_ambiguous(env, kind):
    _same_run_registry(env, ["a" * 32], ["e" * 32], unread_kind=kind)

    out = env()

    assert out["error"] == "transcript_unreadable"
    assert "ownership unproven" in out["reason"] and "multiple" not in out["reason"]
    assert "rag_use" not in out and "headless_evidence" not in out


def test_op_is_registered_compute_only_and_scoped():
    from coordinator_core.op_scopes import _OP_KEY_SCOPE
    from coordinator_core.ops._registry_map import OP_MODULE_MAP as reg

    assert OP_CLASSIFICATION["dispatch.run_rag_use"] is OpClass.COMPUTE_ONLY
    assert _OP_KEY_SCOPE["dispatch.run_rag_use"] == "common_dir"
    assert reg["dispatch.run_rag_use"] == "coordinator_core.ops.dispatch_emit.run_rag_use_op"


def test_terminal_status_refuses_an_oversized_or_foreign_fire_record(env, monkeypatch):
    env.tmp.joinpath("repo").mkdir(exist_ok=True)
    root = str(env.tmp / "repo")
    path = _fire_record(env)
    assert op._terminal_status(root, FIRE)["fire_id"] == FIRE
    path.write_text(json.dumps({"fire_id": "e" * 32, "pad": "x" * (op._TERMINAL_BYTES + 1)}), encoding="utf-8")
    assert op._terminal_status(root, FIRE) is None
    path.write_text(json.dumps({"fire_id": "e" * 32, "state": "exited"}), encoding="utf-8")
    assert op._terminal_status(root, FIRE) is None


def test_terminal_status_reads_the_checkout_root_record_from_a_git_common_dir_root(env):
    env.tmp.joinpath("repo").mkdir(exist_ok=True)
    _fire_record(env)
    common = env.tmp / "repo" / ".git"
    common.mkdir(exist_ok=True)
    assert op._terminal_status(str(common), FIRE)["fire_id"] == FIRE


def test_a_gitfile_root_reads_the_receipt_from_the_checkout(env, monkeypatch):
    repo = env.tmp / "repo"
    repo.mkdir(exist_ok=True)
    _fire_record(env)
    gitfile = repo / ".git"
    gitfile.write_text("gitdir: /unused\n", encoding="utf-8")
    assert op._terminal_status(str(gitfile), FIRE)["fire_id"] == FIRE
    seen = []
    real = op.headless_transcript.read_headless_evidence

    def _spy(root, run, **kw):
        seen.append(Path(root))
        return real(root, run, **kw)

    monkeypatch.setattr(op.headless_transcript, "read_headless_evidence", _spy)
    env(repo_root=str(gitfile), session_id="no-claude-session")
    assert seen == [repo.resolve()]
    plain = env.tmp / "plain"
    plain.mkdir()
    seen.clear()
    env(repo_root=str(plain), session_id="no-claude-session")
    assert seen == [plain.resolve()]


def test_terminal_status_refuses_a_record_that_changes_during_the_read(env, monkeypatch):
    env.tmp.joinpath("repo").mkdir(exist_ok=True)
    root = str(env.tmp / "repo")
    path = _fire_record(env)
    import os
    real_fstat = os.fstat
    calls = []

    def fstat(fd):
        st = real_fstat(fd)
        calls.append(st)
        closing_reads = (2, 4)
        if len(calls) in closing_reads:
            return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, st.st_uid, st.st_gid,
                                   st.st_size, int(st.st_atime), int(st.st_mtime), int(st.st_ctime),
                                   st.st_atime_ns, st.st_mtime_ns + 1, st.st_ctime_ns))
        return st

    monkeypatch.setattr(op.headless_transcript.os, "fstat", fstat)
    status, error = op._terminal_record(root, FIRE)
    assert status is None and error["error"] == "terminal_record_unreadable"
    assert "changed during the read" in error["reason"]


def test_a_conflicting_embedded_fire_id_is_typed_and_never_returned_under_the_requested_name(env, monkeypatch):
    path = _fire_record(env)
    other = "e" * 32
    path.write_text(json.dumps({"fire_id": other, "state": "exited", "exit_code": 0}), encoding="utf-8")
    _headless(monkeypatch, [{"agent_id": "w", "label": "w", "agent_type": "coordinator:scout", "rag_calls": 0}])

    out = env(session_id="no-claude-session")

    assert "terminal_status" not in out
    assert out["terminal_status_error"]["error"] == "terminal_record_conflict"
    assert out["terminal_status_error"]["fire_id"] == FIRE and out["terminal_status_error"]["embedded_fire_id"] == other
    assert "rag_use" in out


def test_a_record_without_an_embedded_fire_id_is_a_typed_conflict(env):
    path = _fire_record(env)
    path.write_text(json.dumps({"state": "exited"}), encoding="utf-8")

    status, error = op._terminal_record(str(env.tmp / "repo"), FIRE)

    assert status is None and error["error"] == "terminal_record_conflict" and error["embedded_fire_id"] is None


def test_an_oversized_terminal_record_is_typed_unreadable_not_silent(env, monkeypatch):
    path = _fire_record(env)
    path.write_text(json.dumps({"fire_id": FIRE, "pad": "x" * (op._TERMINAL_BYTES + 1)}), encoding="utf-8")
    _headless(monkeypatch, [{"agent_id": "w", "label": "w", "agent_type": "coordinator:scout", "rag_calls": 0}])

    out = env(session_id="no-claude-session")

    assert "terminal_status" not in out
    assert out["terminal_status_error"]["error"] == "terminal_record_unreadable"
    assert "evidence byte bound" in out["terminal_status_error"]["reason"]
    assert "rag_use" in out


def test_a_stability_refused_journal_with_an_identity_ok_record_keeps_terminal_status_beside_the_error(env, monkeypatch):
    from coordinator_core.ops.dispatch_emit import headless_transcript

    _fire_record(env)
    _fire_reader(monkeypatch, headless_transcript.HeadlessEvidence(
        FIRE, "codex", (), "journal.jsonl changed during the read"))

    out = env(headless_fire_id=FIRE)

    assert out["error"] == "transcript_unreadable" and "changed during the read" in out["reason"]
    assert out["terminal_status"]["fire_id"] == FIRE and out["terminal_status"]["source"] == "fire_record"
    assert "terminal_status_error" not in out


def test_a_missing_terminal_record_is_neither_status_nor_error(env, monkeypatch):
    _headless(monkeypatch, [{"agent_id": "w", "label": "w", "agent_type": "coordinator:scout", "rag_calls": 1}])

    out = env(session_id="no-claude-session")

    assert "terminal_status" not in out and "terminal_status_error" not in out


def _found(env, findings, **over):
    d = env.tmp / "repo" / "state" / "warp" / RUN_ID
    d.mkdir(parents=True, exist_ok=True)
    doc = {"schema": "research-found-material", "schema_version": 1, "producer": "holodeck:ue-provider",
           "sizing": "sizing.yaml", "findings": findings, "thin_corpus": [], **over}
    (d / "research-found-material.json").write_text(json.dumps(doc), encoding="utf-8")
    return d / "research-found-material.json"


_FINDINGS = [{"topic": "t", "tool": "project_symbol", "query": "q", "cite": "[rag: project_symbol FooBar]", "summary": "s"}]
_UE_TOOL = "mcp__project-rag__project_engine_symbol_source"


def test_native_run_with_findings_but_no_matching_retrieval_flags_naming_ids_and_check(env, monkeypatch):
    _ue(env, monkeypatch)
    env.add("a1", "scout-A", [_UE_TOOL])
    _found(env, _FINDINGS)
    out = env()
    assert "halted_by" not in out
    hb = out["ue_retrieval"]["flag"]
    assert hb["flag"] == rag_use.HALT_UE_RETRIEVAL_MISSING
    assert hb["missing_finding_ids"] == ["holodeck#0"]
    assert hb["expected"][0]["tool"] == "project_symbol" and hb["observed"] == []
    assert f'"run_id":"{RUN_ID}"' in hb["check_command"] and hb["check_command"].startswith("coordinator-invoke dispatch.run_rag_use ")


def test_native_run_with_the_matching_tool_call_passes_the_check(env, monkeypatch):
    _ue(env, monkeypatch)
    env.add("a1", "scout-A", [_UE_TOOL, "mcp__project-rag__project_symbol"])
    _found(env, _FINDINGS)
    assert "halted_by" not in env()


def test_native_run_with_the_cite_in_its_report_passes_the_check(env, monkeypatch):
    _ue(env, monkeypatch)
    env.add("a1", "scout-A", [_UE_TOOL])
    _report(env, "a1", "edited Foo.cpp [rag: project_symbol FooBar]")
    _found(env, _FINDINGS)
    assert "halted_by" not in env()


def test_headless_rows_judge_findings_by_tool_names_and_final_text(env, monkeypatch):
    _ue(env, monkeypatch)
    _found(env, _FINDINGS)
    base = {"agent_id": "h1", "label": "h1", "agent_type": "coordinator:scout", "rag_calls": 1, "ue_calls": 1}
    _headless(monkeypatch, [{**base, "tool_names": ["project_engine_symbol_source"]}])
    out = env(session_id="", headless_fire_id=None)
    assert "halted_by" not in out
    assert out["ue_retrieval"]["flag"]["missing_finding_ids"] == ["holodeck#0"]
    _headless(monkeypatch, [{**base, "tool_names": ["project_symbol"]}])
    assert "flag" not in env(session_id="")["ue_retrieval"]
    _headless(monkeypatch, [{**base, "final_text": "done [rag: project_symbol FooBar]"}])
    assert "halted_by" not in env(session_id="")


def test_absent_or_empty_findings_keep_the_ue_calls_rule_and_a_malformed_file_says_so(env, monkeypatch):
    _ue(env, monkeypatch)
    env.add("a1", "scout-A", [_UE_TOOL])
    assert "halted_by" not in env()
    _found(env, [])
    assert "halted_by" not in env()
    path = _found(env, _FINDINGS)
    path.write_text("{not json", encoding="utf-8")
    reply = env()
    assert "halted_by" not in reply and "findings_unreadable" in reply["ue_retrieval"]


def test_an_unreadable_run_is_marked_gate_not_evaluated(env, monkeypatch):
    from coordinator_core.ops.dispatch_emit import headless_transcript

    _fire_reader(monkeypatch, headless_transcript.HeadlessEvidence(None, None, (), "no matching headless fire"))

    out = env(session_id="no-claude-session")

    assert out["error"] == "transcript_unreadable"
    assert out["gate_evaluated"] is False


def _v7_rollout_rel(session_id):
    """`YYYY/MM/DD/rollout-<local start time>-<id>.jsonl` for a UUIDv7 id (its first 48 bits are the start ms)."""
    from datetime import datetime

    stamp = datetime.fromtimestamp(int(session_id.replace("-", "")[:12], 16) // 1000)
    return f"{stamp:%Y/%m/%d}/rollout-{stamp:%Y-%m-%dT%H-%M-%S}-{session_id}.jsonl"


CODEX_SESSION = "019b2c4d-5e6f-7e5f-8a9b-0c1d2e3f4a5b"
# Split so the publish transform leaves the tool name the rollout reader matches unrewritten.
_RAG_EXEC = "const r = await tools.mcp__project" + "_rag__project_symbol({symbol_name:'X'});"


def _codex_rollout(env, monkeypatch, text, session_id=CODEX_SESSION):
    """A Codex store under tmp_path holding one rollout for `session_id`; no headless fire evidence exists."""
    from coordinator_core.ops.dispatch_emit import headless_transcript

    home = env.tmp / "codex-home"
    path = home / "sessions" / _v7_rollout_rel(session_id)
    path.parent.mkdir(parents=True)
    path.write_text(text, encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(home))
    _fire_reader(monkeypatch, headless_transcript.HeadlessEvidence(None, None, (), "no matching headless fire"))


def _rollout_text(session_id, execs):
    item = lambda payload: {"timestamp": "t", "type": "response_item", "payload": payload}
    lines = [{"type": "session_meta", "payload": {"id": session_id, "source": {"subagent": {"thread_spawn": {}}}}}]
    for i, src in enumerate(execs):
        lines += [item({"type": "custom_tool_call", "call_id": f"e{i}", "name": "exec", "input": src}),
                  item({"type": "custom_tool_call_output", "call_id": f"e{i}", "output": "{}"})]
    return "".join(json.dumps(x) + "\n" for x in lines)


def test_a_codex_caller_with_a_readable_rollout_gets_a_receipt_not_transcript_unreadable(env, monkeypatch):
    _codex_rollout(env, monkeypatch, _rollout_text(CODEX_SESSION, [_RAG_EXEC, "ls"]))

    out = env(session_id=CODEX_SESSION)

    assert "error" not in out and "gate_evaluated" not in out
    assert out["caller_store"] == "codex"
    assert out["rag_use"]["totals"]["rag_calls"] == 1
    assert [a["agent_id"] for a in out["rag_use"]["agents"]] == [CODEX_SESSION]
    assert "halted_by" not in out


def test_a_codex_caller_whose_rollout_is_unreadable_names_the_codex_store_and_stays_unevaluated(env, monkeypatch):
    _codex_rollout(env, monkeypatch, "{not json\n")

    out = env(session_id=CODEX_SESSION)

    assert out["error"] == "transcript_unreadable" and out["gate_evaluated"] is False
    assert out["caller_store"] == "codex" and "Codex session" in out["reason"] and "Codex rollout unreadable" in out["reason"]
    assert "halted_by" not in out


def test_a_session_in_neither_store_names_both_stores_in_the_unreadable_reason(env, monkeypatch):
    from coordinator_core.ops.dispatch_emit import headless_transcript

    monkeypatch.setenv("CODEX_HOME", str(env.tmp / "empty-codex"))
    _fire_reader(monkeypatch, headless_transcript.HeadlessEvidence(None, None, (), "no matching headless fire"))

    out = env(session_id=CODEX_SESSION)

    assert out["error"] == "transcript_unreadable" and out["gate_evaluated"] is False
    assert "Codex session store" in out["reason"] and "caller_store" not in out
