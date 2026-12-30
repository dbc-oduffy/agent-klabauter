"""`nudge_em_code_dispatch.op`: an EM hand write with no live run draws nothing until a run of code edits
without an engine submission: a reminder at the fifth, a timed pause from the tenth."""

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
        by_hand = False
        now = 1_000_000.0

        def __call__(self, rel="pkg/module.py", **extra):
            return hook.op(_payload(repo, "Edit", rel, **extra))

    edit = Edit()
    # The test repo sits in the temp dir, which is otherwise not counted.
    monkeypatch.setattr(hook, "_is_scratch_or_tmp", lambda path: "scratch" in Path(path).relative_to(repo).parts)
    monkeypatch.setattr(hook, "_engine_use", lambda sid, root: edit.engine)
    monkeypatch.setattr(_em_post_fire, "fired", lambda sid, root="": edit.live)
    monkeypatch.setattr(_em_post_fire, "pm_directed_hand_work", lambda sid, cwd=None: edit.by_hand)
    monkeypatch.setattr(hook.time, "time", lambda: edit.now)
    return edit


def _said(answer) -> str:
    """`-` for silence, `r` for a reminder, `P` for a pause."""
    if answer is None:
        return "-"
    out = answer["hookSpecificOutput"]
    if out.get("permissionDecision") == "deny":
        assert out["permissionDecisionReason"].startswith("[coordinator] Code edits paused: "), out
        return "P"
    assert "in a row without an engine submission" in out["additionalContext"], out
    return "r"


def _run(edit, n: int, *args, **extra) -> str:
    return "".join(_said(edit(*args, **extra)) for _ in range(n))


@pytest.mark.parametrize("level", ["off", "warn", "strict"])
def test_the_fifth_edit_reminds_and_the_tenth_pauses_at_every_guard_level(counting, monkeypatch, level) -> None:
    monkeypatch.setattr(machine_profile, "guard_level", lambda name: level)
    assert _run(counting, 12) == "----r----PPP"


def test_a_pause_ends_by_itself_and_is_not_prolonged_by_retries(counting) -> None:
    assert _run(counting, 10)[-1] == "P"
    counting.now += 300
    refused = counting()
    assert "ends in 5 min" in refused["hookSpecificOutput"]["permissionDecisionReason"]
    counting.now += 300
    assert _run(counting, 10) == "----r----P"


def test_an_engine_submission_ends_the_pause_and_restarts_the_count_once(counting) -> None:
    assert _run(counting, 11)[-2:] == "PP"
    counting.engine = "fire-1"
    assert _run(counting, 10) == "----r----P"


def test_hand_work_the_pm_ordered_is_never_paused(counting) -> None:
    counting.by_hand = True
    assert _run(counting, 25) == "-" * 25
    counting.by_hand = False
    assert "P" in _run(counting, 10)
    counting.by_hand = True
    assert counting() is None


def test_docs_and_data_stay_editable_during_a_pause(counting) -> None:
    assert _run(counting, 10)[-1] == "P"
    for rel in ("notes.md", "conf.yaml", "data.json", "scratch/tool.sh"):
        assert counting(rel) is None
    assert counting(agent_id="a1") is None


def test_docs_data_scratch_workers_and_live_run_sessions_are_not_counted(counting) -> None:
    assert _run(counting, 4) == "----"
    for rel in ("notes.md", "a.txt", "conf.yaml", "data.json", "scratch/tool.sh"):
        assert counting(rel) is None
    assert counting(agent_id="a1") is None
    counting.live = True
    assert counting() is None
    counting.live = False
    assert _said(counting()) == "r"


@pytest.mark.parametrize("record", ["{", '{"count": 10, "paused_until": "x"}', '{"count": 3, "paused_until": 9e12}'])
def test_an_unreadable_or_impossible_record_never_blocks(counting, repo, record) -> None:
    from coordinator_core.session import xs_lane_budget

    counting()
    xs_lane_budget.lane_path(repo, "sess-solo-1").with_name("code-edits.json").write_text(record, encoding="utf-8")
    if "10" in record:
        counting.by_hand = True
    assert counting() is None
    assert xs_lane_budget.read_lane(repo, "sess-solo-1") is None


def test_a_count_that_cannot_be_stored_allows_the_edit(counting, monkeypatch) -> None:
    from coordinator_core.session import xs_lane_budget

    def refuse(*_a, **_k):
        raise OSError("read-only")

    assert _run(counting, 9)[-1] == "-"
    monkeypatch.setattr(xs_lane_budget.os, "replace", refuse)
    assert counting() is None


def test_shell_writes_of_code_share_the_count(counting, repo) -> None:
    import json

    from coordinator_core.bash_guards import dispatch, em_code_edit_pause

    def shell(cmd: str):
        return em_code_edit_pause.check(cmd, "sess-solo-1", str(repo), {"cwd": str(repo)})

    assert _run(counting, 8) == "----r---"
    for quiet in ("cat pkg/module.py", "echo x > notes.md", "ls > /dev/null"):
        assert shell(quiet) is None, quiet
    assert shell("echo x > pkg/a.py") is None
    payload = {"tool_name": "Bash", "session_id": "sess-solo-1", "cwd": str(repo),
               "tool_input": {"command": "sed -i '' s/a/b/ pkg/module.py"}}
    out = dispatch.evaluate_payload_json(json.dumps(payload))["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny" and "Code edits paused: 10" in out["permissionDecisionReason"], out
    assert _said(counting()) == "P"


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
