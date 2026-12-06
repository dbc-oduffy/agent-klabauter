"""research.close: a cadence halt's next_action is a dispatch.emit call that re-spawns exactly the halted agents; other halts keep the prose."""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import research_close
from coordinator_core.ops.dispatch_emit import op as op_module
from coordinator_core.ops.dispatch_emit.halt_remedy_class import is_mechanical
from coordinator_core.ops.dispatch_emit.op import _dispatch_emit
from coordinator_core.ops.research_close import _handler

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
RUN = "pipeline-research-20261203T174119-a04b6e"
BATCHES = ["b1", "b2", "b3", "b4", "b5"]

_MANIFEST = """\
schema_version: 1
pipeline: batch-read
description: Readers fan out over batch ids, one result file each.
inputs:
  brief: required
  scratch_dir: optional
  lists:
    batches:
      kind: strings
stages:
  - id: readers
    phase: Read
    agent_type: coordinator:research-specialist
    model: haiku
    template: reader.md
    fan_out:
      over: inputs.batches
    output: "{{scratch_dir}}/batch-{{item}}.json"
"""


def _agent(label: str, calls: int) -> dict:
    return {"agent_id": f"id-{label}", "agent_type": "coordinator:research-specialist", "label": label, "rag_calls": calls}


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Path:
    content = tmp_path / "doe-content"
    pipe = content / "pipelines" / "batch-read"
    pipe.mkdir(parents=True)
    (pipe / "batch-read.manifest.yaml").write_text(_MANIFEST, encoding="utf-8")
    (pipe / "reader.md").write_text("Read batch {{item}} into {{stage.readers.output}}", encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
    monkeypatch.setattr(op_module, "read_content_root", lambda: "doe")
    monkeypatch.setattr(op_module, "content_root_for", lambda _root: content)
    r = tmp_path / "repo"
    (r / "scratch/run").mkdir(parents=True)
    (r / "brief.md").write_text("read", encoding="utf-8")
    for batch in BATCHES:
        (r / f"scratch/run/batch-{batch}.json").write_text("{}", encoding="utf-8")
    for args in (["init", "-q"], ["add", "-A"]):
        subprocess.run(["git", *args], cwd=r, check=True, capture_output=True, creationflags=_NOWIN)
    return r


def _rerun_emit(repo: Path) -> dict:
    return {
        "pipeline": "batch-read", "brief": "brief.md", "target_root": str(repo), "session_id": "sess-1",
        "lists": {"batches": BATCHES}, "scratch_dir": "scratch/run", "fanout_group": "split",
    }


def _close(repo: Path, tmp_path: Path, monkeypatch, halted_by: dict, **extra) -> dict:
    scratch = tmp_path / "scratch-run"
    scratch.mkdir(exist_ok=True)
    monkeypatch.setattr(
        research_close, "_rag_gate", lambda *_a, **_k: {"halted_by": halted_by, "per_worker": []})
    monkeypatch.setattr(research_close, "_stamp_rag_use", lambda *_a, **_k: None)
    params = {"scratch_dir": str(scratch), "tier": "corpus", "run_id": RUN, "topic_slug": "topic", "session_id": "s", **extra}
    return asyncio.run(_handler(params, repo / ".git"))


def test_cadence_halt_on_two_of_n_agents_reemits_exactly_those_two(repo, tmp_path, monkeypatch):
    agents = [_agent("readers:2", 2), _agent("readers:4", 1)]
    out = _close(repo, tmp_path, monkeypatch, {"halted": "example_retrieval_repo_cadence", "agents": agents},
                 rerun_emit=_rerun_emit(repo))
    assert out["halted"] == "example_retrieval_repo_cadence" and out["committed"] is False
    action = out["next_action"]
    assert action["op"] == "dispatch.emit"
    assert action["params"]["labels"] == ["readers:2", "readers:4"]

    reply = _dispatch_emit(action["params"])
    script = Path(reply["path"]).read_text(encoding="utf-8")
    match = re.search(r"^const RERUN_LABELS = (\[.*\]);$", script, re.M)
    assert match and json.loads(match.group(1)) == ["readers:2", "readers:4"]


def test_cadence_halt_without_rerun_emit_keeps_the_prose(repo, tmp_path, monkeypatch):
    out = _close(repo, tmp_path, monkeypatch, {"halted": "example_retrieval_repo_cadence", "agents": [_agent("readers:1", 1)]})
    assert out["next_action"] == f"re-run stage {RUN} with example-retrieval-repo (example_retrieval_repo_cadence)"


def test_cadence_halt_without_labels_keeps_the_prose(repo, tmp_path, monkeypatch):
    out = _close(repo, tmp_path, monkeypatch, {"halted": "example_retrieval_repo_cadence", "agents": [{"label": ""}]},
                 rerun_emit=_rerun_emit(repo))
    assert out["next_action"] == f"re-run stage {RUN} with example-retrieval-repo (example_retrieval_repo_cadence)"


def test_other_halt_kinds_keep_the_prose(repo, tmp_path, monkeypatch):
    out = _close(repo, tmp_path, monkeypatch, {"halted": "example_retrieval_repo_unused", "agents": [_agent("readers:1", 0)]},
                 rerun_emit=_rerun_emit(repo))
    assert out["next_action"] == f"re-run stage {RUN} with example-retrieval-repo (example_retrieval_repo_unused)"


def test_cadence_is_classed_mechanical():
    assert is_mechanical("example_retrieval_repo_cadence") is True
