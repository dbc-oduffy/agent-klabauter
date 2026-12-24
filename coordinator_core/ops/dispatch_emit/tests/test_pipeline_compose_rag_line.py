"""Composer: every engine-spawned pipeline worker prompt states example-retrieval-repo-first on a served repo, none on an unserved one."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.bash_guards import _rag_serving
from coordinator_core.ops.dispatch_emit.pipeline_compose import compose_chain_script, compose_pipeline_script
from coordinator_core.ops.dispatch_emit.tests.pipeline_graph import agent_graph
from coordinator_core.ops.dispatch_emit.tests.test_pipeline_compose_brief_and_halt import _segment, _stage

_MARK = "Code lookup: example-retrieval-repo first."
_PROMPT_HEAD = "(RELAY + REVISIONS + '\\n\\n' + "


def _script(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, served: bool, rag_root: str | None) -> str:
    monkeypatch.setattr(_rag_serving, "serves_repo", lambda cwd=None: served)
    manifest, inputs, schedule = _segment(tmp_path, "p", [_stage("a"), _stage("b", depends_on=["a"])])
    return compose_pipeline_script(manifest, inputs, schedule, run_id="r1", agent_type_host=None, rag_root=rag_root)


def test_served_repo_worker_prompts_carry_the_line_through_revisions(tmp_path, monkeypatch):
    script = _script(tmp_path, monkeypatch, True, tmp_path.as_posix())
    assert script.count(_MARK) == 1
    assert script.count("const REVISIONS = ") == 1 and _MARK in script.split("const REVISIONS = ", 1)[1].split("\n", 1)[0]
    assert script.count(_PROMPT_HEAD) == len(agent_graph(script)) == 3  # rag-prefetch + stages a, b


def test_unserved_repo_carries_no_line(tmp_path, monkeypatch):
    assert _MARK not in _script(tmp_path, monkeypatch, False, tmp_path.as_posix())


def test_no_rag_root_carries_no_line_even_when_served(tmp_path, monkeypatch):
    assert _MARK not in _script(tmp_path, monkeypatch, True, None)


def test_chain_close_agent_prompt_does_not_carry_the_line(tmp_path, monkeypatch):
    monkeypatch.setattr(_rag_serving, "serves_repo", lambda cwd=None: True)
    close = {"op": "research.close", "params": {"run_id": "r1"}}
    script = compose_chain_script(
        [_segment(tmp_path, "main", [_stage("work")])], run_id="r1", agent_type_host=None,
        next_action=close, rag_root=tmp_path.as_posix(),
    )
    relay = script.split("const closeInRun", 1)[1]
    assert _MARK not in relay


def test_a_preamble_carrying_the_plugin_token_or_the_line_gets_no_second_line(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import emit

    monkeypatch.setattr(_rag_serving, "serves_repo", lambda cwd=None: True)
    for carried in ("intro\nEXAMPLE-RETRIEVAL-REPO-FIRST: example-retrieval-repo is running here", f"intro\n{_MARK} select it"):
        assert emit._with_example_retrieval_repo_line(carried, tmp_path) == carried
    assert _MARK in emit._with_example_retrieval_repo_line("intro", tmp_path)


def test_ue_tier_revisions_state_the_cadence_once_and_other_tiers_do_not(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import rag_use

    monkeypatch.setattr(rag_use, "load_gated_roles", lambda *a, **k: {"ue_cadence": {"window_tool_calls": 9, "min_rag_calls": 2}})
    monkeypatch.setattr(rag_use, "rag_tier", lambda root, **kw: "ue")
    script = _script(tmp_path, monkeypatch, True, tmp_path.as_posix())
    assert script.count("every window of 9 tool calls") == 1
    assert "every window of 9 tool calls" in script.split("const REVISIONS = ", 1)[1].split("\n", 1)[0]
    monkeypatch.setattr(rag_use, "rag_tier", lambda root, **kw: "rag")
    assert "every window of" not in _script(tmp_path, monkeypatch, True, tmp_path.as_posix())


def _bound(reply: str) -> str:
    import json
    import shutil
    import subprocess

    from coordinator_core.ops.dispatch_emit.pipeline_compose import _RAG_BOUND_JS

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    prog = (
        "const _RAG_MARK = 'RAG-MARK'; const _RAG_CAP = 4000; const log = () => {};\n"
        + _RAG_BOUND_JS
        + f"\nprocess.stdout.write(JSON.stringify(_ragBound({json.dumps(reply)})));"
    )
    return json.loads(subprocess.run([node, "-e", prog], capture_output=True, text=True, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout)


@pytest.mark.parametrize("reply", ["BLOCKED: the corpus is down", "e.g. nothing found. end.Next steps follow."])
def test_rag_bound_drops_a_blocked_or_citation_less_reply(reply):
    assert _bound(reply) == ""


@pytest.mark.parametrize("reply", ["pipeline_compose.py:168 - the bound", "coordinator_core/ops/x - the bound"])
def test_rag_bound_keeps_a_cited_reply(reply):
    assert _bound(reply).endswith(reply)


def test_plugin_token_preamble_gets_the_repo_key_sentence_once(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import emit

    monkeypatch.setattr(_rag_serving, "serves_repo", lambda cwd=None: True)
    monkeypatch.setattr(_rag_serving, "rag_repo_key", lambda cwd=None: "repos.x")
    out = emit._with_example_retrieval_repo_line("intro\nEXAMPLE-RETRIEVAL-REPO-FIRST: running", tmp_path)
    assert out.count('repo="repos.x"') == 1 and _MARK not in out
    assert emit._with_example_retrieval_repo_line(out, tmp_path) == out
