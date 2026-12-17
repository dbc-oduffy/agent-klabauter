"""A relay whose agent alters the params-file path or the chain-emit JSON is refused as relay-argv-mismatch, not run.

Run: python -m pytest coordinator_core/ops/dispatch_emit/tests/test_relay_argv_mismatch_refused.py -q
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import deferred_emit_script as des
from coordinator_core.ops.dispatch_emit import relay_argv
from coordinator_core.ops.dispatch_emit.nested_run_contract import CHAIN_HANDOFF_KEY

_REPO = Path(__file__).resolve().parents[4]
_ASK = "ask-20261114T192247-8a366b"
_ASK_PATH = f"/r/scratch/warp/{_ASK}.workflow.mjs"

_ENGINE_STANDIN = '''
import json, sys
from pathlib import Path
from coordinator_core.ops.dispatch_emit import relay_argv

mode, arg, cwd, ran = sys.argv[1:5]


def refused(message, code=1):
    print(json.dumps({"path": "", "run_id": "", "fire_args": {}, "error": message, "exit_code": code}))


def matched(stamp):
    Path(ran).write_text("ran", encoding="utf-8")
    print(json.dumps({"path": "/r/scratch/warp/fresh-run.workflow.mjs", "run_id": "fresh-run", "fire_args": {}, "relay_argv": stamp}))


if mode == "file":
    if not Path(arg).exists():
        from coordinator_core.invoke.__main__ import _dispatch_argv
        _, stderr, code = _dispatch_argv(["dispatch.emit", "--params-file", arg], cwd, allow_warm=False)
        refused(json.loads(stderr.strip())["error"]["message"], code)
    else:
        params = json.loads(Path(arg).read_text(encoding="utf-8"))
        bad = relay_argv.verify(params, arg, cwd)
        if bad:
            refused(bad)
        else:
            matched({"verdict": "MATCH", "params_file": arg, "params_sha256": relay_argv.canonical_sha256(params)})
else:
    params = json.loads(arg)
    bad = relay_argv.verify(params, None, cwd)
    if bad:
        refused(bad)
    else:
        matched({"verdict": "MATCH", "params_sha256": relay_argv.canonical_sha256(params)})
'''

_STUB_PRELUDE = r"""const { spawnSync } = require('child_process');
const fs = require('fs');
const MODE = process.env.RELAY_MODE;
const calls = [];
function _engine(mode, arg) {
  const r = spawnSync(process.env.RELAY_PY, [process.env.RELAY_HELPER, mode, arg, process.env.RELAY_CWD, process.env.RELAY_RAN], {
    encoding: 'utf8', env: { ...process.env, PYTHONPATH: process.env.RELAY_REPO },
  });
  if (r.status !== 0) throw new Error('engine stand-in failed: ' + r.stderr);
  return JSON.parse(r.stdout);
}
"""


def _node() -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    return node


def _run(code: str, tmp_path: Path, mode: str) -> dict:
    helper = tmp_path / "engine_standin.py"
    helper.write_text(_ENGINE_STANDIN, encoding="utf-8")
    ran = tmp_path / "engine-ran.marker"
    env = {
        **os.environ, "RELAY_MODE": mode, "RELAY_PY": sys.executable, "RELAY_HELPER": str(helper),
        "RELAY_CWD": str(tmp_path), "RELAY_REPO": str(_REPO), "RELAY_RAN": str(ran),
    }
    out = subprocess.run([_node(), "-e", code], capture_output=True, text=True, timeout=60, env=env,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    result = json.loads(out.stdout)
    result["ran"] = ran.exists()
    return result


def _run_deferred(tmp_path: Path, mode: str) -> tuple[dict, str]:
    root = tmp_path / "agent-klabauter"
    root.mkdir()
    script = des.write_deferred_script(root, {"ask": "build it"})
    body = script.read_text(encoding="utf-8").replace("export const meta", "const meta", 1)
    params_file = json.loads(re.search(r"^const PARAMS_FILE = (.*);$", body, re.M)[1])
    stub = (
        _STUB_PRELUDE
        + "const agent = async (prompt) => {\n"
        "  const m = /--params-file \"([^\"]+)\"/.exec(prompt);\n"
        "  let p = m[1];\n"
        "  calls.push(p);\n"
        "  if (MODE === 'no-stamp') return { path: '/r/scratch/warp/fresh-run.workflow.mjs', run_id: 'fresh-run', fire_args: {} };\n"
        "  if (MODE === 'bad-stamp') return { path: '/r/scratch/warp/fresh-run.workflow.mjs', run_id: 'fresh-run', fire_args: {}, relay_argv: { verdict: 'MATCH', params_file: p.replace('agent-klabauter', 'makina') } };\n"
        "  if (MODE === 'typo') p = p.replace('agent-klabauter', 'makina');\n"
        "  if (MODE === 'twin') { const q = p.replace('.json', '-copy.json'); fs.copyFileSync(p, q); p = q; }\n"
        "  return _engine('file', p);\n"
        "};\n"
    )
    code = stub + "(async () => {\n" + body + "\n})().then((result) => console.log(JSON.stringify({ result, calls })));\n"
    return _run(code, tmp_path, mode), params_file


def test_the_rendered_params_file_describes_its_own_path_and_hash(tmp_path: Path) -> None:
    script = des.write_deferred_script(tmp_path, {"ask": "build it"})
    params_file = json.loads(re.search(r"^const PARAMS_FILE = (.*);$", script.read_text(), re.M)[1])
    written = json.loads(Path(params_file).read_text(encoding="utf-8"))
    assert written["_relay_expect"]["params_file"] == params_file
    assert written["_relay_expect"]["params_sha256"] == relay_argv.canonical_sha256(written)
    assert relay_argv.verify(written, params_file, tmp_path) is None


def test_an_untouched_relay_is_not_refused_and_the_engine_ran(tmp_path: Path) -> None:
    out, _ = _run_deferred(tmp_path, "same")
    assert out["ran"] is True
    assert out["result"]["status"] != "relay-argv-mismatch"


def test_a_retyped_params_file_root_is_refused_not_run_and_names_both_paths(tmp_path: Path) -> None:
    out, params_file = _run_deferred(tmp_path, "typo")
    result = out["result"]
    assert result["status"] == "relay-argv-mismatch"
    assert result["halted_by"]["halted"] == result["error"]
    assert params_file in result["error"]
    assert params_file.replace("agent-klabauter", "makina", 1) in result["error"]
    assert out["ran"] is False
    assert len(out["calls"]) == 1


def test_a_params_file_copied_to_another_existing_path_is_refused_not_run(tmp_path: Path) -> None:
    out, params_file = _run_deferred(tmp_path, "twin")
    result = out["result"]
    assert result["status"] == "relay-argv-mismatch"
    assert params_file in result["error"] and "-copy.json" in result["error"]
    assert out["ran"] is False
    assert len(out["calls"]) == 1


@pytest.mark.parametrize("mode,sends", [("no-stamp", 2), ("bad-stamp", 1)])
def test_a_success_reply_without_a_matching_stamp_is_refused(tmp_path: Path, mode: str, sends: int) -> None:
    out, params_file = _run_deferred(tmp_path, mode)
    assert out["result"]["status"] == "relay-argv-mismatch"
    assert params_file in out["result"]["error"]
    assert len(out["calls"]) == sends


def test_a_refused_success_reply_names_the_child_it_tried_to_release(tmp_path: Path) -> None:
    out, _ = _run_deferred(tmp_path, "bad-stamp")
    assert out["result"]["status"] == "relay-argv-mismatch"
    assert out["result"]["released_child"]["run_id"] == "fresh-run"
    assert out["result"]["released_child"]["released"] is False


def _chain_vector() -> dict:
    return {
        "ask_brief": "café “quoted” \U0001f600 del\x7f and 'tick'",
        "nested": {"b": [1, 2.5, {"z": None, "a": True}], "a": "x\ny"},
        "10": 1, "2": 2, "é": "k",
        "n": -3, "f": 0.125,
    }


def _run_chain(tmp_path: Path, mode: str) -> dict:
    values = des._chain_follow_values()
    values["__RUN_SCRIPT_SUFFIX__"] = json.dumps(".workflow.mjs")
    chain_js = re.sub("|".join(values), lambda m: values[m.group(0)], des._EMIT_RELAY_JS + des._CHAIN_FOLLOW_JS)
    first = {"ok": True, "result": {CHAIN_HANDOFF_KEY: _chain_vector()}}
    stub = (
        _STUB_PRELUDE
        + "const prompts = [];\n"
        "const agent = async (prompt) => {\n"
        "  prompts.push(prompt);\n"
        "  const prefix = \"dispatch.emit '\";\n"
        "  const line = prompt.split('\\n').find((l) => l.indexOf(prefix) !== -1);\n"
        "  let arg = line.slice(line.indexOf(prefix) + prefix.length, line.lastIndexOf(\"'\"));\n"
        "  if (MODE === 'altered') arg = arg.replace('tick', 'tock');\n"
        "  return _engine('chain', arg);\n"
        "};\n"
    )
    code = (
        "const RUN_SCRIPT_SUFFIX = '.workflow.mjs';\n"
        f"const ASK_RUN_ID = {json.dumps(_ASK)};\n"
        f"const ASK_SCRIPT_PATH = {json.dumps(_ASK_PATH)};\n"
        f"const first = {json.dumps(first)};\n"
        "const started = [];\n"
        "const _normPath = (p) => p;\n"
        "const _startLoop = async (p) => { started.push(p); return { ok: true, result: { done: true } }; };\n"
        + stub
        + "(async () => {\n" + chain_js + "\n})().then((result) => console.log(JSON.stringify({ result, started, prompts })));\n"
    )
    return _run(code, tmp_path, mode)


def test_the_chain_emit_inline_json_carries_the_hash_the_engine_recomputes(tmp_path: Path) -> None:
    out = _run_chain(tmp_path, "same")
    assert out["ran"] is True, out["result"]
    assert out["started"] == ["/r/scratch/warp/fresh-run.workflow.mjs"]
    assert out["result"].get("status") != "relay-argv-mismatch"


def test_an_altered_chain_emit_json_is_refused_not_run(tmp_path: Path) -> None:
    out = _run_chain(tmp_path, "altered")
    assert out["result"]["status"] == "relay-argv-mismatch"
    assert "params_sha256" in out["result"]["error"]
    assert out["result"]["halted_by"]["halted"] == out["result"]["error"]
    assert out["ran"] is False
    assert out["started"] == []
    assert len(out["prompts"]) == 1


def _emit_prompt_text(body: str) -> str:
    return re.search(r"^const EMIT_PROMPT = .*?;$", body, re.M | re.S)[0]


def test_the_deferred_emit_prompt_and_its_recheck_resend_name_relay_argv(tmp_path: Path) -> None:
    root = tmp_path / "agent-klabauter"
    root.mkdir()
    body = des.write_deferred_script(root, {"ask": "build it"}).read_text(encoding="utf-8")
    prompt = _emit_prompt_text(body)
    assert "relay_argv" in prompt
    assert re.search(r"RESEND_FRAMING \+ EMIT_PROMPT", body)


def test_the_chain_emit_prompt_names_relay_argv(tmp_path: Path) -> None:
    out = _run_chain(tmp_path, "same")
    (prompt,) = out["prompts"]
    assert "relay_argv" in prompt


def test_a_reply_with_receipt_verdict_match_but_no_relay_argv_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "agent-klabauter"
    root.mkdir()
    body = des.write_deferred_script(root, {"ask": "build it"}).read_text(encoding="utf-8").replace("export const meta", "const meta", 1)
    code = (
        _STUB_PRELUDE
        + "const agent = async () => ({ path: '/r/scratch/warp/fresh-run.workflow.mjs', run_id: 'fresh-run', fire_args: {}, receipt_verdict: { verdict: 'MATCH', sha256: 'abc' } });\n"
        "(async () => {\n" + body + "\n})().then((result) => console.log(JSON.stringify({ result, calls })));\n"
    )
    out = _run(code, tmp_path, "receipt-only")
    assert out["result"]["status"] == "relay-argv-mismatch"
    assert "no engine relay_argv MATCH stamp" in out["result"]["error"]


def test_a_headless_engine_op_reads_a_params_file_without_the_relay_expect_block(tmp_path: Path) -> None:
    root = tmp_path / "agent-klabauter"
    root.mkdir()
    script = des.write_deferred_script(root, {"ask": "build it"})
    body = script.read_text(encoding="utf-8").replace("export const meta", "const meta", 1)
    relay_file = json.loads(re.search(r"^const PARAMS_FILE = (.*);$", body, re.M)[1])
    code = (
        _STUB_PRELUDE
        + "const engineOp = async (op, p) => {\n"
        "  calls.push(p.paramsFile);\n"
        "  return { path: '', run_id: '', fire_args: {}, error: 'stop here', exit_code: 1 };\n"
        "};\n"
        "(async () => {\n" + body + "\n})().then((result) => console.log(JSON.stringify({ result, calls })));\n"
    )
    out = _run(code, tmp_path, "headless")
    (read_file,) = out["calls"]
    assert read_file != relay_file
    headless = json.loads(Path(read_file).read_text(encoding="utf-8"))
    assert relay_argv.EXPECT_KEY not in headless
    assert headless["ask"] == "build it"
    assert relay_argv.EXPECT_KEY in json.loads(Path(relay_file).read_text(encoding="utf-8"))
    assert out["result"]["status"] == "emit_refused"
