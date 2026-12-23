"""DR-147 door test: a PreToolUse event driven through coordinator/bin/hook-run.py `main` reaches
the em-prefire-survey guard and returns its deny on stdout with exit 0, with the argv DoE wires."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import sys

import pytest
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from types import ModuleType

pytestmark = pytest.mark.complete

from coordinator_core import machine_profile, warp_fire
from coordinator_core.session import engine_route_state as ers
from coordinator_core.session import xs_lane_budget
from coordinator_core.session_hub_path import session_dir_for

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
HOOK_RUN_PATH = os.path.join(REPO_ROOT, "coordinator", "bin", "hook-run.py")
SID = "6f1c2a3e-8b4d-4e5f-9a60-1b2c3d4e5f60"

SEARCH_ARGV = ["hook-run", "--advisory", "hooks.preuse_search_dispatch"]
BASH_ARGV = ["hook-run", "hooks.preuse_bash_dispatch"]


def _load_hook_run() -> ModuleType:
    spec = importlib.util.spec_from_file_location("_hook_run_prefire_door", HOOK_RUN_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _line(rec: dict) -> str:
    return json.dumps(rec, separators=(",", ":")) + "\n"


def _user() -> str:
    return _line({"type": "user", "message": {"role": "user", "content": "go"}})


def _use(tid: str, name: str, inp: dict) -> str:
    return _line(
        {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}]}}
    )


def _read_input(i) -> dict:
    return {"file_path": f"src/f{i}.py"}


def _bash_input(i) -> dict:
    return {"command": f"ls dir{i}"}


_INPUTS = {"Read": _read_input, "Bash": _bash_input}


class Door:
    def __init__(self, tmp_path, role_marker: bool = True) -> None:
        self.repo = tmp_path / "repo"
        (self.repo / ".git").mkdir(parents=True)
        if role_marker:
            marker_dir = session_dir_for(self.repo / ".git", SID)
            marker_dir.mkdir(parents=True)
            (marker_dir / "em-role-asserted").write_text("1", encoding="utf-8")
        self.home = tmp_path / "sh"
        self.transcript = tmp_path / "t.jsonl"
        self.lines = [_user()]
        self.flush()

    def flush(self) -> None:
        self.transcript.write_text("".join(self.lines), encoding="utf-8")

    def history(self, n: int, name: str) -> None:
        for i in range(n):
            self.lines.append(_use(f"h{i}", name, _INPUTS[name](i)))
        self.flush()

    def event(self, name: str, inp: dict | None = None) -> dict:
        return {
            "session_id": SID,
            "transcript_path": str(self.transcript),
            "cwd": str(self.repo),
            "hook_event_name": "PreToolUse",
            "tool_name": name,
            "tool_input": inp if inp is not None else _INPUTS[name]("cur"),
            "tool_use_id": "cur",
        }

    def run(self, monkeypatch, capsys, name: str, inp: dict | None = None):
        argv = SEARCH_ARGV if name == "Read" else BASH_ARGV
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(self.event(name, inp))))
        rc = _load_hook_run().main(list(argv))
        out = capsys.readouterr().out
        return rc, (json.loads(out) if out.strip() else {})


def _stamped_engine_twin(tmp_path) -> str:
    """A stamped engine root whose coordinator_core entries symlink the working tree's: the gate
    refuses a agent-klabauter tree as an engine, and the stamp must not be written into the checkout.
    Returned as a symlink: the provenance check admits an already-bound tree only for a linked engine root."""
    twin = tmp_path / "engine-real"
    core = twin / "coordinator_core"
    core.mkdir(parents=True)
    for entry in os.scandir(os.path.join(REPO_ROOT, "coordinator_core")):
        if entry.name not in ("__pycache__", "_engine_stamp"):
            os.symlink(entry.path, core / entry.name)
    (core / "_engine_stamp").write_bytes(b"stamped\n")
    link = tmp_path / "engine"
    os.symlink(twin, link)
    return str(link)


@pytest.fixture
def door_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ipc import allow_unstamped_dispatch

    allow_unstamped_dispatch()
    for mod in ("lib", "cc_invoke"):
        sys.modules.pop(mod, None)
    bin_dir = os.path.join(REPO_ROOT, "coordinator", "bin")
    for d in (bin_dir, os.path.join(bin_dir, "lib")):
        if d not in sys.path:
            sys.path.insert(0, d)
    monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", _stamped_engine_twin(tmp_path))
    monkeypatch.setenv("COORDINATOR_DOOR_STDIN_MODE", "hook")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "sh"))
    monkeypatch.delenv("COORDINATOR_HOOK_EM_PREFIRE_SURVEY_DISABLED", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_ENTRYPOINT", raising=False)
    monkeypatch.setenv("COORDINATOR_HOOK_CONTEXT", "1")
    monkeypatch.setattr(machine_profile, "guard_level", lambda name: "strict")
    monkeypatch.setattr(ers, "session_route_phase", lambda *a, **k: ers.RoutePhase(ers.PHASE_UNFIRED))

@pytest.fixture
def door(door_env, tmp_path: Path) -> Door:
    return Door(tmp_path)


@pytest.fixture
def cell_door(door_env, tmp_path: Path) -> Door:
    """A ladder-cell EM session: the ask is the first prompt; SessionStart wrote the role marker."""
    return Door(tmp_path)


@pytest.fixture
def markerless_door(door_env, tmp_path: Path) -> Door:
    """A non-EM session (G-EM, DoE, experiments): no role marker."""
    return Door(tmp_path, role_marker=False)


def _decision(body: dict) -> str:
    return (body.get("hookSpecificOutput") or {}).get("permissionDecision", "")


def _nudged(body: dict) -> bool:
    hso = body.get("hookSpecificOutput") or {}
    text = str(hso.get("additionalContext", ""))
    return ("[engine-ask nag" in text or "[em-prefire-survey]" in text) and "permissionDecision" not in hso


def _reason(body: dict) -> str:
    text = body["hookSpecificOutput"]["additionalContext"]
    marker = "[coordinator] "
    return text[len(marker):] if text.startswith(marker) else text


@pytest.mark.parametrize("name", ["Read", "Bash"])
def test_ninth_call_advises_through_the_door_with_fire_step_and_is_allowed(door, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], name, tmp_path: Path) -> None:
    # The nag counter is per session and process-wide: point it at this test's dir so the first
    # nag is deterministically the full text and the next one the terse counted repeat.
    real_bump = warp_fire._bump
    monkeypatch.setattr(warp_fire, "_bump", lambda sid, state_dir=None: real_bump(sid, tmp_path / "nag-state"))
    door.history(8, name)
    rc, body = door.run(monkeypatch, capsys, name)
    assert rc == 0 and _nudged(body)
    assert _reason(body).startswith("[em-prefire-survey]")
    assert warp_fire.fire_step().split("call ", 1)[1] in _reason(body)
    rc, body = door.run(monkeypatch, capsys, name)
    assert rc == 0 and _nudged(body)
    assert _reason(body).startswith("[engine-ask nag")
    assert warp_fire.fire_command() in _reason(body)


@pytest.mark.parametrize("name", ["Read", "Bash"])
def test_eighth_call_allows_through_the_door(door, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], name) -> None:
    door.history(7, name)
    rc, body = door.run(monkeypatch, capsys, name)
    assert rc == 0
    assert _decision(body) != "deny"


def test_exempt_path_is_not_counted(door, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    door.history(8, "Read")
    rc, body = door.run(monkeypatch, capsys, "Read", {"file_path": "/r/state/warp/x/requirements.md"})
    assert rc == 0 and _decision(body) != "deny"


def test_fire_disarms(door, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    door.history(8, "Read")
    door.lines.append(_use("fire", "Workflow", {"name": warp_fire.SUBMIT_STUB_NAME}))
    door.flush()
    rc, body = door.run(monkeypatch, capsys, "Read")
    assert rc == 0 and _decision(body) != "deny"


def _command_opening(name: str) -> str:
    return _line(
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": f"<command-message>{name}</command-message>\n<command-name>/{name}</command-name>",
            },
        }
    )


@pytest.mark.parametrize("skill", ["consolidate-git", "merging-to-main"])
@pytest.mark.parametrize("via", ["skill", "command"])
@pytest.mark.parametrize("name", ["Read", "Bash"])
def test_ceremony_window_never_nags_across_repeated_calls(door, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], skill, via, name) -> None:
    plugin = tmp_path / "plugin"
    (plugin / "snippets").mkdir(parents=True)
    (plugin / "skills" / skill).mkdir(parents=True)
    (plugin / "skills" / skill / "SKILL.md").write_text("---\nengine-role: none\n---\n", encoding="utf-8")
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin))
    if via == "command":
        door.lines[0] = _command_opening(skill)
    else:
        door.lines.append(_use("sk", "Skill", {"skill": skill}))
    door.history(8, name)
    for _ in range(3):
        rc, body = door.run(monkeypatch, capsys, name)
        if "guard did not run" in str(body):
            pytest.skip("engine root unresolved: the door never reached the guard")
        assert rc == 0 and not _nudged(body) and _decision(body) != "deny"


def test_ordinary_ask_after_a_ceremony_window_still_nags(door, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    door.lines[0] = _command_opening("consolidate-git")
    door.lines.append(_user())
    door.history(8, "Read")
    rc, body = door.run(monkeypatch, capsys, "Read")
    assert rc == 0 and _nudged(body)


def test_open_xs_lane_does_not_exempt(door, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    door.history(8, "Read")
    assert xs_lane_budget.open_xs_lane(door.repo, SID, "abc")
    rc, body = door.run(monkeypatch, capsys, "Read")
    assert rc == 0 and _nudged(body)


@pytest.mark.parametrize("name", ["Read", "Bash"])
def test_markerless_session_is_never_denied(markerless_door, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], name) -> None:
    markerless_door.history(12, name)
    rc, body = markerless_door.run(monkeypatch, capsys, name)
    assert rc == 0 and _decision(body) != "deny"


@pytest.mark.parametrize("name", ["Read", "Bash"])
def test_cell_session_ninth_call_advises_with_role_marker(cell_door, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], name) -> None:
    cell_door.history(8, name)
    rc, body = cell_door.run(monkeypatch, capsys, name)
    assert rc == 0
    assert _nudged(body)
    assert _reason(body).startswith("[engine-ask nag")


@pytest.mark.parametrize("name", ["Read", "Bash"])
def test_cell_session_eighth_call_allows(cell_door, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], name) -> None:
    cell_door.history(7, name)
    rc, body = cell_door.run(monkeypatch, capsys, name)
    assert rc == 0 and _decision(body) != "deny"


def test_cell_session_worker_is_never_denied(cell_door, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    cell_door.history(8, "Read")
    event = cell_door.event("Read")
    event["agent_id"] = "worker-1"
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
    rc = _load_hook_run().main(list(SEARCH_ARGV))
    out = capsys.readouterr().out
    assert rc == 0 and _decision(json.loads(out) if out.strip() else {}) != "deny"


def test_phase_unknown_allows(door, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(ers, "session_route_phase", lambda *a, **k: ers.RoutePhase(ers.PHASE_UNKNOWN))
    door.history(10, "Read")
    rc, body = door.run(monkeypatch, capsys, "Read")
    assert rc == 0 and _decision(body) != "deny"
