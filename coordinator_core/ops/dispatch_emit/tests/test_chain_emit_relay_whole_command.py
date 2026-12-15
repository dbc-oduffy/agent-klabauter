"""The chain-emit relay prompt keeps its whole `dispatch.emit` command after literal staging.

Run: python -m pytest coordinator_core/ops/dispatch_emit/tests/test_chain_emit_relay_whole_command.py -q
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

from coordinator_core.ipc import _REGISTRY
from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit import op
from coordinator_core.ops.dispatch_emit.ask_staged_prompts import stage

_RUN = "run-1"
_HEAD = "A large static head sentence the relay must follow. " * 30


def _run_node(code: str) -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    out = subprocess.run([node, "-e", code], capture_output=True, text=True, timeout=30,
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


def test_carry_cannot_be_opened_through_a_sibling_run_alias(tmp_path):
    owner = tmp_path / "state" / "warp" / "ask-20261114T192247-8a366b"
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
