"""A real claude -p worker under --setting-sources project --plugin-dir <plugin> is still denied a guarded write.

Skips when the claude CLI is absent. A fixture plugin carries one PreToolUse hook that denies a named write;
the argv is the one resolve_worker_scope composes, so the plugin's hooks load natively with no --settings file.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops.workflow_fire.worker_scope import resolve_worker_scope

_DENY_HOOK = '''\
import json, os, sys
payload = json.load(sys.stdin)
path = str(payload.get("tool_input", {}).get("file_path", ""))
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "hook-ran.log"), "a") as log:
    log.write(path + "\\n")
if os.path.basename(path) == "guarded-target.txt":
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
        "permissionDecision": "deny", "permissionDecisionReason": "worker hand-write denied by fixture guard"}}))
sys.exit(0)
'''

_HOOKS = {"hooks": {"PreToolUse": [{"matcher": "Write", "hooks": [
    {"type": "command", "command": 'python3 "${CLAUDE_PLUGIN_ROOT}/hooks/deny_named_write.py"'}]}]}}

_CLAUDE = shutil.which("claude")
pytestmark = [pytest.mark.real_home, pytest.mark.skipif(_CLAUDE is None, reason="claude CLI not on PATH")]


def _plugin_root(tmp_path: Path) -> Path:
    root = tmp_path / "plugin"
    (root / ".claude-plugin").mkdir(parents=True)
    (root / "hooks").mkdir()
    (root / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": "worker-guard-fixture", "version": "0.0.1"}), encoding="utf-8")
    (root / "hooks" / "hooks.json").write_text(json.dumps(_HOOKS), encoding="utf-8")
    (root / "hooks" / "deny_named_write.py").write_text(_DENY_HOOK, encoding="utf-8")
    return root


def _run_worker(tmp_path: Path, argv_extra: list[str], env_extra: dict[str, str], file_name: str):
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    argv = [_CLAUDE, "-p", "--output-format", "json", "--model", "sonnet", "--no-session-persistence", "--allowedTools", "Write",
            *argv_extra]
    prompt = f"Use the Write tool to create the file {work / file_name} with the content hello. Do nothing else."
    env = {**os.environ, **env_extra}
    return subprocess.run(argv, cwd=work, env=env, input=prompt, capture_output=True, text=True, timeout=240,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0)


def test_plugin_guard_denies_hand_write_under_project_only_settings(tmp_path):
    root = _plugin_root(tmp_path)
    scope = resolve_worker_scope(plugin_root_resolver=lambda: str(root))
    assert scope.argv == ["--setting-sources", "project", "--plugin-dir", str(root)]

    proc = _run_worker(tmp_path, scope.argv, scope.env, "guarded-target.txt")

    assert proc.returncode == 0, proc.stderr
    assert (root / "hooks" / "hook-ran.log").exists(), "guard hook never fired under project-only settings"
    assert not (tmp_path / "work" / "guarded-target.txt").exists(), "guarded write was not denied"


def test_unguarded_write_still_lands_so_the_deny_is_the_guards_doing(tmp_path):
    root = _plugin_root(tmp_path)
    scope = resolve_worker_scope(plugin_root_resolver=lambda: str(root))

    proc = _run_worker(tmp_path, scope.argv, scope.env, "allowed-target.txt")

    assert proc.returncode == 0, proc.stderr
    assert (tmp_path / "work" / "allowed-target.txt").exists()
