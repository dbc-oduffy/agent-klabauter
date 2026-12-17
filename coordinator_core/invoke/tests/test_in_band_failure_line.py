"""`_in_band_failure_line` reads result.error, then result.message, then stderr."""
from coordinator_core.invoke.__main__ import _in_band_failure_line as line


def test_error_field_is_the_reason():
    out = line({"result": {"exit_code": 1, "error": "boom"}}, "op.x", "")
    assert "boom" in out and "result.error" in out
    assert "carries no reason" not in out


def test_message_field_is_the_reason():
    out = line({"result": {"exit_code": 1, "message": "bad"}}, "op.x", "stale\n")
    assert "bad" in out and "result.message" in out
    assert "carries no reason" not in out


def test_error_wins_over_message_and_stderr():
    out = line({"result": {"exit_code": 2, "error": "E", "message": "M"}}, "op.x", "S")
    assert "(result.error): E" in out


def test_blank_fields_fall_back_to_stderr():
    out = line({"result": {"exit_code": 1, "error": "  ", "message": ""}}, "op.x", "a\nlast\n")
    assert out.endswith("Reason: last")


def test_nothing_anywhere_keeps_legacy_text():
    out = line({"result": {"exit_code": 1}}, "op.x", "")
    assert "no reason was written to stderr" in out


def test_refusal_is_a_process_failure_naming_its_reason():
    from coordinator_core.invoke.__main__ import _exit_code_for_response as code

    resp = {"result": {"refused": "gate-refused", "reason": "lock denied"}}
    assert code(resp, 99, "engine_ask.submit") == 1
    out = line(resp, "engine_ask.submit", "")
    assert "gate-refused" in out and "lock denied" in out
    assert code(resp, 99, "ceremony.commit_v2") == 0
    assert line(resp, "ceremony.commit_v2", "") is None


def test_fire_wait_nonzero_exit_fails_process_and_names_result_reason():
    from coordinator_core.invoke.__main__ import _exit_code_for_response as code

    resp = {"result": {"exit_code": 1, "reason": "outcome=failed"}}
    assert code(resp, 99, "workflow.fire_wait") == 1
    assert "outcome=failed" in line(resp, "workflow.fire_wait", "")
    assert code({"result": {"exit_code": 0}}, 99, "workflow.fire_wait") == 0
    assert code({"result": {"exit_code": 1}}, 99, "op.x") == 0
    assert code({"result": {"refused": None}}, 99, "op.x") == 0


def test_zero_exit_code_without_error_returns_none():
    assert line({"result": {"exit_code": 0}}, "op.x", "") is None
    assert line({"result": {"exit_code": 0, "error": ""}}, "op.x", "") is None


def test_top_level_result_error_fails_process_and_names_reason():
    from coordinator_core.invoke.__main__ import _exit_code_for_response as code

    resp = {"result": {"ok": False, "error": "unknown run: ask-x"}}
    assert code(resp, 99, "workflow.revise") == 1
    out = line(resp, "workflow.revise", "")
    assert "FAILED in-band" in out and "process exit 1" in out
    assert "(result.error): unknown run: ask-x" in out
    zero = {"result": {"exit_code": 0, "error": "x"}}
    assert code(zero, 99, "op.x") == 1
    assert "(result.error): x" in line(zero, "op.x", "")


def test_error_with_nonzero_exit_code_reports_process_exit_one():
    resp = {"result": {"exit_code": 1, "error": "boom"}}
    assert "process exit 1" in line(resp, "op.x", "")


def test_blank_or_absent_result_error_keeps_exit_zero():
    from coordinator_core.invoke.__main__ import _exit_code_for_response as code

    for result in ({"error": ""}, {"error": "   "}, {"error": None}, {"error": {}}, {"error": []}, {"ok": True}):
        assert code({"result": result}, 99, "op.x") == 0
        assert line({"result": result}, "op.x", "") is None


def test_structured_result_error_fails_process():
    from coordinator_core.invoke.__main__ import _exit_code_for_response as code

    resp = {"result": {"error": {"code": "unknown_run", "run_id": "r1"}}}
    assert code(resp, 99, "op.x") == 1
    assert "unknown_run" in line(resp, "op.x", "")


def test_envelope_error_exit_codes_are_unchanged():
    from coordinator_core.invoke.__main__ import _exit_code_for_response as code

    assert code({"error": {"code": 99}}, 99, "op.x") == 2
    assert code({"error": {"code": 1}}, 99, "op.x") == 1


def test_submit_launch_error_preserves_minted_handoff(monkeypatch, tmp_path):
    import json
    from coordinator_core.invoke.__main__ import _dispatch_argv

    result = {"run_id": "ask-fixture", "script_path": "task.mjs", "sha256": "a" * 64}
    envelope = {"jsonrpc": "2.0", "id": 1, "result": result}
    monkeypatch.setattr("coordinator_core.warm.settings.is_warm_enabled", lambda: True)
    monkeypatch.setattr("coordinator_core.warm.client.try_warm_dispatch", lambda msg: envelope)

    for fields, expected_exit in [
        ({}, 0),
        ({"fire": {"fire_id": "b" * 32}}, 0),
        ({"fire_error": "warm engine unreachable"}, 1),
        ({"fire_error": "dispatch indeterminate", "fire": {"state": "indeterminate"}}, 1),
    ]:
        envelope["result"] = {**result, **fields}
        stdout, stderr, code = _dispatch_argv(["engine_ask.submit", "{}", "--repo", str(tmp_path)], str(tmp_path))
        assert stdout, stderr
        assert json.loads(stdout)["result"] == envelope["result"]
        assert code == expected_exit
        if expected_exit:
            assert result["run_id"] in stderr and fields["fire_error"] in stderr


def test_submit_preserves_mint_and_reports_failed_requested_fire():
    from coordinator_core.invoke.__main__ import _exit_code_for_response as code

    reason = "PermissionError: [Errno 1] Operation not permitted: '/Users/example-operator/X'"
    response = {"result": {"run_id": "ask-r1", "fire_error": reason}}
    assert code(response, 99, "engine_ask.submit") == 1
    assert reason in line(response, "engine_ask.submit", "")
    assert code(response, 99, "other.op") == 0
    assert line(response, "other.op", "") is None
    for success in ({"run_id": "r1"}, {"run_id": "r1", "fire": {"fire_id": "f1"}}):
        assert code({"result": success}, 99, "engine_ask.submit") == 0
        assert line({"result": success}, "engine_ask.submit", "") is None


def test_fire_status_observed_failed_fire_exits_zero_with_matching_failed_line():
    from coordinator_core.invoke.__main__ import _exit_code_for_response as code

    resp = {"result": {"fire_id": "f1", "found": True, "state": "exited", "exit_code": 1, "reason": "outcome=failed"}}
    assert code(resp, 99, "workflow.fire_status") == 0
    out = line(resp, "workflow.fire_status", "")
    assert "FAILED in-band: result exit_code=1" in out and "process exit 0" in out


def test_fire_status_found_failed_fire_with_result_error_exits_zero_with_agreeing_line():
    from coordinator_core.invoke.__main__ import _exit_code_for_response as code

    for extra in ({"exit_code": 1}, {}):
        resp = {"result": {"fire_id": "f1", "found": True, "state": "exited", "error": "boom", **extra}}
        assert code(resp, 99, "workflow.fire_status") == 0
        out = line(resp, "workflow.fire_status", "")
        assert "process exit 0" in out and "process exit 1" not in out and "boom" in out
    assert code({"result": {"found": True, "error": "boom"}}, 99, "op.x") == 1
    assert code({"error": {"code": -32603}}, 99, "workflow.fire_status") == 1
    assert code({"result": {"found": False, "error": "boom"}}, 99, "workflow.fire_status") == 1


def test_fire_status_unknown_fire_is_a_lookup_failure_exiting_nonzero():
    from coordinator_core.invoke.__main__ import _exit_code_for_response as code

    resp = {"result": {"fire_id": "nope", "found": False}}
    assert code(resp, 99, "workflow.fire_status") == 1
    out = line(resp, "workflow.fire_status", "")
    assert "LOOKUP FAILED" in out and "FAILED in-band" not in out
    assert code(resp, 99, "op.x") == 0 and line(resp, "op.x", "") is None


def test_fire_wait_failed_fire_exits_one_with_in_band_line_matching_json():
    from coordinator_core.invoke.__main__ import _exit_code_for_response as code

    resp = {"result": {"found": True, "state": "exited", "exit_code": 3, "reason": "outcome=failed"}}
    assert code(resp, 99, "workflow.fire_wait") == 1
    assert "exit_code=3" in line(resp, "workflow.fire_wait", "")


def test_a_committed_result_with_a_nonzero_code_says_committed_not_failed():
    out = line({"result": {"exit_code": 1, "committed": True, "sha": "c83b2215cc"}}, "research.close", "")
    assert out.startswith("[invoke] research.close COMMITTED c83b2215cc") and "FAILED" not in out
    halted = line({"result": {"exit_code": 2, "committed": True, "sha": "abc", "halted": "criterion_not_met"}}, "research.close", "")
    assert "criterion_not_met" in halted
