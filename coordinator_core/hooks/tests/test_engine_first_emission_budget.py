"""The engine-first text is silent on a plain read and spoken at most once per session across repeated
code edits, with no N/4 counter. Entry point: coordinator/bin/hook-run.py `hooks.preuse_write_dispatch`
(the write door that reaches `_em_write_budget._gradient_verdict`; `hooks.nudge_em_code_dispatch` is an
async handler that reads flat fields and answers `{}` to a nested PreToolUse event), driven in-process
through `hook-run.main` with the event on stdin; the in-process door is used because a CI subprocess
cannot reach a stamped engine root. The session route phase is pinned to unknown so the pre-fire deny
does not stand ahead of the gradient."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from time import process_time
from unittest.mock import patch

import pytest

from coordinator_core import machine_profile

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
HOOK_RUN_PATH = os.path.join(REPO_ROOT, "coordinator", "bin", "hook-run.py")
OP_ARGV = ["hook-run", "hooks.preuse_write_dispatch"]
SID = "6f1c2a3e-8b4d-4e5f-9a60-1b2c3d4e5f61"


def _load_hook_run():
    spec = importlib.util.spec_from_file_location("_hook_run_engine_first_budget", HOOK_RUN_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from coordinator_core.ipc import allow_unstamped_dispatch

    allow_unstamped_dispatch()
    for mod in ("lib", "cc_invoke"):
        sys.modules.pop(mod, None)
    bin_dir = os.path.join(REPO_ROOT, "coordinator", "bin")
    for d in (bin_dir, os.path.join(bin_dir, "lib")):
        if d not in sys.path:
            sys.path.insert(0, d)
    import cc_invoke

    monkeypatch.setattr(cc_invoke, "require_dispatch_engine_on_path", lambda: REPO_ROOT)
    monkeypatch.setenv("COORDINATOR_DOOR_STDIN_MODE", "hook")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "sh"))
    monkeypatch.setenv("COORDINATOR_HOOK_CONTEXT", "1")
    monkeypatch.setattr(machine_profile, "guard_level", lambda name: "strict")
    from coordinator_core.session import engine_route_state

    monkeypatch.setattr(engine_route_state, "session_route_phase",
                        lambda root, sid, engine_run_id=None: engine_route_state.RoutePhase(engine_route_state.PHASE_UNKNOWN))
    root = tmp_path / "repo"
    git = root / ".git"
    git.mkdir(parents=True)
    (git / "HEAD").write_text("a" * 40 + "\n", encoding="ascii")
    return root


def _drive(monkeypatch: pytest.MonkeyPatch, capsys, event: dict) -> str:
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
    assert _load_hook_run().main(list(OP_ARGV)) == 0
    return capsys.readouterr().out


def _event(repo: Path, tool: str, tool_input: dict) -> dict:
    return {"session_id": SID, "cwd": str(repo), "hook_event_name": "PreToolUse", "tool_name": tool,
            "tool_input": tool_input}


def _edit(repo: Path, n: int) -> dict:
    return _event(repo, "Edit", {"file_path": str(repo / "pkg" / "module.py"), "old_string": f"def f{n}(): pass",
                                 "new_string": f"def f{n}(): return compute(a, b, c, {n})"})


def test_a_plain_read_carries_no_engine_first_text(repo, monkeypatch, capsys):
    out = _drive(monkeypatch, capsys, _event(repo, "Read", {"file_path": str(repo / "pkg" / "module.py")}))
    assert "engine-first" not in out.lower(), out
    assert "additionalContext" not in out, out


def test_repeated_edits_emit_exactly_one_engine_first_line_and_no_counter(repo, monkeypatch, capsys):
    outputs = [_drive(monkeypatch, capsys, _edit(repo, n)) for n in range(5)]
    assert sum(out.lower().count("engine-first") for out in outputs) == 1, outputs
    assert "engine-first" in outputs[0].lower() and "additionalContext" in outputs[0], outputs
    assert not any("/10 consecutive" in out or "consecutive code edits)" in out for out in outputs), outputs


def _op_texts(repo: Path, count: int) -> list[str]:
    """`nudge_em_code_dispatch.op` is the emitter the DoE stub calls; the door above reaches only the
    async `_handler`, which never speaks the engine-first line."""
    from coordinator_core.hooks import _em_write_budget, nudge_em_code_dispatch

    out = []
    for n in range(count):
        event = _edit(repo, n)
        result = nudge_em_code_dispatch.op(event)
        _em_write_budget.mark_code_nag_delivered(event, result or {})
        out.append(json.dumps(result) if result else "")
    return out


def test_op_speaks_engine_first_exactly_once_across_edits_and_no_counter(repo):
    texts = _op_texts(repo, 3)
    assert sum(t.lower().count("engine-first") for t in texts) == 1, texts
    assert texts[0].lower().count("engine-first") == 1, texts
    assert not any("/10" in t or "consecutive code edits)" in t for t in texts), texts


def test_native_write_shim_stamps_only_the_warning_that_reaches_stdout(repo, monkeypatch, capsys):
    from coordinator_core.hooks import _em_write_budget
    from coordinator_core.host_hooks import shim
    from coordinator_core.session import xs_lane_budget as xlb

    monkeypatch.setattr(shim, "_with_caller_env", lambda event: event)
    monkeypatch.setattr(shim, "_dial", lambda request: None)
    monkeypatch.setattr(shim, "_record_engine_unreachable", lambda *args: None)
    monkeypatch.setattr(shim, "_nag_text", lambda *args: "Unrelated assignment reminder.")
    assert xlb.open_xs_lane(repo, SID, "a" * 40)
    for _ in range(9):
        xlb.increment_code_streak(repo, SID)

    def run(event):
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
        assert shim.main(["--host", "muse"]) == 0
        return json.loads(capsys.readouterr().out).get("hookSpecificOutput", {})

    assert "Unrelated assignment reminder." in run(_edit(repo, 1))["additionalContext"]
    assert "code_nag_delivered" not in xlb.read_lane(repo, SID)
    monkeypatch.setattr(shim, "_nag_text", lambda *args: "")

    assert "repeats every tenth code edit" in run(_edit(repo, 2))["additionalContext"]
    assert xlb.code_streak(xlb.read_lane(repo, SID)) == 1
    with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as spawn:
        started = process_time()
        for n in range(3, 11):
            assert run(_edit(repo, n)).get("permissionDecision") != "deny"
        nag = run(_edit(repo, 11))
        process_ms = (process_time() - started) * 1000
    assert nag.get("permissionDecision") != "deny"
    assert "10 code edits without an engine submission" in nag["additionalContext"]
    assert xlb.code_streak(xlb.read_lane(repo, SID)) == 0
    with capsys.disabled():
        print(f"native edit/write shim threshold: {process_ms:.2f} ms process time, {spawn.call_count} child spawns over nine calls")


def test_prose_writes_never_deny_and_nag_exactly_at_the_tenth_and_twentieth(repo, monkeypatch, capsys):
    from coordinator_core.host_hooks import shim

    monkeypatch.setattr(shim, "_with_caller_env", lambda event: event)
    monkeypatch.setattr(shim, "_dial", lambda request: None)
    monkeypatch.setattr(shim, "_record_engine_unreachable", lambda *args: None)
    monkeypatch.setattr(shim, "_nag_text", lambda *args: "")

    def run(event):
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
        assert shim.main(["--host", "muse"]) == 0
        return json.loads(capsys.readouterr().out).get("hookSpecificOutput", {})

    nags = []
    for n in range(1, 26):
        name = "reply.txt" if n % 2 else "notes.md"
        out = run(_event(repo, "Write", {"file_path": str(repo / "docs" / name), "content": f"line {n}\n"}))
        assert out.get("permissionDecision") != "deny"
        if "Prose edits" in out.get("additionalContext", ""):
            nags.append(n)
    assert nags == [10, 20]
