"""A review-wave dispatch.test_leg slot that resolves null is re-run in-wave up to TEST_INFRA_RETRY_LIMIT."""

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit.clean_overlay_verify import TEST_INFRA_RETRY_LIMIT
from coordinator_core.ops.review_mint import execute_review as er
from coordinator_core.ops.review_mint.tests.test_execute_review_op_entry import _compose, _with_op
from coordinator_core.ops.review_mint.tests.test_execute_review import _ratio_review


def _wave_block() -> str:
    return dict(_compose(_with_op(_ratio_review(), per="run")))["Review wave"]


def test_the_test_leg_thunk_retries_up_to_the_imported_bound():
    block = _wave_block()
    assert f"_t < {TEST_INFRA_RETRY_LIMIT} && !_r" in block
    assert block.count("const _go = ") == 1


def test_the_retry_bound_is_read_from_the_constant_not_hardcoded(monkeypatch):
    monkeypatch.setattr(er, "TEST_INFRA_RETRY_LIMIT", 3)
    block = _wave_block()
    assert "_t < 3 && !_r" in block
    assert "returned no review after 3 retries" in block


def test_the_not_run_push_follows_the_retry_and_names_the_bound():
    block = _wave_block()
    expected = "returned no review after 1 retry" if TEST_INFRA_RETRY_LIMIT == 1 else "retries"
    assert expected in block
    assert block.index("_t < ") < block.index("agent_type: 'dispatch.test_leg', reason: 'returned no review")


def test_a_non_test_leg_slot_gets_no_retry_suffix():
    block = _wave_block()
    suffixed = [ln for ln in block.splitlines() if " after " in ln and "returned no review" in ln]
    assert suffixed and all("agent_type: 'dispatch.test_leg'" in ln for ln in suffixed)


def _run(direct_replies, verify_only=False):
    """Run the emitted wave under node with engineOp scripted to return `direct_replies` in turn."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    body = "\n".join(ln for ln in _wave_block().splitlines() if not ln.lstrip().startswith("phase("))
    prep = {"verdict": "SINGLE", "product_files": 1, "slices": [], "whole_diff_path": "d/w.diff",
            "whole_diff_sidecars": {"personas": []}}
    script = (
        f"const _reviewPrep = {json.dumps(prep)}; const _verifyOnly = {json.dumps(verify_only)}; let _calls = 0;\n"
        f"const _replies = {json.dumps(direct_replies)};\n"
        "const engineOp = Object.assign(async () => _replies[_calls++] ?? null, { directRun: true });\n"
        "const log = () => {};\n"
        "const agent = async () => ({ verdict: 'APPROVED' });\n"
        "const parallel = (fns) => Promise.all(fns.map(f => f()));\n"
        f"(async () => {{ {body}\n console.log(JSON.stringify({{ calls: _calls, wave: _reviewWave, notRun: _waveNotRun }})); }})();"
    )
    out = subprocess.run(
        [node, "-"], input=script, capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return json.loads(out.stdout)


def test_a_null_test_leg_is_re_run_and_a_later_reply_lands():
    replies = [None] * TEST_INFRA_RETRY_LIMIT + [{"verdict": "PASS"}]
    result = _run(replies)
    assert result["calls"] == TEST_INFRA_RETRY_LIMIT + 1
    assert result["wave"][-1] == {"verdict": "PASS"}
    assert not [n for n in result["notRun"] if n["agent_type"] == "dispatch.test_leg"]


def test_a_test_leg_still_null_after_the_bound_is_recorded_not_run_once():
    result = _run([None] * (TEST_INFRA_RETRY_LIMIT + 5))
    assert result["calls"] == TEST_INFRA_RETRY_LIMIT + 1
    entries = [n for n in result["notRun"] if n["agent_type"] == "dispatch.test_leg"]
    assert len(entries) == 1
    assert entries[0]["reason"].startswith("returned no review after ")


def test_a_test_leg_that_already_recorded_a_skip_is_not_re_run():
    result = _run([None] * 5, verify_only=True)
    assert result["calls"] == 0
    entries = [n for n in result["notRun"] if n["agent_type"] == "dispatch.test_leg"]
    assert [e["reason"] for e in entries] == ["skipped: verify-only"]
