"""The EM write budget stands down for a skill declaring `engine-role: none`, from the Edit hook and the
Bash guard, at guard level strict; a path a live run declares stays refused."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core import warp_live
from coordinator_core.bash_guards import guard_xs_lane_shell_write as guard
from coordinator_core.hooks import _em_write_budget as leaf
from coordinator_core.hooks import nudge_em_code_dispatch as mod
from coordinator_core.hooks.tests.test_em_write_budget_strict_latch import _lines, _make_repo
from coordinator_core.session import em_turn_count as etc
from coordinator_core.session import xs_lane_budget as xb

SID = "sess-engine-free"
SHELL = "cat > a.py <<'EOF'\nx = 1\nEOF"
FREE = ["prompt", "skill_load", "turn_flag"]
NOT_FREE = ["engine_ask", "missing_skill", "no_skill"]


def _record(role: str, content) -> str:
    return json.dumps({"message": {"role": role, "content": content}}, separators=(",", ":")) + "\n"


def _load(skill: str) -> str:
    return _record("assistant", [{"type": "tool_use", "name": "Skill", "input": {"skill": skill}}])


class _Session:
    def __init__(self, root: Path, sha: str, transcript: Path) -> None:
        self.root, self.sha, self.transcript = root, sha, transcript
        self.advisories: list = []

    def skill(self, how: str) -> None:
        lines = {
            "prompt": [_record("user", "please /tidy this")],
            "skill_load": [_record("user", "go"), _load("coordinator:tidy")],
            "turn_flag": [_record("user", "go")],
            "engine_ask": [_record("user", "please /ask"), _load("ask")],
            "missing_skill": [_record("user", "please /ghost"), _load("ghost")],
            "no_skill": [_record("user", "go")],
        }[how]
        self.transcript.write_text("".join(lines), encoding="utf-8")
        if how == "turn_flag":
            state = etc.state_path(self.root, SID).with_name("em-turn-state.json")
            state.parent.mkdir(parents=True, exist_ok=True)
            state.write_text('{"engine_free": true}', encoding="utf-8")

    def payload(self, **extra) -> dict:
        return {"session_id": SID, "cwd": str(self.root), "transcript_path": str(self.transcript), **extra}

    def edit(self, rel: str = "a.py", old: str = "l1\n"):
        return mod.op(self.payload(tool_name="Edit", tool_input={
            "file_path": str(self.root / rel), "old_string": old, "new_string": "v = compute(1, 2)\n"}))

    def shell(self, cmd: str = SHELL) -> list:
        self.advisories.clear()
        assert guard.check(cmd, SID, str(self.root), self.payload()) is None
        return list(self.advisories)

    def lane(self):
        return xb.read_lane(self.root, SID)


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Session:
    plugin = tmp_path / "plugin"
    (plugin / "snippets").mkdir(parents=True)
    for name, role in (("tidy", "none"), ("ask", "engine-ask")):
        (plugin / "skills" / name).mkdir(parents=True)
        (plugin / "skills" / name / "SKILL.md").write_text(f"---\nengine-role: {role}\n---\n", encoding="utf-8")
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin))
    for target in (mod, leaf):
        monkeypatch.setattr(target, "_is_bootstrap_or_out_of_repo", lambda file_path: False)
        monkeypatch.setattr(target, "_session_sizing_state", lambda payload, sid: (True, False))
    monkeypatch.setattr(leaf, "_is_scratch_or_tmp", lambda file_path: False)
    monkeypatch.setattr(mod, "resolve_mode", lambda key, sid: False)
    monkeypatch.setattr(leaf._em_post_fire, "hand_work_admitted", lambda root, sid, cwd=None: None)
    import coordinator_core.machine_profile as mp

    monkeypatch.setattr(mp, "guard_level", lambda name: "strict")
    root, sha = _make_repo(tmp_path, {"a.py": _lines(10)})
    out = _Session(root, sha, tmp_path / "transcript.jsonl")
    monkeypatch.setattr(guard, "_log", lambda sid, cwd: out.advisories.append(sid))
    return out


def _silent(result) -> bool:
    return result is None or result == {}


@pytest.mark.parametrize("how", FREE)
def test_free_skill_draws_nothing_and_charges_no_lane(session: _Session, how: str) -> None:
    session.skill(how)
    assert _silent(session.edit())
    for i in range(xb.PROSE_NAG_EVERY):
        assert _silent(session.edit(f"note{i}.md"))
    assert session.shell() == []
    assert session.lane() is None


@pytest.mark.parametrize("how", FREE)
def test_free_skill_ignores_a_latched_lane(session: _Session, how: str) -> None:
    assert xb.open_xs_lane(session.root, SID, session.sha)
    xb.latch_advised(session.root, SID)
    before = session.lane()
    session.skill(how)
    assert _silent(session.edit())
    assert session.shell() == []
    assert session.lane() == before


@pytest.mark.parametrize("how", FREE)
def test_free_skill_in_budget_path_is_not_charged(
    session: _Session, how: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(leaf._em_post_fire, "hand_work_admitted", lambda root, sid, cwd=None: True)
    session.skill(how)
    assert _silent(session.edit())
    assert session.shell() == []
    assert session.lane() is None


def test_arm_advised_opens_no_lane_under_the_turn_flag(session: _Session) -> None:
    session.skill("turn_flag")
    leaf.arm_advised(session.root, SID)
    assert session.lane() is None


@pytest.mark.parametrize("how", NOT_FREE)
def test_other_sessions_answer_as_before(session: _Session, how: str) -> None:
    session.skill(how)
    assert "engine" in json.dumps(session.edit())
    nags = [session.edit(f"note{i}.md") for i in range(xb.PROSE_NAG_EVERY)]
    assert "Prose edits" in json.dumps(nags[-1])
    assert session.shell()


@pytest.mark.parametrize("how", NOT_FREE)
def test_other_sessions_still_meet_the_latch(
    session: _Session, how: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(leaf._em_post_fire, "hand_work_admitted", lambda root, sid, cwd=None: True)
    assert xb.open_xs_lane(session.root, SID, session.sha)
    xb.latch_advised(session.root, SID)
    session.skill(how)
    assert "closed until engine-ask fires" in json.dumps(session.edit())
    assert session.shell()


@pytest.mark.parametrize("how", FREE)
def test_a_live_runs_declared_path_is_still_refused(
    session: _Session, how: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = "ask-20261210T000000-aaaaaa"
    staged = session.root / "scratch" / "warp" / run
    staged.mkdir(parents=True)
    (staged / "manifest.json").write_text(json.dumps({"rows": [{"writes": ["a.py"]}]}), encoding="utf-8")
    monkeypatch.setattr(leaf, "unfired_sizings", lambda payload, sid: (["state/sizings/s.yaml"], []))
    monkeypatch.setattr(warp_live, "live_run_for_sizing", lambda repo, rel, **kw: run)
    session.skill(how)
    assert "live and declares this path" in json.dumps(session.edit())
    assert session.shell()
    assert _silent(session.edit("b.py"))
