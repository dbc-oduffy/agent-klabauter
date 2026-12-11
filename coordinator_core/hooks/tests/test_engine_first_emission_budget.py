"""The engine-first text is silent on a plain read and spoken at most once per session across repeated
code edits, with no N/4 counter. Entry point: coordinator/bin/hook-run.py `hooks.nudge_em_code_dispatch`,
driven in-process through `hook-run.main` with the event on stdin (the door's own stdin->stdout contract);
the in-process door is used because a CI subprocess cannot reach a stamped engine root."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import sys
from pathlib import Path

import pytest

from coordinator_core import machine_profile

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
HOOK_RUN_PATH = os.path.join(REPO_ROOT, "coordinator", "bin", "hook-run.py")
OP_ARGV = ["hook-run", "hooks.nudge_em_code_dispatch"]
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
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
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


def test_repeated_edits_emit_at_most_one_engine_first_line_and_no_counter(repo, monkeypatch, capsys):
    outputs = [_drive(monkeypatch, capsys, _edit(repo, n)) for n in range(5)]
    assert sum(out.lower().count("engine-first") for out in outputs) <= 1, outputs
    assert not any("/4 consecutive" in out or "consecutive code edits)" in out for out in outputs), outputs


def _op_texts(repo: Path, count: int) -> list[str]:
    """`nudge_em_code_dispatch.op` is the emitter the DoE stub calls; the door above reaches only the
    async `_handler`, which never speaks the engine-first line."""
    from coordinator_core.hooks import nudge_em_code_dispatch

    out = []
    for n in range(count):
        result = nudge_em_code_dispatch.op(_edit(repo, n))
        out.append(json.dumps(result) if result else "")
    return out


def test_op_speaks_engine_first_exactly_once_across_edits_and_no_counter(repo):
    texts = _op_texts(repo, 3)
    assert sum(t.lower().count("engine-first") for t in texts) == 1, texts
    assert texts[0].lower().count("engine-first") == 1, texts
    assert not any("/4" in t or "consecutive code edits)" in t for t in texts), texts
