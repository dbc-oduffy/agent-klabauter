"""coordinator_core/ops/workflow_fire/tests/test_fired_drift_guard.py

The `workflow.fire` op's `expected` wire param: coordinator-content-repo parity port, leg 3
of `2026-09-21-bug-blitz-emitter-engine-leg.md`'s follow-on port
(`emit-dispatch-workflow.py :: _guard_against_fired_drift`, called at
`fire()` before `engine_fire.fire_workflow`). Ported into the engine's own
fire op (`coordinator_core.ops.workflow_fire.op :: _workflow_fire`) rather
than left to a caller's own pre-call discipline, so every caller of
`workflow.fire` gets the refusal, not only DoE's wrapper.

No spawn happens in the refusal case below -- `guard_against_fired_drift`
raises before `fire.fire_workflow` is ever called, so these tests need no
git fixture and spawn nothing.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit.op import FiredDriftError
from coordinator_core.ops.workflow_fire import fire
from coordinator_core.ops.workflow_fire.op import _workflow_fire
from coordinator_core.win_portability import no_console_creationflags
from pathlib import Path


@pytest.fixture(autouse=True)
def verified_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.workflow_fire import authority
    monkeypatch.setattr(authority, 'caller_principal', lambda *a: authority.Principal('verified-test-em', 'em', {}))


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.mark.parametrize("args", [None, {"runToken": "fixture"}])
def test_checked_launcher_refuses_the_first_mismatched_read(tmp_path, monkeypatch, args):
    script = tmp_path / "plan.workflow.mjs"
    script.write_bytes(b"changed script\n")
    expected = _sha256("reviewed script\n")
    read_bytes = Path.read_bytes

    def replace_after_read(path):
        captured = read_bytes(path)
        if path == script:
            path.write_bytes(b"reviewed script\n")
        return captured

    def unexpected_reservation(*args, **kwargs):
        pytest.fail("A mismatched capture reached fire reservation")

    monkeypatch.setattr(Path, "read_bytes", replace_after_read)
    monkeypatch.setattr(fire, "_resolve_target_repo", lambda *args: str(tmp_path))
    monkeypatch.setattr(fire, "reserve_fire", unexpected_reservation)
    with pytest.warns(UserWarning, match="workflow.fire"), pytest.raises(FiredDriftError) as raised:
        fire.fire_workflow(str(script), expected=expected, args=args)
    assert expected in str(raised.value)
    assert _sha256("changed script\n") in str(raised.value)


@pytest.mark.parametrize("args", [None, {"runToken": "fixture"}])
def test_checked_launcher_refuses_drift_during_command_preparation(tmp_path, monkeypatch, args):
    script = tmp_path / "plan.workflow.mjs"
    script.write_bytes(b"reviewed script\n")
    expected = _sha256("reviewed script\n")
    record_path = tmp_path / "fire.json"
    record_path.write_text("{}", encoding="utf-8")
    build_command = fire.build_fire_command

    def replace_during_setup(*args, **kwargs):
        script.write_bytes(b"changed script\n")
        return build_command(*args, **kwargs)

    monkeypatch.setattr(fire, "_resolve_target_repo", lambda *args: str(tmp_path))
    monkeypatch.setattr(fire, "reserve_fire", lambda *args, **kwargs: (tmp_path, "fire", record_path, {}))
    monkeypatch.setattr(fire, "resolve_plugin_dir", lambda: str(tmp_path))
    monkeypatch.setattr(fire, "build_fire_command", replace_during_setup)
    monkeypatch.setattr(fire.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("unexpected spawn"))
    with pytest.warns(UserWarning, match="workflow.fire"), pytest.raises(FiredDriftError):
        fire.fire_workflow(str(script), expected=expected, args=args)
    assert not record_path.exists()
    assert not list(tmp_path.rglob("*.start-args.json"))


def test_checked_launcher_hands_the_child_the_verified_copy(tmp_path, monkeypatch):
    script = tmp_path / "plan.workflow.mjs"
    reviewed = b"reviewed script\n"
    script.write_bytes(reviewed)
    launch_paths = []
    build_command = fire.build_fire_command

    def capture_launch_path(path, *args, **kwargs):
        launch_paths.append(Path(path))
        return build_command(path, *args, **kwargs)

    class FinishedChild:
        pid = 12345

        def poll(self):
            return 0

    def popen(command, **kwargs):
        script.write_bytes(b"a peer's new emission\n")
        [launch_path] = launch_paths
        assert launch_path != script
        assert launch_path.read_bytes() == reviewed
        assert repr(launch_path.as_posix()) in command[2]
        assert repr(script.as_posix()) in command[2]
        return FinishedChild()

    monkeypatch.setattr(fire, "_resolve_target_repo", lambda *args: str(tmp_path))
    monkeypatch.setattr(fire, "reserve_fire", lambda *args, **kwargs: (tmp_path, "fire", tmp_path / "fire.json", {}))
    monkeypatch.setattr(fire, "resolve_plugin_dir", lambda: str(tmp_path))
    monkeypatch.setattr(fire, "_publish_lag_message", lambda *args: None)
    monkeypatch.setattr(fire, "_pid_birth", lambda *args: None)
    monkeypatch.setattr(fire, "build_fire_command", capture_launch_path)
    monkeypatch.setattr(fire.subprocess, "Popen", popen)
    with pytest.warns(UserWarning, match="workflow.fire"):
        record = fire.fire_workflow(str(script), expected=hashlib.sha256(reviewed).hexdigest())
    assert Path(record["script_path"]) == script
    assert record["exit_code"] == 0


@pytest.mark.spawns_process
@pytest.mark.parametrize("matches", [True, False])
def test_headless_runtime_checks_the_bytes_it_executes(tmp_path, matches):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required by the headless runtime")
    script = tmp_path / "plan.workflow.mjs"
    reviewed = "export const meta = {};\nreturn 'reviewed';\n"
    current = reviewed if matches else reviewed.replace("'reviewed'", "'draft'")
    script.write_bytes(current.encode("utf-8"))
    runtime = Path(fire.__file__).with_name("runtime.mjs")
    result = subprocess.run(
        [node, str(runtime), str(script), "--expected-sha", _sha256(reviewed)],
        input="", text=True, capture_output=True, timeout=5, **no_console_creationflags(),
    )
    events = [json.loads(line) for line in result.stdout.splitlines()]
    [reply] = [event for event in events if event["type"] in {"result", "error"}]
    if matches:
        assert result.returncode == 0
        assert reply == {"type": "result", "result": "reviewed"}
    else:
        assert result.returncode == 1
        assert reply["type"] == "error"
        assert "emitted workflow changed after fire" in reply["error"]


def test_fire_refuses_a_script_edited_after_emit(tmp_path: Path) -> None:
    """A peer (or the operator) overwrote the deterministic script path
    after this caller's emit returned but before it fired -- firing must
    refuse rather than run the bytes now on disk under this caller's
    handle. ``expected`` is the sha256 the caller emitted, never the
    script text (`dispatch.emit`'s reply `"sha256"` key)."""
    script_path = tmp_path / "plan.workflow.mjs"
    script_path.write_text("phase('Wave 1: C1');\n", encoding="utf-8")

    with pytest.raises(FiredDriftError):
        _workflow_fire(
            {
                "script_path": str(script_path),
                "expected": _sha256("phase('Wave 1: C1, C2');\n"),
            }
        )


def test_fire_with_expected_omitted_is_unverified_same_as_before(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No ``expected`` param -- the guard never runs, and the call reaches
    ``fire.fire_workflow`` exactly as it did before this param existed."""
    script_path = tmp_path / "plan.workflow.mjs"
    script_path.write_text("phase('Wave 1: C1');\n", encoding="utf-8")

    called = {}

    def _fake_fire_workflow(script_path_arg, **kwargs) -> dict[str, str]:
        called["script_path"] = script_path_arg
        return {"fire_id": "fake"}

    import coordinator_core.ops.workflow_fire.op as op_mod

    monkeypatch.setattr(op_mod.fire, "fire_workflow", _fake_fire_workflow)

    result = _workflow_fire({"script_path": str(script_path)})

    assert result == {"fire_id": "fake"}
    assert called["script_path"] == str(script_path)


def test_fire_with_expected_matching_on_disk_bytes_proceeds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``expected`` equal to the on-disk bytes is the ordinary case: the
    guard is silent and the call still reaches ``fire.fire_workflow``."""
    script_path = tmp_path / "plan.workflow.mjs"
    script_text = "phase('Wave 1: C1');\n"
    script_path.write_text(script_text, encoding="utf-8", newline="\n")

    called = {}

    def _fake_fire_workflow(script_path_arg, **kwargs) -> dict[str, str]:
        called["script_path"] = script_path_arg
        return {"fire_id": "fake"}

    import coordinator_core.ops.workflow_fire.op as op_mod

    monkeypatch.setattr(op_mod.fire, "fire_workflow", _fake_fire_workflow)

    result = _workflow_fire(
        {"script_path": str(script_path), "expected": _sha256(script_text)}
    )

    assert result == {"fire_id": "fake"}
    assert called["script_path"] == str(script_path)
