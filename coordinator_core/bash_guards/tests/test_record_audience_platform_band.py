"""Platform rewrites keep the command and the audience-specific advice."""

from __future__ import annotations
from coordinator_core.bash_guards import _platform_verdict, guard_grep_via_bash, multiprobe_banner_rewrite
from coordinator_core.guard_messages.alternative_record import AlternativeRecord, Audience, EscalationRoute, Override
from coordinator_core.guard_messages.render import render

_NOTE = "OVERRIDE-POINTER-SENTINEL"


def _payload(command):
    return {
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "session_id": "platform-band-sess",
        "cwd": None,
    }


def _text(envelope) -> str:
    return envelope["hookSpecificOutput"]["additionalContext"]


def test_ready_rewrite_outlet_is_a_ready_command_and_a_skeleton_is_adaptable():
    from coordinator_core.guard_messages.alternative_record import AdaptableOffer, ReadyCommand

    ready = _platform_verdict.shape_advisory_record("s", "cmd", guard_name="g", ready=True)
    skeleton = _platform_verdict.shape_advisory_record("s", "cmd", guard_name="g")
    assert isinstance(ready.members[0], ReadyCommand)
    assert isinstance(skeleton.members[0], AdaptableOffer)
    assert not any(isinstance(m, Override) for m in skeleton.members)


def test_multiprobe_rewrite_record_keeps_the_updated_command_and_hides_the_override_from_subagents():
    record = multiprobe_banner_rewrite.check_multiprobe_banner_rewrite(
        'echo "=== facts ==="; pwd; whoami; date',
        "platform-band-sess",
        payload=_payload('echo "=== facts ==="; pwd; whoami; date'),
    )
    assert isinstance(record, AlternativeRecord)
    assert record.verdict_kind == "rewrite"
    assert record.updated_input["command"]
    em = render(record, Audience.EM, override_note=_NOTE)
    sub = render(record, Audience.SUBAGENT, override_note=_NOTE)
    assert em["hookSpecificOutput"]["updatedInput"] == record.updated_input
    assert sub["hookSpecificOutput"]["updatedInput"] == record.updated_input
    assert em["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert _text(em) == record.em_text
    assert "guard-override-keys.md" in _text(em)
    assert "guard-override-keys.md" not in _text(sub)
    assert _NOTE not in _text(sub)


def test_multiprobe_rewrite_declines_a_chain_with_an_unrecognized_probe():
    assert (
        multiprobe_banner_rewrite.check_multiprobe_banner_rewrite(
            "sed -n 1,5p a.py; echo ===; sed -n 6,9p b.py", "platform-band-sess"
        )
        is None
    )


def test_platform_verdict_for_shape_still_renders_a_dict_for_the_em():
    out = _platform_verdict.platform_verdict_for_shape("shape-x", "cmd", "the outlet", "outlet()")
    ctx = _text(out)
    assert "shape-x" in ctx and "the outlet" in ctx and "outlet()" in ctx
    assert out["hookSpecificOutput"]["permissionDecision"] == "allow"


def test_grep_guard_advises_with_an_env_scoped_override_the_subagent_never_sees():
    record = guard_grep_via_bash.check(_payload("grep -Pn TODO src/"), host_is_windows=False)
    assert isinstance(record, AlternativeRecord)
    assert record.verdict_kind == "advisory"
    env_var = "COORDINATOR_OVERRIDE_GREP_VIA_BASH_GUARD"
    assert [m.env_var for m in record.members if isinstance(m, Override)] == [env_var]
    em = _text(render(record, Audience.EM, override_note=_NOTE))
    assert em == record.em_text
    assert "guard-override-keys.md" in em
    subagent = _text(render(record, Audience.SUBAGENT, override_note=_NOTE))
    assert _NOTE not in subagent and env_var not in subagent
    assert any(isinstance(m, EscalationRoute) for m in record.members)
    assert "needs authorizing" in subagent
    assert guard_grep_via_bash.check(_payload("grep -rn TODO src/"), host_is_windows=False) is None
