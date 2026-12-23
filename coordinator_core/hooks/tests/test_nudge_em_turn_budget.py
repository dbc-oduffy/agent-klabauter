"""Tests for hooks.nudge_em_turn_budget: fire-once pre-fire and post-landing advisories."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from coordinator_core.hooks import nudge_em_turn_budget as nb  # noqa: E402
from coordinator_core.hooks import postuse_advisory_dispatch as pad  # noqa: E402
from coordinator_core.session import em_turn_count as etc  # noqa: E402
from coordinator_core.session import engine_route_state as ers  # noqa: E402
from coordinator_core.session import general_work_scope as gws  # noqa: E402
from coordinator_core.warp_fire import NAG_REPEAT_PREFIX, nag_text  # noqa: E402

SID = "sess-turns-1"


class Env:
    def __init__(self, tmp_path: Path):
        self.root = tmp_path / "repo"
        (self.root / ".git").mkdir(parents=True)
        self.transcript = tmp_path / "t.jsonl"
        self.transcript.write_bytes(b"")
        self.state = tmp_path / "hub" / SID / "em-turns.json"
        self.n = 0
        self.phase = ers.RoutePhase(ers.PHASE_UNFIRED)

    def turns(self, k: int, fire: bool = False) -> None:
        with open(self.transcript, "ab") as fh:
            for _ in range(k):
                self.n += 1
                content = [{"type": "text", "text": "x"}]
                if fire:
                    content = [{
                        "type": "tool_use", "name": "Workflow",
                        "input": {"name": "coordinator:engine-ask"},
                    }]
                    fire = False
                rec = {
                    "type": "assistant",
                    "message": {"role": "assistant", "id": f"m{self.n}", "model": "x", "content": content},
                }
                fh.write(json.dumps(rec, separators=(",", ":")).encode() + b"\n")

    def params(self, **extra) -> dict:
        p = {
            "session_id": SID, "transcript_path": str(self.transcript),
            "cwd": str(self.root), "hook_event_name": "PostToolUse",
        }
        p.update(extra)
        return p


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = Env(tmp_path)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "nagtmp"))
    monkeypatch.setattr(etc, "state_path", lambda root, sid: e.state)
    monkeypatch.setattr(ers, "session_route_phase", lambda *a, **k: e.phase)
    monkeypatch.delenv("COORDINATOR_HOOK_NUDGE_EM_TURN_BUDGET_DISABLED", raising=False)
    monkeypatch.setattr(gws, "general_work_root", lambda: None)
    plugin = tmp_path / "plugin"
    (plugin / "snippets").mkdir(parents=True)
    for name in ("new-project", "repo-setup"):
        (plugin / "skills" / name).mkdir(parents=True)
        (plugin / "skills" / name / "SKILL.md").write_text("---\nengine-role: none\n---\n", encoding="utf-8")
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin))
    return e


def _say(env: Env, text: str) -> None:
    env.n += 1
    rec = {
        "type": "assistant",
        "message": {"role": "assistant", "id": f"m{env.n}", "model": "x", "content": [{"type": "text", "text": text}]},
    }
    with open(env.transcript, "ab") as fh:
        fh.write(json.dumps(rec, separators=(",", ":")).encode() + b"\n")


def _user(env: Env, content) -> None:
    rec = {"type": "user", "message": {"role": "user", "content": content}}
    with open(env.transcript, "ab") as fh:
        fh.write(json.dumps(rec, separators=(",", ":")).encode() + b"\n")


REASON = "Named reason: this is hands-on debugging with the PM watching, nothing to commit."


def test_eleventh_prefire_turn_signals_once(env):
    env.turns(10)
    assert nb.advisory_text(env.params()) == ""
    env.turns(1)
    text = nb.advisory_text(env.params())
    assert "11 turns" in text and "bar 10" in text
    env.turns(1)
    assert nb.advisory_text(env.params()) == ""


def test_prefire_advisory_arms_the_session_latch(env):
    from coordinator_core.hooks._em_write_budget import advised_deny_envelope

    (env.root / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (env.root / ".git" / "refs" / "heads").mkdir(parents=True)
    (env.root / ".git" / "refs" / "heads" / "main").write_text("a" * 40 + "\n")
    env.turns(10)
    assert nb.advisory_text(env.params()) == ""
    assert advised_deny_envelope(str(env.root), SID) is None
    env.turns(1)
    assert nb.advisory_text(env.params()) != ""
    assert advised_deny_envelope(str(env.root), SID) is not None


def test_fired_at_turn_three_never_prefire_signals(env, monkeypatch):
    env.turns(2)
    env.turns(1, fire=True)
    env.phase = ers.RoutePhase(ers.PHASE_IN_FLIGHT, "run-1")
    env.turns(12)
    assert nb.advisory_text(env.params()) == ""


def test_landed_green_run_never_signals_past_the_post_landing_bar(env):
    env.turns(1, fire=True)
    env.phase = ers.RoutePhase(ers.PHASE_IN_FLIGHT, "run-1")
    assert nb.advisory_text(env.params()) == ""
    env.phase = ers.RoutePhase(ers.PHASE_LANDED_GREEN, "run-1")
    assert nb.advisory_text(env.params()) == ""
    env.turns(etc.POST_LANDING_TURNS_MAX + 1)
    assert nb.advisory_text(env.params()) == ""
    env.turns(10)
    assert nb.advisory_text(env.params()) == ""
    assert not hasattr(nb, "post_landing_text")


def test_submit_workflow_payload_is_the_fire_and_never_nags(env):
    env.turns(11)
    p = env.params(tool_name="Workflow", tool_input={"name": "coordinator:engine-ask"})
    assert nb.advisory_text(p) == ""
    assert json.loads(env.state.read_text())["fire_turn"] == 11
    env.turns(1)
    assert nb.advisory_text(env.params()) == ""


def test_non_submit_workflow_payload_past_bar_still_nags(env):
    env.turns(11)
    p = env.params(tool_name="Workflow", tool_input={"name": "coordinator:other"})
    assert "11 turns" in nb.advisory_text(p)
    assert json.loads(env.state.read_text())["fire_turn"] is None


def test_named_reason_stops_the_repeat(env):
    env.turns(10)
    _say(env, REASON)
    env.turns(1)
    assert nb.advisory_text(env.params()) == ""
    assert json.loads(env.state.read_text())["reason_named"] is True
    env.turns(3)
    assert nb.advisory_text(env.params()) == ""


def test_a_nag_another_caller_spent_is_not_repeated(env):
    nag_text(SID)  # another caller already spent the full first nag
    env.turns(11)
    assert nb.advisory_text(env.params()) == ""
    assert json.loads(env.state.read_text())["pre_fire_signalled"] is True


def test_a_prefire_survey_nag_is_not_followed_by_a_turn_budget_nag(env):
    from coordinator_core.hooks import guard_em_prefire_survey as g

    assert g.prefire_advisory_text(9, 8, SID).startswith("[em-prefire-survey]")
    env.turns(11)
    assert nb.advisory_text(env.params()) == ""


@pytest.mark.parametrize(
    "prose",
    [
        "Named reason: not now",
        "Named reason: too small",
        "Named reason: [engine-ask nag #2] call it once",
        "I have a named reason but will not state it",
        "not a Named reason: this is hands-on debugging with the PM watching",
    ],
)
def test_bare_or_restated_reason_does_not_stop_the_nag(env, prose):
    env.turns(10)
    _say(env, prose)
    assert "turns before the first engine-ask" in nb.advisory_text(env.params())


def test_new_user_turn_rearms_the_nag(env):
    env.turns(10)
    _say(env, REASON)
    assert nb.advisory_text(env.params()) == ""
    _user(env, "carry on with the next item")
    env.turns(1)
    assert json.loads(env.state.read_text())["reason_named"] is True
    assert "turns before the first engine-ask" in nb.advisory_text(env.params())
    assert json.loads(env.state.read_text())["reason_named"] is False


def test_tool_result_and_harness_user_records_do_not_rearm(env):
    env.turns(10)
    _say(env, REASON)
    assert nb.advisory_text(env.params()) == ""
    _user(env, [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}])
    _user(env, "<task-notification><status>completed</status></task-notification>")
    _user(env, [{"type": "text", "text": "<system-reminder>x</system-reminder>"}])
    env.turns(1)
    assert nb.advisory_text(env.params()) == ""
    assert json.loads(env.state.read_text())["reason_named"] is True


def test_reason_after_user_turn_in_same_delta_wins(env):
    env.turns(10)
    _user(env, "why not fire?")
    _say(env, REASON)
    assert nb.advisory_text(env.params()) == ""


def test_cwd_under_general_work_root_is_silent(env, monkeypatch, tmp_path):
    monkeypatch.setattr(gws, "general_work_root", lambda: str(tmp_path))
    env.turns(11)
    assert nb.advisory_text(env.params()) == ""
    assert nb.advisory_text(env.params(cwd=str(tmp_path / "repo" / "sub"))) == ""


def test_cwd_outside_general_work_root_is_nagged(env, monkeypatch, tmp_path):
    other = tmp_path / "elsewhere"
    other.mkdir()
    monkeypatch.setattr(gws, "general_work_root", lambda: str(other))
    env.turns(11)
    assert "11 turns" in nb.advisory_text(env.params())


def test_sibling_prefix_dir_is_not_under_the_root(env, monkeypatch, tmp_path):
    (tmp_path / "rep").mkdir()
    monkeypatch.setattr(gws, "general_work_root", lambda: str(tmp_path / "rep"))
    env.turns(11)
    assert "11 turns" in nb.advisory_text(env.params())


def test_unset_root_nags(env):
    env.turns(11)
    assert "11 turns" in nb.advisory_text(env.params())


def test_unreadable_root_lookup_nags(env, monkeypatch):
    def boom():
        raise RuntimeError("registry unreadable")

    monkeypatch.setattr(gws, "general_work_root", boom)
    env.turns(11)
    assert "11 turns" in nb.advisory_text(env.params())


def test_carve_out_does_not_suppress_recording_a_fire(env, monkeypatch, tmp_path):
    monkeypatch.setattr(gws, "general_work_root", lambda: str(tmp_path))
    env.turns(11)
    p = env.params(tool_name="Workflow", tool_input={"name": "coordinator:engine-ask"})
    assert nb.advisory_text(p) == ""
    assert json.loads(env.state.read_text())["fire_turn"] == 11


def test_second_landed_run_stays_silent_and_records_no_landing(env):
    env.turns(1, fire=True)
    for run in ("run-1", "run-2"):
        env.phase = ers.RoutePhase(ers.PHASE_LANDED_GREEN, run)
        assert nb.advisory_text(env.params()) == ""
        env.turns(6)
        assert nb.advisory_text(env.params()) == ""
    assert not json.loads(env.state.read_text()).get("landings")


def test_halted_never_signals(env):
    env.turns(1, fire=True)
    env.phase = ers.RoutePhase(ers.PHASE_HALTED, "run-1")
    env.turns(20)
    assert nb.advisory_text(env.params()) == ""


def test_agent_id_never_signals(env):
    env.turns(30)
    assert nb.advisory_text(env.params(agent_id="a1")) == ""
    assert not env.state.exists()


def test_kill_switch_payload_env(env):
    env.turns(30)
    assert nb.advisory_text(env.params(env={nb._KILL_SWITCH: "1"})) == ""


def test_corrupt_state_resets_at_tail_and_stays_silent(env):
    env.turns(30)
    env.state.parent.mkdir(parents=True)
    env.state.write_text("{not json")
    assert nb.advisory_text(env.params()) == ""
    assert json.loads(env.state.read_text())["turns"] == 0


def test_unreadable_transcript_is_silent(env):
    p = env.params(transcript_path=str(env.root / "missing.jsonl"))
    assert nb.advisory_text(p) == ""


def test_under_bar_never_computes_phase(env, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("phase computed under the bar")

    monkeypatch.setattr(ers, "session_route_phase", boom)
    env.turns(10)
    assert nb.advisory_text(env.params()) == ""


def test_op_spawns_no_process_and_emits_context(env, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("spawned")

    monkeypatch.setattr(subprocess, "Popen", boom)
    env.turns(11)
    out = asyncio.run(nb._handler(env.params()))
    assert "em-turn-budget" in out["hookSpecificOutput"]["additionalContext"]
    assert out["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    assert asyncio.run(nb._handler(env.params())) == {}


def test_postuse_dispatch_merges_turn_advisory(env, monkeypatch, tmp_path):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    env.turns(11)
    out = asyncio.run(pad._handler(env.params(tool_name="Write", agent_id="")))
    assert "[em-turn-budget]" in out["hookSpecificOutput"]["additionalContext"]


def test_task_finished_in_tail_matches_terminal_status_only(tmp_path):
    t = tmp_path / "tail.jsonl"
    note = "<task-notification><task-id>w1</task-id><status>{}</status></task-notification>\n"
    t.write_text(note.format("running"), encoding="utf-8")
    assert pad._task_finished_in_tail(str(t), "w1") is False
    t.write_text(note.format("completed"), encoding="utf-8")
    assert pad._task_finished_in_tail(str(t), "w1") is True
    assert pad._task_finished_in_tail(str(t), "w2") is False


def test_postuse_dispatch_under_bar_has_no_turn_advisory(env, monkeypatch, tmp_path):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    env.turns(3)
    out = asyncio.run(pad._handler(env.params(tool_name="Write")))
    assert "[em-turn-budget]" not in json.dumps(out)


def _entrypoint_head(env: Env, entrypoint: str) -> None:
    rec = {"type": "user", "entrypoint": entrypoint, "message": {"role": "user", "content": "go"}}
    env.transcript.write_bytes(json.dumps(rec, separators=(",", ":")).encode() + b"\n")


@pytest.mark.parametrize("via", ["env", "transcript"])
def test_headless_session_gets_no_turn_budget_nudge(env, via):
    extra = {}
    if via == "env":
        extra["env"] = {"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}
    else:
        _entrypoint_head(env, "sdk-cli")
    env.turns(12)
    assert nb.advisory_text(env.params(**extra)) == ""


def test_live_gem_session_is_never_nudged_but_other_sessions_are(env, monkeypatch):
    from coordinator_core.bash_guards import _gem_cross_repo_commit as gcc

    monkeypatch.setattr(gcc, "session_holds_live_gem_standing", lambda sid, root: sid == SID)
    env.turns(12)
    assert nb.advisory_text(env.params()) == ""
    env.phase = ers.RoutePhase(ers.PHASE_LANDED_GREEN, "run-1")
    env.turns(8)
    assert nb.advisory_text(env.params()) == ""
    monkeypatch.setattr(gcc, "session_holds_live_gem_standing", lambda sid, root: False)
    env.phase = ers.RoutePhase(ers.PHASE_UNFIRED)
    assert "turns before the first engine-ask" in nb.advisory_text(env.params())


def _tool_use(env: Env, name: str, tool_input: dict) -> None:
    env.n += 1
    rec = {
        "type": "assistant",
        "message": {
            "role": "assistant", "id": f"m{env.n}", "model": "x",
            "content": [{"type": "tool_use", "name": name, "input": tool_input}],
        },
    }
    with open(env.transcript, "ab") as fh:
        fh.write(json.dumps(rec, separators=(",", ":")).encode() + b"\n")


@pytest.mark.parametrize(
    ("name", "tool_input"),
    [
        ("Skill", {"skill": "coordinator:new-project"}),
        ("Skill", {"skill": "repo-setup"}),
        ("Bash", {"command": "coordinator-invoke repo.setup --target x"}),
        ("Bash", {"command": "python -m coordinator_core.ops.new_project_scaffold --name x"}),
    ],
)
def test_new_project_skill_flow_is_never_nudged(env, name, tool_input):
    env.turns(2)
    _tool_use(env, name, tool_input)
    env.turns(12)
    assert nb.advisory_text(env.params()) == ""
    env.turns(5)
    assert nb.advisory_text(env.params()) == ""


@pytest.mark.parametrize(
    ("name", "tool_input"),
    [
        ("Skill", {"skill": "coordinator:review"}),
        ("Bash", {"command": "ls new-project-notes"}),
        ("Read", {"file_path": "docs/new-project.md"}),
    ],
)
def test_other_tool_use_still_gets_the_nudge(env, name, tool_input):
    _tool_use(env, name, tool_input)
    env.turns(11)
    assert "turns before the first engine-ask" in nb.advisory_text(env.params())


def test_skill_flow_flag_only_counts_assistant_tool_use(env):
    _user(env, "please run Skill new-project repo.setup")
    _say(env, "I will use new-project and repo-setup")
    env.turns(11)
    assert "turns before the first engine-ask" in nb.advisory_text(env.params())


@pytest.mark.parametrize("via", ["env", "transcript"])
def test_interactive_session_still_gets_turn_budget_nudge(env, via):
    extra = {}
    if via == "env":
        extra["env"] = {"CLAUDE_CODE_ENTRYPOINT": "cli"}
    else:
        _entrypoint_head(env, "cli")
    env.turns(11)
    assert "11 turns" in nb.advisory_text(env.params(**extra))
