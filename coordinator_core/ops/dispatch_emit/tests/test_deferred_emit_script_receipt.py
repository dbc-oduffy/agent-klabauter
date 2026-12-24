"""The stage loop starts the twin the reply names, and the nested-halt fold treats an emit reply naming its script as no halt."""

from __future__ import annotations

import subprocess
import json

import pytest

from coordinator_core.ops.dispatch_emit import deferred_emit_script as des


def _run_stage_loop(pending: dict, first: str = "/r/scratch/warp/ask-r1.workflow.mjs") -> list:
    """Run the start script's `_startLoop` in node; returns [outcome, scriptPaths workflow() was started with]."""
    import re
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    values = des._stage_loop_values()
    loop = re.sub("|".join(values), lambda m: values[m.group(0)], des._STAGE_LOOP_JS)
    code = (
        "const REPO_ROOT = '/r';\n"
        "const calls = [];\n"
        f"const PENDING = {json.dumps({'stage_pending': pending})};\n"
        "const workflow = async (o) => { calls.push(o.scriptPath); return calls.length === 1 ? PENDING : { done: true }; };\n"
        + loop
        + f"_startLoop({json.dumps(first)}).then((r) => console.log(JSON.stringify([r, calls])));\n"
    )
    out = subprocess.run([node, "-e", code], capture_output=True, text=True, timeout=30,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@pytest.mark.parametrize("first", [
    "/r/scratch/warp/ask-r1.workflow.mjs",
    r"C:\dev\repo\scratch\warp\ask-r1.workflow.mjs",
])
def test_a_restaged_twin_named_by_the_reply_is_started_not_the_stale_handle_twin(first) -> None:
    from coordinator_core.ops.dispatch_emit.nested_run_contract import staged_twin_rel

    stale, fresh = "3c" * 32, "2d" * 32
    out, calls = _run_stage_loop({"handle": {"sha256": stale}, "twin_path": staged_twin_rel("ask-r1", fresh)}, first=first)
    assert out["ok"] is True
    assert calls[1] == "/r/" + staged_twin_rel("ask-r1", fresh)


def test_a_reply_that_names_no_twin_still_resumes_from_the_handle_sha() -> None:
    from coordinator_core.ops.dispatch_emit.nested_run_contract import staged_twin_rel

    sha = "ab" * 32
    out, calls = _run_stage_loop({"handle": {"sha256": sha}})
    assert out["ok"] is True and calls[1] == "/r/" + staged_twin_rel("ask-r1", sha)


def test_a_malformed_or_foreign_named_twin_falls_back_to_the_handle_sha_twin() -> None:
    from coordinator_core.ops.dispatch_emit.nested_run_contract import staged_twin_rel

    sha = "2d" * 32
    for bad in (staged_twin_rel("ask-other", sha), "scratch/warp/../x.staged-" + sha + ".workflow.mjs", 7):
        out, calls = _run_stage_loop({"handle": {"sha256": sha}, "twin_path": bad})
        assert out["ok"] is True and calls[1] == "/r/" + staged_twin_rel("ask-r1", sha)


def test_a_truncated_sha_named_twin_falls_back_to_the_handle_sha_twin() -> None:
    from coordinator_core.ops.dispatch_emit.nested_run_contract import staged_twin_rel

    sha = "8dff616215ddb27aa76848e0e3323440d424bac62d716c0156a55327f6f95346"
    bad = "scratch/warp/ask-r1.staged-" + sha[:56] + ".workflow.mjs"
    out, calls = _run_stage_loop({"handle": {"sha256": sha}, "twin_path": bad})
    assert out["ok"] is True and calls[1] == "/r/" + staged_twin_rel("ask-r1", sha)


def test_a_malformed_named_twin_with_no_valid_handle_sha_fails() -> None:
    out, calls = _run_stage_loop({"handle": {"sha256": "ab"}, "twin_path": "scratch/warp/x"})
    assert out["ok"] is False and "not 64 lowercase hex" in out["error"] and len(calls) == 1


def test_a_refire_twin_staged_under_an_earlier_stamp_is_started_and_another_warp_run_falls_back() -> None:
    from coordinator_core.ops.dispatch_emit.nested_run_contract import staged_twin_rel

    sha = "2d" * 32
    first = "/r/scratch/warp/warp-plan-20261031T120809-5a6216.workflow.mjs"
    own = staged_twin_rel("warp-plan-20261030T010101-aaaaaa", sha)
    out, calls = _run_stage_loop({"handle": {"sha256": sha}, "twin_path": own}, first=first)
    assert out["ok"] is True and calls[1] == "/r/" + own
    other = staged_twin_rel("warp-other-20261030T010101-aaaaaa", sha)
    out, calls = _run_stage_loop({"handle": {"sha256": sha}, "twin_path": other}, first=first)
    assert out["ok"] is True and calls[1] == "/r/" + staged_twin_rel("warp-plan-20261031T120809-5a6216", sha)


def _fold(result: dict, leg: str = "leg-x") -> object:
    import subprocess

    program = des.NESTED_HALT_JS + f"\nconsole.log(JSON.stringify(_nestedHalt(JSON.parse(process.argv[1]), {json.dumps(leg)})));\n"
    out = subprocess.run(["node", "-e", program, json.dumps(result)], capture_output=True, text=True, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return json.loads(out.stdout)


@pytest.mark.parametrize("leg", ["emit", "chain-emit"])
def test_an_emit_reply_naming_its_script_is_not_a_halt_though_the_relay_reports_committed_false(leg) -> None:
    reply = {"path": "/r/scratch/warp/ask-x.workflow.mjs", "run_id": "ask-x", "exit_code": 0, "committed": False, "reply": "ok=true"}
    assert _fold(reply, leg) is None


@pytest.mark.parametrize("leg", ["emit", "chain-emit"])
def test_an_emit_result_with_no_script_and_committed_false_is_still_a_halt(leg) -> None:
    halt = _fold({"status": "emit_refused", "exit_code": 0, "committed": False}, leg)
    assert halt["halted"] == "nested_refused" and halt["leg"] == leg


@pytest.mark.parametrize("leg", ["emit", "chain-emit"])
def test_an_emit_reply_naming_a_hand_off_doc_is_not_a_halt(leg) -> None:
    assert _fold({"path": "/r/scratch/warp/ask-x.handoff.md", "exit_code": 0, "committed": False}, leg) is None


@pytest.mark.parametrize("leg", ["emit", "chain-emit"])
def test_an_emit_reply_naming_a_hand_off_doc_with_a_nonzero_exit_is_still_a_halt(leg) -> None:
    assert _fold({"path": "/r/scratch/warp/ask-x.handoff.md", "exit_code": 2, "committed": False}, leg)["exit_code"] == 2


@pytest.mark.parametrize("leg", ["emit", "chain-emit"])
def test_an_emit_reply_with_a_blank_path_is_still_a_halt(leg) -> None:
    assert _fold({"path": " '' ", "exit_code": 0, "committed": False}, leg)["halted"] == "nested_refused"


def test_a_start_result_with_a_script_path_and_committed_false_is_still_a_halt() -> None:
    assert _fold({"path": "/r/x.workflow.mjs", "exit_code": 0, "committed": False}, "start")["committed"] is False


@pytest.mark.parametrize("result", [{"exit_code": 0, "committed": True}, {"exit_code": 0}, {"committed": True}, {}])
def test_a_nested_result_with_exit_zero_and_no_refused_commit_is_not_a_halt(result) -> None:
    assert _fold(result) is None


def test_a_nested_result_that_reports_committed_false_is_a_halt_even_at_exit_zero() -> None:
    halt = _fold({"exit_code": 0, "committed": False, "reply": "nothing landed"})
    assert halt["halted"] == "nested_refused" and halt["committed"] is False and halt["leg"] == "leg-x"
    assert halt["reply"] == "nothing landed"


def test_a_nonzero_exit_is_a_halt() -> None:
    assert _fold({"exit_code": 2})["exit_code"] == 2
