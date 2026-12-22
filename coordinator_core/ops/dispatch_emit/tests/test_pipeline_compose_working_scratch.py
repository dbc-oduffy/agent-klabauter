"""The composed shared prompt head binds the working scratch once, labels the run's own files, and fills {{run_id}}."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

from coordinator_core.ops.dispatch_emit.pipeline_compose import compose_chain_script
from coordinator_core.ops.dispatch_emit.pipeline_contract import Manifest, RUN_DIR_ROOT
from coordinator_core.ops.dispatch_emit.pipeline_run import REVISIONS_MARKER, finished_rel, revisions_rel
from coordinator_core.ops.dispatch_emit.tests.test_pipeline_compose import _structured, agent_graph

_RUN = "pipeline-research-20261222T011519-ead2b3"
_SCRATCH = "scratch/warp/pipeline-research-20261220T011024-ead2b3"
_OWN = "(the run's own file, not the working scratch)"


def _compose(scratch_dir: str, *, template: str | None = None) -> str:
    manifest, inputs, schedule = _structured()
    if template is not None:
        manifest = Manifest(**{**manifest.__dict__, "templates": {**manifest.templates, "scout.md": template}})
    inputs = replace(inputs, scratch_dir=scratch_dir)
    return compose_chain_script([(manifest, inputs, schedule)], run_id=_RUN, agent_type_host=None)


def _const(script: str, name: str) -> str:
    line = next(ln for ln in script.splitlines() if ln.startswith(f"const {name} = "))
    return json.loads(line[len(f"const {name} = "):-1])


def test_re_emit_into_another_scratch_binds_it_once_and_labels_run_own_files() -> None:
    script = _compose(_SCRATCH)
    revisions, finish = _const(script, "REVISIONS"), _const(script, "FINISH")
    bindings = [ln for ln in revisions.split("\n") if ln.startswith("Working scratch: ")]
    assert bindings == [
        f"Working scratch: {_SCRATCH}. Read and write every stage input and output under the working scratch; "
        "never derive a path from the run id."
    ]
    assert script.count("Working scratch: ") == 1
    assert f"Revisions file: {revisions_rel(_RUN)} {_OWN} " in revisions
    assert f"{finished_rel(_RUN)} {_OWN}." in finish
    assert f"Run id: {_RUN} (this run's own files: revisions.md, finished.md under {RUN_DIR_ROOT}/{_RUN}/)." in revisions
    assert script.count("(RELAY + REVISIONS + '\\n\\n' + ") == len(agent_graph(script))


def test_standalone_run_differs_from_the_legacy_head_only_by_the_binding_lines() -> None:
    run_dir = f"{RUN_DIR_ROOT}/{_RUN}"
    script = _compose(run_dir)
    revisions, finish = _const(script, "REVISIONS"), _const(script, "FINISH")
    assert _OWN not in revisions and _OWN not in finish
    legacy = f"\n\n{REVISIONS_MARKER} Revisions file: {revisions_rel(_RUN)} (read it if it exists; a later revision governs)."
    assert revisions.startswith(legacy)
    added = revisions[len(legacy):].split("\n\n")[1:]
    assert [part.split(":")[0] for part in added] == ["Working scratch", "Run id"]
    assert finish == f"\n\nOn finishing, write one line, this stage's label, to {finished_rel(_RUN)}."


def test_run_id_placeholder_fills_to_the_new_run_and_a_template_without_it_is_unchanged() -> None:
    with_token = _compose(_SCRATCH, template="Scout {{subject}}: gate --run-id {{run_id}} in {{scratch_dir}}")
    assert f"gate --run-id {_RUN} in {_SCRATCH}/A" not in with_token  # scratch_dir stays the segment dir, not rewritten
    assert f"gate --run-id {_RUN} in {_SCRATCH}" in with_token
    assert "{{run_id}}" not in with_token
    literal = _compose(_SCRATCH, template=f"Scout {{{{subject}}}}: gate --run-id {_RUN} in {{{{scratch_dir}}}}")
    assert with_token == literal
    plain = "Scout {{subject}}: {{brief}} depth={{flags.depth}}"
    assert "{{" not in _compose(_SCRATCH, template=plain).split("const REVISIONS")[0]
