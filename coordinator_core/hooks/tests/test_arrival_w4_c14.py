
from __future__ import annotations

import asyncio

import pytest

from coordinator_core.session_hub_path import session_dir_for
from pathlib import Path


def _run(coro):
    return asyncio.run(coro)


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
