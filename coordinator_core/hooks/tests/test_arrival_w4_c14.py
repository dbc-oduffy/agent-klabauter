
from __future__ import annotations

import asyncio

import pytest

from coordinator_core.session_hub_path import session_dir_for
from pathlib import Path


def _stop_message(out):
    """A Stop-event envelope carries its advisory at top-level systemMessage; Stop drops hookSpecificOutput."""
    assert "hookSpecificOutput" not in out
    return out.get("systemMessage")


def _run(coro):
    return asyncio.run(coro)


def test_guard_manufactured_blocker_registers() -> None:
    from coordinator_core.ipc import _REGISTRY
    import coordinator_core.hooks.guard_manufactured_blocker  # noqa: F401

    assert "hooks.guard_manufactured_blocker" in _REGISTRY


def test_guard_manufactured_blocker_no_op_on_subagent_stop() -> None:
    from coordinator_core.hooks.guard_manufactured_blocker import _handler

    assert _handler({"payload": {"agent_id": "sub-1"}}) == {}


def test_guard_manufactured_blocker_no_op_without_transcript_path() -> None:
    from coordinator_core.hooks.guard_manufactured_blocker import _handler

    assert _handler({"payload": {}}) == {}


def test_guard_manufactured_blocker_fires_on_handoff_construct(tmp_path: Path) -> None:
    from coordinator_core.hooks.guard_manufactured_blocker import _handler

    transcript = tmp_path / "transcript.jsonl"
    entry = {
        "type": "assistant",
        "message": {
            "content": [
                {"type": "text", "text": "Three things now wait on you: A, B, C."}
            ]
        },
    }
    import json

    transcript.write_text(json.dumps(entry) + "\n", encoding="utf-8")
    out = _handler(
        {
            "payload": {
                "transcript_path": str(transcript),
                "session_id": "sess-1",
                "cwd": str(tmp_path),
            }
        }
    )
    assert _stop_message(out)


def _write_transcript(tmp_path, text):
    import json

    transcript = tmp_path / "transcript.jsonl"
    entry = {
        "type": "assistant",
        "message": {"content": [{"type": "text", "text": text}]},
    }
    transcript.write_text(json.dumps(entry) + "\n", encoding="utf-8")
    return transcript


def test_guard_manufactured_blocker_skips_negated_handoff(tmp_path: Path) -> None:
    from coordinator_core.hooks.guard_manufactured_blocker import _handler

    transcript = _write_transcript(
        tmp_path, "Nothing is waiting on you here -- proceeding on my own."
    )
    out = _handler(
        {
            "payload": {
                "transcript_path": str(transcript),
                "session_id": "sess-neg",
                "cwd": str(tmp_path),
            }
        }
    )
    assert not _stop_message(out)


def test_guard_manufactured_blocker_skips_quoted_handoff(tmp_path: Path) -> None:
    from coordinator_core.hooks.guard_manufactured_blocker import _handler

    transcript = _write_transcript(
        tmp_path,
        'As another session put it, "merging is your call" -- noted for context only.',
    )
    out = _handler(
        {
            "payload": {
                "transcript_path": str(transcript),
                "session_id": "sess-quote",
                "cwd": str(tmp_path),
            }
        }
    )
    assert not _stop_message(out)


def test_guard_manufactured_blocker_genuine_handup_still_fires(tmp_path: Path) -> None:
    from coordinator_core.hooks.guard_manufactured_blocker import _handler

    transcript = _write_transcript(
        tmp_path, "Three things now wait on you: A, B, C."
    )
    out = _handler(
        {
            "payload": {
                "transcript_path": str(transcript),
                "session_id": "sess-genuine",
                "cwd": str(tmp_path),
            }
        }
    )
    assert _stop_message(out)


def test_guard_manufactured_blocker_fires_at_most_once_per_session(tmp_path: Path) -> None:
    from coordinator_core.hooks.guard_manufactured_blocker import _handler

    (tmp_path / ".git").mkdir()
    payload = {
        "session_id": "sess-once",
        "cwd": str(tmp_path),
    }

    transcript_1 = _write_transcript(tmp_path, "Three things now wait on you: A, B, C.")
    first = _handler({"payload": {**payload, "transcript_path": str(transcript_1)}})
    assert _stop_message(first)

    transcript_2 = _write_transcript(tmp_path, "Two more things now wait on you: D, E.")
    second = _handler({"payload": {**payload, "transcript_path": str(transcript_2)}})
    assert second == {}


def test_postuse_stop_family_dispatch_registers() -> None:
    from coordinator_core.ipc import _REGISTRY
    import coordinator_core.hooks.postuse_stop_family_dispatch  # noqa: F401

    assert "hooks.postuse_stop_family_dispatch" in _REGISTRY


def test_postuse_stop_family_dispatch_no_op_on_non_dict_payload() -> None:
    from coordinator_core.hooks.postuse_stop_family_dispatch import _handler

    assert _run(_handler({"payload": None})) == {}


def test_postuse_stop_family_dispatch_runs_write_legs_for_subagents(monkeypatch: pytest.MonkeyPatch) -> None:
    import coordinator_core.hooks.postuse_stop_family_dispatch as mod

    seen: list[tuple[str, dict]] = []

    async def fake_call_leg(module_path: str, params: dict):
        seen.append((module_path, params))
        return f"ran:{module_path.rsplit('.', 1)[-1]}"

    monkeypatch.setattr(mod, "_call_leg", fake_call_leg)
    out = _run(mod._handler({"payload": {"agent_id": "subagent-42", "tool_name": "Write", "cwd": "/tmp"}}))
    assert len(seen) == len(mod._LEG_MODULES)
    assert all(p["payload"]["agent_id"] == "subagent-42" for _, p in seen)
    assert "ran:derive_global_doctrine_live_copy" in out["hookSpecificOutput"]["additionalContext"]


def test_sessionend_auto_commit_registers() -> None:
    from coordinator_core.ipc import _REGISTRY
    import coordinator_core.hooks.sessionend_auto_commit  # noqa: F401

    assert "hooks.sessionend_auto_commit" in _REGISTRY


def test_sessionend_auto_commit_no_op_without_session_id() -> None:
    from coordinator_core.hooks.sessionend_auto_commit import _handler

    assert _handler({"payload": {}}) == {}


def test_subagent_zero_tool_use_detect_registers() -> None:
    from coordinator_core.ipc import _REGISTRY
    import coordinator_core.hooks.subagent_zero_tool_use_detect  # noqa: F401

    assert "hooks.subagent_zero_tool_use_detect" in _REGISTRY


def test_subagent_zero_tool_use_detect_no_op_without_agent_type() -> None:
    from coordinator_core.hooks.subagent_zero_tool_use_detect import _handler

    assert _run(_handler({"payload": {}})) == {}


def test_subagent_zero_tool_use_detect_no_op_when_not_dispatched_this_session(
    tmp_path: Path,
) -> None:
    from coordinator_core.hooks.subagent_zero_tool_use_detect import _handler

    (tmp_path / ".git").mkdir()
    out = _run(
        _handler(
            {
                "payload": {
                    "agent_type": "coordinator:executor",
                    "session_id": "sess-1",
                    "agent_id": "agent-1",
                    "cwd": str(tmp_path),
                }
            }
        )
    )
    assert out == {}


def _arm_zero_tool_use_detect(tmp_path, monkeypatch, raising=()):
    import coordinator_core.hooks.subagent_zero_tool_use_detect as mod

    (tmp_path / ".git").mkdir()
    sess_dir = session_dir_for(tmp_path / ".git", "sess-1")
    sess_dir.mkdir(parents=True)
    (sess_dir / "dispatched-agents.txt").write_text("agent-1\texecutor\n")

    calls: dict = {}

    def make(name):
        async def leg(params, repo_root=None):
            calls.setdefault(name, []).append(params)
            if name in raising:
                raise RuntimeError(name)
            return {}

        return leg

    monkeypatch.setattr(mod, "_subagent_zero_tool_use_handler", make("zero"))
    monkeypatch.setattr(mod, "_subagent_review_mark_handler", make("mark"))
    monkeypatch.setattr(mod, "_receiver_state_sensor_handler", make("sensor"))

    payload = {
        "agent_type": "coordinator:executor",
        "session_id": "sess-1",
        "agent_id": "agent-1",
        "cwd": str(tmp_path),
        "agent_transcript_path": "/agent/transcript.jsonl",
        "transcript_path": "/decoy/parent.jsonl",
    }
    return mod, calls, payload


def test_subagent_zero_tool_use_detect_fires_each_leg_with_agent_transcript(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod, calls, payload = _arm_zero_tool_use_detect(tmp_path, monkeypatch)

    assert _run(mod._handler({"payload": payload})) == {}

    assert set(calls) == {"zero", "mark", "sensor"}
    assert all(len(v) == 1 for v in calls.values())
    assert calls["zero"][0]["agent_transcript_path"] == "/agent/transcript.jsonl"
    assert calls["mark"][0]["agent_transcript_path"] == "/agent/transcript.jsonl"
    assert calls["sensor"][0]["transcript_path"] == "/agent/transcript.jsonl"
    for params in (p[0] for p in calls.values()):
        assert "/decoy/parent.jsonl" not in params.values()


def test_subagent_zero_tool_use_detect_raising_leg_does_not_drop_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod, calls, payload = _arm_zero_tool_use_detect(
        tmp_path, monkeypatch, raising=("zero",)
    )

    assert _run(mod._handler({"payload": payload})) == {}

    assert {k: len(v) for k, v in calls.items()} == {
        "zero": 1,
        "mark": 1,
        "sensor": 1,
    }


def test_group_em_park_spool_registers() -> None:
    from coordinator_core.ipc import _REGISTRY
    import coordinator_core.hooks.group_em_park_spool  # noqa: F401

    assert "hooks.group_em_park_spool" in _REGISTRY


def test_group_em_park_spool_no_op_without_session_id() -> None:
    from coordinator_core.hooks.group_em_park_spool import _handler

    assert _handler({"payload": {}}) == {}


def test_group_em_park_spool_no_op_without_state_dir(tmp_path: Path) -> None:
    from coordinator_core.hooks.group_em_park_spool import _handler

    (tmp_path / ".git").mkdir()
    out = _handler(
        {"payload": {"session_id": "sess-1", "cwd": str(tmp_path)}}
    )
    assert out == {}


def test_group_em_park_spool_build_record_only_spools_paused() -> None:
    from coordinator_core.hooks.group_em_park_spool import build_record

    assert build_record("sess-1", {"verdict": "ACTIVE"}) is None
    assert build_record("sess-1", {"verdict": "PAUSED"}) is None
    record = build_record(
        "sess-1", {"verdict": "PAUSED", "stamped_at": "2026-09-18T00:00:00Z"}
    )
    assert record == {
        "session_id": "sess-1",
        "state": "PAUSED",
        "at": "2026-09-18T00:00:00Z",
        "writer": "receiver-state-sensor",
    }


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))


def test_day_branch_assert_loads_the_engines_own_session_ensure_branch() -> None:
    from coordinator_core.hooks import day_branch_assert

    day_branch_assert._session_ensure_branch = None
    fn = day_branch_assert._load_session_ensure_branch()
    assert callable(fn)
    assert day_branch_assert._load_session_ensure_branch() is fn


def _stop(tmp_path, text, sid):
    from coordinator_core.hooks.guard_manufactured_blocker import _handler

    transcript = _write_transcript(tmp_path, text)
    return _handler(
        {
            "payload": {
                "transcript_path": str(transcript),
                "session_id": sid,
                "cwd": str(tmp_path),
            }
        }
    )


@pytest.mark.parametrize(
    "line",
    [
        "Hands-on task: waiting on you to add a redirect URI in the Stytch dashboard.",
        "- **Operator action:** waiting on you to sign in once so the cookie lands.",
        "Operator action: now wait on you for the sign-in.",
    ],
)
def test_declared_operator_action_is_exempt(tmp_path: Path, line) -> None:
    out = _stop(tmp_path, "Deployed the fix.\n" + line + "\nDone otherwise.", "sess-op")
    assert out == {}


def test_declared_construct_does_not_exempt_other_lines(tmp_path: Path) -> None:
    text = "Operator action: sign in once.\nThe merge strategy is waiting on you to decide."
    out = _stop(tmp_path, text, "sess-op-mixed")
    assert _stop_message(out)


def test_hand_up_message_names_the_construct(tmp_path: Path) -> None:
    out = _stop(tmp_path, "Three things now wait on you: A, B, C.", "sess-msg")
    msg = _stop_message(out)
    assert "Hands-on task:" in msg and "Operator action:" in msg
