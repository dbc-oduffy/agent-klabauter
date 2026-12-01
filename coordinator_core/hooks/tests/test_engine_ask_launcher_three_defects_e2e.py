"""Falsifier for the engine-ask launcher's three defects, each driven through its production entry.

(a) `test_a_launcher_follows_a_second_chain_hand_off_instead_of_asking_for_a_workflow_call`: the launchers of
    ask-20261130T222756-b98155 (sizing 2bc700-1) and sizing e6de98-2 ended "the chained run returned a second
    hand-off ... resubmit Workflow(...)": the EM had to start the run by hand.
(b) `test_two_submissions_of_one_session_each_name_only_their_own_run`: defer-90bcfbf785cf carried run 6712f2, the
    ask premint of the same session, while its own sizing submission 0080b6 stayed unstarted.
(c) `test_a_stored_resume_script_is_recomposed_when_the_embedded_workflow_text_changes`: the resume script 6b47d491
    of f7d0ea (composed 23:01Z, before DoE f9d7f6c3f0 landed at 23:09Z) was reused and halted on a missing agent type.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import threading
from pathlib import Path

import pytest
import yaml

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests import test_submit_engine_ask_real_emit as real
from coordinator_core.hooks.tests.test_submit_engine_ask_emit_budget import _reply, _run_deferred
from coordinator_core.hooks.tests.test_submit_engine_ask_mint_or_refuse import _decision, _mint
from coordinator_core.ops.dispatch_emit import ask_compose, ask_plan_blitz, fan_launcher as fl
from coordinator_core.ops.dispatch_emit import halt_resume_build as hrb, halt_resume_record as hrr, halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.nested_run_contract import CHAIN_HANDOFF_KEY

repo = real.repo

FRESH_1 = "/scratch/warp/warp-sizing-20261130T230000-abcdef.workflow.mjs"
FRESH_2 = "/scratch/warp/warp-sizing-20261130T230100-fedcba.workflow.mjs"
HANDOFF = {"sizing_path": "state/sizings/ask-r1.yaml", "ask": True}


def _node() -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    return node


def _run_launcher_chain(script: str, chain_paths: list) -> list:
    """Run the fan launcher's `_runChild` under node where the first run and every chained run hand off again until
    `chain_paths` is spent; returns [result, emit prompts, started paths]."""
    body = script.split("\n", 1)[1].split("const _settled", 1)[0].replace("export const meta", "const meta")
    root = re.search(r"const REPO_ROOT = (\".*?\");", body).group(1)
    code = (
        "const prompts = [];\nconst calls = [];\n"
        f"const FIRST = {{ path: {root} + '/scratch/warp/ask-r1.workflow.mjs', run_id: 'ask-r1', fire_args: {{}} }};\n"
        f"const CHAINS = {json.dumps(chain_paths)}.map((p) => ({{ path: {root} + p, run_id: '', fire_args: {{}} }}));\n"
        "const agent = async (p, o) => { prompts.push(p); return CHAINS[Math.min(prompts.length, CHAINS.length) - 1]; };\n"
        f"const workflow = async (o) => {{ calls.push(o.scriptPath); return calls.length <= {len(chain_paths)} ? {{ {CHAIN_HANDOFF_KEY}: {json.dumps(HANDOFF)} }} : {{ done: true }}; }};\n"
        "const parallel = async () => [];\n"
        + body
        + "\n_runChild(CHILDREN[0], FIRST).then((r) => console.log(JSON.stringify([r, prompts, calls])));\n"
    )
    out = subprocess.run([_node(), "-e", code], capture_output=True, text=True, timeout=30,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@pytest.mark.spawns_process
def test_a_launcher_follows_a_second_chain_hand_off_instead_of_asking_for_a_workflow_call(tmp_path):
    """Incident: ask-20261130T222756-b98155 and e6de98-2 ended on 'the chained run returned a second hand-off'."""
    child = fl.LaunchChild(
        run_id="ask-r1", sizing_rel="state/sizings/ask-r1.yaml",
        emit_params={"ask": True, "sizing_path": "state/sizings/ask-r1.yaml", "reserved_run_id": "ask-r1"},
    )
    path = fl.write_launcher(tmp_path, "ask-parent", [child], "sess-1",
                             [{"path": "scratch/warp/ask-r1.workflow.mjs", "run_id": "ask-r1", "fire_args": {"repoRoot": "/r"}}])
    result, _, calls = _run_launcher_chain(path.read_text(encoding="utf-8"), [FRESH_1, FRESH_2])
    assert "second hand-off" not in json.dumps(result), result
    assert result["status"] == "ok", result
    assert [Path(c).name for c in calls] == ["ask-r1.workflow.mjs", Path(FRESH_1).name, Path(FRESH_2).name]
    assert "Workflow(" not in json.dumps(result)

    deferred = _run_deferred(
        tmp_path, {"ask": "x", "session_id": ""},
        replies=[_reply(), _reply("scratch/warp/chain-2.workflow.mjs", "chain-2"), _reply("scratch/warp/chain-3.workflow.mjs", "chain-3")],
        results=[{"chain": HANDOFF}, {"chain": HANDOFF}, {"done": True}],
    )
    starts = [Path(c["workflow"]["scriptPath"]).name for c in deferred["calls"] if "workflow" in c]
    assert deferred["out"].get("status") != "failed", deferred["out"]
    assert deferred["out"]["done"] is True and starts == ["ask-1.workflow.mjs", "chain-2.workflow.mjs", "chain-3.workflow.mjs"]


A_RUN = "ask-20261130T200000-6712f2"
B_RUN = "warp-2026-11-30-sizing-20261130T200004-0080b6"


@pytest.mark.spawns_process
def test_two_submissions_of_one_session_each_name_only_their_own_run(repo, monkeypatch):
    """Incident: defer-90bcfbf785cf carried 6712f2 (the ask premint of the same session) while the sizing's own run
    0080b6 stayed unstarted; both submissions came four seconds apart under one session id."""
    real._put_sizing(repo)
    monkeypatch.setenv("COORDINATOR_WORKFLOW_HOOK_TIMEOUT_S", "1.0")
    session = "sess-real-emit"
    release = threading.Event()

    def emit(params, root):
        # trap: a plain thread inherits no write gate, so A's record is published outside B's call.
        relay = threading.Thread(target=_mint, args=(root, True, A_RUN, session))
        relay.start()
        relay.join()
        _mint(root, True, B_RUN, session)  # B's own record, published through B's gate
        release.wait(30)
        return {}

    try:
        env = mod.evaluate(real._payload(repo, {"sizing": real.REL}), emit=emit)
    finally:
        release.set()

    assert _decision(env) == "allow", env
    hso = env["hookSpecificOutput"]
    started = Path(hso["updatedInput"]["scriptPath"]).read_text(encoding="utf-8")
    assert A_RUN not in started and A_RUN not in json.dumps(env), env
    assert B_RUN in started or B_RUN in hso["additionalContext"], env


_BLITZ_V1 = "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [], text: 'blitz-v1' };\n"
_BLITZ_V2 = "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [], text: 'blitz-v2' };\n"
_HALTED_RUN = "warp-2026-11-30-resume-20261130T230100-aaaaaa"
_SIZING_REL = "state/sizings/2026-11-30-resume.yaml"


@pytest.fixture
def halted(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    doc = {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "M", "provisional": True},
        "route": "plan", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "build the op"}],
        "interaction_mode": "pm", "deliverable_id": "dlv-resume-abc123",
        "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "yes", "on": "2026-11-30", "mode": "pm"}},
    }
    (tmp_path / _SIZING_REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    text = {"plan": _BLITZ_V1}
    monkeypatch.setattr(ask_plan_blitz, "load_plan_blitz_text", lambda plugin_root=None: text["plan"])
    monkeypatch.setattr(hrr, "engine_sha", lambda: "e" * 40)
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)
    halted_run.write_halt_marker(record_dir(tmp_path, _HALTED_RUN), halted="criterion", sizing_rel=_SIZING_REL, run_base_sha="a" * 40)
    return tmp_path, text


def test_a_stored_resume_script_is_recomposed_when_the_embedded_workflow_text_changes(halted):
    """Incident: f7d0ea's stored resume script 6b47d491 (composed_by 91a6c36784) embedded the plan-blitz text of 23:01Z,
    so 592c5f-1 halted on an agent type DoE f9d7f6c3f0 added at 23:09Z; reuse was keyed on the engine sha alone."""
    root, text = halted
    record = hrb.build(root, _HALTED_RUN)
    kept = record_dir(root, _HALTED_RUN) / hrb.COMPOSED_SCRIPT_FILE
    assert "blitz-v1" in kept.read_text(encoding="utf-8")

    kept.write_text("// stored bytes", encoding="utf-8")
    assert hrb.recompose_script(root, _HALTED_RUN) == ("// stored bytes", "")  # unchanged text: the stored bytes

    text["plan"] = _BLITZ_V2
    rebuilt, why = hrb.recompose_script(root, _HALTED_RUN)
    assert why == "" and rebuilt != "// stored bytes", why
    assert "blitz-v2" in rebuilt and "blitz-v1" not in rebuilt
    assert kept.read_text(encoding="utf-8") == rebuilt
    assert record["composed_script_rel"]
