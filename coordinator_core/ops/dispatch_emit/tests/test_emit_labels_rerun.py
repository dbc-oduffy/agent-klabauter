"""dispatch.emit pipeline route, labels: only the listed fan-out agents are spawned, even when their output exists."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import op as op_module, rag_use
from coordinator_core.ops.dispatch_emit.cli import _build_parser
from coordinator_core.ops.dispatch_emit.op import _dispatch_emit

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


@pytest.fixture
def repo(monkeypatch, tmp_path):
    content = tmp_path / "doe-content"
    pipe = content / "pipelines" / "batch-read"
    pipe.mkdir(parents=True)
    (pipe / "batch-read.manifest.yaml").write_text(_MANIFEST, encoding="utf-8")
    (pipe / "reader.md").write_text("Read batch {{item}} into {{stage.readers.output}}", encoding="utf-8")
    monkeypatch.setattr(op_module, "read_content_root", lambda: "doe")
    monkeypatch.setattr(op_module, "content_root_for", lambda _root: content)
    root = tmp_path / "repo"
    (root / "scratch/run").mkdir(parents=True)
    (root / "brief.md").write_text("read", encoding="utf-8")
    for batch in ("b1", "b2", "b3", "b4"):
        (root / f"scratch/run/batch-{batch}.json").write_text("{}", encoding="utf-8")
    return root


def _emit(root, **extra):
    return _dispatch_emit({
        "pipeline": "batch-read", "brief": "brief.md", "target_root": str(root),
        "session_id": "sess-1", "lists": {"batches": ["b1", "b2", "b3", "b4"]},
        "scratch_dir": "scratch/run", "fanout_group": "split", **extra,
    })


def _script(reply):
    return Path(reply["path"]).read_text(encoding="utf-8")


def _rerun_labels(script):
    match = re.search(r"^const RERUN_LABELS = (\[.*\]);$", script, re.M)
    return json.loads(match.group(1)) if match else None


def test_labels_name_exactly_the_agents_the_script_spawns(repo):
    script = _script(_emit(repo, labels=["readers:2", "readers:4"]))

    assert _rerun_labels(script) == ["readers:2", "readers:4"]
    assert "RERUN_LABELS.includes(" in script
    assert "Promise.resolve(null)" in script


def test_absent_labels_leaves_the_script_without_a_label_filter(repo):
    script = _script(_emit(repo))

    assert _rerun_labels(script) is None
    assert "RERUN_LABELS" not in script


def test_labels_do_not_change_the_script_beyond_the_filter(repo):
    plain = _script(_emit(repo))
    labelled = _script(_emit(repo, labels=["readers:1"]))

    def strip(text):
        text = re.sub(r"^const RERUN_LABELS = .*\n", "", text, flags=re.M)
        text = re.sub(r"\(RERUN_LABELS\.includes\([^)]*\) \? ", "", text)
        text = text.replace(" : Promise.resolve(null))", "")
        return re.sub(r"(run-id|name:)[^\n]*", "", text)

    assert strip(labelled).count("agent(") == strip(plain).count("agent(")


@pytest.mark.parametrize("bad", [[], "readers:1", [""], [1], ["readers:1", None]])
def test_labels_that_are_not_a_non_empty_list_of_strings_are_refused(repo, bad):
    with pytest.raises(ValueError, match="labels must be a non-empty list"):
        _emit(repo, labels=bad)


def test_labels_without_a_pipeline_are_refused(repo):
    with pytest.raises(ValueError, match="labels is a pipeline-route option"):
        _dispatch_emit({"labels": ["readers:1"], "target_root": str(repo), "session_id": "sess-1"})


def test_cli_labels_flag_reaches_the_op_param():
    args = _build_parser().parse_args(["--labels", "readers:2", "readers:4"])

    assert args.labels == ["readers:2", "readers:4"]


@pytest.mark.parametrize("bad", [["nosuchstage:1"], ["readers:0"], ["readers"], ["readers:2", "readers:x"], ["readers:5"], ["readers:99"]])
def test_labels_matching_no_fan_out_agent_are_refused(repo, bad):
    with pytest.raises(Exception, match="match no fan-out agent"):
        _emit(repo, labels=bad)


def test_labels_of_a_known_stage_are_still_accepted(repo):
    assert _rerun_labels(_script(_emit(repo, labels=["readers:4"]))) == ["readers:4"]
    assert _rerun_labels(_script(_emit(repo, labels=["readers:1", "readers:4"]))) == ["readers:1", "readers:4"]


def test_a_cadence_halt_on_two_of_four_agents_next_action_re_emits_exactly_those_two(repo):
    from coordinator_core.ops.dispatch_emit.pipeline_manifest import PipelineInputs, load_manifest, validate
    from coordinator_core.ops.research_close import _halt_next_action

    manifest = load_manifest(op_module.content_root_for(repo), "batch-read")
    inputs = PipelineInputs(
        brief="brief.md", subjects=(), scratch_dir="scratch/run", flags={},
        lists={"batches": ["b1", "b2", "b3", "b4"]}, validator=None,
    )
    rerun_emit = op_module._cadence_rerun_emit(repo, [(manifest, inputs, validate(manifest, inputs))], {})
    halted_by = {
        "halted": rag_use.HALT_PROJECT_RAG_CADENCE,
        "agents": [
            {"label": "readers:2", "rag_calls": 1},
            {"label": "readers:4", "rag_calls": 3},
            {"label": "readers:2", "rag_calls": 1},
        ],
    }

    next_action = _halt_next_action("run-1", halted_by, rerun_emit)

    assert next_action["op"] == "dispatch.emit"
    assert next_action["params"]["labels"] == ["readers:2", "readers:4"]
    reply = _dispatch_emit({**next_action["params"], "session_id": "sess-1"})
    assert _rerun_labels(_script(reply)) == ["readers:2", "readers:4"]
    assert "RERUN_LABELS.includes(" in _script(reply)


def test_a_cadence_halt_without_a_rerun_emit_keeps_the_prose_next_action():
    from coordinator_core.ops.research_close import _halt_next_action

    halted_by = {"halted": rag_use.HALT_PROJECT_RAG_CADENCE, "agents": [{"label": "readers:2"}]}

    assert isinstance(_halt_next_action("run-1", halted_by, None), str)


def test_the_research_route_rerun_emit_is_consumed_by_dispatch_emit_labels(repo):
    from dataclasses import replace

    from coordinator_core.ops.dispatch_emit.pipeline_manifest import PipelineInputs, load_manifest, validate

    manifest = load_manifest(op_module.content_root_for(repo), "batch-read")
    inputs = PipelineInputs(
        brief="brief.md", subjects=(), scratch_dir="scratch/run", flags={},
        lists={"batches": ["b1", "b2", "b3", "b4"]}, validator=None,
    )
    rerun = op_module._cadence_rerun_emit(repo, [(manifest, inputs, validate(manifest, inputs))], {"fanout_group": "split"})
    assert rerun["pipeline"] == "batch-read" and rerun["fanout_group"] == "split"
    reply = _dispatch_emit({**rerun, "session_id": "sess-1", "labels": ["readers:2", "readers:4"]})
    assert _rerun_labels(_script(reply)) == ["readers:2", "readers:4"]
    assert op_module._cadence_rerun_emit(repo, [(manifest, replace(inputs, subjects=("x",)), None)], {}) is None
    two = [(manifest, inputs, None), (manifest, replace(inputs, subjects=("x",)), None)]
    assert op_module._cadence_rerun_emit(repo, two, {}) is None


def _chain(repo):
    from dataclasses import replace

    from coordinator_core.ops.dispatch_emit.pipeline_manifest import PipelineInputs, load_manifest, validate

    manifest = load_manifest(op_module.content_root_for(repo), "batch-read")
    root = PipelineInputs(
        brief="brief.md", subjects=(), scratch_dir="scratch/run", flags={},
        lists={"batches": ["b1", "b2", "b3", "b4"]}, validator=None,
    )
    second = replace(root, lists={"batches": ["c1", "c2", "c3"]}, segment_key="second")
    return [(manifest, i, validate(manifest, i)) for i in (root, second)]


def _chain_script(repo, labels):
    from coordinator_core.ops.dispatch_emit.pipeline_compose import compose_chain_script

    return compose_chain_script(
        _chain(repo), run_id="run-1", agent_type_host=None, fanout_group="split", rerun_labels=labels,
    )


def _segment_block_labels(script):
    blocks = re.split(r"^segment\d+: \{$", script, flags=re.M)[1:]
    return [json.loads(m.group(1)) if (m := re.search(r"^const RERUN_LABELS = (\[.*\]);$", b, re.M)) else None for b in blocks]


def test_a_chain_label_names_its_segment_and_a_bare_label_is_the_root_segments(repo):
    script = _chain_script(repo, ("readers:2", "second/readers:3"))

    assert _segment_block_labels(script) == [["readers:2"], ["readers:3"]]
    assert script.count("const RERUN_LABELS") == 2


def test_a_chain_segment_with_no_listed_label_spawns_none_of_its_fan_out(repo):
    assert _segment_block_labels(_chain_script(repo, ("second/readers:1",))) == [[], ["readers:1"]]


def test_chain_labels_naming_no_agent_of_their_segment_are_refused(repo):
    from coordinator_core.ops.dispatch_emit.pipeline_contract import PipelineEmitRefused

    for bad in ("second/readers:4", "readers:5", "nosuch/readers:1"):
        with pytest.raises(PipelineEmitRefused, match="match no fan-out agent"):
            _chain_script(repo, (bad,))


def test_a_two_segment_cadence_halt_re_emits_exactly_the_two_qualified_labels(repo):
    from coordinator_core.ops.dispatch_emit import stage_rag_gate_op
    from coordinator_core.ops.research_close import _halt_next_action

    rerun_emit = op_module._cadence_rerun_emit(
        repo, _chain(repo), {"ask": "survey", "topic_slug": "t", "fanout_group": "split", "output_path": "x.mjs", "session_id": "s"},
    )
    assert rerun_emit == {
        "ask": "survey", "topic_slug": "t", "fanout_group": "split", "research": True,
        "target_root": repo.as_posix(), "scratch_dir": (repo / "scratch/run").as_posix(),
    }
    halted_by = stage_rag_gate_op._with_segments(
        {"halted": rag_use.HALT_PROJECT_RAG_CADENCE, "agents": [
            {"agent_id": "a1", "label": "readers:2"}, {"agent_id": "a2", "label": "readers:3"},
        ]},
        {"a1": (), "a2": ("second",)},
    )
    assert [a["segment"] for a in halted_by["agents"]] == ["", "second"]

    next_action = _halt_next_action("run-1", halted_by, rerun_emit)

    assert next_action["op"] == "dispatch.emit"
    assert next_action["params"]["labels"] == ["readers:2", "second/readers:3"]
    assert next_action["params"]["research"] is True


def test_an_agent_whose_segment_is_unknown_keeps_the_prose_next_action_on_a_chain():
    from coordinator_core.ops.dispatch_emit import stage_rag_gate_op
    from coordinator_core.ops.research_close import _halt_next_action

    halted_by = stage_rag_gate_op._with_segments(
        {"halted": rag_use.HALT_PROJECT_RAG_CADENCE, "agents": [{"agent_id": "a1", "label": "readers:2"}, {"agent_id": "a2", "label": "readers:3"}]},
        {"a1": ("second", "third")},
    )

    assert "segment" not in halted_by["agents"][0] and "segment" not in halted_by["agents"][1]
    assert isinstance(_halt_next_action("run-1", halted_by, {"research": True, "target_root": "r"}), str)


def test_a_sized_single_segment_replays_as_the_research_route_with_unprefixed_labels(repo):
    from dataclasses import replace

    from coordinator_core.ops.dispatch_emit.pipeline_manifest import PipelineInputs, load_manifest, validate
    from coordinator_core.ops.research_close import _halt_next_action

    manifest = load_manifest(op_module.content_root_for(repo), "batch-read")
    inputs = PipelineInputs(
        brief="brief.md", subjects=(), scratch_dir="scratch/run", flags={},
        lists={"batches": ["b1", "b2", "b3", "b4"]}, validator=None,
    )
    one = [(manifest, inputs, validate(manifest, inputs))]
    params = {"from_sizing": "state/sizings/s.yaml", "topic_slug": "t", "fanout_group": "split"}
    rerun_emit = op_module._cadence_rerun_emit(repo, one, params)
    assert rerun_emit == {
        "from_sizing": "state/sizings/s.yaml", "topic_slug": "t", "fanout_group": "split",
        "target_root": repo.as_posix(), "scratch_dir": (repo / "scratch/run").as_posix(),
    }
    assert "pipeline" not in rerun_emit

    halted_by = {"halted": rag_use.HALT_PROJECT_RAG_CADENCE, "agents": [{"label": "readers:2"}, {"label": "readers:4"}]}
    next_action = _halt_next_action("run-1", halted_by, rerun_emit, [])
    assert next_action["op"] == "dispatch.emit"
    assert next_action["params"]["labels"] == ["readers:2", "readers:4"]
    assert next_action["params"]["from_sizing"] == "state/sizings/s.yaml"
    # Other side of each decision: unknown or nested segment_dirs keep the prose; unsized and local-only keep the pipeline shape.
    assert isinstance(_halt_next_action("run-1", halted_by, rerun_emit), str)
    assert isinstance(_halt_next_action("run-1", halted_by, rerun_emit, ["second"]), str)
    assert op_module._cadence_rerun_emit(repo, one, {})["pipeline"] == "batch-read"
    assert op_module._cadence_rerun_emit(repo, one, {**params, "local_only": True})["pipeline"] == "batch-read"
    assert op_module._cadence_rerun_emit(repo, [(manifest, replace(inputs, subjects=("x",)), None)], params) is None
