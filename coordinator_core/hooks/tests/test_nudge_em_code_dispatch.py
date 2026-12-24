"""`nudge_em_code_dispatch.op`: an EM hand write with no live run is never denied; every tenth code
edit without an engine submission carries a reminder."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core import machine_profile
from coordinator_core.hooks import _em_post_fire
from coordinator_core.hooks import nudge_em_code_dispatch as hook


def _payload(repo: Path, tool: str, rel: str, **extra) -> dict:
    return {
        "tool_name": tool,
        "session_id": "sess-solo-1",
        "cwd": str(repo),
        "tool_input": {"file_path": str(repo / rel), "content": "x = 1\n"},
        **extra,
    }


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    return root


@pytest.mark.parametrize("level", ["warn", "strict"])
@pytest.mark.parametrize("tool", ["Write", "Edit", "MultiEdit"])
@pytest.mark.parametrize("rel", ["pkg/module.py", "coordinator_core/x.py", "notes.md", "scratch/probe.py"])
def test_em_hand_write_with_no_live_run_is_silent(repo, monkeypatch, level, tool, rel) -> None:
    monkeypatch.setattr(machine_profile, "guard_level", lambda name: level)
    assert hook.op(_payload(repo, tool, rel)) is None


@pytest.fixture
def counting(repo, monkeypatch):
    """`edit(rel)` answers one EM edit; `edit.engine` is the session's engine submission, `edit.live` a live run."""
    class Edit:
        engine = None
        live = False

        def __call__(self, rel="pkg/module.py", **extra):
            return hook.op(_payload(repo, "Edit", rel, **extra))

    edit = Edit()
    # The test repo sits in the temp dir, which is otherwise not counted.
    monkeypatch.setattr(hook, "_is_scratch_or_tmp", lambda path: "/scratch/" in path.replace("\\", "/"))
    monkeypatch.setattr(hook, "_engine_use", lambda sid, root: edit.engine)
    monkeypatch.setattr(_em_post_fire, "fired", lambda sid, root="": edit.live)
    return edit


def _reminds(answer) -> bool:
    if answer is None:
        return False
    out = answer["hookSpecificOutput"]
    assert "permissionDecision" not in out, out
    assert "in a row without an engine submission" in out["additionalContext"], out
    return True


@pytest.mark.parametrize("level", ["warn", "strict"])
def test_every_tenth_code_edit_carries_a_reminder_and_none_is_denied(counting, monkeypatch, level) -> None:
    monkeypatch.setattr(machine_profile, "guard_level", lambda name: level)
    assert [n for n in range(1, 31) if _reminds(counting())] == [10, 20, 30]


def test_an_engine_submission_restarts_the_count_once(counting) -> None:
    assert not any(_reminds(counting()) for _ in range(9))
    counting.engine = "fire-1"
    assert [n for n in range(1, 13) if _reminds(counting())] == [10]
    counting.engine = "fire-2"
    assert [n for n in range(1, 12) if _reminds(counting())] == [10]


def test_docs_data_scratch_workers_and_live_run_sessions_are_not_counted(counting) -> None:
    assert not any(_reminds(counting()) for _ in range(9))
    for rel in ("notes.md", "a.txt", "conf.yaml", "data.json", "scratch/tool.sh"):
        assert counting(rel) is None
    assert counting(agent_id="a1") is None
    counting.live = True
    assert counting() is None
    counting.live = False
    assert _reminds(counting())


def test_an_unreadable_count_starts_again_and_never_blocks(counting, repo) -> None:
    from coordinator_core.session import xs_lane_budget

    counting()
    xs_lane_budget.lane_path(repo, "sess-solo-1").with_name("code-edits.json").write_text("{", encoding="utf-8")
    assert [n for n in range(1, 11) if _reminds(counting())] == [10]
    assert xs_lane_budget.read_lane(repo, "sess-solo-1") is None


@pytest.mark.parametrize("extra", [{"agent_id": "a1"}, {"agent_type": "coordinator:executor", "agent_id": "a2"}])
def test_worker_payload_outside_a_size_stage_is_silent(repo, monkeypatch, extra) -> None:
    monkeypatch.setattr(machine_profile, "guard_level", lambda name: "strict")
    assert hook.op(_payload(repo, "Write", "pkg/module.py", **extra)) is None


def test_live_run_path_is_recorded_and_terminal_recovery_admits_it(repo, monkeypatch) -> None:
    record = {"hookSpecificOutput": {"additionalContext": "owned"}}
    monkeypatch.setattr(_em_post_fire, "terminal_recovery_authorized", lambda root, sid: False)
    monkeypatch.setattr(hook, "_post_fire_deny", lambda sid, paths, root: record)
    assert hook.op(_payload(repo, "Edit", "pkg/module.py")) == record
    monkeypatch.setattr(_em_post_fire, "terminal_recovery_authorized", lambda root, sid: True)
    assert hook.op(_payload(repo, "Edit", "pkg/module.py")) is None


@pytest.mark.parametrize("prompt", ["do it yourself", "Please do this by hand.", "without the engine this time", "edit directly"])
def test_a_recorded_hand_work_turn_is_recognized(monkeypatch, prompt: str) -> None:
    from coordinator_core.ops import baton_pm_turns

    monkeypatch.setattr(baton_pm_turns, "read_turns", lambda sid, cwd, all_turns=False: {"turns": [{"prompt": prompt}], "log_path": "x"})
    assert _em_post_fire.pm_directed_hand_work("s", "/repo") is True


@pytest.mark.parametrize("prompt", ["do not do it yourself", "never edit directly", "use the engine", ""])
def test_a_negated_or_absent_hand_work_turn_is_not_recognized(monkeypatch, prompt: str) -> None:
    from coordinator_core.ops import baton_pm_turns

    monkeypatch.setattr(baton_pm_turns, "read_turns", lambda sid, cwd, all_turns=False: {"turns": [{"prompt": prompt}], "log_path": "x"})
    assert _em_post_fire.pm_directed_hand_work("s", "/repo") is False
