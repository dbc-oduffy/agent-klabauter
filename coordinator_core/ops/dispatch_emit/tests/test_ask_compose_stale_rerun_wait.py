"""ask_compose: the commit stage waits on a pending stale-test rerun off-engine and re-sends its own commit."""

from __future__ import annotations

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose import _compose

_LOOP = (
    "while (!_halted && _commit && _commit.refused === 'ledger-unmet' && _commit.stale_rerun_pending "
    f"&& _srWaits < {ask_compose.STALE_RERUN_MAX_WAITS}) {{"
)


def _script() -> str:
    return _compose(in_run_commit=True, script_path="x.mjs")


def _loop_block(script: str) -> str:
    return script.split(_LOOP, 1)[1].split("\n    }\n", 1)[0]


def test_commit_stage_carries_the_bounded_stale_rerun_loop():
    script = _script()
    assert script.count(_LOOP) == 1
    assert ask_compose.STALE_RERUN_MAX_WAITS == 2
    block = _loop_block(script)
    assert "_srWaits++;" in block
    assert block.index("stale-rerun-wait") < block.index("_commit = await _commitStage()")


def test_loop_sits_after_the_awaiting_loop_and_before_the_red_refusal_handling():
    script = _script()
    assert (
        script.index("_commit.awaiting && _awaits < 2")
        < script.index(_LOOP)
        < script.index("const _redSeen = [];")
    )


def test_wait_agent_prompt_carries_both_shell_forms_and_the_writes_expression():
    call = ask_compose._stale_rerun_wait_call(head="H", anchor="A", repo_root="REPO", run_id="run-1")
    assert "stale-rerun-wait" in call
    assert "coordinator_core.ops.dispatch_emit.ledger_stale_rerun" in call
    assert call.count("--wait --root REPO --run-id run-1 --writes") == 2
    assert "Bash:" in call and "PowerShell:" in call
    assert "_commit.stale_rerun_pending?.writes" in call
    assert "run_in_background" in call


def test_exhaustion_rewrites_the_error_to_name_resume_paused_never_land_run():
    text = ask_compose.STALE_RERUN_EXHAUSTED_ERROR
    assert "dispatch.resume_paused" in text
    assert "dispatch.land_run" not in text and "re-send" not in text
    script = _script()
    rewrite = (
        "if (!_halted && _commit && _commit.refused === 'ledger-unmet' && _commit.stale_rerun_pending) { "
        "_commit = { ..._commit, error: "
    )
    assert script.count(rewrite) == 1
    tail = script.split(rewrite, 1)[1].split("\n", 1)[0]
    assert "dispatch.resume_paused" in tail and "dispatch.land_run" not in tail


def test_commit_reply_schema_and_prompt_carry_the_pending_field():
    props = ask_compose._COMMIT_SCHEMA["properties"]
    assert props["stale_rerun_pending"] == {"type": ["object", "null"]}
    assert "stale_rerun_pending" in _script()


_STRANDED_GUARD = (
    "if (!_halted && _commit && _commit.refused === 'ledger-unmet' && _commit.stranded_green) { "
)


def test_commit_stage_halts_stranded_green_unlanded_naming_run_and_writes():
    script = _script()
    assert script.count(_STRANDED_GUARD) == 1
    block = script.split(_STRANDED_GUARD, 1)[1].split("\n", 1)[0]
    assert f"halted: {ask_compose._lit(ask_compose.HALT_STRANDED_GREEN_UNLANDED)}" in block
    assert "_sg.run_id" in block and "_sg.writes" in block and "_sgWrites.join" in block
    assert script.index("_commit.stale_rerun_pending) { _commit = {") < script.index(_STRANDED_GUARD)
    assert script.index(_STRANDED_GUARD) < script.index("const _redSeen = [];")


def test_commit_reply_schema_and_land_prompt_carry_stranded_green():
    assert ask_compose._COMMIT_SCHEMA["properties"]["stranded_green"] == {"type": ["object", "null"]}
    assert "awaiting, stale_rerun_pending, stranded_green, sizing_shipped" in _script()
    assert "stranded_green" in ask_compose._COMMIT_SCHEMA["properties"]
