
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from coordinator_core.hooks import agent_postuse_dispatch as apd  # noqa: E402
from coordinator_core.hooks._envelope import no_advisory, post_advisory  # noqa: E402


@pytest.fixture
def legs(monkeypatch):
    calls: list[tuple[str, dict, object]] = []

    def _stub(label, result):
        async def _run(params, repo_root=None):
            calls.append((label, params, repo_root))
            if isinstance(result, BaseException):
                raise result
            return result

        return _run

    def _install(*specs):
        monkeypatch.setattr(
            apd, "_LEGS", tuple((label, _stub(label, result)) for label, result in specs)
        )
        return calls

    return _install


def test_both_legs_fire_once_with_the_handler_params(legs):
    calls = legs(("first", no_advisory()), ("second", no_advisory()))

    params = {"session_id": "test-session-fanin", "dispatched_agent_id": "abcdef123456"}
    result = asyncio.run(apd._handler(params, repo_root="/repo"))

    assert [label for label, _p, _r in calls] == ["first", "second"]
    assert all(p is params for _l, p, _r in calls)
    assert all(r == "/repo" for _l, _p, r in calls)
    assert result == no_advisory()


def test_a_raising_leg_does_not_suppress_its_sibling(legs, capsys):
    calls = legs(("raiser", RuntimeError("audit log unwritable")), ("sibling", no_advisory()))

    result = asyncio.run(apd._handler({}, repo_root=None))

    assert [label for label, _p, _r in calls] == ["raiser", "sibling"]
    assert result == no_advisory()
    stderr = capsys.readouterr().err
    assert "leg=raiser" in stderr
    assert "RuntimeError" in stderr


def test_advisory_text_from_one_leg_survives_the_merge(legs):
    """Both legs return `no_advisory()` today; the merge must not hardcode that.

    A leg that grows prose later has to be heard without this module being edited --
    the same silent-drop shape `_EAGER_HOOK_MODULES` closes off one level up.
    """
    legs(("quiet", no_advisory()), ("loud", post_advisory("something worth saying")))

    result = asyncio.run(apd._handler({}, repo_root=None))

    assert result["hookSpecificOutput"]["additionalContext"].endswith(
        "something worth saying"
    )


def test_two_advisory_texts_merge_in_leg_order(legs):
    legs(("first", post_advisory("alpha")), ("second", post_advisory("beta")))

    result = asyncio.run(apd._handler({}, repo_root=None))

    context = result["hookSpecificOutput"]["additionalContext"]
    assert context.index("alpha") < context.index("beta")
    assert "\n\n" in context


def test_a_leg_returning_an_unexpected_shape_is_treated_as_silent(legs):
    calls = legs(("odd", "not a dict"), ("sibling", no_advisory()))

    result = asyncio.run(apd._handler({}, repo_root=None))

    assert [label for label, _p, _r in calls] == ["odd", "sibling"]
    assert result == no_advisory()


def test_the_op_is_registered_and_eagerly_imported():
    from coordinator_core import hooks, ipc

    assert "coordinator_core.hooks.agent_postuse_dispatch" in hooks._EAGER_HOOK_MODULES
    assert ipc.get_op_handler("hooks.agent_postuse_dispatch") is not None


def test_scope_and_class_are_the_union_of_the_legs():
    from coordinator_core import op_scopes
    from coordinator_core.authz import classification

    scopes = op_scopes.OP_KEY_SCOPE
    assert scopes["hooks.agent_postuse_dispatch"] == "common_dir"
    assert scopes["hooks.agent_completion_log"] == "common_dir"
    assert scopes["hooks.track_dispatched_agents"] == "common_dir"

    classes = classification.OP_CLASSIFICATION
    assert (
        classes["hooks.agent_postuse_dispatch"]
        == classes["hooks.agent_completion_log"]
        == classification.OpClass.MUTATING
    )


def test_the_folded_legs_stay_registered_for_direct_callers():
    from coordinator_core import ipc

    assert ipc.get_op_handler("hooks.agent_completion_log") is not None
    assert ipc.get_op_handler("hooks.track_dispatched_agents") is not None


# --- terse-reply shaping seam (PostToolUse(Agent) updatedToolOutput) ---------

LONG_BODY = "## Findings\n" + "\n".join(f"detail line {i} " * 8 for i in range(30))
STRUCTURED = "<exit-status>DONE</exit-status>"
SIDECAR_REL = "state/subagent-share/s1/report-a.md"


@pytest.fixture
def shaping_env(legs, monkeypatch, tmp_path):
    from coordinator_core import lifecycle
    from coordinator_core.subagent_sandbox import provision_report

    legs(("quiet", no_advisory()))
    (tmp_path / "state/subagent-share/s1").mkdir(parents=True)
    sidecar = tmp_path / SIDECAR_REL
    sidecar.write_text("---\nverdict: \n---\n", encoding="utf-8")
    monkeypatch.setattr(lifecycle, "git_common_dir", lambda _r: tmp_path)
    monkeypatch.setattr(lifecycle, "main_worktree_root", lambda _c: tmp_path)
    monkeypatch.setattr(provision_report, "_read_sidecar_pointer", lambda *_a, **_k: SIDECAR_REL)
    return tmp_path, sidecar


def _agent_payload(text, agent_id="agent-a"):
    return {
        "session_id": "s1",
        "tool_name": "Agent",
        "tool_input": {"subagent_type": "coordinator:executor"},
        "tool_response": {
            "agentId": agent_id,
            "status": "completed",
            "content": [{"type": "text", "text": text}],
        },
    }


def _set_shaping(monkeypatch, value):
    from coordinator_core.subagent_sandbox import terse_reply

    monkeypatch.setattr(terse_reply, "SHAPING_ENABLED", value)


def test_long_reply_advisory_only_when_shaping_off(shaping_env, monkeypatch):
    from coordinator_core.subagent_sandbox import terse_reply

    tmp_path, sidecar = shaping_env
    _set_shaping(monkeypatch, False)

    result = asyncio.run(apd._handler(_agent_payload(LONG_BODY + "\n" + STRUCTURED), str(tmp_path)))

    hso = result["hookSpecificOutput"]
    assert "updatedToolOutput" not in hso
    assert "decision" not in result
    assert "We want your opinions and feedback" in hso["additionalContext"]
    assert "easy to share and act on" in hso["additionalContext"]
    assert "the full text is in your sidecar at " + SIDECAR_REL in hso["additionalContext"]
    assert SIDECAR_REL in hso["additionalContext"]
    assert "detail line 3" in sidecar.read_text(encoding="utf-8")
    assert terse_reply.ADVISORY_TEXT.split("{")[0] in hso["additionalContext"]


def test_long_reply_is_shaped_when_shaping_on(shaping_env, monkeypatch):
    tmp_path, _sidecar = shaping_env
    _set_shaping(monkeypatch, True)
    payload = _agent_payload(LONG_BODY + "\n" + STRUCTURED)

    result = asyncio.run(apd._handler(payload, str(tmp_path)))

    hso = result["hookSpecificOutput"]
    shaped = hso["updatedToolOutput"]
    assert "decision" not in result
    assert shaped["agentId"] == "agent-a" and shaped["status"] == "completed"
    (block,) = shaped["content"]
    assert block["type"] == "text"
    assert f"Sidecar: {SIDECAR_REL}" in block["text"]
    assert STRUCTURED in block["text"]
    assert "detail line 5" not in block["text"]
    assert len(block["text"]) < len(LONG_BODY) // 2
    assert "sidecar verdict: blank" in block["text"]
    assert "We want your opinions and feedback" in block["text"]
    assert "easy to share and act on" in block["text"]
    assert "Reply shortened" in block["text"]
    assert f"your sidecar at {SIDECAR_REL}" in block["text"]
    assert payload["tool_response"]["content"][0]["text"].startswith("## Findings")


def test_short_reply_is_untouched_with_shaping_on(shaping_env, monkeypatch):
    tmp_path, sidecar = shaping_env
    _set_shaping(monkeypatch, True)
    before = sidecar.read_text(encoding="utf-8")

    result = asyncio.run(
        apd._handler(_agent_payload(f"Done.\nSidecar: {SIDECAR_REL}\n{STRUCTURED}"), str(tmp_path))
    )

    assert result == no_advisory()
    assert sidecar.read_text(encoding="utf-8") == before


def test_no_known_sidecar_never_drops_the_reply(legs, monkeypatch, tmp_path):
    from coordinator_core import lifecycle
    from coordinator_core.subagent_sandbox import provision_report

    legs(("quiet", no_advisory()))
    monkeypatch.setattr(lifecycle, "git_common_dir", lambda _r: tmp_path)
    monkeypatch.setattr(lifecycle, "main_worktree_root", lambda _c: tmp_path)
    monkeypatch.setattr(provision_report, "_read_sidecar_pointer", lambda *_a, **_k: None)
    _set_shaping(monkeypatch, True)

    result = asyncio.run(apd._handler(_agent_payload(LONG_BODY), str(tmp_path)))

    assert "updatedToolOutput" not in result["hookSpecificOutput"]
    assert "(none provisioned)" in result["hookSpecificOutput"]["additionalContext"]


def test_shaping_cases_fail_with_the_leg_removed(shaping_env, monkeypatch):
    tmp_path, _sidecar = shaping_env
    _set_shaping(monkeypatch, True)
    monkeypatch.setattr(apd, "_shape_agent_reply", lambda *_a, **_k: None)

    result = asyncio.run(apd._handler(_agent_payload(LONG_BODY), str(tmp_path)))

    assert result == no_advisory()


def test_string_shaped_tool_response_keeps_its_shape(shaping_env, monkeypatch):
    tmp_path, _sidecar = shaping_env
    _set_shaping(monkeypatch, True)
    payload = _agent_payload("x")
    payload["tool_response"] = {"agentId": "agent-a", "result": LONG_BODY}

    result = asyncio.run(apd._handler(payload, str(tmp_path)))

    shaped = result["hookSpecificOutput"]["updatedToolOutput"]
    assert set(shaped) == {"agentId", "result"}
    assert f"Sidecar: {SIDECAR_REL}" in shaped["result"]


def test_failed_persist_never_drops_the_reply(shaping_env, monkeypatch):
    from coordinator_core.hooks import subagent_zero_tool_use as szt

    tmp_path, _sidecar = shaping_env
    _set_shaping(monkeypatch, True)
    monkeypatch.setattr(szt, "_persist_final_report_sync", lambda *_a, **_k: None)

    result = asyncio.run(apd._handler(_agent_payload(LONG_BODY + "\n" + STRUCTURED), str(tmp_path)))

    assert "updatedToolOutput" not in result["hookSpecificOutput"]
    assert "We want your opinions and feedback" in result["hookSpecificOutput"]["additionalContext"]


def test_response_without_a_text_field_is_left_alone(shaping_env, monkeypatch):
    tmp_path, _sidecar = shaping_env
    _set_shaping(monkeypatch, True)
    payload = _agent_payload("x")
    payload["tool_response"] = {"agentId": "agent-a", "content": [{"type": "image", "source": "x"}]}

    result = asyncio.run(apd._handler(payload, str(tmp_path)))

    assert result == no_advisory()
    assert apd._response_with_text({"agentId": "a"}, "t") is None
