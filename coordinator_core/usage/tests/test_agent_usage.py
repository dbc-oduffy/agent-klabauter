"""agent_usage.scan_run: per-agent four-field split, model tag, USD, rollups."""

import json

from coordinator_core.usage.agent_usage import own_agents, roll_up, role_of, scan_own, scan_run
from pathlib import Path

OPUS = "claude-opus-5-5-20260101"
HAIKU = "claude-haiku-5-5-20260101"


def _u(inp, out, read, write, speed=None):
    u = {"input_tokens": inp, "output_tokens": out,
         "cache_read_input_tokens": read, "cache_creation_input_tokens": write}
    if speed:
        u["speed"] = speed
    return u


def _agent(run_dir, agent_id, rows) -> None:
    """rows: (message id, requestId, model, usage) in file order."""
    lines = [{"type": "user", "message": {"role": "user"}}]
    for mid, rid, model, usage in rows:
        msg = {"id": mid, "usage": usage}
        if model:
            msg["model"] = model
        lines.append({"type": "assistant", "requestId": rid, "message": msg})
    (run_dir / f"agent-{agent_id}.jsonl").write_text(
        "\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")


def _journal(run_dir, agents) -> None:
    lines = [{"type": "launched"}] + [
        {"type": "started", "agentId": a, "key": f"k{a}", "label": label} for a, label in agents]
    (run_dir / "journal.jsonl").write_text(
        "\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")


def test_opus_44k_costs_more_than_three_haiku_185k(tmp_path: Path) -> None:
    _agent(tmp_path, "o1", [("m1", "r1", OPUS, _u(10_000, 4_600, 30_000, 0))])
    for i in range(3):
        _agent(tmp_path, f"h{i}", [("m1", "r1", HAIKU, _u(2_000, 2_000, 57_933, 0))])
    _journal(tmp_path, [("o1", "opus"), ("h0", "h0"), ("h1", "h1"), ("h2", "h2")])

    res = scan_run(str(tmp_path))
    by_id = {a["agent_id"]: a for a in res["agents"]}
    assert by_id["o1"]["total_tokens"] == 44_600
    assert by_id["o1"]["model"] == OPUS
    haiku_tokens = sum(by_id[f"h{i}"]["total_tokens"] for i in range(3))
    assert haiku_tokens > 4 * by_id["o1"]["total_tokens"] - 1_000
    haiku_usd = sum(by_id[f"h{i}"]["usd"] for i in range(3))
    assert by_id["o1"]["usd"] > haiku_usd
    assert res["run_total"]["total_tokens"] == 44_600 + haiku_tokens
    assert abs(res["run_total"]["usd"] - (by_id["o1"]["usd"] + haiku_usd)) < 1e-9
    assert res["by_model"][OPUS]["agents"] == 1 and res["by_model"][HAIKU]["agents"] == 3
    assert by_id["o1"]["input_tokens"] == 10_000
    assert by_id["o1"]["cache_read_input_tokens"] == 30_000


def test_by_role_groups_family_labels_and_empty_is_unknown(tmp_path: Path) -> None:
    for aid in ("a", "b", "c", "d"):
        _agent(tmp_path, aid, [("m1", "r1", OPUS, _u(1_000, 100, 0, 0))])
    _journal(tmp_path, [("a", "work:C1"), ("b", "work:C2"), ("c", "verify:C1"), ("d", "opus")])

    res = scan_run(str(tmp_path))
    roles = res["by_role"]
    assert set(roles) == {"work", "verify", "opus"}
    assert role_of("") == "unknown" and role_of(None) == "unknown" and role_of(":x") == "unknown"
    assert roles["work"]["agents"] == 2 and roles["verify"]["agents"] == 1
    assert roles["work"]["total_tokens"] == 2 * 1_100
    assert sum(r["total_tokens"] for r in roles.values()) == res["run_total"]["total_tokens"]


def test_split_streamed_message_counts_once_last_row_wins(tmp_path: Path) -> None:
    _agent(tmp_path, "a", [
        ("m1", "r1", OPUS, _u(100, 5, 0, 0)),
        ("m1", "r1", OPUS, _u(100, 50, 0, 0)),
        ("m2", "r2", OPUS, _u(10, 1, 0, 0)),
    ])
    _journal(tmp_path, [("a", "a")])
    row = scan_run(str(tmp_path))["agents"][0]
    assert row["input_tokens"] == 110 and row["output_tokens"] == 51


def test_unknown_model_is_unpriced_not_zero(tmp_path: Path) -> None:
    _agent(tmp_path, "a", [("m1", "r1", "claude-mystery-9", _u(1_000, 0, 0, 0))])
    _agent(tmp_path, "b", [("m1", "r1", OPUS, _u(1_000_000, 0, 0, 0))])
    _journal(tmp_path, [("a", "a"), ("b", "b")])
    res = scan_run(str(tmp_path))
    a, b = res["agents"]
    assert a["unpriced"] is True and a["usd"] is None and a["total_tokens"] == 1_000
    assert b["unpriced"] is False and abs(b["usd"] - 4.0) < 1e-9
    assert res["run_total"]["unpriced_tokens"] == 1_000
    assert abs(res["run_total"]["usd"] - 4.0) < 1e-9
    assert res["run_total"]["total_tokens"] == 1_001_000


def test_fast_speed_doubles_and_meta_model_fallback(tmp_path: Path) -> None:
    _agent(tmp_path, "a", [("m1", "r1", OPUS, _u(1_000_000, 0, 0, 0, speed="fast"))])
    _agent(tmp_path, "b", [("m1", "r1", None, _u(5, 5, 0, 0))])
    (tmp_path / "agent-b.meta.json").write_text(json.dumps({"model": "sonnet"}), encoding="utf-8")
    _journal(tmp_path, [("a", "a"), ("b", "b")])
    a, b = scan_run(str(tmp_path))["agents"]
    assert a["speed"] == "fast" and abs(a["usd"] - 8.0) < 1e-9
    assert b["model"] == "sonnet" and b["unpriced"] is True


def test_missing_transcript_and_journal_do_not_crash(tmp_path: Path) -> None:
    _journal(tmp_path, [("ghost", "g")])
    res = scan_run(str(tmp_path))
    assert res["agents"][0]["total_tokens"] == 0 and res["agents"][0]["model"] is None
    empty = scan_run(str(tmp_path / "nowhere"))
    assert empty["agents"] == [] and empty["run_total"]["total_tokens"] == 0


def _tool_msg(mid, rid, blocks, usage):
    return {"type": "assistant", "requestId": rid,
            "message": {"id": mid, "model": OPUS, "usage": usage, "content": blocks}}


def _tu(tid, name, path=None):
    return {"type": "tool_use", "id": tid, "name": name,
            "input": {"file_path": path} if path else {"command": "x"}}


def test_tool_calls_peak_context_and_same_file_reads(tmp_path: Path) -> None:
    lines = [
        _tool_msg("m1", "r1", [_tu("t1", "Read", "/a/File.py")], _u(10, 1, 100, 5)),
        _tool_msg("m1", "r1", [_tu("t1", "Read", "/a/File.py"), _tu("t2", "Bash")],
                  _u(10, 9, 100, 5)),
        _tool_msg("m2", "r2", [_tu("t3", "Read", "\\a\\file.py"), _tu("t4", "Read", "/a/b.py")],
                  _u(20, 1, 300, 40)),
        _tool_msg("m3", "r3", [{"type": "text", "text": "hi"}], _u(1, 1, 0, 0)),
    ]
    (tmp_path / "agent-a.jsonl").write_text(
        "\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    _journal(tmp_path, [("a", "a")])
    row = scan_run(str(tmp_path))["agents"][0]
    assert row["tool_calls"] == 4
    assert row["peak_context"] == 360
    assert row["max_same_file_reads"] == 2


def test_rag_calls_counts_only_example_retrieval_repo_tools(tmp_path: Path) -> None:
    lines = [
        _tool_msg("m1", "r1", [_tu("t1", "mcp__project-rag__project_symbol"), _tu("t2", "Read", "/a")],
                  _u(1, 1, 0, 0)),
        _tool_msg("m2", "r2", [_tu("t3", "mcp__project-rag__project_referencers"),
                               _tu("t4", "mcp__other__example_retrieval_repo__x")], _u(1, 1, 0, 0)),
    ]
    (tmp_path / "agent-a.jsonl").write_text(
        "\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    _journal(tmp_path, [("a", "a")])
    row = scan_run(str(tmp_path))["agents"][0]
    assert row["rag_calls"] == 2
    assert row["tool_calls"] == 4


def _bash(tid, command):
    return {"type": "tool_use", "id": tid, "name": "Bash", "input": {"command": command}}


def test_search_calls_and_rag_uptake_ratio(tmp_path: Path) -> None:
    def write(aid, blocks) -> None:
        (tmp_path / f"agent-{aid}.jsonl").write_text(
            json.dumps(_tool_msg("m1", "r1", blocks, _u(1, 1, 0, 0))) + "\n", encoding="utf-8")

    write("g", [{"type": "tool_use", "id": "t1", "name": "Grep", "input": {}},
                _bash("t2", "grep -rn x ."), _bash("t3", "git grep x"), _bash("t4", "ls")])
    write("r", [_tu("t1", "mcp__project-rag__project_symbol"), _bash("t2", "rg foo")])
    write("o", [_tu("t1", "Read", "/a"), _bash("t2", "pytest -k find")])
    write("f", [_bash("t1", "find . -name x"), {"type": "tool_use", "id": "t2", "name": "Glob", "input": {}}])
    _journal(tmp_path, [("g", "g"), ("r", "r"), ("o", "o"), ("f", "f")])
    res = scan_run(str(tmp_path))
    by_id = {a["agent_id"]: a for a in res["agents"]}
    assert by_id["g"]["search_calls"] == 2
    assert by_id["r"]["search_calls"] == 1 and by_id["r"]["rag_calls"] == 1
    assert by_id["o"]["search_calls"] == 0
    assert by_id["f"]["search_calls"] == 2
    assert res["run_total"]["rag_uptake"] == {
        "searching_agents": 3, "rag_agents": 1, "fallback_agents": 0, "ratio": 1 / 3}


def test_grep_calls_counts_wrapped_and_subshell_segments(tmp_path: Path) -> None:
    blocks = [
        _bash("w1", 'bash -c "grep x f"'),
        _bash("w2", "sh -c 'cd d && rg x'"),
        _bash("w3", "(grep x f)"),
        _bash("w4", "echo `grep x f`"),
        _bash("w5", "echo $(rg x)"),
        _bash("w6", 'bash -c "ls"'),
        _bash("w7", "bash script.sh"),
        _bash("w8", "git -C /some/repo grep x"),
    ]
    (tmp_path / "agent-w.jsonl").write_text(
        json.dumps(_tool_msg("m1", "r1", blocks, _u(1, 1, 0, 0))) + "\n", encoding="utf-8")
    _journal(tmp_path, [("w", "w")])
    assert scan_run(str(tmp_path))["agents"][0]["grep_calls"] == 6


def test_grep_calls_counts_any_pipeline_segment_and_rag_errors(tmp_path: Path) -> None:
    rag = "mcp__project-rag__project_symbol"
    blocks = [
        {"type": "tool_use", "id": "t1", "name": "Grep", "input": {}},
        {"type": "tool_use", "id": "t2", "name": "Glob", "input": {}},
        _bash("t3", "cat a.py | grep foo"),
        _bash("t4", "cd x && rg foo"),
        _bash("t5", "git grep foo"),
        _bash("t6", "FOO=1 find . -name x"),
        _bash("t7", "ls"),
        _bash("t8", "pytest -k find; echo grep"),
        _bash("t9", "echo " + "a" * 100 + " | grep x"),
        _tu("t10", rag), _tu("t11", rag),
    ]
    lines = [_tool_msg("m1", "r1", blocks, _u(1, 1, 0, 0)), _result("t10", True), _result("t11", False)]
    (tmp_path / "agent-g.jsonl").write_text(
        "\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    _journal(tmp_path, [("g", "g")])
    res = scan_run(str(tmp_path))
    row = res["agents"][0]
    assert row["grep_calls"] == 7
    assert row["search_calls"] == 2
    assert row["rag_calls"] == 2 and row["rag_errors"] == row["rag_failed"] == 1
    assert res["run_total"]["grep_calls"] == 7 and res["run_total"]["rag_calls"] == 2


def test_acceptance_fixture_grep_4_rag_1_error_1(tmp_path: Path) -> None:
    blocks = [
        {"type": "tool_use", "id": "a1", "name": "Grep", "input": {}},
        {"type": "tool_use", "id": "a2", "name": "Glob", "input": {}},
        _bash("a3", "ls | grep x"),
        _bash("a4", "rg y"),
        _tu("a5", "mcp__project-rag__project_symbol"),
    ]
    lines = [_tool_msg("m1", "r1", blocks, _u(1, 1, 0, 0)), _result("a5", True)]
    (tmp_path / "agent-q.jsonl").write_text(
        "\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    _journal(tmp_path, [("q", "q")])
    res = scan_run(str(tmp_path))
    row = res["agents"][0]
    assert (row["grep_calls"], row["rag_calls"], row["rag_errors"]) == (4, 1, 1)
    assert res["run_total"]["grep_calls"] == 4 and res["run_total"]["rag_calls"] == 1


def _result(tid, is_error):
    return {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": tid, "is_error": is_error, "content": "x"}]}}


def test_failed_rag_call_then_grep_records_fallback(tmp_path: Path) -> None:
    rag = "mcp__project-rag__project_symbol"
    lines = [
        _tool_msg("m1", "r1", [_tu("t1", rag)], _u(1, 1, 0, 0)),
        _result("t1", True),
        _tool_msg("m2", "r2", [{"type": "tool_use", "id": "t2", "name": "Grep", "input": {}}],
                  _u(1, 1, 0, 0)),
    ]
    (tmp_path / "agent-f.jsonl").write_text(
        "\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    ok = [_tool_msg("m1", "r1", [_tu("t1", rag)], _u(1, 1, 0, 0)), _result("t1", False),
          _tool_msg("m2", "r2", [{"type": "tool_use", "id": "t2", "name": "Grep", "input": {}}],
                    _u(1, 1, 0, 0))]
    (tmp_path / "agent-k.jsonl").write_text(
        "\n".join(json.dumps(x) for x in ok) + "\n", encoding="utf-8")
    grep_first = [_tool_msg("m1", "r1", [{"type": "tool_use", "id": "t2", "name": "Grep", "input": {}}],
                            _u(1, 1, 0, 0)),
                  _tool_msg("m2", "r2", [_tu("t1", rag)], _u(1, 1, 0, 0)), _result("t1", True)]
    (tmp_path / "agent-o.jsonl").write_text(
        "\n".join(json.dumps(x) for x in grep_first) + "\n", encoding="utf-8")
    _journal(tmp_path, [("f", "f"), ("k", "k"), ("o", "o")])
    res = scan_run(str(tmp_path))
    by_id = {a["agent_id"]: a for a in res["agents"]}
    assert by_id["f"]["rag_calls"] == 1 and by_id["f"]["rag_failed"] == 1
    assert by_id["f"]["rag_fallback"] == 1
    assert by_id["k"]["rag_failed"] == 0 and by_id["k"]["rag_fallback"] == 0
    assert by_id["o"]["rag_failed"] == 1 and by_id["o"]["rag_fallback"] == 0
    assert res["run_total"]["rag_uptake"]["fallback_agents"] == 1


def test_rag_failures_split_by_kind(tmp_path: Path) -> None:
    rag = "mcp__project-rag__project_engine_examples"

    def res(tid, text):
        return {"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": tid, "is_error": True, "content": text}]}}
    lines = [
        _tool_msg("m1", "r1", [_tu("a", rag), _tu("b", rag), _tu("c", rag)], _u(1, 1, 0, 0)),
        res("a", "stalled_stage dispatch: timed out after 25s"),
        res("b", "connect ECONNREFUSED 127.0.0.1"),
        res("c", [{"type": "text", "text": "boom"}]),
    ]
    (tmp_path / "agent-s.jsonl").write_text(
        "\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    _journal(tmp_path, [("s", "s")])
    row = scan_run(str(tmp_path))["agents"][0]
    assert (row["rag_failed"], row["rag_timeouts"], row["rag_refused"]) == (3, 1, 1)


def test_backpressure_and_call_deadline_count_as_timeouts(tmp_path: Path) -> None:
    rag = "mcp__project-rag__project_symbol"

    def res(tid, text):
        return {"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": tid, "is_error": True, "content": text}]}}
    lines = [
        _tool_msg("m1", "r1", [_tu("a", rag), _tu("b", rag)], _u(1, 1, 0, 0)),
        res("a", "call_deadline exceeded"),
        res("b", [{"type": "text", "text": "Backpressure: all lanes cut"}]),
    ]
    (tmp_path / "agent-s.jsonl").write_text(
        "\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    _journal(tmp_path, [("s", "s")])
    row = scan_run(str(tmp_path))["agents"][0]
    assert (row["rag_calls"], row["rag_failed"], row["rag_timeouts"]) == (2, 2, 2)


def test_agent_type_rag_positions_and_rag_empty(tmp_path: Path) -> None:
    eng = "mcp__project-rag__project_engine_examples"
    sym = "mcp__project-rag__project_symbol"

    def res(tid, content, is_error=False):
        return {"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": tid, "is_error": is_error, "content": content}]}}
    lines = [
        _tool_msg("m1", "r1", [_tu("a", "Read", "/x"), _tu("b", eng), _tu("c", sym)], _u(1, 1, 0, 0)),
        res("b", '{"results": []}'),
        res("c", ""),
        _tool_msg("m2", "r2", [_tu("d", eng), _tu("e", eng), _tu("f", eng)], _u(1, 1, 0, 0)),
        res("d", [{"type": "text", "text": "ue-addon: source not indexed"}]),
        res("e", '{"results": [{"path": "x"}]}'),
        res("f", "boom", is_error=True),
    ]
    (tmp_path / "agent-u.jsonl").write_text(
        "\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    (tmp_path / "agent-u.meta.json").write_text(
        json.dumps({"agentType": "coordinator:code-reviewer"}), encoding="utf-8")
    _agent(tmp_path, "n", [("m1", "r1", OPUS, _u(1, 1, 0, 0))])
    _journal(tmp_path, [("u", "u"), ("n", "n")])
    by_id = {a["agent_id"]: a for a in scan_run(str(tmp_path))["agents"]}
    u = by_id["u"]
    assert u["agent_type"] == "coordinator:code-reviewer"
    assert u["rag_positions"] == [1, 2, 3, 4, 5]
    assert u["rag_empty"] == 2
    assert u["rag_failed"] == 1
    assert by_id["n"]["agent_type"] is None
    assert (by_id["n"]["rag_positions"], by_id["n"]["rag_empty"]) == ([], 0)


def test_ue_calls_counts_addon_tools_and_engine_band_inputs(tmp_path: Path) -> None:
    blocks = [
        {"type": "tool_use", "id": "e1", "name": "mcp__project-rag__project_engine_examples", "input": {}},
        {"type": "tool_use", "id": "e2", "name": "mcp__project-rag__project_semantic_search", "input": {"band": "engine-source"}},
        {"type": "tool_use", "id": "e3", "name": "mcp__project-rag__project_semantic_search", "input": {"bands": ["project", "Engine-api"]}},
        {"type": "tool_use", "id": "e4", "name": "mcp__project-rag__project_semantic_search", "input": {"band": "project"}},
    ]
    (tmp_path / "agent-e.jsonl").write_text(
        json.dumps(_tool_msg("m1", "r1", blocks, _u(1, 1, 0, 0))) + "\n", encoding="utf-8")
    _journal(tmp_path, [("e", "e")])
    row = scan_run(str(tmp_path))["agents"][0]
    assert (row["rag_calls"], row["ue_calls"]) == (4, 3)


def test_split_server_calls_count_as_code_index_calls(tmp_path: Path) -> None:
    lines = [
        _tool_msg("m1", "r1", [
            {"type": "tool_use", "id": "a", "name": "mcp__this-repo__symbol", "input": {"name": "X"}},
            {"type": "tool_use", "id": "b", "name": "mcp__reference-library__search", "input": {"source": "unreal"}},
            {"type": "tool_use", "id": "c", "name": "mcp__reference-library__search", "input": {"source": "openusd"}},
            {"type": "tool_use", "id": "d", "name": "mcp__github__search", "input": {"source": "unreal"}},
        ], _u(1, 1, 0, 0)),
        *({"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": tid, "is_error": False, "content": '{"results": []}'}]}} for tid in "ab"),
    ]
    (tmp_path / "agent-s.jsonl").write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    _journal(tmp_path, [("s", "s")])
    row = scan_run(str(tmp_path))["agents"][0]
    assert (row["rag_calls"], row["rag_positions"], row["ue_calls"], row["rag_empty"]) == (3, [0, 1, 2], 1, 1)


def test_unreal_addon_tools_count_as_engine_calls_on_any_server(tmp_path: Path) -> None:
    blocks = [{"type": "tool_use", "id": name, "name": name, "input": {}} for name in (
        "mcp__this-repo__project_engine_examples", "mcp__project-rag__project_cpp_symbol", "mcp__this-repo__symbol")]
    (tmp_path / "agent-u.jsonl").write_text(
        json.dumps(_tool_msg("m1", "r1", blocks, _u(1, 1, 0, 0))) + "\n", encoding="utf-8")
    _journal(tmp_path, [("u", "u")])
    row = scan_run(str(tmp_path))["agents"][0]
    assert (row["rag_calls"], row["ue_calls"]) == (3, 2)


def test_rag_uptake_ratio_none_without_searchers(tmp_path: Path) -> None:
    _agent(tmp_path, "a", [("m1", "r1", OPUS, _u(1, 1, 0, 0))])
    _journal(tmp_path, [("a", "a")])
    assert scan_run(str(tmp_path))["run_total"]["rag_uptake"]["ratio"] is None


def test_missing_transcript_zeroes_new_fields(tmp_path: Path) -> None:
    _journal(tmp_path, [("ghost", "g")])
    row = scan_run(str(tmp_path))["agents"][0]
    assert row["rag_calls"] == 0
    assert (row["tool_calls"], row["peak_context"], row["max_same_file_reads"]) == (0, 0, 0)


RUN = "ask-20261222T100000-aaaaaa"
OTHER = "ask-20261222T100000-bbbbbb"


def _owned(run_dir, agent_id, prompt, tokens=10) -> None:
    lines = [{"type": "user", "message": {"role": "user", "content": prompt}},
             {"type": "assistant", "requestId": "r1",
              "message": {"id": "m1", "model": OPUS, "usage": _u(tokens, 0, 0, 0)}}]
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / f"agent-{agent_id}.jsonl").write_text(
        "\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")


def _phased(run_dir, agents, results=()) -> None:
    lines = [{"type": "started", "agentId": a, "label": a, **({"phase": p} if p else {})}
             for a, p in agents] + [{"type": "result", "agentId": a} for a in results]
    (run_dir / "journal.jsonl").write_text(
        "\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")


def _staged(run_id) -> str:
    return f"Read /x/state/warp/{run_id}/prompts/p-1.md"


def test_two_runs_in_one_journal_are_counted_apart(tmp_path: Path) -> None:
    _owned(tmp_path, "a1", _staged(RUN), 10)
    _owned(tmp_path, "a2", "no path at all", 20)
    _owned(tmp_path, "b1", _staged(OTHER), 40)
    _phased(tmp_path, [("a1", "\u25b8 warp-ask"), ("b1", "\u25b8 warp-ask #2"), ("a2", "\u25b8 warp-ask")],
            results=["a1"])
    assert own_agents(str(tmp_path), RUN) == ([("a1", "a1"), ("a2", "a2")], 0)
    scan = scan_own([tmp_path], RUN)
    assert scan["run_total"]["total_tokens"] == 30
    assert scan["unsettled"] == ["a2"] and scan["unattributed_agents"] == 0
    assert scan_run(str(tmp_path))["run_total"]["total_tokens"] == 70


def test_staged_prompt_path_beats_mentions_and_stops_reading(tmp_path: Path, monkeypatch) -> None:
    noise = f" state/warp/{OTHER}/a.md scratch/warp/{OTHER}/b.md"
    for aid in ("a", "b", "c"):
        _owned(tmp_path, aid, _staged(RUN) + noise)
    _phased(tmp_path, [(x, "\u25b8 warp-ask") for x in ("a", "b", "c")])
    opened = []
    real_open = open
    monkeypatch.setattr("builtins.open", lambda p, *a, **k: opened.append(str(p)) or real_open(p, *a, **k))
    own, unowned = own_agents(str(tmp_path), RUN)
    assert [a for a, _ in own] == ["a", "b", "c"] and unowned == 0
    assert [p for p in opened if p.endswith(".jsonl") and "agent-" in p] == [str(tmp_path / "agent-a.jsonl")]


def test_a_path_after_the_first_assistant_line_is_not_read(tmp_path: Path) -> None:
    lines = [{"type": "user", "message": {"role": "user", "content": "hi"}},
             {"type": "assistant", "message": {"content": _staged(RUN)}}]
    (tmp_path / "agent-a.jsonl").write_text(
        "\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    _phased(tmp_path, [("a", "")])
    assert own_agents(str(tmp_path), RUN) == ([], 1)


def test_group_without_staged_path_is_decided_by_vote_and_tie_is_unowned(tmp_path: Path) -> None:
    mine, theirs = f"scratch/warp/{RUN}/terminal-commit-params.json", f"state/warp/{OTHER}/x"
    _owned(tmp_path, "v1", mine)
    _owned(tmp_path, "v2", mine)
    _owned(tmp_path, "v3", theirs)
    _phased(tmp_path, [("v1", ""), ("v2", ""), ("v3", "")])
    assert [a for a, _ in own_agents(str(tmp_path), RUN)[0]] == ["v1", "v2", "v3"]
    _phased(tmp_path, [("v1", ""), ("v3", "")])
    assert own_agents(str(tmp_path), RUN) == ([], 2)
    scan = scan_own([tmp_path], RUN)
    assert scan["agents"] == [] and scan["unattributed_agents"] == 2


def test_a_path_past_the_head_byte_cap_is_not_read(tmp_path: Path) -> None:
    _owned(tmp_path, "a", "x" * 65536 + _staged(RUN))
    _phased(tmp_path, [("a", "")])
    assert own_agents(str(tmp_path), RUN) == ([], 1)


def test_one_run_in_two_wf_dirs_with_a_windows_path(tmp_path: Path) -> None:
    one, two = tmp_path / "wf_1", tmp_path / "wf_2"
    _owned(one, "a", _staged(RUN), 10)
    _owned(two, "b", f"C:\\x\\state\\warp\\{RUN}\\prompts\\p.md", 20)
    _phased(one, [("a", "")])
    _phased(two, [("b", ""), ("a", "")])
    scan = scan_own([one, two], RUN)
    assert [a["agent_id"] for a in scan["agents"]] == ["a", "b"]
    assert scan["run_total"]["total_tokens"] == 30


def test_wholly_unpriced_is_null_and_mixed_keeps_the_priced_part(tmp_path: Path) -> None:
    _agent(tmp_path, "a", [("m1", "r1", "claude-mystery-9", _u(1_000, 0, 0, 0))])
    _agent(tmp_path, "b", [("m1", "r1", OPUS, _u(1_000_000, 0, 0, 0))])
    _journal(tmp_path, [("a", "work:1"), ("b", "verify:1")])
    res = scan_run(str(tmp_path))
    mystery = res["by_model"]["claude-mystery-9"]
    assert mystery["usd"] is None and mystery["unpriced_tokens"] == 1_000
    assert res["by_role"]["work"]["usd"] is None
    assert res["by_role"]["verify"]["unpriced_tokens"] == 0
    assert abs(res["run_total"]["usd"] - 4.0) < 1e-9 and res["run_total"]["unpriced_tokens"] == 1_000
    alone = roll_up([res["agents"][0]])["run_total"]
    assert alone["usd"] is None
    assert roll_up([])["run_total"]["usd"] == 0.0


def test_messages_and_session_cost_advance_agree(tmp_path: Path) -> None:
    from coordinator_core.usage import session_cost
    from coordinator_core.usage.agent_usage import _messages
    from coordinator_core.usage.price_table import estimate_usd

    _agent(tmp_path, "a", [
        ("m1", "r1", OPUS, _u(100, 5, 0, 0)),
        ("m1", "r1", OPUS, _u(100, 50, 10, 0)),
        ("m2", "r2", HAIKU, _u(2_000, 300, 500, 0)),
        (None, None, OPUS, _u(7, 7, 0, 0)),
    ])
    path = tmp_path / "agent-a.jsonl"
    expected = sum(estimate_usd(m["model"], m["usage"], m["usage"].get("speed"))
                   for m in _messages(str(path)))
    got = session_cost.advance(str(path), tmp_path / "cache.json", now=1e9, byte_budget=10**9)
    assert got["complete"] and abs(got["usd"] - expected) < 1e-9
