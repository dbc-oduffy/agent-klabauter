"""`hooks.preuse_python_thread_caps` against the plugin script's rewrite."""

from __future__ import annotations

import pytest

from coordinator_core.hooks import preuse_bash_bulk_cpu_priority as priority
from coordinator_core.hooks import preuse_python_thread_caps as caps
from coordinator_core.hooks.session_start_thread_caps import THREAD_CAP_ENV_KEYS

TOOLS = ("Bash", "PowerShell")
CAPPED = {
    "Bash": "".join(f"{key}=2 " for key in THREAD_CAP_ENV_KEYS) + "python x.py",
    "PowerShell": "".join(f"$env:{key}='2'; " for key in THREAD_CAP_ENV_KEYS) + "python x.py",
}


@pytest.fixture(autouse=True)
def work(tmp_path, monkeypatch):
    monkeypatch.setattr(caps, "thread_cap", lambda: 2)
    (tmp_path / "x.py").write_text("print(1)\n", encoding="utf-8")
    (tmp_path / "explicit.py").write_text("from multiprocessing import Pool\nPool(2)\n", encoding="utf-8")
    (tmp_path / "pool.py").write_text("from multiprocessing import Pool\nPool()\n", encoding="utf-8")
    return tmp_path


def _run(work, tool, command, **tool_input):
    return caps._handler({"payload": {"tool_name": tool, "cwd": str(work),
                                      "tool_input": {"command": command, **tool_input}}})


@pytest.mark.parametrize("tool", TOOLS)
def test_uncapped_launch_is_rewritten_without_a_decision(work, tool):
    answer = _run(work, tool, "python x.py", description="d")
    assert answer == {"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "updatedInput": {"command": CAPPED[tool], "description": "d"},
    }}


@pytest.mark.parametrize("tool", TOOLS)
@pytest.mark.parametrize("command", [
    "python -m x",
    "coordinator-invoke op '{}'",
    "python explicit.py",
    "ls",
])
def test_nothing_to_cap(work, tool, command):
    assert _run(work, tool, command) == {}


@pytest.mark.parametrize("tool", TOOLS)
def test_capped_launch_gets_nothing(work, tool):
    assert _run(work, tool, CAPPED[tool]) == {}


@pytest.mark.parametrize("tool", TOOLS)
@pytest.mark.parametrize("command", [
    "python pool.py",
    "python x.py; python pool.py",
    "nohup python x.py",
    "Start-Process python x.py",
    "git gc",
    "python x.py; git repack",
    "bash -c 'python x.py'",
    "# owned-launch:bm90IGEgdGVtcGxhdGU=\npython x.py",
])
def test_refused_commands_get_nothing(work, tool, command):
    assert _run(work, tool, command) == {}


@pytest.mark.parametrize("tool,command", [
    ("Bash", "cat <<EOF\npython x.py\nEOF"),
    ("PowerShell", "python x.py `\n --a"),
])
def test_unrewritable_launch_gets_nothing(work, tool, command):
    assert _run(work, tool, command) == {}


@pytest.mark.parametrize("payload", [
    {}, "x", {"tool_name": "Read", "tool_input": {"command": "python x.py"}, "cwd": "."},
    {"tool_name": "Bash", "tool_input": {"command": "python x.py"}},
    {"tool_name": "Bash", "tool_input": None, "cwd": "."},
])
def test_unrelated_and_malformed_get_nothing(payload):
    assert caps._handler({"payload": payload}) == {}


@pytest.mark.parametrize("tool", TOOLS)
def test_priority_rewrite_of_the_capped_command_keeps_the_caps(work, tool, monkeypatch):
    monkeypatch.setattr(priority.shutil, "which", lambda name: "/usr/bin/nice")
    capped = _run(work, tool, "python x.py")["hookSpecificOutput"]["updatedInput"]
    answer = priority._handler({"payload": {"tool_name": tool, "tool_input": capped}})
    lowered = answer["hookSpecificOutput"]["updatedInput"]["command"]
    assert lowered != capped["command"]
    assert all(key in lowered for key in THREAD_CAP_ENV_KEYS)
