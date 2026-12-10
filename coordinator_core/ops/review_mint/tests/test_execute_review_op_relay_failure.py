"""A relayed review-wave op that fails surfaces as an op failure carrying its error text, never as a review verdict."""
import dataclasses
import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.review_mint.execute_review import compose_execute_review
from coordinator_core.ops.review_mint.tests.test_execute_review import _STAGE_SCHEMAS, _ratio_review
from coordinator_core.ops.review_mint.tests.test_execute_review_op_entry import _with_op

OP_ERROR = "dispatch.test_leg: plan 'state/mise-inventory/x.spine.md' carries no plan_id"


def _relay_only_phases():
    review = _with_op(_ratio_review(), per="run")
    only_op = dataclasses.replace(review, review_wave=[review.review_wave[-1]])
    return dict(compose_execute_review(
        only_op, stage_schemas=_STAGE_SCHEMAS, plan_path="docs/plans/example.md", run_base_sha="a" * 40,
        declared_paths=["x.py"], executor_rows=9,
    ))


def _relay_schema(block: str) -> dict:
    tail = block[block.index("coordinator:op-relay"):]
    start = tail.index("schema: ") + len("schema: ")
    return json.JSONDecoder().raw_decode(tail[start:])[0]


def _run(reply, replies=None):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    block = _relay_only_phases()["Review wave"]
    body = "\n".join(ln for ln in block.splitlines() if not ln.lstrip().startswith("phase("))
    prep = {"verdict": "SINGLE", "product_files": 1, "slices": [], "whole_diff_path": "d/w.diff",
            "whole_diff_sidecars": {"personas": []}}
    script = (
        f"const _reviewPrep = {json.dumps(prep)}; const _verifyOnly = false; const _prompts = []; const _logs = [];\n"
        "const engineOp = Object.assign(async () => null, { directRun: false });\n"
        "const log = (m) => _logs.push(m);\n"
        f"const _replies = {json.dumps(replies or [reply])}; let _n = 0;\n"
        "const agent = async (p, o) => { _prompts.push(p); return _replies[Math.min(_n++, _replies.length - 1)]; };\n"
        "const parallel = (fns) => Promise.all(fns.map(f => f()));\n"
        f"(async () => {{ {body}\n console.log(JSON.stringify({{ prompts: _prompts, wave: _reviewWave, notRun: _waveNotRun, logs: _logs }})); }})();"
    )
    out = subprocess.run([node, "-"], input=script, capture_output=True, text=True, check=True,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return json.loads(out.stdout)


def test_the_relay_schema_lets_the_relay_return_the_op_error_instead_of_a_verdict():
    schema = _relay_schema(_relay_only_phases()["Review wave"])
    assert "op_error" in schema["properties"]
    assert "verdict" not in schema.get("required", [])


def test_the_relay_prompt_tells_the_relay_to_return_a_failed_ops_error_text():
    result = _run({"op_error": OP_ERROR})
    assert "op_error" in result["prompts"][0]


def test_a_failed_op_reply_is_a_not_run_slot_carrying_the_error_not_a_review_verdict():
    result = _run({"op_error": OP_ERROR})
    assert result["wave"][-1] is None
    assert [n["reason"] for n in result["notRun"]] and OP_ERROR in result["notRun"][0]["reason"]
    assert len(result["prompts"]) == 1, "a failed op is not re-relayed"


def test_a_real_verdict_reply_still_fills_the_slot():
    reply = {"verdict": "APPROVED", "findings": 0}
    result = _run(reply)
    assert result["wave"][-1] == reply
    assert result["notRun"] == []
