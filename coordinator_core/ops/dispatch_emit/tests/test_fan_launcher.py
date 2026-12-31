"""write_launcher: the lazy-emit launcher script and its emission receipt (textual, no JS runtime)."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import fan_launcher as fl
from coordinator_core.ops.dispatch_emit import terminal_commit_refusals
from coordinator_core.ops.dispatch_emit.emission_receipt import emission_receipt_path
from coordinator_core.ops.dispatch_emit.nested_run_contract import (
    CHAIN_HANDOFF_KEY,
    LAUNCHER_CHILD_EMIT_PARAM,
    STAGE_PENDING_KEY,
    STAGED_PART_TEXTS_ARG,
    staged_twin_rel,
)
from coordinator_core.ops.dispatch_emit.reply_sidecar import READ_STAGE_SIDECAR_JS, VERIFY_REPLY_JS
from coordinator_core.ops.dispatch_emit.tests._child_script_reads import assert_only_part_and_row_reads

pytestmark = pytest.mark.complete


def _children(*ids: str) -> list:
    return [
        fl.LaunchChild(
            run_id=i,
            sizing_rel=f"state/sizings/{i}.yaml",
            emit_params={"ask": True, "sizing_path": f"state/sizings/{i}.yaml", "reserved_run_id": i},
        )
        for i in ids
    ]


def _replies(*ids: str) -> list:
    return [
        {"path": f"scratch/warp/{i}.workflow.mjs", "run_id": i, "fire_args": {"repoRoot": "/r"}}
        for i in ids
    ]


def _write(tmp_path: Path, parent: str = "ask-parent", ids=("ask-r1", "ask-r2")) -> tuple:
    path = fl.write_launcher(tmp_path, parent, _children(*ids), "sess-1", _replies(*ids))
    return path, path.read_text(encoding="utf-8")


def _literal(script: str, name: str):
    line = next(ln for ln in script.splitlines() if ln.startswith(f"const {name} = "))
    return json.loads(line[len(f"const {name} = "):].rstrip(";"))


def test_meta_is_the_first_statement(tmp_path: Path) -> None:
    _, script = _write(tmp_path)
    assert script.startswith("export const meta = {")


def test_every_run_id_appears_once_in_children_and_the_replies_ride_in_order(tmp_path: Path) -> None:
    _, script = _write(tmp_path)
    for run_id in ("ask-r1", "ask-r2"):
        assert script.count(f'{{"run_id": {json.dumps(run_id)}, ') == 1
    assert _literal(script, "EMITTED") == _replies("ask-r1", "ask-r2")
    assert "emit_params" not in script and "ask_compose" not in script


def test_emitted_must_be_one_reply_per_child(tmp_path: Path) -> None:
    for bad in (_replies("ask-r1"), _replies("ask-r1", "ask-r2", "ask-r3")):
        with pytest.raises(ValueError, match="emitted replies"):
            fl.write_launcher(tmp_path, "ask-parent", _children("ask-r1", "ask-r2"), None, bad)
    assert not (tmp_path / fl.launcher_rel("ask-parent")).exists()


def test_emitted_is_required(tmp_path: Path) -> None:
    with pytest.raises(TypeError):
        fl.write_launcher(tmp_path, "ask-parent", _children("ask-r1"), None)


def test_the_run_token_never_reaches_the_script(tmp_path: Path) -> None:
    token = "ab" * 16
    reply = {"path": "scratch/warp/ask-r1.workflow.mjs", "run_id": "ask-r1", "fire_args": {"runToken": token, "repoRoot": "/r"}}
    path = fl.write_launcher(tmp_path, "ask-parent", _children("ask-r1"), None, [reply])
    script = path.read_text(encoding="utf-8")
    assert token not in script
    assert _literal(script, "EMITTED") == [dict(reply, fire_args={"repoRoot": "/r"})]
    assert reply["fire_args"]["runToken"] == token


def test_a_refused_emit_reply_rides_through_as_that_childs_entry(tmp_path: Path) -> None:
    failed = {"path": "", "run_id": "", "fire_args": {}, "error": "SizingFireRefused: not found"}
    path = fl.write_launcher(tmp_path, "ask-parent", _children("ask-r1", "ask-r2"), None, [failed, _replies("ask-r2")[0]])
    assert _literal(path.read_text(encoding="utf-8"), "EMITTED")[0] == failed


def test_zero_children_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no children"):
        fl.write_launcher(tmp_path, "ask-parent", [], None, [])
    assert not (tmp_path / fl.launcher_rel("ask-parent")).exists()


def test_duplicate_run_ids_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="duplicate run_id"):
        fl.write_launcher(tmp_path, "ask-parent", _children("ask-r1", "ask-r1"), None, _replies("ask-r1", "ask-r1"))


@pytest.mark.parametrize("parent", ["", "../escape", "a/b", "a\\b"])
def test_unsafe_parent_id_refused(tmp_path: Path, parent) -> None:
    with pytest.raises(ValueError, match="parent_id"):
        fl.write_launcher(tmp_path, parent, _children("ask-r1"), None, _replies("ask-r1"))


def test_repo_root_is_a_posix_literal(tmp_path: Path) -> None:
    _, script = _write(tmp_path)
    assert f"const REPO_ROOT = {json.dumps(tmp_path.as_posix())};" in script
    root_line = next(ln for ln in script.splitlines() if ln.startswith("const REPO_ROOT"))
    assert "\\" not in root_line


def test_no_run_token_literal_in_the_script(tmp_path: Path) -> None:
    _, script = _write(tmp_path)
    assert not re.search(r"(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])", script)


def test_every_start_passes_script_path_only(tmp_path: Path) -> None:
    _, script = _write(tmp_path)
    assert script.count("workflow({ scriptPath: scriptPath })") == 1
    assert script.count("workflow({ scriptPath: scriptPath }, { " + STAGED_PART_TEXTS_ARG + ": partTexts })") == 1
    assert assert_only_part_and_row_reads(script) == ["REPO_ROOT+'/'+ph.path"]
    assert re.findall(r"workflow\([^)]*\bargs\s*:", script) == []
    assert "launcherChild" not in script and "stagedManifest" not in script
    assert STAGE_PENDING_KEY in script


def test_children_run_under_parallel_with_isolated_failure(tmp_path: Path) -> None:
    _, script = _write(tmp_path)
    assert "await parallel(CHILDREN.map(" in script
    assert "_guardedChild(child, EMITTED[i])" in script
    assert "status: 'emit_refused'" in script  # a refused emit is that child's entry, never a throw


def test_no_emit_batch_leg_is_rendered(tmp_path: Path) -> None:
    _, script = _write(tmp_path)
    assert "_emitAll" not in script and "emit-batch" not in script and "BATCH_PARAMS_FILE" not in script
    assert "--params-file" not in script


def test_emit_leg_contract(tmp_path: Path) -> None:
    _, script = _write(tmp_path)
    assert "model: 'haiku'" in script
    assert "dispatch.emit" in script
    assert "label: 'abandon-batch'" in script
    assert "'general-purpose'" not in script
    assert "agentType: 'coordinator:op-relay'" in script
    assert "'path', 'run_id', 'fire_args'" in script or "required: ['path', 'run_id', 'fire_args']" in script
    assert "e.run_id !== child.run_id" in script
    assert "WARP_PREFIX" in script and "scratch/warp/" in script


def _refusal(script: str, child_id: str, reply: dict, sizing_rel: str = ""):
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    m = re.search(r"function _normEmitPath\(.*?\n\}\n\n.*?function _isOwnRedirect\(.*?\n\}\n\nfunction _emitRefusal\(child, e, chained\) \{.*?\n\}\n\nfunction _emitRefusalReason\(.*?\n\}\n", script, re.S)
    assert m
    prog = (
        "const WARP_PREFIX='/r/scratch/warp/';const RUN_SCRIPT_SUFFIX='.workflow.mjs';"
        + m.group(0)
        + f"console.log(JSON.stringify(_emitRefusal({{run_id:{json.dumps(child_id)},sizing_rel:{json.dumps(sizing_rel)}}},{json.dumps(reply)})));"
    )
    out = subprocess.run([node, "-e", prog], capture_output=True, text=True, check=True,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return _strip_reemit(json.loads(out.stdout), sizing_rel)


_REEMIT = '; correct the refusal and resubmit the original engine-ask'


def _strip_reemit(why, sizing_rel=""):
    if why is None:
        return None
    from coordinator_core.warp_fire import fire_command

    remedy = _REEMIT if not sizing_rel else '; correct the refusal and resubmit ' + fire_command(sizing_rel)
    assert why.endswith(remedy)
    assert "params_file" not in why
    return why[: -len(remedy)]


@pytest.mark.spawns_process
def test_failed_emit_surfaces_the_op_error_not_a_run_id_mismatch(tmp_path: Path) -> None:
    _, script = _write(tmp_path)
    assert "error: { type: 'string' }" in script
    failed = {"path": "", "run_id": "", "fire_args": {}, "error": "SizingFireRefused: sizing-object not found on disk"}
    got = _refusal(script, "ask-r1", failed)
    assert got == "emit failed: SizingFireRefused: sizing-object not found on disk"
    assert "run_id" not in got
    assert _refusal(script, "ask-r1", failed, "state/sizings/ask-r1.yaml") == got


@pytest.mark.spawns_process
def test_genuine_run_id_mismatch_still_refused(tmp_path: Path) -> None:
    _, script = _write(tmp_path)
    ok_shape = {"path": "/r/scratch/warp/x/s.js", "run_id": "ask-other", "fire_args": {}}
    assert _refusal(script, "ask-r1", ok_shape) == "emit reply run_id ask-other is not ask-r1"
    good = dict(ok_shape, run_id="ask-r1")
    assert _refusal(script, "ask-r1", good) is None


def _chain_refusal(script: str, child_id: str, reply: dict):
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    m = re.search(r"function _normEmitPath\(.*?\n\}\n\n.*?function _isOwnRedirect\(.*?\n\}\n\nfunction _emitRefusal\(child, e, chained\) \{.*?\n\}\n\nfunction _emitRefusalReason\(.*?\n\}\n", script, re.S)
    assert m
    prog = (
        "const WARP_PREFIX='/r/scratch/warp/';const RUN_SCRIPT_SUFFIX='.workflow.mjs';"
        + m.group(0)
        + f"console.log(JSON.stringify(_emitRefusal({{run_id:{json.dumps(child_id)},sizing_rel:''}},{json.dumps(reply)},true)));"
    )
    out = subprocess.run([node, "-e", prog], capture_output=True, text=True, check=True,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return json.loads(out.stdout)


@pytest.mark.spawns_process
def test_chain_emit_path_with_empty_run_id_is_a_named_refusal(tmp_path: Path) -> None:
    _, script = _write(tmp_path)
    base = {"run_id": "", "fire_args": {}}
    empty = dict(base, path="/r/scratch/warp/x/not-a-run-script.js")
    assert "yields an empty run id" in _chain_refusal(script, "ask-r1", empty)
    same = dict(base, path="/r/scratch/warp/ask-r1.workflow.mjs")
    assert "is not a fresh run id" in _chain_refusal(script, "ask-r1", same)
    fresh = dict(base, path="/r/scratch/warp/ask-r2.workflow.mjs", fire_args={})
    assert "run id" not in (_chain_refusal(script, "ask-r1", fresh) or "")


@pytest.mark.spawns_process
def test_doubled_separator_path_in_tree_accepted_outside_still_refused(tmp_path: Path) -> None:
    _, script = _write(tmp_path)
    base = {"run_id": "ask-r1", "fire_args": {}}
    doubled = dict(base, path="/r//scratch//warp//ask-r1.workflow.mjs")
    assert _refusal(script, "ask-r1", doubled) is None
    backslashes = dict(base, path="\\r\\\\scratch\\\\warp\\\\ask-r1.workflow.mjs")
    assert _refusal(script, "ask-r1", backslashes) is None
    outside = dict(base, path="/r//elsewhere//warp//ask-r1.workflow.mjs")
    assert _refusal(script, "ask-r1", outside) == "emit reply path /r/elsewhere/warp/ask-r1.workflow.mjs is outside /r/scratch/warp/"
    traversal = dict(base, path="/r//scratch//warp//..//x.mjs")
    assert _refusal(script, "ask-r1", traversal) == "emit reply path contains .."


@pytest.mark.spawns_process
def test_repo_relative_emit_path_resolves_under_the_root(tmp_path: Path) -> None:
    _, script = _write(tmp_path)
    base = {"run_id": "ask-r1", "fire_args": {}}
    assert _refusal(script, "ask-r1", dict(base, path="scratch/warp/ask-r1.workflow.mjs")) is None
    assert _refusal(script, "ask-r1", dict(base, path="scratch\\warp\\ask-r1.workflow.mjs")) is None
    assert _refusal(script, "ask-r1", dict(base, path="elsewhere/ask-r1.workflow.mjs")) == (
        "emit reply path /r/elsewhere/ask-r1.workflow.mjs is outside /r/scratch/warp/"
    )


def test_every_start_site_normalizes_the_emitted_path(tmp_path: Path) -> None:
    _, script = _write(tmp_path)
    assert script.count("_normEmitPath(emitted.path)") == 2
    assert "emitted.path.replace" not in script


@pytest.mark.spawns_process
def test_own_redirect_run_id_accepted_foreign_still_refused(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import OUTPUT_PATH_REDIRECT_KEY

    _, script = _write(tmp_path)
    redirect = {"from": "d/ask-r1.workflow.mjs", "to": "d/warp-new.workflow.mjs", "halted_run": "ask-r1"}
    reply = {"path": "/r/scratch/warp/x/s.js", "run_id": "warp-new", "fire_args": {}, OUTPUT_PATH_REDIRECT_KEY: redirect}
    assert _refusal(script, "ask-r1", reply) is None
    foreign = dict(reply, run_id="warp-other")
    assert _refusal(script, "ask-r1", foreign) == "emit reply run_id warp-other is not ask-r1"
    other_child = dict(reply, **{OUTPUT_PATH_REDIRECT_KEY: dict(redirect, halted_run="ask-r2")})
    assert _refusal(script, "ask-r1", other_child) == "emit reply run_id warp-new is not ask-r1"


@pytest.mark.spawns_process
def test_stale_record_recomposed_refire_id_accepted_foreign_still_refused(tmp_path: Path) -> None:
    _, script = _write(tmp_path)
    sizing = "state/sizings/2026-10-29-recomposed-refire-id-multi-ask-launcher-cec55b.yaml"
    stem = "2026-10-29-recomposed-refire-id-multi-ask-launcher-cec55b"
    reply = {"path": "/r/scratch/warp/x/s.js", "run_id": f"warp-{stem}-20261029T155740-428c62", "fire_args": {}}
    assert _refusal(script, "ask-20261029T132341-9572ec", reply, sizing) is None
    foreign = dict(reply, run_id="warp-2026-10-29-other-sizing-20261029T155740-428c62")
    assert _refusal(script, "ask-20261029T132341-9572ec", foreign, sizing) == (
        f"emit reply run_id {foreign['run_id']} is not ask-20261029T132341-9572ec"
    )
    malformed = dict(reply, run_id=f"warp-{stem}-x")
    assert _refusal(script, "ask-20261029T132341-9572ec", malformed, sizing).startswith("emit reply run_id")


@pytest.mark.spawns_process
def test_launcher_starts_the_redirected_run_id(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import OUTPUT_PATH_REDIRECT_KEY

    _, script = _write(tmp_path, ids=("ask-r1",))
    sha = "ab" * 32
    redirect = {"halted_run": "ask-r1", "to": "scratch/warp/warp-new.workflow.mjs"}
    result, calls, _ = _run_child_stage(
        script, sha, emit_extra={OUTPUT_PATH_REDIRECT_KEY: redirect}, emit_run_id="warp-new"
    )
    assert result["status"] == "ok"
    assert calls[1] == {"scriptPath": f"{tmp_path.as_posix()}/{staged_twin_rel('warp-new', sha)}"}


def test_chain_hop_renders_one_hop_on_the_one_start_site(tmp_path: Path) -> None:
    _, script = _write(tmp_path)
    assert f"result.{CHAIN_HANDOFF_KEY}" in script
    assert f"{LAUNCHER_CHILD_EMIT_PARAM}: true" in script
    assert "'chain-emit-'" in script and "+ child.run_id" in script
    assert "TWIN_MIDDLE + sha + TWIN_SUFFIX" in script and "TWIN_PREFIX + runId" not in script
    assert "the chained run returned a third hand-off" in script
    assert "const MAX_CHAIN_HOPS = 2;" in script
    assert "Workflow({name: " in script
    assert assert_only_part_and_row_reads(script) == ["REPO_ROOT+'/'+ph.path"]


def test_launcher_no_longer_reads_the_sidecar(tmp_path: Path) -> None:
    _, script = _write(tmp_path)
    assert READ_STAGE_SIDECAR_JS not in script and VERIFY_REPLY_JS not in script
    assert "_readStageSidecar" not in script and "_makeStageReader" not in script
    assert "legMemo" not in script
    assert "stage_pending repeated for a handle already supplied" in script


def _run_child_stage(script: str, sha, fire_args=None, repeat: bool = False, emit_extra=None, emit_run_id: str = "ask-r1", emit_stem=None, twin_path=None) -> list:
    """Run _runChild in node with stubs; returns [result, paths workflow() was started with]."""
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    body = script.split("\n", 1)[1].split("const _settled", 1)[0].replace("export const meta", "const meta")
    pending = {"stage_pending": {"handle": {"sha256": sha}, **({"twin_path": twin_path} if twin_path is not None else {})}}
    root = re.search(r"const REPO_ROOT = (\".*?\");", body).group(1)
    code = (
        f"const PENDING = {json.dumps(pending)};\n"
        "const calls = [];\n"
        "const labels = [];\n"
        f"const REPLY = {{ path: {root} + '/scratch/warp/' + {json.dumps(emit_stem or emit_run_id)} + '.workflow.mjs', run_id: {json.dumps(emit_run_id)}, fire_args: {json.dumps(fire_args or {})}, ...{json.dumps(emit_extra or {})} }};\n"
        "const agent = async (p, o) => { labels.push(o.label); return REPLY; };\n"
        f"const workflow = async (o) => {{ calls.push(o); return {'true' if repeat else 'calls.length === 1'} ? PENDING : {{ done: true }}; }};\n"
        "const parallel = async () => [];\n"
        + body
        + "\n_runChild(CHILDREN[0], REPLY).then((r) => console.log(JSON.stringify([r, calls, labels])));\n"
    )
    out = subprocess.run([node, "-"], input=code, capture_output=True, text=True, timeout=30,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def _run_chain_hop(script: str, handoff: dict, chain_path: str):
    """Run _runChild under node with a child whose first run hands off; returns [result, emit prompts, started paths]."""
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    body = script.split("\n", 1)[1].split("const _settled", 1)[0].replace("export const meta", "const meta")
    root = re.search(r"const REPO_ROOT = (\".*?\");", body).group(1)
    code = (
        "const prompts = [];\nconst calls = [];\n"
        f"const FIRST = {{ path: {root} + '/scratch/warp/ask-r1.workflow.mjs', run_id: 'ask-r1', fire_args: {{}} }};\n"
        f"const CHAINED = {{ path: {root} + {json.dumps(chain_path)}, run_id: '', fire_args: {{}} }};\n"
        "const agent = async (p, o) => { prompts.push(p); return CHAINED; };\n"
        f"const workflow = async (o) => {{ calls.push(o.scriptPath); return calls.length === 1 ? {{ {CHAIN_HANDOFF_KEY}: {json.dumps(handoff)} }} : {{ done: true }}; }};\n"
        "const parallel = async () => [];\n"
        + body
        + "\n_runChild(CHILDREN[0], FIRST).then((r) => console.log(JSON.stringify([r, prompts, calls])));\n"
    )
    out = subprocess.run([node, "-"], input=code, capture_output=True, text=True, timeout=30,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@pytest.mark.spawns_process
def test_a_chain_hop_emits_under_the_child_run_id_as_chain_parent_and_starts_the_fresh_run(tmp_path: Path) -> None:
    _, script = _write(tmp_path, ids=("ask-r1",))
    fresh = "/scratch/warp/warp-sizing-20261115T200000-abcdef.workflow.mjs"
    result, prompts, calls = _run_chain_hop(script, {"sizing_path": "state/sizings/ask-r1.yaml", "ask": True}, fresh)
    assert result["status"] == "ok" and result["result"]["chained_from"] == "ask-r1"
    assert len(prompts) == 1 and '"chain_parent":"ask-r1"' in prompts[0]
    assert calls[1].endswith(fresh)


@pytest.mark.spawns_process
def test_a_chain_hop_still_refuses_an_emit_reply_under_the_child_own_run_id(tmp_path: Path) -> None:
    _, script = _write(tmp_path, ids=("ask-r1",))
    result, _, calls = _run_chain_hop(script, {"sizing_path": "state/sizings/ask-r1.yaml"}, "/scratch/warp/ask-r1.workflow.mjs")
    assert result["status"] == "failed" and "is not a fresh run id" in result["error"]
    assert len(calls) == 1


@pytest.mark.spawns_process
def test_a_hand_off_chain_parent_is_kept_over_the_child_run_id(tmp_path: Path) -> None:
    _, script = _write(tmp_path, ids=("ask-r1",))
    fresh = "/scratch/warp/warp-sizing-20261115T200000-abcdef.workflow.mjs"
    _, prompts, _ = _run_chain_hop(script, {"sizing_path": "state/sizings/ask-r1.yaml", "chain_parent": "ask-own"}, fresh)
    assert prompts[0].count("chain_parent") == 1 and '"chain_parent":"ask-own"' in prompts[0]


@pytest.mark.spawns_process
def test_two_m_plus_children_with_a_pre_emitted_chain_script_each_end_ok_in_one_hand_off(tmp_path: Path) -> None:
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    _, script = _write(tmp_path, ids=("ask-r1", "ask-r2"))
    body = script.split("\n", 1)[1].split("const _settled", 1)[0].replace("export const meta", "const meta")
    root = re.search(r"const REPO_ROOT = (\".*?\");", body).group(1)
    handoff = json.dumps({CHAIN_HANDOFF_KEY: {"sizing_path": "state/sizings/x.yaml"}})
    code = (
        "const calls = [];\nconst prompts = [];\n"
        f"const mk = (stem) => ({{ path: {root} + '/scratch/warp/' + stem + '.workflow.mjs', run_id: '', fire_args: {{}} }});\n"
        "const pre = { 'ask-r1': mk('warp-sizing-20261203T100000-aaaaaa'), 'ask-r2': mk('warp-sizing-20261203T100000-bbbbbb') };\n"
        "const later = { 'ask-r1': mk('warp-sizing-20261203T100001-cccccc'), 'ask-r2': mk('warp-sizing-20261203T100001-dddddd') };\n"
        "const agent = async (p, o) => { prompts.push(p); return p.indexOf('ask-r1') !== -1 ? later['ask-r1'] : later['ask-r2']; };\n"
        f"const HAND = {handoff};\n"
        "const workflow = async (o) => {\n"
        "  calls.push(o.scriptPath);\n"
        "  const s = o.scriptPath;\n"
        "  if (/ask-r[12]\\.workflow\\.mjs$/.test(s)) return { ...HAND, [Object.keys(HAND)[0]]: { ...HAND[Object.keys(HAND)[0]], path: pre[s.indexOf('ask-r1') !== -1 ? 'ask-r1' : 'ask-r2'].path } };\n"
        "  if (/-(aaaaaa|bbbbbb)\\.workflow\\.mjs$/.test(s)) return HAND;\n"
        "  return { done: true };\n"
        "};\n"
        "const parallel = async () => [];\n"
        + body
        + "\nPromise.all([0, 1].map((i) => _runChild(CHILDREN[i], { path: " + root + " + '/scratch/warp/' + CHILDREN[i].run_id + '.workflow.mjs', run_id: CHILDREN[i].run_id, fire_args: {} })))"
        ".then((r) => console.log(JSON.stringify([r, calls, prompts])));\n"
    )
    out = subprocess.run([node, "-"], input=code, capture_output=True, text=True, timeout=30,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    results, calls, prompts = json.loads(out.stdout)
    assert [r["status"] for r in results] == ["ok", "ok"], results
    assert all("hand-off" not in (r.get("error") or "") for r in results)
    assert len(calls) == 6 and len(prompts) == 2


@pytest.mark.spawns_process
def test_stage_pending_with_a_good_handle_starts_the_twin_path(tmp_path: Path) -> None:
    _, script = _write(tmp_path, ids=("ask-r1",))
    sha = "ab" * 32
    result, calls, _ = _run_child_stage(script, sha)
    assert result["status"] == "ok"
    root = tmp_path.as_posix()
    assert calls[1] == {"scriptPath": f"{root}/{staged_twin_rel('ask-r1', sha)}"}
    assert all(set(c) == {"scriptPath"} for c in calls)


@pytest.mark.spawns_process
def test_a_restaged_twin_named_by_the_reply_is_started_not_the_stale_handle_twin(tmp_path: Path) -> None:
    _, script = _write(tmp_path, ids=("ask-r1",))
    stale, fresh = "3c" * 32, "2d" * 32
    result, calls, _ = _run_child_stage(script, stale, twin_path=staged_twin_rel("ask-r1", fresh))
    assert result["status"] == "ok"
    assert calls[1] == {"scriptPath": f"{tmp_path.as_posix()}/{staged_twin_rel('ask-r1', fresh)}"}


@pytest.mark.spawns_process
@pytest.mark.parametrize("bad", ["scratch/warp/ask-other.staged-" + "2d" * 32 + ".workflow.mjs", "scratch/warp/../x", 7])
def test_a_malformed_or_foreign_named_twin_falls_back_to_the_handle_sha_twin(tmp_path: Path, bad) -> None:
    _, script = _write(tmp_path, ids=("ask-r1",))
    result, calls, _ = _run_child_stage(script, "2d" * 32, twin_path=bad)
    assert result["status"] == "ok"
    assert calls[1] == {"scriptPath": f"{tmp_path.as_posix()}/{staged_twin_rel('ask-r1', '2d' * 32)}"}


@pytest.mark.spawns_process
def test_a_truncated_sha_named_twin_falls_back_to_the_handle_sha_twin(tmp_path: Path) -> None:
    _, script = _write(tmp_path, ids=("ask-r1",))
    sha = "8dff616215ddb27aa76848e0e3323440d424bac62d716c0156a55327f6f95346"
    result, calls, _ = _run_child_stage(script, sha, twin_path="scratch/warp/ask-r1.staged-" + sha[:56] + ".workflow.mjs")
    assert result["status"] == "ok"
    assert calls[1] == {"scriptPath": f"{tmp_path.as_posix()}/{staged_twin_rel('ask-r1', sha)}"}


@pytest.mark.spawns_process
def test_a_refire_resumes_the_twin_the_halted_run_staged_under_an_earlier_stamp(tmp_path: Path) -> None:
    _, script = _write(tmp_path, ids=("ask-r1",))
    halted = staged_twin_rel("warp-plan-20261030T010101-aaaaaa", "2d" * 32)
    result, calls, _ = _run_child_stage(script, "ab" * 32, emit_stem="warp-plan-20261031T120809-5a6216", twin_path=halted)
    assert result["status"] == "ok"
    assert calls[1] == {"scriptPath": f"{tmp_path.as_posix()}/{halted}"}


@pytest.mark.spawns_process
def test_a_twin_of_another_warp_run_falls_back_on_a_refire(tmp_path: Path) -> None:
    _, script = _write(tmp_path, ids=("ask-r1",))
    other = staged_twin_rel("warp-other-20261030T010101-aaaaaa", "2d" * 32)
    result, calls, _ = _run_child_stage(script, "ab" * 32, emit_stem="warp-plan-20261031T120809-5a6216", twin_path=other)
    assert result["status"] == "ok"
    assert calls[1] == {"scriptPath": f"{tmp_path.as_posix()}/{staged_twin_rel('warp-plan-20261031T120809-5a6216', 'ab' * 32)}"}


@pytest.mark.spawns_process
def test_the_twin_is_named_from_the_started_script_stem_not_the_reply_run_id(tmp_path: Path) -> None:
    _, script = _write(tmp_path, ids=("ask-r1",))
    sha = "ab" * 32
    result, calls, _ = _run_child_stage(script, sha, emit_stem="warp-plan-20261031T120809-5a6216")
    assert result["status"] == "ok" and result["run_id"] == "ask-r1"
    assert calls[1] == {"scriptPath": f"{tmp_path.as_posix()}/{staged_twin_rel('warp-plan-20261031T120809-5a6216', sha)}"}


@pytest.mark.spawns_process
def test_a_started_path_with_no_run_script_stem_halts_by_name_never_the_reply_run_id(tmp_path: Path) -> None:
    _, script = _write(tmp_path, ids=("ask-r1",))
    result, calls, _ = _run_child_stage(script, "ab" * 32, emit_stem="x.staged-" + "ab" * 32)
    assert result["status"] == "failed" and "stage resume path is not a run script" in result["error"]
    assert len(calls) == 1


@pytest.mark.spawns_process
@pytest.mark.parametrize("sha", ["AB" * 32, "ab" * 31, None, "../" + "a" * 61])
def test_malformed_sha_refuses_by_name(tmp_path: Path, sha) -> None:
    _, script = _write(tmp_path, ids=("ask-r1",))
    result, calls, _ = _run_child_stage(script, sha)
    assert result["status"] == "failed"
    assert result["error"] == "stage_pending handle sha256 is not 64 lowercase hex"
    assert len(calls) == 1


def test_placeholder_shaped_emitted_text_stays_literal(tmp_path: Path) -> None:
    child = fl.LaunchChild("ask-r1", "s.yaml", {})
    reply = {"path": "", "run_id": "", "fire_args": {}, "error": "__REPO_ROOT__ __CHILDREN__"}
    script = fl.write_launcher(tmp_path, "ask-parent", [child], None, [reply]).read_text(encoding="utf-8")
    assert _literal(script, "EMITTED") == [reply]
    assert script.count("__REPO_ROOT__") == 1 and script.count("__CHILDREN__") == 1


def test_receipt_sha_matches_the_file(tmp_path: Path) -> None:
    path, _ = _write(tmp_path)
    receipt = json.loads(emission_receipt_path(path).read_text(encoding="utf-8"))
    assert receipt["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert receipt["session_id"] == "sess-1"
    assert path == tmp_path / fl.launcher_rel("ask-parent")


def test_second_write_for_the_same_parent_is_refused(tmp_path: Path) -> None:
    path, script = _write(tmp_path)
    with pytest.raises(FileExistsError):
        fl.write_launcher(tmp_path, "ask-parent", _children("ask-r3"), "sess-1", _replies("ask-r3"))
    assert path.read_text(encoding="utf-8") == script


def test_the_launcher_is_the_only_file_written_and_a_failed_write_retries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(path, text, *a, **k):
        raise OSError("launcher write failed")

    monkeypatch.setattr(fl.claimed_write, "create_exclusive", fail)
    with pytest.raises(OSError):
        fl.write_launcher(tmp_path, "ask-parent", _children("ask-r1"), "sess-1", _replies("ask-r1"))
    monkeypatch.undo()
    path = fl.write_launcher(tmp_path, "ask-parent", _children("ask-r1"), "sess-1", _replies("ask-r1"))
    assert path.exists()
    assert not list((tmp_path / "scratch" / "warp").glob("*.params.json"))


_TOKEN = "cd" * 16


@pytest.mark.spawns_process
def test_a_runtoken_child_starts_the_twin_with_no_agent_leg_of_its_own(tmp_path: Path) -> None:
    _, script = _write(tmp_path, ids=("ask-r1",))
    sha = "ab" * 32
    result, calls, labels = _run_child_stage(script, sha, {"runToken": _TOKEN})
    assert result["status"] == "ok"
    assert labels == []
    assert calls[1] == {"scriptPath": f"{tmp_path.as_posix()}/{staged_twin_rel('ask-r1', sha)}"}


def test_no_twin_token_leg_remains_in_the_script(tmp_path: Path) -> None:
    _, script = _write(tmp_path)
    assert "stage_twin_token" not in script and "_twinTokenLeg" not in script and "twin-token-" not in script


@pytest.mark.spawns_process
def test_a_repeated_handle_still_fails_by_name(tmp_path: Path) -> None:
    _, script = _write(tmp_path, ids=("ask-r1",))
    result, calls, _ = _run_child_stage(script, "ab" * 32, repeat=True)
    assert result["status"] == "failed"
    assert result["error"] == "stage_pending repeated for a handle already supplied"
    assert len(calls) == 2


def _xs_digest(run_id: str, arm: str = "xs") -> dict:
    return {
        "arm": arm,
        "run_id": run_id,
        "review": {"prep": None, "wave": [], "delivery": None, "integration": None, "reverify": None},
        "next_action": {
            "kind": "terminal_commit",
            "op": "dispatch.terminal_commit",
            "params": {
                "incomplete_chunks": [],
                "script_path": f"scratch/warp/{run_id}.workflow.mjs",
                "inline_review": None,
                "held": [],
            },
        },
    }


def _envelope(tmp_path: Path, *digests: dict) -> Path:
    body = {
        "summary": "launcher",
        "result": {"parent_id": "ask-parent", "runs": [{"run_id": d["run_id"], "status": "ok", "result": d} for d in digests]},
    }
    out = tmp_path / "launcher.output"
    out.write_text(json.dumps(body), encoding="utf-8")
    return out


def test_a_two_child_xs_launcher_envelope_commits_each_child_past_the_review_gate(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import terminal_commit as tc

    out = _envelope(tmp_path, _xs_digest("ask-r1"), _xs_digest("ask-r2"))
    (tmp_path / ".git").mkdir()
    for run_id in ("ask-r1", "ask-r2"):
        params = terminal_commit_refusals._params_from_task_output(str(out), run_id)
        assert params["script_path"] == f"scratch/warp/{run_id}.workflow.mjs"
        assert params["inline_review"]["integration_stem"] == f"{run_id}.review-wave-bookkeeping"
        assert params["inline_review"]["slices"] == 0
        reply = tc._terminal_commit({"task_output_path": str(out), "run_id": run_id}, tmp_path / ".git", {}, {})
        assert reply.get("refused") != "unreviewed" and "carries no next_action.params" not in reply["error"]
        assert f"{run_id}.workflow.mjs" in reply["error"], "the envelope's params must reach the script read"


def test_launcher_envelope_refuses_an_unselected_or_unknown_run(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import terminal_commit as tc

    out = _envelope(tmp_path, _xs_digest("ask-r1"), _xs_digest("ask-r2"))
    with pytest.raises(ValueError, match="pass params.run_id"):
        terminal_commit_refusals._params_from_task_output(str(out))
    with pytest.raises(ValueError, match="no single run 'ask-zz'"):
        terminal_commit_refusals._params_from_task_output(str(out), "ask-zz")


def test_a_non_xs_digest_with_null_inline_review_stays_unreviewed(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import terminal_commit as tc

    out = _envelope(tmp_path, _xs_digest("ask-r1", arm="s"))
    assert terminal_commit_refusals._params_from_task_output(str(out), "ask-r1")["inline_review"] is None, "only an XS digest gets the zero-slice review"


def _halted_digest(run_id: str) -> dict:
    """An XS child digest as the launcher returns it when the child halted at commit."""
    d = _xs_digest(run_id)
    d["incomplete"] = ["X1"]
    d["halted_by"] = {"halted": "commit", "refused": "unreviewed"}
    d["ledger"] = {"items": [{"id": "R1", "status": "met", "wired": True, "root_read": "a.py"}]}
    d["next_action"] = {"kind": "revise_and_refire", "op": "workflow.revise", "params": {"run_id": run_id, "note": "halted: commit"}}
    return d


def test_a_child_halted_at_commit_yields_its_own_commit_params(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import terminal_commit as tc

    out = _envelope(tmp_path, _halted_digest("ask-r1"), _halted_digest("ask-r2"))
    params = terminal_commit_refusals._params_from_task_output(str(out), "ask-r2")
    assert params["script_path"] == "scratch/warp/ask-r2.workflow.mjs"
    assert params["incomplete_chunks"] == ["X1"]
    assert params["inline_review"]["integration_stem"] == "ask-r2.review-wave-bookkeeping"
    assert params["ledger_verdict"]["items"] == [
        {"essential": True, "id": "R1", "status": "met", "wired": True, "root_read": "a.py"}
    ]


def test_a_non_commit_halt_keeps_the_revise_params(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import terminal_commit as tc

    d = _halted_digest("ask-r1")
    d["halted_by"] = {"halted": "review"}
    out = _envelope(tmp_path, d)
    assert "script_path" not in terminal_commit_refusals._params_from_task_output(str(out), "ask-r1")


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_declared_directory_path_does_not_stop_the_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import copy

    from coordinator_core.benchmarks import terminal_commit_full_path as driver
    from coordinator_core.ops.dispatch_emit import terminal_commit as tc
    from coordinator_core.ops.dispatch_emit import terminal_commit_refusals

    repo, script = driver.build_fixture(tmp_path)
    marker = repo / script
    text = marker.read_text(encoding="utf-8")
    assert '"paths":["a.py"]' in text
    marker.write_text(text.replace('"paths":["a.py"]', '"paths":["a.py","docs"]'), encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_SESSION_ID", driver.SESSION_ID)
    out = tc._handler(
        {"script_path": script, "incomplete_chunks": [], "session_id": driver.SESSION_ID,
         "inline_review": copy.deepcopy(driver.INLINE_REVIEW)},
        repo_root=repo / ".git",
    )
    assert out.get("committed") is True and out.get("sha"), out.get("error")
    assert "is a directory" not in json.dumps(out, default=str)


@pytest.mark.spawns_process
def test_a_failed_start_of_the_redirected_run_abandons_it_and_a_good_start_does_not(tmp_path: Path) -> None:
    import shutil
    import subprocess

    from coordinator_core.ops.dispatch_emit.ask_contract import OUTPUT_PATH_REDIRECT_KEY

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    _, script = _write(tmp_path, ids=("ask-r1",))
    body = script.split("\n", 1)[1].split("const _settled", 1)[0].replace("export const meta", "const meta")
    root = re.search(r"const REPO_ROOT = (\".*?\");", body).group(1)
    redirect = {"halted_run": "ask-r1", "to": "scratch/warp/warp-new.workflow.mjs"}

    def run(workflow_js):
        code = (
            "const prompts = [];\n"
            f"const REPLY = {{ path: {root} + '/scratch/warp/x/s.mjs', run_id: 'warp-new', fire_args: {{}}, "
            f"{json.dumps(OUTPUT_PATH_REDIRECT_KEY)}: {json.dumps(redirect)} }};\n"
            "const agent = async (p, o) => { prompts.push(p + ' ' + o.label); return { replies: [] }; };\n"
            f"const workflow = async (o) => {workflow_js};\n"
            "const parallel = async () => [];\n" + body
            + "\n_runChild(CHILDREN[0], REPLY).then(async (r) => { await _abandonAll(); console.log(JSON.stringify([r, prompts])); });\n"
        )
        out = subprocess.run([node, "-"], input=code, capture_output=True, text=True, timeout=30,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        assert out.returncode == 0, out.stderr
        return json.loads(out.stdout)

    failed, prompts = run("(() => { throw new Error('boom'); })()")
    assert failed["status"] == "failed"
    assert any('"abandon_run":"warp-new"' in p and p.endswith("abandon-batch") for p in prompts)
    ok, prompts = run("({ done: true })")
    assert ok["status"] == "ok"
    assert not any("abandon_run" in p for p in prompts)


_DECLINE = "The user's request takes precedence, so I did not invoke coordinator-invoke."


@pytest.mark.spawns_process
def test_a_refused_emitted_reply_starts_nothing_and_carries_the_reason(tmp_path: Path) -> None:
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    refused = {"path": "", "run_id": "", "fire_args": {}, "error": _DECLINE}
    path = fl.write_launcher(tmp_path, "ask-parent", _children("ask-r1"), "sess-1", [refused])
    script = path.read_text(encoding="utf-8")
    body = script.split("\n", 1)[1].split("const _settled", 1)[0].replace("export const meta", "const meta")
    code = (
        "const prompts = [];\n"
        "const agent = async (p, o) => { prompts.push(p); return " + json.dumps(refused) + "; };\n"
        "const workflow = async () => { throw new Error('must not start'); };\n"
        "const parallel = async (fns) => Promise.all(fns.map((f) => f()));\n" + body
        + "\n_startAll().then((r) => console.log(JSON.stringify([r, prompts])));\n"
    )
    out = subprocess.run([node, "-"], input=code, capture_output=True, text=True, timeout=30,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    results, prompts = json.loads(out.stdout)
    assert results[0]["status"] == "emit_refused"
    assert _DECLINE in results[0]["error"]
    assert _strip_reemit(results[0]["error"], "state/sizings/ask-r1.yaml") == "emit failed: " + _DECLINE
    assert prompts == []


@pytest.mark.spawns_process
def test_a_rerun_launcher_never_re_emits_a_refused_baked_reply_and_leaves_an_ok_child_alone(tmp_path: Path) -> None:
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    refused = {"path": "", "run_id": "", "fire_args": {}, "error": _DECLINE}
    replies = [refused, _replies("ask-r2")[0]]
    path = fl.write_launcher(tmp_path, "ask-parent", _children("ask-r1", "ask-r2"), "sess-1", replies)
    script = path.read_text(encoding="utf-8")
    assert "re-emit-" not in script and "_reemit" not in script
    body = script.split("\n", 1)[1].split("const _settled", 1)[0].replace("export const meta", "const meta")
    code = (
        "const legs = [];\n"
        "const agent = async (p, o) => { legs.push(o.label); return {}; };\n"
        "const calls = [];\n"
        "const workflow = async (o) => { calls.push(o.scriptPath); return { done: true }; };\n"
        "const parallel = async (fns) => Promise.all(fns.map((f) => f()));\n" + body
        + "\n_startAll().then((r) => console.log(JSON.stringify([r, calls, legs])));\n"
    )
    out = subprocess.run([node, "-"], input=code, capture_output=True, text=True, timeout=30,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    results, calls, legs = json.loads(out.stdout)
    assert [r["status"] for r in results] == ["emit_refused", "ok"]
    assert _strip_reemit(results[0]["error"], "state/sizings/ask-r1.yaml") == "emit failed: " + _DECLINE
    assert legs == []
    assert calls == [f"{tmp_path.as_posix()}/scratch/warp/ask-r2.workflow.mjs"]




@pytest.mark.spawns_process
def test_start_all_starts_each_child_from_its_own_emitted_reply(tmp_path: Path) -> None:
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    _, script = _write(tmp_path, ids=("ask-r1", "ask-r2"))
    body = script.split("\n", 1)[1].split("const _settled", 1)[0].replace("export const meta", "const meta")
    code = (
        "const legs = [];\n"
        "const agent = async (p, o) => { legs.push(o.label); return {}; };\n"
        "const calls = [];\n"
        "const workflow = async (o) => { calls.push(o.scriptPath); return { done: true }; };\n"
        "const parallel = async (fns) => Promise.all(fns.map((f) => f()));\n" + body
        + "\n_startAll().then((r) => console.log(JSON.stringify([r.map((x) => x.status), calls, legs])));\n"
    )
    out = subprocess.run([node, "-"], input=code, capture_output=True, text=True, timeout=30,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    statuses, calls, legs = json.loads(out.stdout)
    root = tmp_path.as_posix()
    assert statuses == ["ok", "ok"]
    assert calls == [f"{root}/scratch/warp/ask-r1.workflow.mjs", f"{root}/scratch/warp/ask-r2.workflow.mjs"]
    assert legs == []


def _settle_under_node(tmp_path: Path, workflow_js: str, pre: str = "", ids=("ask-r1", "ask-r2"), settled_js: str | None = None) -> list:
    """Run _startAll then _settleRuns under node; parallel() maps a thrown thunk to null as the harness does."""
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    _, script = _write(tmp_path, ids=ids)
    body = script.split("\n", 1)[1].split("const _settled", 1)[0].replace("export const meta", "const meta")
    code = (
        "const agent = async () => ({});\n"
        f"const workflow = async (o) => {workflow_js};\n"
        "const parallel = async (fns) => Promise.all(fns.map((f) => f().catch(() => null)));\n" + body
        + f"\n{pre}\n"
        + (f"console.log(JSON.stringify(_settleRuns({settled_js})));\n" if settled_js is not None
           else "_startAll().then((s) => console.log(JSON.stringify(_settleRuns(s))));\n")
    )
    out = subprocess.run([node, "-"], input=code, capture_output=True, text=True, timeout=30,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@pytest.mark.spawns_process
def test_a_child_that_threw_before_its_start_returned_is_not_started_with_its_leg_and_cause(tmp_path: Path) -> None:
    # _runChild throwing settles the child to null under parallel(); only the recorded leg and cause can explain it.
    _, script = _write(tmp_path / "s", ids=("ask-r1",))
    assert "status: 'not_started'" in script
    pre = (
        "const _real = _runChild;\n"
        "_runChild = async (child, emitted) => {\n"
        "  if (child.run_id !== 'ask-r1') return _real(child, emitted);\n"
        "  LEGS[child.run_id] = 'start';\n"
        "  throw new Error('spawn failed');\n"
        "};\n"
    )
    runs = _settle_under_node(tmp_path / "a", "({ done: true })", pre)
    by_id = {r["run_id"]: r for r in runs}
    assert by_id["ask-r1"] == {"run_id": "ask-r1", "status": "not_started", "reason": "start leg threw before its start returned: spawn failed"}
    assert by_id["ask-r2"]["status"] == "ok"


@pytest.mark.spawns_process
def test_a_child_that_settled_to_null_without_a_start_is_not_started_naming_its_last_leg(tmp_path: Path) -> None:
    # A child that settled before any start was entered is explained by the emit leg alone.
    pre = "LEGS['ask-r2'] = 'start'; STARTED['ask-r2'] = true;"
    runs = _settle_under_node(tmp_path, "({ done: true })", pre, settled_js="[null, undefined]")
    first, second = runs
    assert first == {"run_id": "ask-r1", "status": "not_started", "reason": "emit leg settled without a start"}
    assert second == {"run_id": "ask-r2", "status": "failed", "error": "child threw"}  # a start that returned stays failed


def _three_ready_one_starts(tmp_path: Path, parallel_js: str) -> list:
    """Run _startAll then _settleRuns for three ready children where only ask-r1 ever starts."""
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    ids = ("ask-r1", "ask-r2", "ask-r3")
    _, script = _write(tmp_path, ids=ids)
    body = script.split("\n", 1)[1].split("const _settled", 1)[0].replace("export const meta", "const meta")
    code = (
        "const agent = async () => ({});\n"
        "const workflow = async (o) => ({ done: true });\n"
        f"const parallel = {parallel_js};\n" + body
        + "\n_startAll().then((s) => console.log(JSON.stringify(_settleRuns(s))));\n"
    )
    out = subprocess.run([node, "-"], input=code, capture_output=True, text=True, timeout=30,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@pytest.mark.spawns_process
@pytest.mark.parametrize(
    "parallel_js",
    [
        # only the first thunk runs; the harness hands back a one-entry list
        "async (fns) => [await fns[0]()]",
        # the harness ends the whole settle after the first child
        "async (fns) => { await fns[0](); throw new Error('launcher ended'); }",
        # the harness resolves to no list at all
        "async (fns) => { await fns[0](); return undefined; }",
    ],
)
def test_three_ready_runs_where_only_the_first_starts_name_the_other_two_not_started(tmp_path: Path, parallel_js: str) -> None:
    runs = _three_ready_one_starts(tmp_path, parallel_js)
    assert [r["run_id"] for r in runs] == ["ask-r1", "ask-r2", "ask-r3"]
    assert runs[0]["status"] in ("ok", "failed")  # its start returned: never not_started
    for r in runs[1:]:
        assert r["status"] == "not_started"
        assert r["reason"].startswith("emit leg ")


@pytest.mark.spawns_process
def test_minted_sibling_settles_not_started(tmp_path: Path) -> None:
    err = "minted, not started: the emit of ask-r2 was still running after 120s; dispatch.minted_run start ask-r2 once it lands"
    minted = {"status": "minted_not_started", "run_id": "ask-r2", "error": err}
    ok = {"run_id": "ask-r1", "status": "ok", "result": {"done": True}}
    for sibling in (minted, {"run_id": "ask-r2", "status": "ok", "result": minted}):
        runs = _settle_under_node(tmp_path / sibling["status"], "({ done: true })", "LEGS['ask-r2'] = 'emit';",
                                  settled_js=f"[{json.dumps(ok)}, {json.dumps(sibling)}]")
        assert [r["run_id"] for r in runs] == ["ask-r1", "ask-r2"]
        assert runs[0] == ok
        assert runs[1] == {"run_id": "ask-r2", "status": "not_started", "reason": "emit leg " + err}
    renamed = dict(minted, run_id="warp-x-20261201T000000-aaaaaa")
    runs = _settle_under_node(tmp_path / "renamed", "({ done: true })", settled_js=f"[{json.dumps(ok)}, {json.dumps(renamed)}]")
    assert runs[1]["run_id"] == "ask-r2" and runs[1]["status"] == "not_started"
    assert runs[1]["minted_run_id"] == "warp-x-20261201T000000-aaaaaa"
    bare = {"status": "minted_not_started", "run_id": "ask-r2"}
    runs = _settle_under_node(tmp_path / "bare", "({ done: true })", "LEGS['ask-r2'] = 'emit';", settled_js=f"[{json.dumps(ok)}, {json.dumps(bare)}]")
    assert runs[1] == {"run_id": "ask-r2", "status": "not_started", "reason": "emit leg minted, not started"}
    refused = {"run_id": "ask-r2", "status": "emit_refused", "error": "x"}
    runs = _settle_under_node(tmp_path / "refused", "({ done: true })", settled_js=f"[{json.dumps(ok)}, {json.dumps(refused)}]")
    assert runs == [ok, refused]


@pytest.mark.spawns_process
def test_started_children_keep_ok_and_a_thrown_workflow_stays_failed_never_not_started(tmp_path: Path) -> None:
    runs = _settle_under_node(tmp_path / "ok", "({ done: true })")
    assert [r["status"] for r in runs] == ["ok", "ok"]
    assert all("reason" not in r for r in runs)
    runs = _settle_under_node(tmp_path / "boom", "(() => { throw new Error('boom'); })()")
    assert [r["status"] for r in runs] == ["failed", "failed"]


@pytest.mark.spawns_process
def test_multi_ask_child_ask_id_and_recomposed_warp_id_pair(tmp_path: Path) -> None:
    _, script = _write(tmp_path)
    stem = "2026-10-30-7a2866-2-next-runtime-batch-build"
    sizing = f"state/sizings/{stem}.yaml"
    ask_id = "ask-20261030T004013-2c2a74"
    warp_id = f"warp-{stem}-20261030T004115-2a9f99"
    reply = {"path": "/r/scratch/warp/x/s.js", "run_id": warp_id, "fire_args": {}}
    assert _refusal(script, ask_id, reply, sizing) is None
    foreign = dict(reply, run_id="warp-2026-10-30-other-sizing-20261030T004115-2a9f99")
    assert _refusal(script, ask_id, foreign, sizing) == f"emit reply run_id {foreign['run_id']} is not {ask_id}"
    assert _refusal(script, ask_id, dict(reply, run_id=ask_id), sizing) is None
    # The reported shape: the resume names the recomposed warp id and the emit replies with the ask id.
    assert _refusal(script, warp_id, dict(reply, run_id=ask_id), sizing) is None


def test_a_24_child_launcher_renders_no_emit_agent_leg_and_carries_every_reply(tmp_path: Path) -> None:
    ids = tuple(f"ask-r{i}" for i in range(24))
    _, script = _write(tmp_path, ids=ids)
    assert "emit-batch" not in script and script.count("'emit-' + ") == 0
    assert [r["run_id"] for r in _literal(script, "EMITTED")] == list(ids)
    assert "state/sizings/ask-r23.yaml" in script and '"emit_params"' not in script


@pytest.mark.spawns_process
def test_abandons_of_several_children_batch_into_one_leg(tmp_path: Path) -> None:
    import shutil
    import subprocess

    from coordinator_core.ops.dispatch_emit.ask_contract import OUTPUT_PATH_REDIRECT_KEY

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    _, script = _write(tmp_path, ids=("ask-r1", "ask-r2"))
    body = script.split("\n", 1)[1].split("const _settled", 1)[0].replace("export const meta", "const meta")
    code = (
        "const legs = [];\n"
        "const agent = async (p, o) => { legs.push([o.label, o.agentType, p]); return { replies: [] }; };\n"
        "const workflow = async () => { throw new Error('boom'); };\n"
        "const parallel = async () => [];\n" + body
        + f"\nconst red = (id, to) => ({{ path: {json.dumps(tmp_path.as_posix())} + '/scratch/warp/x/s.mjs', run_id: 'warp-' + id, fire_args: {{}}, "
        f"{json.dumps(OUTPUT_PATH_REDIRECT_KEY)}: {{ halted_run: id, to: 'scratch/warp/warp-' + id + '.workflow.mjs' }} }});\n"
        "Promise.all(CHILDREN.map((c) => _runChild(c, red(c.run_id)))).then(async () => { await _abandonAll(); console.log(JSON.stringify(legs)); });\n"
    )
    out = subprocess.run([node, "-"], input=code, capture_output=True, text=True, timeout=30,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    legs = json.loads(out.stdout)
    assert [(label, agent_type) for label, agent_type, _ in legs] == [("abandon-batch", "coordinator:op-relay")]
    assert '"abandon_run":"warp-ask-r1"' in legs[0][2] and '"abandon_run":"warp-ask-r2"' in legs[0][2]


def test_emit_leg_prompt_carries_the_shared_no_veto_sentence(tmp_path: Path) -> None:
    _, script = _write(tmp_path)
    assert json.dumps(fl.EMIT_RELAY_AUTHORITY, ensure_ascii=True) in script
    assert "__RELAY_AUTHORITY__" not in script
    assert "No session chat, user turns included" in fl.EMIT_RELAY_AUTHORITY


def _run_start_loop_under_node(tmp_path, workflow_results, parent: str = "ask-parent"):
    """Cut the launcher's start loop from the rendered script and run it under node with a scripted `workflow`.

    Returns (loop result, scriptPaths started in order)."""
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    child = _children("ask-r1")[0]
    text = fl.write_launcher(tmp_path, parent, [child], "sess-1", _replies("ask-r1")).read_text(encoding="utf-8")
    body = text[text.index("const REPO_ROOT"):text.index("function _handoffOf")]
    prog = "\n".join([
        "const started = []; const _results = " + json.dumps(workflow_results) + ";",
        "const workflow = async ({ scriptPath }) => { started.push(scriptPath); return _results.shift(); };",
        body,
        "(async () => { const out = await _startLoop(CHILDREN[0], REPO_ROOT + '/scratch/warp/ask-r1.workflow.mjs');"
        " console.log(JSON.stringify([out, started])); })();",
    ])
    out = subprocess.run(
        [node, "-e", prog], capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return json.loads(out.stdout)


def _deferred(tmp_path, name: str = "ask-r1", run_id: str = "ask-r1"):
    return {fl.DEFERRED_EMIT_KEY: {"path": f"{tmp_path.as_posix()}/scratch/warp/{name}.workflow.mjs", "run_id": run_id, "fire_args": {}}}


@pytest.mark.spawns_process
def test_the_start_loop_starts_a_handed_back_deferred_emit_without_spending_a_stage_round(tmp_path: Path) -> None:
    out, started = _run_start_loop_under_node(tmp_path, [_deferred(tmp_path, "ask-r1-b"), {"done": True}])
    assert out["status"] == "ok" and out["result"] == {"done": True}
    assert [s.rsplit("/", 1)[-1] for s in started] == ["ask-r1.workflow.mjs", "ask-r1-b.workflow.mjs"]


@pytest.mark.spawns_process
def test_the_start_loop_refuses_a_second_deferred_emit_and_an_out_of_tree_one(tmp_path: Path) -> None:
    out, started = _run_start_loop_under_node(tmp_path, [_deferred(tmp_path, "a"), _deferred(tmp_path, "b")], "ask-p1")
    assert out["status"] == "failed" and "second deferred emit" in out["error"] and len(started) == 2
    bad = {fl.DEFERRED_EMIT_KEY: {"path": "/elsewhere/x.workflow.mjs", "run_id": "ask-r1", "fire_args": {}}}
    out, started = _run_start_loop_under_node(tmp_path, [bad], "ask-p2")
    assert out["status"] == "emit_refused" and len(started) == 1


def _mark_parked(root: Path, run_id: str) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import STOP_AFTER_PLAN, record_dir, write_stop_after_marker

    d = record_dir(root, run_id)
    d.mkdir(parents=True, exist_ok=True)
    write_stop_after_marker(d, STOP_AFTER_PLAN)


def test_child_emit_params_carry_the_parents_stop_after_and_nothing_otherwise(tmp_path: Path) -> None:
    base = {"ask": True, "sizing_path": "s.yaml"}
    assert fl.child_emit_params(tmp_path, "ask-parent", base) == base
    _mark_parked(tmp_path, "ask-parent")
    assert fl.child_emit_params(tmp_path, "ask-parent", base) == {**base, "stop_after": "plan"}
    assert "stop_after" not in base


def test_write_launcher_refuses_children_emitted_without_the_parents_stop_after(tmp_path: Path) -> None:
    _mark_parked(tmp_path, "ask-parent")
    with pytest.raises(ValueError, match="stop_after"):
        _write(tmp_path)
    children = [
        fl.LaunchChild(run_id=c.run_id, sizing_rel=c.sizing_rel, emit_params=fl.child_emit_params(tmp_path, "ask-parent", c.emit_params))
        for c in _children("ask-r1", "ask-r2")
    ]
    path = fl.write_launcher(tmp_path, "ask-parent", children, "sess-1", _replies("ask-r1", "ask-r2"))
    assert path.exists()


def test_write_launcher_without_a_parked_lineage_is_unchanged(tmp_path: Path) -> None:
    path, script = _write(tmp_path)
    assert path.exists() and "stop_after" not in script


def test_emit_leg_reconciles_a_32004_before_any_reply_is_judged(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.fan_launcher import EMIT_RECONCILE_CLAUSE

    _, script = _write(tmp_path)
    leg = script[script.index("async function _emitLeg"):script.index("async function _abandonAll")]
    assert "const EMIT_RECONCILE = " in script and json.dumps(EMIT_RECONCILE_CLAUSE) in script
    assert "' + EMIT_RECONCILE" in leg
    assert "-32004" in EMIT_RECONCILE_CLAUSE and "reconcile_command" in EMIT_RECONCILE_CLAUSE
    assert "not_received" in EMIT_RECONCILE_CLAUSE and "never invent a path or run_id" in EMIT_RECONCILE_CLAUSE
    assert "__EMIT_RECONCILE__" not in script


@pytest.mark.spawns_process
def test_unreconciled_32004_emit_reply_is_an_emit_failure_never_an_empty_run_id(tmp_path: Path) -> None:
    _, script = _write(tmp_path)
    indeterminate = {"path": "", "run_id": "", "fire_args": {}, "error": "-32004 warm dispatch indeterminate"}
    got = _chain_refusal(script, "ask-r1", indeterminate)
    assert got == "emit failed: -32004 warm dispatch indeterminate"
    assert "run id" not in got
    silent = {"path": "", "run_id": "", "fire_args": {}}
    assert _chain_refusal(script, "ask-r1", silent) == "emit reply path is not a non-empty string"


def _emit_js(script: str, prefix: str, expr: str):
    """Evaluate ``expr`` under node against the launcher's emit-path functions with WARP_PREFIX=``prefix``."""
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    m = re.search(r"function _normEmitPath\(.*?\n\}\n\n.*?function _isOwnRedirect\(.*?\n\}\n\nfunction _emitRefusal\(child, e, chained\) \{.*?\n\}\n\nfunction _emitRefusalReason\(.*?\n\}\n", script, re.S)
    assert m
    prog = f"const WARP_PREFIX={json.dumps(prefix)};const RUN_SCRIPT_SUFFIX='.workflow.mjs';" + m.group(0) + f"console.log(JSON.stringify({expr}));"
    out = subprocess.run([node, "-e", prog], capture_output=True, text=True, check=True,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return json.loads(out.stdout)


_ROOTS = [
    ("/r/scratch/warp/", lambda p: p),
    ("C:/r/scratch/warp/", lambda p: "C:" + p),
]


@pytest.mark.spawns_process
@pytest.mark.parametrize("prefix,mk", _ROOTS)
def test_own_state_warp_run_dir_reply_is_accepted_and_resolves_to_the_run_script(tmp_path: Path, prefix, mk) -> None:
    _, script = _write(tmp_path)
    child = '{run_id:"ask-r1",sizing_rel:""}'
    base = {"run_id": "ask-r1", "fire_args": {}}
    for path in (mk("/r/state/warp/ask-r1"), mk("/r/state/warp/ask-r1/"), mk("/r//state//warp//ask-r1"),
                 mk("/r/state/warp/ask-r1").replace("/", "\\"), "state/warp/ask-r1"):
        reply = dict(base, path=path)
        assert _emit_js(script, prefix, f"_emitRefusal({child},{json.dumps(reply)})") is None, path
        assert _emit_js(script, prefix, f"_normEmitPath({json.dumps(path)})") == prefix + "ask-r1.workflow.mjs"


@pytest.mark.spawns_process
@pytest.mark.parametrize("prefix,mk", _ROOTS)
def test_foreign_state_warp_paths_are_still_refused(tmp_path: Path, prefix, mk) -> None:
    _, script = _write(tmp_path)
    child = '{run_id:"ask-r1",sizing_rel:""}'
    base = {"run_id": "ask-r1", "fire_args": {}}
    deeper = dict(base, path=mk("/r/state/warp/ask-r1/run-stage.json"))
    assert "is outside" in _emit_js(script, prefix, f"_emitRefusal({child},{json.dumps(deeper)})")
    other_state = dict(base, path=mk("/r/state/elsewhere/ask-r1"))
    assert "is outside" in _emit_js(script, prefix, f"_emitRefusal({child},{json.dumps(other_state)})")
    traversal = dict(base, path=mk("/r/state/warp/../x"))
    assert _emit_js(script, prefix, f"_emitRefusal({child},{json.dumps(traversal)})") == (
        "emit reply path contains .." + _REEMIT
    )
    other_repo = dict(base, path=mk("/other/state/warp/ask-r1"))
    assert "is outside" in _emit_js(script, prefix, f"_emitRefusal({child},{json.dumps(other_repo)})")
    foreign_run = dict(base, run_id="ask-other", path=mk("/r/state/warp/ask-other"))
    assert _emit_js(script, prefix, f"_emitRefusal({child},{json.dumps(foreign_run)})").startswith("emit reply run_id ask-other is not")


@pytest.mark.spawns_process
@pytest.mark.parametrize("prefix,mk", _ROOTS)
def test_chained_handoffs_reply_resolves_to_the_run_id_the_size_step_returned(tmp_path: Path, prefix, mk) -> None:
    _, script = _write(tmp_path)
    child = '{run_id:"ask-r1",sizing_rel:""}'
    handoff = mk("/r/state/handoffs/2026-11/2026-11-07-917a58-4-fleet-state-response-shape.md")
    reply = {"path": handoff, "run_id": "warp-fleet-20261107T120000-7a5db6", "fire_args": {}}
    resolved = _emit_js(script, prefix, f"_handoffScript({json.dumps(reply)})")
    assert resolved["path"] == prefix + "warp-fleet-20261107T120000-7a5db6.workflow.mjs"
    assert _emit_js(script, prefix, f"_emitRefusal({child},{json.dumps(resolved)},true)") is None
    qualified = dict(reply, path="example-cockpit-repo:state/handoffs/2026-11/x.md")
    assert _emit_js(script, prefix, f"_handoffScript({json.dumps(qualified)})")["path"] == resolved["path"]
    assert _emit_js(script, prefix, f"_emitRefusal({child},{json.dumps(resolved)},true)") is None
    state_dir = {"path": mk("/r/state/warp/warp-fleet-20261107T120000-7a5db6"), "run_id": "", "fire_args": {}}
    assert _emit_js(script, prefix, f"_pathRunId({json.dumps(state_dir['path'])})") == "warp-fleet-20261107T120000-7a5db6"
    assert _emit_js(script, prefix, f"_emitRefusal({child},{json.dumps(state_dir)},true)") is None


@pytest.mark.spawns_process
def test_chained_handoffs_reply_stays_refused_without_a_fresh_run_id_or_outside_handoffs(tmp_path: Path) -> None:
    _, script = _write(tmp_path)
    prefix = "/r/scratch/warp/"
    child = '{run_id:"ask-r1",sizing_rel:""}'

    def refusal(reply):
        got = _emit_js(script, prefix, f"_emitRefusal({child},_handoffScript({json.dumps(reply)}),true)")
        return got

    md = "/r/state/handoffs/2026-11/x.md"
    no_run = {"path": md, "run_id": "", "fire_args": {}}
    assert "yields an empty run id" in refusal(no_run)
    own = dict(no_run, run_id="ask-r1")
    assert "is not a fresh run id" in refusal(own)
    unsafe = dict(no_run, run_id="../evil")
    assert "yields an empty run id" in refusal(unsafe)
    elsewhere = {"path": "/r/state/other/x.md", "run_id": "warp-fresh", "fire_args": {}}
    assert "yields an empty run id" in refusal(elsewhere)
    outside_repo = {"path": "/other/state/handoffs/x.md", "run_id": "warp-fresh", "fire_args": {}}
    assert "yields an empty run id" in refusal(outside_repo)
    not_md = {"path": "/r/state/handoffs/x.json", "run_id": "warp-fresh", "fire_args": {}}
    assert "yields an empty run id" in refusal(not_md)
    traversal = {"path": "/r/state/handoffs/../x.md", "run_id": "warp-fresh", "fire_args": {}}
    assert "yields an empty run id" in refusal(traversal)


def test_chain_hop_keeps_the_hand_off_run_id_when_its_path_is_not_a_run_script(tmp_path: Path) -> None:
    _, script = _write(tmp_path)
    assert "_pathRunId(_rp) || (named(_rr) ? _rr : '')" in script
    assert "emitted = _handoffScript(emitted);" in script


@pytest.mark.parametrize("kind", ["warp", "handoffs"])
def test_home_prefix_is_repo_relative_state_home_slash_terminated(kind: str) -> None:
    assert fl._home_prefix(kind) == f"state/{kind}/"


def _chain_emit(repo, sizing_rel, chain_parent=None):
    from coordinator_core.ops.dispatch_emit.op import _dispatch_emit
    from coordinator_core.session.caller_env import bind_caller_env

    params = {"ask": True, "sizing_path": sizing_rel, "target_root": str(repo), LAUNCHER_CHILD_EMIT_PARAM: True}
    with bind_caller_env({"COORDINATOR_AGENT_ROLE": "em"}):
        return _dispatch_emit({**params, "chain_parent": chain_parent} if chain_parent else params)


def test_a_chain_emit_for_a_halted_entry_run_mints_a_fresh_run_the_launcher_accepts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.tests.test_stop_after_survives_chained_runs_e2e import REL, _SIZING_DOC, _BASE, _BLITZ
    from coordinator_core.ops.dispatch_emit import ask_compose
    import yaml

    (tmp_path / ".git").mkdir()
    (tmp_path / REL).parent.mkdir(parents=True)
    (tmp_path / REL).write_text(yaml.safe_dump(_SIZING_DOC, sort_keys=False), encoding="utf-8", newline="\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: _BLITZ)
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)

    entry = _chain_emit(tmp_path, REL)
    assert "run_id" in entry, entry
    halted_run.write_halt_marker(record_dir(tmp_path, entry["run_id"]), halted="criterion", sizing_rel=REL, run_base_sha=_BASE)

    chained = _chain_emit(tmp_path, REL, chain_parent=entry["run_id"])

    assert chained["run_id"] != entry["run_id"]
    assert Path(chained["path"]).name != Path(entry["path"]).name
    assert Path(chained["path"]).name == chained["run_id"] + ".workflow.mjs"
    rebound = _chain_emit(tmp_path, REL)
    assert rebound["run_id"] == chained["run_id"]


def test_windows_invoke_word_parses_in_powershell_and_bash(monkeypatch, tmp_path) -> None:
    """A leading quoted exe path is a ParserError in pwsh without `&`; the word must need neither quotes nor `&` when the path allows."""
    import coordinator_core._settings_home as sh
    from coordinator_core.ops.dispatch_emit import fan_launcher

    monkeypatch.setattr(sh, "settings_home", lambda: tmp_path / "settings")
    word = fan_launcher._invoke_command("nt")
    assert not word.startswith('"')
    assert word.endswith("coordinator-invoke.exe") and " " not in word


def test_windows_invoke_word_with_space_uses_call_operator(monkeypatch, tmp_path) -> None:
    import coordinator_core._settings_home as sh
    from coordinator_core.ops.dispatch_emit import fan_launcher

    monkeypatch.setattr(sh, "settings_home", lambda: tmp_path / "a b")
    assert fan_launcher._invoke_command("nt").startswith("& '")


def test_windows_invoke_word_keeps_dollar_and_quote_literal(monkeypatch, tmp_path) -> None:
    import coordinator_core._settings_home as sh
    from coordinator_core.ops.dispatch_emit import fan_launcher

    monkeypatch.setattr(sh, "settings_home", lambda: tmp_path / "a$b'c")
    word = fan_launcher._invoke_command("nt")
    assert word.startswith("& '") and "a$b''c" in word


def _node_eval(script: str, expr: str):
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    m = re.search(r"function _normEmitPath\(.*?\n\}\n\n.*?function _isOwnRedirect\(.*?\n\}\n\nfunction _emitRefusal\(child, e, chained\) \{.*?\n\}\n\nfunction _emitRefusalReason\(.*?\n\}\n", script, re.S)
    assert m
    prog = (
        "const WARP_PREFIX='/r/scratch/warp/';const RUN_SCRIPT_SUFFIX='.workflow.mjs';"
        + m.group(0)
        + f"console.log(JSON.stringify({expr}));"
    )
    out = subprocess.run([node, "-e", prog], capture_output=True, text=True, check=True,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return json.loads(out.stdout)


@pytest.mark.spawns_process
def test_own_resume_script_path_accepted_and_resolves_to_its_run(tmp_path: Path) -> None:
    _, script = _write(tmp_path)
    run = "warp-2026-12-15-x-6ec4d7-20261215T060000-abcdef"
    base = {"run_id": run, "fire_args": {}}
    for path in (
        f"/r/state/warp/{run}/resume-script.workflow.mjs",
        f"state/warp/{run}/resume-script.workflow.mjs",
        f"\\r\\\\state\\\\warp\\\\{run}\\\\resume-script.workflow.mjs",
        f"state\\warp\\{run}\\resume-script.workflow.mjs",
    ):
        assert _refusal(script, run, dict(base, path=path)) is None, path
        assert _node_eval(script, f"_pathRunId({json.dumps(path)})") == run, path


@pytest.mark.spawns_process
def test_resume_script_path_unsafe_or_foreign_still_refused(tmp_path: Path) -> None:
    _, script = _write(tmp_path)
    run = "warp-r1"
    base = {"run_id": run, "fire_args": {}}
    traversal = dict(base, path=f"/r/state/warp/{run}/../x/resume-script.workflow.mjs")
    assert _refusal(script, run, traversal) == "emit reply path contains .."
    unsafe = dict(base, path="/r/state/warp/.hidden/resume-script.workflow.mjs")
    assert "is outside /r/scratch/warp/" in _refusal(script, run, unsafe)
    deeper = dict(base, path=f"/r/state/warp/{run}/sub/resume-script.workflow.mjs")
    assert "is outside /r/scratch/warp/" in _refusal(script, run, deeper)
    other = dict(base, path="/r/state/warp/warp-other/resume-script.workflow.mjs")
    assert "is outside /r/scratch/warp/" in _refusal(script, run, other)
    claimed = dict(base, run_id="warp-other", path="/r/state/warp/warp-other/resume-script.workflow.mjs")
    assert _refusal(script, run, claimed) is not None
    elsewhere = dict(base, path=f"/r/elsewhere/warp/{run}/resume-script.workflow.mjs")
    assert "is outside /r/scratch/warp/" in _refusal(script, run, elsewhere)
    assert _node_eval(script, "_pathRunId('/r/elsewhere/resume-script.workflow.mjs')") == "resume-script"


@pytest.mark.spawns_process
def test_relative_script_path_resolves_against_the_repo_root_never_the_gitdir(tmp_path: Path) -> None:
    _, script = _write(tmp_path)
    assert _node_eval(script, "_normEmitPath('scratch/warp/ask-r1.workflow.mjs')") == "/r/scratch/warp/ask-r1.workflow.mjs"
    assert _node_eval(script, "_normEmitPath('scratch\\\\warp\\\\ask-r1.workflow.mjs')") == "/r/scratch/warp/ask-r1.workflow.mjs"
    assert ".git" not in _node_eval(script, "_normEmitPath('state/warp/ask-r1/resume-script.workflow.mjs')")


@pytest.mark.spawns_process
def test_start_handoff_names_a_repo_relative_script_path_absolute(tmp_path: Path) -> None:
    import shutil
    import subprocess

    _, script = _write(tmp_path)
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    norm = re.search(r"function _normEmitPath\(.*?(?=\n// A size-step hand-off)", script, re.S)
    entry = re.search(r"function _startHandoffEntry\(.*?\n\}\n", script, re.S)
    assert norm and entry
    prog = (
        "const WARP_PREFIX='/r/scratch/warp/';const RUN_SCRIPT_SUFFIX='.workflow.mjs';"
        + norm.group(0).replace("__WARP_STATE_HOME__", "'state/warp/'").replace("__RESUME_SCRIPT_FILE__", "'resume-script.workflow.mjs'")
        + entry.group(0)
        + "console.log(JSON.stringify(_startHandoffEntry({run_id:'warp-r1'},"
        "{script_path:'scratch/warp/warp-6ec4d7.workflow.mjs',run_id:'warp-6ec4d7',fire_args:{a:1}})));"
    )
    out = subprocess.run([node, "-e", prog], capture_output=True, text=True, check=True,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    entry_out = json.loads(out.stdout)
    assert entry_out["script_path"] == "/r/scratch/warp/warp-6ec4d7.workflow.mjs"
    assert '"/r/scratch/warp/warp-6ec4d7.workflow.mjs"' in entry_out["reason"]
    assert entry_out["fire_args"] == {"a": 1}


def _two_launchers(tmp_path: Path) -> tuple:
    a, b = tmp_path / "repo-a", tmp_path / "repo-b"
    paths = []
    for root, parent, ids in ((a, "ask-parent-a", ("a-r1",)), (b, "ask-parent-b", ("b-r1", "b-r2"))):
        root.mkdir()
        paths.append(fl.write_launcher(root, parent, _children(*ids), "sess-1", _replies(*ids)))
    return a, b, paths


def test_combine_launchers_holds_the_body_once_and_starts_no_launcher_through_workflow(tmp_path: Path) -> None:
    a, b, paths = _two_launchers(tmp_path)
    text = fl.combine_launchers(paths)
    assert text.startswith("export const meta = { name: 'engine-ask-multi-repo'")
    assert text.count("async function _runChild(") == 1 and text.count("async function _launchRepo(") == 1
    assert not re.search(r"workflow\(\{ scriptPath: (L|LAUNCHERS)", text)
    for name in ("REPO_ROOT", "PARENT_ID", "CHILDREN", "EMITTED"):
        assert not re.search(rf"^const {name} = ", text, re.M)
    launchers = _literal(text, "LAUNCHERS")
    assert [(e["repo"], e["parent_id"], e["run_ids"]) for e in launchers] == [
        (a.as_posix(), "ask-parent-a", ["a-r1"]),
        (b.as_posix(), "ask-parent-b", ["b-r1", "b-r2"]),
    ]
    assert [e["scriptPath"] for e in launchers] == [p.as_posix() for p in paths]


def test_combine_launchers_refuses_a_foreign_file_by_name(tmp_path: Path) -> None:
    _a, _b, paths = _two_launchers(tmp_path)
    foreign = tmp_path / "foreign.workflow.mjs"
    foreign.write_text("// launcher\n", encoding="utf-8")
    with pytest.raises(ValueError, match="foreign.workflow.mjs"):
        fl.combine_launchers([paths[0], foreign])
    drifted = tmp_path / "drifted.workflow.mjs"
    drifted.write_text(paths[1].read_text(encoding="utf-8") + "const extra = 1;\n", encoding="utf-8")
    with pytest.raises(ValueError, match="drifted.workflow.mjs"):
        fl.combine_launchers([paths[0], drifted])
    with pytest.raises(ValueError, match="no launchers"):
        fl.combine_launchers([])


def test_combine_launchers_refuses_a_launcher_whose_children_are_not_a_list(tmp_path: Path) -> None:
    _a, _b, paths = _two_launchers(tmp_path)
    broken = tmp_path / "broken.workflow.mjs"
    text = paths[0].read_text(encoding="utf-8")
    broken.write_text(re.sub(r"^const CHILDREN = .*$", "const CHILDREN = null;", text, flags=re.M), encoding="utf-8")
    with pytest.raises(ValueError, match="broken.workflow.mjs.*CHILDREN"):
        fl.combine_launchers([paths[1], broken])
