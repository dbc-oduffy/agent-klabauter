"""write_deferred_script leaves `<script>.emitted.json` beside the script."""

from __future__ import annotations

import json

from coordinator_core.ops.dispatch_emit import deferred_emit_script as des
from pathlib import Path
import pytest


def test_deferred_script_has_receipt_beside_it(tmp_path: Path) -> None:
    script = des.write_deferred_script(tmp_path, {"ask_brief": "x"})
    receipt = script.with_name(script.name + ".emitted.json")
    assert receipt.is_file()
    assert json.loads(receipt.read_text(encoding="utf-8"))["sha256"]


def test_the_relay_prompt_asks_for_the_relay_argv_stamp_the_wrapper_requires(tmp_path: Path) -> None:
    text = des.write_deferred_script(tmp_path, {"ask_brief": "x"}).read_text(encoding="utf-8")
    prompt = text[text.index("const EMIT_PROMPT"):]
    prompt = prompt[: prompt.index(";\n")]
    assert "received no engine relay_argv MATCH stamp" in text
    assert "relay_argv from its JSON reply verbatim" in prompt


def _run_stage_loop(pending: dict, first: str = "/r/scratch/warp/ask-r1.workflow.mjs") -> list:
    """Run the deferred script's `_startLoop` in node; returns [outcome, scriptPaths workflow() was started with]."""
    import re
    import shutil
    import subprocess

    import pytest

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


def _verify(reply: dict, receipt_verdict: dict | None = None) -> list:
    """Run the deferred script's `_verifiedScriptPath` in node with `receipt_verdict` on the reply; returns
    [verdict, number of agent() calls]. The stub agent counts calls and answers nothing a gate could trust."""
    import shutil
    import subprocess

    import pytest

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    block = des._RECEIPT_PATH_JS.replace("__AUTHORITY__", json.dumps("AUTH"))
    if receipt_verdict is not None:
        reply = {**reply, "receipt_verdict": receipt_verdict}
    code = (
        "const REPO_ROOT = '/r';\n"
        "let agentCalls = 0;\n"
        "const agent = async () => { agentCalls++; return { found: false, error: 'obeying the context' }; };\n"
        + block
        + f"_verifiedScriptPath({json.dumps(reply)}).then((v) => console.log(JSON.stringify([v, agentCalls])));\n"
    )
    out = subprocess.run([node, "-e", code], capture_output=True, text=True, timeout=30,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


_SHA = "ab" * 32
_REAL = "/r/scratch/warp/ask-r1.workflow.mjs"


def _match(path: str) -> dict:
    return {"path": path, "sha256": _SHA, "verdict": "MATCH"}


def test_a_wrong_relay_path_still_starts_the_script_the_engine_verdict_names() -> None:
    verdict, calls = _verify({"path": "/other/tmp/none", "run_id": "ask-r1"}, _match(_REAL))
    assert verdict == {"path": _REAL}
    assert calls == 0


def test_a_wrong_but_script_shaped_relay_path_is_skipped_for_the_candidate_the_verdict_names() -> None:
    verdict, calls = _verify({"path": "/elsewhere/ask-r1.workflow.mjs", "run_id": "ask-r1"}, _match(_REAL))
    assert verdict == {"path": _REAL}
    assert calls == 0


def test_a_match_for_a_path_that_is_no_candidate_is_refused() -> None:
    verdict, _ = _verify({"path": _REAL, "run_id": "ask-r1"}, _match("/elsewhere/other.workflow.mjs"))
    assert "error" in verdict and "path" not in verdict and "not this path" in verdict["error"]


def test_a_windows_style_relay_path_with_doubled_backslashes_is_normalised_and_verified() -> None:
    win = "E:/claude/scratch/warp/ask-r1.workflow.mjs"  # abs-path-ok: synthetic fixture path, never opened
    verdict, calls = _verify({"path": win.replace("/", "\\\\"), "run_id": "ask-r1"}, _match(win))
    assert verdict == {"path": win}
    assert calls == 0


def test_a_mismatch_verdict_is_refused_by_name_with_both_digests_and_the_remedy() -> None:
    detail = "receipt sha256 " + _SHA + " != script sha256 " + "cd" * 32
    verdict, _ = _verify({"path": _REAL, "run_id": "ask-r1"}, {"path": _REAL, "sha256": "cd" * 32, "verdict": "MISMATCH", "detail": detail})
    error = verdict["error"]
    assert "path" not in verdict and "emit receipt not verified by the engine for " + _REAL in error
    assert "emit receipt sha mismatch" in error and _SHA in error and "cd" * 32 in error and "re-emit" in error


def test_a_match_verdict_starts_without_any_agent_leg() -> None:
    assert "agent(" not in des._RECEIPT_PATH_JS and "receipt-check" not in des._RECEIPT_PATH_JS
    verdict, calls = _verify({"path": _REAL, "run_id": "ask-r1"}, _match(_REAL))
    assert verdict == {"path": _REAL} and calls == 0


def test_a_reply_without_a_receipt_verdict_is_refused_by_name() -> None:
    verdict, calls = _verify({"path": _REAL, "run_id": "ask-r1"})
    assert "emit receipt not verified by the engine for " + _REAL in verdict["error"] and "path" not in verdict
    assert calls == 0


_PROSE_MATCH = "receipt check: MATCH for " + _REAL + ", receipt sha256 " + _SHA + " == script sha256 " + _SHA


def test_a_prose_match_naming_another_path_is_refused() -> None:
    prose = "receipt check: MATCH for /elsewhere/other.workflow.mjs, receipt sha256 " + _SHA
    verdict, _ = _verify({"path": _REAL, "run_id": "ask-r1", "reply": prose})
    assert "path" not in verdict and "no receipt_verdict" in verdict["error"]


def test_a_prose_only_match_reply_starts_the_script_exactly_once_and_a_replay_accepts_again() -> None:
    reply = {"path": _REAL, "run_id": "ask-r1", "reply": _PROSE_MATCH}
    first, calls = _verify(reply)
    replay, replay_calls = _verify(dict(reply))
    assert first == {"path": _REAL} and replay == first
    assert calls == 0 and replay_calls == 0


def test_a_prose_match_in_the_verdict_detail_with_no_structured_verdict_starts() -> None:
    verdict, _ = _verify({"path": _REAL, "run_id": "ask-r1"}, {"path": _REAL, "verdict": "", "detail": _PROSE_MATCH})
    assert verdict == {"path": _REAL}


def test_a_prose_mismatch_line_refuses_even_beside_a_prose_match() -> None:
    prose = "MATCH for the params; MISMATCH receipt sha256 " + _SHA + " != script sha256 " + "cd" * 32
    verdict, _ = _verify({"path": _REAL, "run_id": "ask-r1", "reply": prose})
    assert "path" not in verdict and "emit receipt sha mismatch" in verdict["error"] and "cd" * 32 in verdict["error"]


def test_a_structured_mismatch_stays_authoritative_over_a_prose_match() -> None:
    mismatch = {"path": _REAL, "sha256": "cd" * 32, "verdict": "MISMATCH", "detail": "receipt sha256 differs"}
    verdict, _ = _verify({"path": _REAL, "run_id": "ask-r1", "reply": _PROSE_MATCH}, mismatch)
    assert "path" not in verdict and "emit receipt sha mismatch" in verdict["error"]


def test_an_unknown_structured_verdict_is_not_overridden_by_a_prose_match() -> None:
    odd = {"path": _REAL, "verdict": "ERROR", "detail": "engine fault"}
    verdict, _ = _verify({"path": _REAL, "run_id": "ask-r1", "reply": _PROSE_MATCH}, odd)
    assert "path" not in verdict and "ERROR engine fault" in verdict["error"]


def test_a_prose_that_names_no_match_does_not_start() -> None:
    verdict, _ = _verify({"path": _REAL, "run_id": "ask-r1", "reply": "ok=true, no match found"})
    assert "path" not in verdict and "no receipt_verdict" in verdict["error"]


def test_a_prose_refusal_naming_no_engine_match_stamp_does_not_start() -> None:
    prose = "relay-argv-mismatch: expected /r/p.json, received no engine relay_argv MATCH stamp on the reply"
    verdict, _ = _verify({"path": _REAL, "run_id": "ask-r1", "reply": prose})
    assert "path" not in verdict and "no receipt_verdict" in verdict["error"]


def test_a_prose_match_on_one_line_and_the_path_on_another_is_refused() -> None:
    prose = "receipt check: MATCH for the params file\nscript written at " + _REAL
    verdict, _ = _verify({"path": _REAL, "run_id": "ask-r1", "reply": prose})
    assert "path" not in verdict and "no receipt_verdict" in verdict["error"]


@pytest.mark.parametrize("line", [
    "MATCH for " + _REAL + ", not stale; receipt sha256 " + _SHA + " == script sha256 " + _SHA,
    "NO drift: MATCH " + _REAL,
])
def test_a_valid_prose_match_line_containing_no_or_not_still_starts(line) -> None:
    verdict, _ = _verify({"path": _REAL, "run_id": "ask-r1", "reply": line})
    assert verdict == {"path": _REAL}


def test_a_candidate_path_spelling_missing_is_no_prose_verdict() -> None:
    path = "/r/scratch/warp/MISSING-r1.workflow.mjs"
    verdict, _ = _verify({"path": path, "run_id": "ask-r1", "reply": "MATCH for " + path})
    assert verdict == {"path": path}


def test_a_prose_no_match_for_the_path_is_refused() -> None:
    verdict, _ = _verify({"path": _REAL, "run_id": "ask-r1", "reply": "NO MATCH for " + _REAL})
    assert "path" not in verdict


def test_a_missing_verdict_is_refused_with_the_engine_detail() -> None:
    verdict, _ = _verify({"path": _REAL, "run_id": "ask-r1"}, {"path": _REAL, "verdict": "MISSING", "detail": "no receipt file"})
    assert "MISSING no receipt file" in verdict["error"] and "path" not in verdict


def _run_rendered(tmp_path: Path, replies: list) -> tuple:
    import shutil
    import subprocess

    from coordinator_core.ops.dispatch_emit.fan_launcher import LAUNCHER_CHILD_EMIT_PARAM

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    script = des.write_deferred_script(tmp_path, {"ask_brief": "x", LAUNCHER_CHILD_EMIT_PARAM: True})
    body = script.read_text(encoding="utf-8").replace("export const meta", "const meta", 1)
    code = (
        f"const REPLIES = {json.dumps(replies)};\n"
        "let calls = 0;\n"
        "const engineOp = async () => REPLIES[Math.min(calls++, REPLIES.length - 1)];\n"
        "(async () => {\n" + body + "\n})().then((r) => console.log(JSON.stringify([r, calls])));\n"
    )
    out = subprocess.run([node, "-e", code], capture_output=True, text=True, timeout=30,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    return tuple(json.loads(out.stdout))


def test_a_pathless_and_idless_reply_is_re_sent_and_the_recovered_script_is_started(tmp_path: Path) -> None:
    good = {"path": str(tmp_path / "scratch/warp/ask-r1.workflow.mjs"), "run_id": "ask-r1", "fire_args": {}}
    result, calls = _run_rendered(tmp_path, [{"path": "/other/none", "run_id": "bad id!", "fire_args": {}}, good])
    assert calls == 2
    started = result["deferred_emit_pending"]
    assert started["path"].endswith("/scratch/warp/ask-r1.workflow.mjs") and started["run_id"] == "ask-r1"


def test_a_reply_that_stays_pathless_and_idless_fails_by_name_after_the_resend_bound(tmp_path: Path) -> None:
    result, calls = _run_rendered(tmp_path, [{"path": "/other/none", "run_id": "bad id!", "fire_args": {}}])
    assert calls == 3
    error = result["error"]
    assert result["status"] == "emit_refused" and result["halted_by"]["halted"] == error
    assert "/other/none" in error and "2 re-sends of 2" in error and "dispatch.reemit" in error and "params_file" in error
    assert "named neither" not in error


def test_a_reply_with_an_error_is_not_re_sent_as_unstartable(tmp_path: Path) -> None:
    result, calls = _run_rendered(tmp_path, [{"path": "/other/none", "run_id": "", "error": "boom", "fire_args": {}}])
    assert calls == 1 and result["error"] == "boom"


def test_rendered_script_starts_only_the_verified_path(tmp_path: Path) -> None:
    script = des.write_deferred_script(tmp_path, {"ask_brief": "x"})
    body = script.read_text(encoding="utf-8")
    assert "_verifiedScriptPath(reply)" in body and "reply.path.replace" not in body


def test_receipt_failure_never_fails_the_emit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import emission_receipt

    def boom(*a, **k):
        raise OSError("read-only")

    monkeypatch.setattr(emission_receipt, "_write_emission_receipt", boom)
    script = des.write_deferred_script(tmp_path, {"ask_brief": "x"})
    assert script.is_file()
    assert not script.with_name(script.name + ".emitted.json").exists()


_CHAIN_ASK = "ask-20261116T074832-d9c25e"


def _chain_emit_prompt(carry_file: str, handoff: dict) -> str:
    """The prompt `_relayEmit` hands the chain-emit agent, captured by running the real chain-hop template under node."""
    import re
    import shutil
    import subprocess

    from coordinator_core.ops.dispatch_emit.nested_run_contract import CHAIN_HANDOFF_KEY

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    values = des._chain_follow_values(carry_file)
    values["__RUN_SCRIPT_SUFFIX__"] = json.dumps(".workflow.mjs")
    chain_js = re.sub("|".join(values), lambda m: values[m.group(0)], des._EMIT_RELAY_JS + des._CHAIN_FOLLOW_JS)
    code = (
        "const REPO_ROOT = '/r';\n"
        "const RUN_SCRIPT_SUFFIX = '.workflow.mjs';\n"
        f"const ASK_RUN_ID = {json.dumps(_CHAIN_ASK)};\n"
        f"const ASK_SCRIPT_PATH = {json.dumps('scratch/warp/' + _CHAIN_ASK + '.workflow.mjs')};\n"
        f"const first = {{ ok: true, result: {{ {json.dumps(CHAIN_HANDOFF_KEY)}: {json.dumps(handoff)} }} }};\n"
        "const prompts = [];\n"
        "const _normPath = (p) => p;\n"
        "const _startLoop = async () => ({ ok: true, result: { done: true } });\n"
        "const agent = async (p) => { prompts.push(p); return { path: 'scratch/warp/warp-x-20261116T080000-abcdef.workflow.mjs', run_id: 'warp-x-20261116T080000-abcdef', fire_args: {} }; };\n"
        "(async () => {\n" + chain_js + "\n})().then(() => console.log(JSON.stringify(prompts)));\n"
    )
    out = subprocess.run([node, "-e", code], capture_output=True, text=True, timeout=30,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)[0]


@pytest.mark.parametrize("carry,handoff", [
    ("", {"ask_brief": "it's é"}),
    ("/c/carry.json", {"ask": True, "value_class": "corpus", "note": "it's é"}),
    ("/c/carry.json", {"ask": True, "sizing_path": "state/sizings/x.yaml", "chain_parent": _CHAIN_ASK, "note": "it's é"}),
])
def test_the_chain_emit_relay_command_is_one_line_without_a_heredoc_and_the_json_arg_round_trips(carry, handoff) -> None:
    """A heredoc is a PowerShell ParserError; the relay command is one line whose single-quoted JSON argument holds no quote."""
    import re

    prompt = _chain_emit_prompt(carry, handoff)
    assert "<<" not in prompt and "CHAIN_PARAMS_JSON" not in prompt and "heredoc" not in prompt
    arg = re.search(r" '(\{[^\n]*\})'(?: \| |\n)", prompt).group(1)
    assert "'" not in arg and arg.isascii()
    assert "it's é" in json.loads(arg).values()


def test_the_chain_emit_relay_names_the_carry_by_reference_and_pipes_nothing(tmp_path: Path) -> None:
    """The brief rides as a `_chain_carry` reference in the emit argument; no client-side merge and no stdin pipe."""
    import re

    carry = tmp_path / "carry.json"
    carry.write_text(json.dumps({"em_context_digest": "d" * 8, "launcher_child": True, "warp_home": str(tmp_path)}), encoding="utf-8")
    prompt = _chain_emit_prompt(str(carry), {"ask": True, "value_class": "corpus"})
    assert "python" not in prompt and " | " not in prompt
    arg = json.loads(re.search(r" '(\{[^\n]*\})'(?: \| |\n)", prompt).group(1))
    assert arg["value_class"] == "corpus"
    assert arg["_chain_carry"]["id"] == str(carry) and arg["_chain_carry"]["owner"]
    assert "em_context_digest" not in arg and "warp_home" not in arg


def _fold(result: dict, leg: str = "leg-x") -> object:
    import subprocess

    program = des.NESTED_HALT_JS + f"\nconsole.log(JSON.stringify(_nestedHalt(JSON.parse(process.argv[1]), {json.dumps(leg)})));\n"
    out = subprocess.run(["node", "-e", program, json.dumps(result)], capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


@pytest.mark.parametrize("leg", ["emit", "chain-emit"])
def test_an_emit_reply_naming_its_script_is_not_a_halt_though_the_relay_reports_committed_false(leg) -> None:
    # 2026-12-08: every relayed emit reported committed:false at exit 0, so successful emits halted nested_refused.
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


_REVERIFY_RUN = "ask-r1"
_REVERIFY_PATH = f"/r/scratch/warp/{_REVERIFY_RUN}.workflow.mjs"


def _reverify(replies: list) -> dict:
    """Run the deferred emit's verify-and-fail block in node with an `agent` relay that answers `replies` in order
    (the last repeats); returns {result, calls}."""
    import re
    import shutil
    import subprocess

    from coordinator_core.ops.dispatch_emit.fan_launcher import _EMIT_OP, _invoke_command

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    block = des._EMIT_RELAY_JS + des._RECEIPT_PATH_JS
    _, tail = des._DEFERRED_JS.split("const EMIT_PROMPT", 1)
    body = "const EMIT_PROMPT" + tail.split("__START__", 1)[0]
    values = {"__AUTHORITY__": json.dumps("AUTH"), "__INVOKE__": json.dumps(_invoke_command()), "__EMIT_OP__": json.dumps(_EMIT_OP)}
    script = re.sub("|".join(values), lambda m: values[m.group(0)], block + "const PARAMS_FILE = '/r/p.json';\n" + body)
    stamped = [{**r, "relay_argv": {"verdict": "MATCH", "params_file": "/r/p.json"}} for r in replies]
    code = (
        "const REPO_ROOT = '/r';\n"
        f"const REPLIES = {json.dumps(stamped)};\n"
        "let calls = 0;\n"
        "const agent = async () => REPLIES[Math.min(calls++, REPLIES.length - 1)];\n"
        "(async () => {\n" + script + "\nreturn { reached: true };\n})().then((result) => console.log(JSON.stringify({ result, calls })));\n"
    )
    out = subprocess.run([node, "-e", code], capture_output=True, text=True, timeout=30,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def _named(verdict: dict | None = None) -> dict:
    reply = {"path": _REVERIFY_PATH, "run_id": _REVERIFY_RUN, "fire_args": {}}
    return {**reply, "receipt_verdict": verdict} if verdict is not None else reply


def test_a_reply_with_no_verdict_is_re_verified_once_and_a_match_starts_the_script() -> None:
    out = _reverify([_named(), _named(_match(_REVERIFY_PATH))])
    assert out["result"] == {"reached": True}
    assert out["calls"] == 2


def test_a_reply_with_no_verdict_twice_keeps_the_no_verdict_error_after_one_re_verify() -> None:
    out = _reverify([_named()])
    assert out["calls"] == 2
    assert out["result"]["status"] == "minted_not_started"
    assert "no receipt_verdict on the emit reply" in out["result"]["error"]


def test_a_non_match_re_verify_reports_its_own_verdict() -> None:
    mismatch = {"path": _REVERIFY_PATH, "sha256": "cd" * 32, "verdict": "MISMATCH", "detail": "receipt sha256 differs"}
    out = _reverify([_named(), _named(mismatch)])
    assert out["calls"] == 2
    assert out["result"]["status"] == "minted_not_started"
    assert "MISMATCH receipt sha256 differs" in out["result"]["error"]


def test_a_reply_carrying_a_non_match_verdict_is_not_re_verified() -> None:
    mismatch = {"path": _REVERIFY_PATH, "sha256": "cd" * 32, "verdict": "MISMATCH", "detail": "x"}
    out = _reverify([_named(mismatch), _named(_match(_REVERIFY_PATH))])
    assert out["calls"] == 1
    assert out["result"]["status"] == "minted_not_started" and "MISMATCH" in out["result"]["error"]


def test_a_re_verify_match_for_another_path_is_refused() -> None:
    out = _reverify([_named(), _named(_match("/r/scratch/warp/other.workflow.mjs"))])
    assert out["calls"] == 2
    assert out["result"]["status"] == "minted_not_started" and "not this path" in out["result"]["error"]
