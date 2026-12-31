"""hooks.postuse_declaration_gate: declaration-gate and hooks.json door-lint advisories, advisory only."""

from __future__ import annotations

import subprocess
from pathlib import Path

from coordinator_core._hook_envelope import COORDINATOR_PROVENANCE_MARKER
from coordinator_core.hooks import postuse_declaration_gate as mod
from coordinator_core.injector_budget import INJECTOR_CAP_BYTES
from coordinator_core.hooks.tests import _doe_script_parity as parity

OP = "hooks.postuse_declaration_gate"
STAMP = {COORDINATOR_PROVENANCE_MARKER + " ": ""}
STUB_GATE = '''
from pathlib import Path
from types import SimpleNamespace

def _relative(repo_root, abs_path):
    return Path(abs_path).relative_to(repo_root).as_posix()

def _is_scannable(rel):
    return not rel.startswith("tests/")

def scan(repo_root, paths, base):
    rel = _relative(repo_root, paths[0])
    return [{"path": rel, "name": "f"}], []

def _render(finding):
    return finding["path"] + ": f declares no return"

def run_ty(paths, timeout):
    return SimpleNamespace(ran=False, returncode=None, output="")
'''
STUB_LINT = '''
def findings(hooks_json):
    return [
        {"event": "PreToolUse", "matcher": "Bash", "script": "a.py", "status": "unlisted"},
        {"event": "PostToolUse", "matcher": "Write", "script": "b.py", "status": "pending-port"},
        {"event": "Stop", "matcher": "", "script": "c.py", "status": "door"},
    ]
'''


def _plugin(tmp_path: Path, gate: str = STUB_GATE) -> Path:
    scripts = tmp_path / "plugin" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "declaration_gate.py").write_text(gate, encoding="utf-8")
    (scripts / "hook_door_lint.py").write_text(STUB_LINT, encoding="utf-8")
    (tmp_path / ".git").mkdir()
    return tmp_path / "plugin"


def _event(file_path: Path, plugin_root: Path, cwd: str = "") -> dict:
    return {
        "hook_event_name": "PostToolUse",
        "tool_name": "Write",
        "tool_input": {"file_path": str(file_path)},
        "cwd": cwd,
        "plugin_root": str(plugin_root),
    }


def _context(envelope: dict) -> str:
    out = envelope["hookSpecificOutput"]
    assert out["hookEventName"] == "PostToolUse"
    assert "permissionDecision" not in out
    return out["additionalContext"]


def test_python_edit_with_findings_returns_advisory_context(tmp_path):
    f = tmp_path / "src" / "mod.py"
    f.parent.mkdir()
    f.write_text("def f(x):\n    return x\n", encoding="utf-8")
    text = _context(parity.run_op(OP, _event(f, _plugin(tmp_path))))
    assert "DECLARATION-GATE (A-NEW-PYTHON-FUNCTION-DECLARES-ITS-RETURN):" in text
    assert "src/mod.py: f declares no return" in text


def test_an_edit_asks_the_gate_for_its_after_edit_view_and_starts_no_program(tmp_path, monkeypatch):
    gate = STUB_GATE + '''
def after_edit(repo_root, path):
    rel = _relative(repo_root, path)
    return [] if rel == "src/plain.py" else [{"path": rel, "name": "after_edit"}]
'''
    root = _plugin(tmp_path, gate)
    plain, told = tmp_path / "src" / "plain.py", tmp_path / "src" / "told.py"
    plain.parent.mkdir()
    for f in (plain, told):
        f.write_text("def f(x):\n    return x\n", encoding="utf-8")
    started = []
    monkeypatch.setattr(subprocess, "Popen", lambda argv, *a, **k: started.append(argv))
    assert parity.run_op(OP, _event(plain, root)) == {}
    assert "src/told.py: f declares no return" in _context(parity.run_op(OP, _event(told, root)))
    assert started == []


def test_mirror_prefix_finding_carries_the_mirror_note(tmp_path):
    f = tmp_path / "coordinator" / "bin" / "tool.py"
    f.parent.mkdir(parents=True)
    f.write_text("def f(x):\n    return x\n", encoding="utf-8")
    text = _context(parity.run_op(OP, _event(f, _plugin(tmp_path))))
    assert f"[{mod.MIRROR_NOTE}]" in text


def test_unscannable_path_non_python_and_missing_file_stay_silent(tmp_path):
    root = _plugin(tmp_path)
    t = tmp_path / "tests" / "test_x.py"
    t.parent.mkdir()
    t.write_text("def f(x):\n    return x\n", encoding="utf-8")
    txt = tmp_path / "notes.txt"
    txt.write_text("x", encoding="utf-8")
    assert parity.run_op(OP, _event(t, root)) == {}
    assert parity.run_op(OP, _event(txt, root)) == {}
    assert parity.run_op(OP, _event(tmp_path / "gone.py", root)) == {}


def test_ty_failure_output_is_appended_and_bounded(tmp_path):
    gate = STUB_GATE.replace(
        'return SimpleNamespace(ran=False, returncode=None, output="")',
        'return SimpleNamespace(ran=True, returncode=1, output="\\n".join(f"e{i}" for i in range(9)))',
    )
    f = tmp_path / "m.py"
    f.write_text("x = 1\n", encoding="utf-8")
    text = _context(parity.run_op(OP, _event(f, _plugin(tmp_path, gate))))
    assert "ty: e0 | e1 | e2 | e3 | e4" in text
    assert "e5" not in text


def test_hooks_json_edit_returns_door_lint_findings(tmp_path):
    hooks = tmp_path / "plugin-x" / "hooks" / "hooks.json"
    hooks.parent.mkdir(parents=True)
    hooks.write_text("{}", encoding="utf-8")
    text = _context(parity.run_op(OP, _event(hooks, _plugin(tmp_path))))
    assert text.removeprefix(COORDINATOR_PROVENANCE_MARKER + " ").startswith(
        "WARM-DOOR-DEFAULT (A-HOOK-REGISTRATION-DEFAULTS-TO-THE-WARM-ENGINE-DOOR):"
    )
    assert "UNLISTED non-door registration" in text and "PreToolUse [Bash] a.py" in text
    assert "pending-port: PostToolUse [Write] b.py" in text
    assert "c.py" not in text


def test_many_findings_stay_under_the_injector_cap_and_are_counted(tmp_path):
    gate = STUB_GATE.replace(
        'return [{"path": rel, "name": "f"}], []',
        'return [{"path": rel + str(i), "name": "f"} for i in range(40)], []',
    )
    f = tmp_path / "src" / "mod.py"
    f.parent.mkdir()
    f.write_text("def f(x):\n    return x\n", encoding="utf-8")
    text = _context(parity.run_op(OP, _event(f, _plugin(tmp_path, gate)))).removeprefix(
        COORDINATOR_PROVENANCE_MARKER + " "
    )
    assert len(text.encode("utf-8")) <= INJECTOR_CAP_BYTES
    assert "more: rerun the gate on this file" in text
    assert "src/mod.py39" not in text


def test_missing_gate_scripts_fail_open_with_empty_envelope(tmp_path):
    f = tmp_path / "m.py"
    f.write_text("def f(x):\n    return x\n", encoding="utf-8")
    empty = tmp_path / "empty-plugin"
    empty.mkdir()
    assert parity.run_op(OP, _event(f, empty)) == {}


def test_gate_exception_fails_open_with_empty_envelope(tmp_path):
    f = tmp_path / "m.py"
    f.write_text("x = 1\n", encoding="utf-8")
    root = _plugin(tmp_path, "raise RuntimeError('boom')")
    assert parity.run_op(OP, _event(f, root)) == {}


def test_matches_recorded_script_envelope_for_a_non_python_edit():
    parity.assert_op_matches_golden(OP, "postuse-declaration-gate", "non_python", replacements=STAMP)
