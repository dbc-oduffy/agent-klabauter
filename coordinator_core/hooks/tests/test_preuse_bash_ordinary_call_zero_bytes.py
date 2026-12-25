"""hooks.preuse_bash_dispatch: an ordinary Bash call emits 0 advisory bytes; a misbehaving one emits one line once per session."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.bash_guards import dispatch
from coordinator_core.hooks import preuse_bash_dispatch as mod

_LOOPS_AND_PIPES = [
    "for f in *.py; do wc -l $f; done",
    "while read l; do echo $l; done < f",
    "cat a.txt | head -5 | wc -l",
]

_ORDINARY = [
    *_LOOPS_AND_PIPES,
    "mv a a:b.txt",
    "git log --oneline -3",
    "git status --short",
    "for f in a b c d e f; do wc -l $f; done",
    "mv a.txt ${r: -6}",
    "mv a.txt \"$d/${r: -6}.log\"",
    "python3 -c 'print(1)'",
    "pytest tests/test_x.py",
    "sleep 30",
]

_MISBEHAVING = [
    "grep -rn foo src",
]


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    return tmp_path


@pytest.fixture(autouse=True)
def windows_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dispatch, "_resolve_host_is_windows_public", lambda override=None: True)


def _context(command: str, cwd: Path, session_id: str) -> str:
    out = mod._handler({"payload": {"tool_name": "Bash", "tool_input": {"command": command},
                                    "session_id": session_id, "cwd": str(cwd)}})
    specific = out.get("hookSpecificOutput", {}) if isinstance(out, dict) else {}
    return specific.get("additionalContext", "") or ""


@pytest.mark.parametrize("command", _ORDINARY)
def test_ordinary_call_emits_zero_advisory_bytes(repo: Path, command: str) -> None:
    assert len(_context(command, repo, "ordinary-sess").encode()) == 0


@pytest.mark.parametrize("command", _ORDINARY)
def test_ordinary_call_stays_silent_on_repeat(repo: Path, command: str) -> None:
    for _ in range(2):
        assert _context(command, repo, "ordinary-repeat-sess") == ""


@pytest.mark.parametrize("command", _MISBEHAVING)
def test_misbehaving_call_advises_one_line_once_per_session(repo: Path, command: str) -> None:
    first = _context(command, repo, "misbehave-sess")
    assert first.strip()
    assert "\n" not in first.strip()
    assert _context(command, repo, "misbehave-sess") == ""


@pytest.mark.parametrize("command", _LOOPS_AND_PIPES)
def test_loops_and_pipes_are_silent_off_windows(repo: Path, monkeypatch: pytest.MonkeyPatch, command: str) -> None:
    monkeypatch.setattr(dispatch, "_resolve_host_is_windows_public", lambda override=None: False)
    assert _context(command, repo, "off-windows-sess") == ""


def test_misbehaving_advisory_returns_in_a_new_session(repo: Path) -> None:
    command = _MISBEHAVING[0]
    assert _context(command, repo, "misbehave-sess-a").strip()
    assert _context(command, repo, "misbehave-sess-b").strip()
