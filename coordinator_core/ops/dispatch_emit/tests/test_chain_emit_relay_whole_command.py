"""The chain-emit relay prompt keeps its whole `dispatch.emit` command after literal staging, and a
hand-off carrying `emit_error` never sends it to `dispatch.emit`.

Run: python -m pytest coordinator_core/ops/dispatch_emit/tests/test_chain_emit_relay_whole_command.py -q
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ipc import _REGISTRY
from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit import deferred_emit_script as des
from coordinator_core.ops.dispatch_emit import op
from coordinator_core.ops.dispatch_emit.ask_staged_prompts import stage
from coordinator_core.ops.dispatch_emit.fan_launcher import _invoke_command
from coordinator_core.ops.dispatch_emit.nested_run_contract import CHAIN_HANDOFF_KEY
from coordinator_core.ops.dispatch_emit.tests import test_ask_ledger_seed, test_cli_research_route
from coordinator_core.ops.dispatch_emit.tests.test_ask_ledger_seed import repo as ask_repo  # noqa: F401
from coordinator_core.ops.sizing_intake_contract import EM_CONTEXT_MARKER, em_context_digest

_RUN = "run-1"
_ASK = "ask-20261114T192247-8a366b"
_ASK_PATH = f"/r/scratch/warp/{_ASK}.workflow.mjs"
_HEAD = "A large static head sentence the relay must follow. " * 30


def _node() -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    return node


def _run_node(code: str) -> str:
    out = subprocess.run([_node(), "-e", code], capture_output=True, text=True, timeout=30,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    return out.stdout


def _staged_call(sink: dict[str, str]) -> str:
    token = ask_compose._ACTIVE_STAGER.set(lambda name, text: stage(name, text, sink, record_dir="rec"))
    try:
        return ask_compose._chain_emit_agent_call(
            sizing_js="_sizingRel", head=_HEAD, anchor="anchor line", run_id=_RUN,
        )
    finally:
        ask_compose._ACTIVE_STAGER.reset(token)


def test_the_relay_prompt_keeps_the_command_head_params_and_tail_after_staging():
    sink: dict[str, str] = {}
    call = _staged_call(sink)
    assert sink, "the large head run must still be staged"
    assert all("dispatch.emit" not in text for text in sink.values())
    assert "dispatch.emit '\" + JSON.stringify(" in call
    assert "Read rec/prompts/chain-emit.md in full and follow it" in call
    assert "\"'` once. " in call
    assert "Return path and run_id from its JSON reply verbatim" in call
    (staged,) = sink.values()
    assert staged.startswith(_HEAD) and "anchor line" in staged


def test_the_relay_receives_the_complete_command_when_the_prompt_is_evaluated():
    sink: dict[str, str] = {}
    call = _staged_call(sink)
    code = (
        "const _sizingRel = 'plans/x.md', _SESSION_ID = 's', REPO_ROOT = '/r', _runId = 'r1', _crossRepoApproved = false;\n"
        "const agent = async (prompt) => { console.log(JSON.stringify(prompt)); return {}; };\n"
        f"(async () => {{ await {call}; }})();\n"
    )
    prompt = json.loads(_run_node(code))
    assert re.search(r"coordinator-invoke\" dispatch\.emit '\{.*\}'` once\. .*Return path and run_id", prompt, re.S), prompt


def _drive_hop(handoff: dict, carry_id: str = "", root: str = "/r") -> dict:
    values = des._chain_follow_values(carry_id)
    values["__RUN_SCRIPT_SUFFIX__"] = json.dumps(".workflow.mjs")
    chain_js = des._EMIT_RELAY_JS + des._CHAIN_FOLLOW_JS
    chain_js = re.sub("|".join(values), lambda m: values[m.group(0)], chain_js)
    code = (
        "const RUN_SCRIPT_SUFFIX = '.workflow.mjs';\n"
        f"const REPO_ROOT = {json.dumps(root)};\n"
        f"const ASK_RUN_ID = {json.dumps(_ASK)};\n"
        f"const ASK_SCRIPT_PATH = {json.dumps(_ASK_PATH)};\n"
        f"const first = {{ ok: true, result: {{ {json.dumps(CHAIN_HANDOFF_KEY)}: {json.dumps(handoff)} }} }};\n"
        "const prompts = [];\n"
        "const _normPath = (p) => p;\n"
        "const _startLoop = async (p) => ({ ok: true, result: { done: true } });\n"
        "const agent = async (prompt) => { prompts.push(prompt); return { path: '', run_id: '', fire_args: {}, error: 'x' }; };\n"
        "(async () => {\n" + chain_js + "\n})().then((result) => console.log(JSON.stringify({ result, prompts })));\n"
    )
    return json.loads(_run_node(code))


def test_a_hand_off_carrying_emit_error_never_sends_it_to_dispatch_emit():
    out = _drive_hop({"ask_brief": "x", "emit_error": "the gate agent returned no emit reply for the chained run"})
    assert len(out["prompts"]) == 1
    assert "emit_error" not in out["prompts"][0]
    assert '"ask_brief":"x"' in out["prompts"][0]
    assert out["result"]["status"] == "failed"


def test_a_hand_off_without_emit_error_still_sends_its_params():
    out = _drive_hop({"ask_brief": "x"})
    assert '"ask_brief":"x"' in out["prompts"][0]


def _relay_params(out: dict) -> dict:
    (prompt,) = out["prompts"]
    command = prompt.splitlines()[1]
    prefix = f"{_invoke_command()} dispatch.emit '"
    assert command.startswith(prefix) and command.endswith("'"), command
    params = json.loads(command[len(prefix):-1])
    assert re.fullmatch(r"[0-9a-f]{64}", params.pop("_relay_expect")["params_sha256"])
    return params


@pytest.mark.parametrize("run_json", [False, True])
@pytest.mark.parametrize("headless_runner", [False, True])
def test_deferred_carry_relay_prepares_params_in_dispatch_emit(tmp_path, monkeypatch, run_json, headless_runner):
    rdir = tmp_path / "state" / "warp" / _ASK
    rdir.mkdir(parents=True)
    sizing_rel = "state/sizings/canonical.yaml"
    if run_json:
        (rdir / "run.json").write_text(json.dumps({"sizing_rel": sizing_rel}), encoding="utf-8")
    brief = "EM context with 'quotes', é and\nnewlines" * (1 if run_json else 8)
    digest = "a1" * 32
    script = des.write_deferred_script(tmp_path, {
        "ask": "build it", "ask_brief": brief, "em_context_digest": digest, "session_id": "owner",
        "headless_runner": headless_runner,
    })
    params_file = json.loads(re.search(r"^const PARAMS_FILE = (.*);$", script.read_text(), re.M)[1])
    initial = json.loads(Path(params_file).read_text(encoding="utf-8"))
    assert initial.pop("_relay_expect")["params_file"] == params_file
    calls = []

    def emit_body(params, *args, **kwargs):
        calls.append(params)
        return {"ok": True, "path": str(tmp_path / f"{_ASK}.workflow.mjs"), "run_id": _ASK}

    monkeypatch.setattr(op, "_dispatch_emit_body", emit_body)
    assert op._dispatch_emit(initial)["ok"] is True
    handoff = {"ask": True, "ask_brief": "stale", "session_id": "stale", "launcher_child": False,
               "chain_parent": _ASK, "name": "it's é"}
    if run_json:
        handoff["sizing_path"] = "stale.yaml"
    carry_id = script.name.removesuffix(".workflow.mjs")
    carry_path = rdir / f"{carry_id}.carry.json"
    carry = json.loads(carry_path.read_text(encoding="utf-8"))
    carry_path.write_text(json.dumps({**carry, "warp_home": "retired"}), encoding="utf-8")
    out = _drive_hop(handoff, carry_id, str(tmp_path))
    params = _relay_params(out)
    assert digest not in out["prompts"][0]
    assert op._dispatch_emit(params)["ok"] is True
    emitted = calls[-1]
    assert (emitted.get("headless_runner") is True) is headless_runner
    assert emitted["em_context_digest"] == digest
    assert emitted["session_id"] == "owner" and emitted["launcher_child"] is True
    assert emitted["target_root"] == tmp_path.as_posix()
    assert emitted["chain_parent"] == _ASK
    assert emitted["name"] == "it's é"
    assert not {"warp_home", "_chain_carry", "_bind_chain_carry"} & emitted.keys()
    if run_json:
        assert emitted["ask_brief"] == brief
        assert emitted["sizing_path"] == sizing_rel
    else:
        assert (tmp_path / emitted["ask_brief_file"]).read_bytes() == brief.encode("utf-8")
        assert "ask_brief" not in emitted
        assert "sizing_path" not in emitted

    for ref in ("../untrusted", "defer-ffffffffffff"):
        bad = {**params, "_chain_carry": {**params["_chain_carry"], "id": ref}}
        assert "chain carry" in op._dispatch_emit(bad)["error"]
    bad = {**params, "_chain_carry": {**params["_chain_carry"], "owner": "different-run"}}
    assert "chain carry" in op._dispatch_emit(bad)["error"]
    assert "is not accepted" in op._dispatch_emit({**params, "warp_home": "caller-supplied"})["error"]
    assert len(calls) == 2
    if run_json:
        child = rdir.parent / "child-run"
        child.mkdir()
        child_record = child / "run.json"
        child_record.write_text(json.dumps({"sizing_rel": sizing_rel}), encoding="utf-8")
        child_params = {**params, "_chain_carry": {**params["_chain_carry"], "run_json_parent": child.name}}
        assert "chain carry" in op._dispatch_emit(child_params)["error"]
        assert len(calls) == 2
        child_record.write_text(json.dumps({"sizing_rel": sizing_rel, "chain_parent": _ASK}), encoding="utf-8")
        assert op._dispatch_emit(child_params)["ok"] is True
        assert calls[-1]["chain_parent"] == child.name


def test_no_carry_relay_sends_only_the_handoff_and_launcher_flag():
    assert _relay_params(_drive_hop({"ask_brief": "it's é"})) == {
        "ask_brief": "it's é", "launcher_child": True,
    }


def _run_deferred_relay(script, initial, handoff, chained):
    body = script.read_text(encoding="utf-8").replace("export const meta", "const meta", 1)
    code = (
        f"const replies = {json.dumps([initial, chained])};\n"
        f"const handoff = {json.dumps({CHAIN_HANDOFF_KEY: handoff})};\n"
        "const prompts = [], starts = [];\n"
        "const agent = async (prompt, opts) => { prompts.push([opts.label, prompt]); return replies.shift(); };\n"
        "const workflow = async ({ scriptPath }) => { starts.push(scriptPath); "
        "return starts.length === 1 ? handoff : { started: true }; };\n"
        "(async () => {\n" + body + "\n})().then((result) => console.log(JSON.stringify({ result, prompts, starts })));\n"
    )
    return json.loads(_run_node(code))


@pytest.mark.parametrize("research", [True, False], ids=["research-carry", "run-json-carry"])
def test_deferred_relay_starts_the_script_written_by_the_registered_emit(ask_repo, monkeypatch, research):
    if research:
        monkeypatch.setattr(op, "_pipeline_content_root", lambda: test_cli_research_route._FIXTURE)
        sizing = test_cli_research_route._write_sizing(
            ask_repo, "--research-class", "corpus", "--research-source", "web",
        )
    else:
        test_ask_ledger_seed._put(ask_repo)
        sizing = test_ask_ledger_seed.REL
    context = "Keep é and 'quotes' intact.\n" * (10 if research else 1)
    brief = EM_CONTEXT_MARKER + context
    digest = em_context_digest(context)
    owner = "11111111-2222-3333-4444-555555555555"
    parent_params = {"ask": "build it", "ask_brief": brief, "em_context_digest": digest, "session_id": owner}
    if not research:
        parent_params.update(ask=True, sizing_path=sizing)
    script = des.write_deferred_script(ask_repo, parent_params)
    params_path = Path(json.loads(re.search(r"^const PARAMS_FILE = (.*);$", script.read_text(), re.M)[1]))
    emit = _REGISTRY["dispatch.emit"]
    written = json.loads(params_path.read_text(encoding="utf-8"))
    written.pop("_relay_expect")
    initial = {**emit(written), "relay_argv": {"verdict": "MATCH", "params_file": str(params_path)}}
    assert initial["ok"], initial
    assert initial["receipt_verdict"]["verdict"] == "MATCH"
    handoff = {"chain_parent": initial["run_id"], "session_id": "stale", "target_root": "/stale"}
    if research:
        handoff["from_sizing"] = sizing
    else:
        handoff.update(ask=True, sizing_path="stale.yaml", ask_brief="stale")
    refused = {"path": "", "run_id": "", "fire_args": {}, "error": "capture command"}
    captured = _run_deferred_relay(script, initial, handoff, refused)
    [(first_label, _), (chain_label, prompt)] = captured["prompts"]
    assert (first_label, chain_label) == ("deferred-emit", "chain-emit")
    assert digest not in prompt and context not in prompt
    params = _relay_params({"prompts": [prompt]})
    assert ("run_json_parent" in params["_chain_carry"]) is not research
    chained = emit(params)
    assert chained["ok"], chained
    assert chained["run_id"] != initial["run_id"]
    assert chained["receipt_verdict"]["verdict"] == "MATCH"
    assert chained["fire_args"]["repoRoot"] == ask_repo.as_posix()
    receipt = json.loads(Path(chained["receipt"]).read_text(encoding="utf-8"))
    if research:
        assert receipt["tier"] == "corpus"
    else:
        assert receipt["sizing_path"] == sizing
        assert receipt["em_brief"] == json.loads(Path(initial["receipt"]).read_text(encoding="utf-8"))["em_brief"]
    from coordinator_core.ops.dispatch_emit import relay_argv
    stamped = {**chained, "relay_argv": {"verdict": "MATCH", "params_sha256": relay_argv.canonical_sha256(params)}}
    started = _run_deferred_relay(script, initial, handoff, stamped)
    assert started["prompts"] == captured["prompts"]
    assert started["starts"] == [Path(initial["path"]).as_posix(), Path(chained["path"]).as_posix()]
    assert started["result"] == {"started": True, "chained_from": initial["run_id"]}


def test_carry_cannot_be_opened_through_a_sibling_run_alias(tmp_path):
    owner = tmp_path / "state" / "warp" / _ASK
    owner.mkdir(parents=True)
    carry_id = "defer-0123456789ab"
    (owner / f"{carry_id}.carry.json").write_text('{"launcher_child": true}', encoding="utf-8")
    alias = owner.with_name("unbound-run")
    try:
        alias.symlink_to(owner, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory symlinks unavailable: {exc}")
    reply = _REGISTRY["dispatch.emit"]({
        "target_root": str(tmp_path), "_chain_carry": {"id": carry_id, "owner": alias.name},
    })
    assert "carry is not bound to the owning run" in reply["error"]


def _minted_run(root, run_id="ask-20261114T192247-8a366b"):
    (root / ".git").mkdir(exist_ok=True)
    rdir = root / "state" / "warp" / run_id
    rdir.mkdir(parents=True)
    (rdir / "run-stage.json").write_text(json.dumps({"stage": "minted"}), encoding="utf-8")
    return run_id


@pytest.mark.parametrize("key", ["repo_root", "target_root"])
def test_abandon_run_resolves_the_caller_repo_from_repo_root_or_target_root(tmp_path, key):
    run_id = _minted_run(tmp_path)
    out = op._abandon_run({"abandon_run": run_id, key: str(tmp_path)}, None)
    assert out["abandoned"] is True


def test_abandon_run_without_any_root_still_refuses(tmp_path):
    with pytest.raises(ValueError, match="repo_root, target_root or a caller cwd"):
        op._abandon_run({"abandon_run": "ask-20261114T192247-8a366b"}, None)
