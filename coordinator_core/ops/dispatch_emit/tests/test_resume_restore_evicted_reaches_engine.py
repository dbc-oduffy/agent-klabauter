"""The ask-level resume script's restore-evicted step reaches `dispatch.restore_evicted` with no bound `engineOp`.

Production form: `halt_pauses.resume_paused` (default arguments) composes `resume-script.workflow.mjs` for a halted
run whose record holds the eviction files; the script text up to the end of its restore step runs under node.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_compose, halt_pauses, halt_resume_record as hrr, halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE
from coordinator_core.ops.dispatch_emit.halt_tree_evict import EVICTED_FILE

pytestmark = pytest.mark.spawns_process

_NODE = shutil.which("node")
REL = "state/sizings/2026-10-16-refire-c2.yaml"
RUN = "warp-2026-10-16-refire-c2-20260101T000000-aaaaaa"
BLITZ = "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n"
_RESTORE_END = "reason: 'restore-evicted: '"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: BLITZ)
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)
    monkeypatch.setattr(hrr, "engine_sha", lambda: "e" * 40)
    monkeypatch.setattr(halt_pauses, "_native_resume_fields", lambda *_a: {"native": False})
    doc = {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "XS", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "build the op"}],
        "interaction_mode": "pm", "deliverable_id": "dlv-refire-abc123",
        "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "yes", "on": "2026-10-16", "mode": "pm"}},
    }
    (tmp_path / REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return tmp_path


def _resume_script(repo: Path) -> str:
    rd = record_dir(repo, RUN)
    halted_run.write_halt_marker(rd, halted="criterion_not_met", sizing_rel=REL, run_base_sha="a" * 40)
    (rd / EVICTED_FILE).write_text("{}", encoding="utf-8")
    (rd / WITHHELD_OWN_DELTA_FILE).write_text("{}", encoding="utf-8")
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert reply["exit_code"] == 0, reply
    return Path(reply["script_path"]).read_text(encoding="utf-8")


def _fire_restore_step(script: str, *, engine_op_js: str, agent_reply: dict | None) -> dict:
    """Run the composed script up to the end of its restore step; `past` marks a step that did not halt."""
    cut = script.index("\n  }\n", script.index(_RESTORE_END)) + len("\n  }")
    tier = re.search(r"function __agentTier\(o\)\{[^\n]*\}\n", script)
    assert tier, "the delivered script declares no __agentTier"
    body = script[:cut].replace("export const meta", "const meta", 1) + "\n" + tier.group(0)
    program = (
        "globalThis.calls = [];\n"
        "globalThis.log = () => {};\n"
        f"{engine_op_js}\n"
        "globalThis.agent = async (prompt, opts) => { calls.push({ prompt: String(prompt), label: opts.label, "
        f"agentType: opts.agentType }}); return {json.dumps(agent_reply)}; }};\n"
        "(async () => {\n" + body + "\nreturn { past: true };\n})()"
        ".then((r) => console.log(JSON.stringify({ result: r, calls })))"
        ".catch((e) => console.log(JSON.stringify({ threw: String((e && e.message) || e) })));\n"
    )
    out = subprocess.run(
        [_NODE, "-e", program], capture_output=True, text=True, timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


_NO_ENGINE_OP = ""


@pytest.mark.skipif(_NODE is None, reason="node is not installed")
def test_a_resume_script_with_no_engine_op_relays_dispatch_restore_evicted_and_passes(repo: Path) -> None:
    script = _resume_script(repo)
    fired = _fire_restore_step(script, engine_op_js=_NO_ENGINE_OP, agent_reply={"paths": {"t.py": {"status": "restored"}}, "refused": None, "error": None})
    assert fired["result"] == {"past": True}
    (call,) = fired["calls"]
    assert call["agentType"] == "coordinator:op-relay"
    staged = Path(re.match(r"Read (\S+\.md)", call["prompt"]).group(1)).read_text(encoding="utf-8")
    assert "dispatch.restore_evicted" in staged and RUN in staged


@pytest.mark.skipif(_NODE is None, reason="node is not installed")
def test_a_refused_relayed_restore_still_halts_the_resume_script(repo: Path) -> None:
    script = _resume_script(repo)
    fired = _fire_restore_step(script, engine_op_js=_NO_ENGINE_OP, agent_reply={"paths": None, "refused": "restore-nothing", "error": None})
    assert fired["result"]["halted"] == "refusal"
    assert fired["result"]["reason"] == "restore-evicted: restore-nothing"
    assert "engineOp unavailable" not in json.dumps(fired)


@pytest.mark.skipif(_NODE is None, reason="node is not installed")
def test_a_failed_relay_halts_naming_the_command_failure_not_a_missing_engine_op(repo: Path) -> None:
    script = _resume_script(repo)
    fired = _fire_restore_step(script, engine_op_js=_NO_ENGINE_OP, agent_reply={"paths": None, "refused": None, "error": "denied"})
    assert fired["result"]["reason"] == "restore-evicted: denied"


@pytest.mark.skipif(_NODE is None, reason="node is not installed")
def test_a_bound_engine_op_is_called_directly_and_no_relay_leg_runs(repo: Path) -> None:
    script = _resume_script(repo)
    engine_op = "globalThis.engineOp = async (op, params) => { calls.push({ op, params }); return { paths: {}, refused: null }; };"
    fired = _fire_restore_step(script, engine_op_js=engine_op, agent_reply=None)
    assert fired["result"] == {"past": True}
    assert fired["calls"] == [{"op": "dispatch.restore_evicted", "params": {"run_id": RUN}}]
