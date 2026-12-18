"""Deny and allow pins for the four production Bash guard legs ported into the native bash guard set."""

from __future__ import annotations

import sys

import pytest

from coordinator_core.bash_guards import (
    guard_codex_exec_windows_sandbox as codex_guard,
    guard_msys_ps_wait as msys_guard,
    guard_recursive_grep_repo_root as grep_guard,
    guard_self_clone_into_repo as clone_guard,
)
from coordinator_core.bash_guards import dispatch
from coordinator_core.guard_messages.alternative_record import AlternativeRecord


def _payload(command, tool="Bash", cwd=None):
    out = {"tool_name": tool, "tool_input": {"command": command}}
    if cwd is not None:
        out["cwd"] = str(cwd)
    return out


def _repo(tmp_path):
    (tmp_path / ".git").mkdir()
    return tmp_path


def _em_text(record):
    assert isinstance(record, AlternativeRecord)
    assert record.verdict_kind == "deny"
    return record.em_text


# recursive grep -----------------------------------------------------------

@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
def test_recursive_grep_over_a_repo_root_is_denied(tmp_path, tool):
    repo = _repo(tmp_path)
    text = _em_text(grep_guard.check(_payload("grep -rn needle .", tool, repo)))
    assert text.startswith("[guard] DENY-RECURSIVE-GREP-REPO-ROOT: recursive grep over a repo root is denied.")
    assert text.endswith("Tripwire: DENY-RECURSIVE-GREP-REPO-ROOT.")


def test_rg_over_a_non_scoped_target_is_denied(tmp_path):
    repo = _repo(tmp_path)
    assert "ripgrep over a non-scoped search target" in _em_text(grep_guard.check(_payload("rg needle .", cwd=repo)))


def test_rg_with_ignore_rules_disabled_is_denied_even_when_scoped(tmp_path):
    repo = _repo(tmp_path)
    sub = repo / "sub"
    sub.mkdir()
    assert "ignore rules disabled" in _em_text(grep_guard.check(_payload("rg -u needle sub", cwd=repo)))


def test_scoped_and_non_recursive_searches_are_allowed(tmp_path):
    repo = _repo(tmp_path)
    (repo / "sub").mkdir()
    assert grep_guard.check(_payload("grep -rn needle sub", cwd=repo)) is None
    assert grep_guard.check(_payload("grep needle file.txt", cwd=repo)) is None
    assert grep_guard.check(_payload("git grep needle -- sub", cwd=repo)) is None
    assert grep_guard.check(_payload("echo hello", cwd=repo)) is None


def test_recursive_grep_ignores_non_command_tools(tmp_path):
    assert grep_guard.check(_payload("grep -rn needle .", "Read", _repo(tmp_path))) is None


# self clone ---------------------------------------------------------------

def test_clone_into_a_work_tree_is_denied(tmp_path):
    repo = _repo(tmp_path)
    text = _em_text(clone_guard.check(_payload("git clone https://example.invalid/x.git sub/x", cwd=repo)))
    assert text.startswith("[guard] A-GIT-CLONE-INTO-A-REPO-TREE-IS-REFUSED: `git clone` into ")
    assert "lands inside the work tree" in text


def test_clone_with_omitted_destination_is_denied(tmp_path):
    repo = _repo(tmp_path)
    assert clone_guard.check(_payload("git clone https://example.invalid/x.git", cwd=repo)) is not None


def test_clone_into_the_repo_scratch_dir_is_allowed(tmp_path):
    repo = _repo(tmp_path)
    assert clone_guard.check(_payload("git clone https://example.invalid/x.git scratch/x", cwd=repo)) is None


def test_clone_outside_any_work_tree_is_allowed(tmp_path):
    assert clone_guard.check(_payload("git clone https://example.invalid/x.git out/x", cwd=tmp_path)) is None


def test_clone_into_a_session_scratchpad_is_denied(tmp_path, monkeypatch):
    import os
    import tempfile

    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    dest = os.path.join(str(tmp_path), "claude", "pad", "x")
    text = _em_text(clone_guard.check(_payload(f"git clone https://example.invalid/x.git {dest}", cwd=tmp_path)))
    assert "A-CLONE-INTO-A-SESSION-SCRATCHPAD-IS-REFUSED" in text


def test_non_clone_commands_are_allowed(tmp_path):
    assert clone_guard.check(_payload("git status", cwd=_repo(tmp_path))) is None


# msys ps wait (win32) -----------------------------------------------------

_WAIT = "until ! ps -ef | grep -q runner; do sleep 5; done"


def test_ps_wait_loop_is_denied_on_win32(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    text = _em_text(msys_guard.check(_payload(_WAIT)))
    assert text.startswith("[guard] DENY-PS-WAIT-ON-WIN32: an until/while wait gated on ps/pgrep/pidof is denied")


def test_ps_wait_loop_is_allowed_off_win32(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    assert msys_guard.check(_payload(_WAIT)) is None


def test_ps_wait_shapes_that_stay_allowed_on_win32(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    assert msys_guard.check(_payload("ps -ef | grep runner")) is None
    assert msys_guard.check(_payload(_WAIT, "PowerShell")) is None
    assert msys_guard.check(_payload('until ! tasklist | grep -q runner; do sleep 5; done')) is None


# codex exec on windows (win32) --------------------------------------------

def test_codex_exec_without_override_is_denied_on_win32(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv(codex_guard.OVERRIDE_KEY, raising=False)
    for tool in ("Bash", "PowerShell"):
        text = _em_text(codex_guard.check(_payload("codex exec --json 'do it'", tool)))
        assert text.startswith("[guard] CODEX-EXEC-ON-WINDOWS-RUNS-UNELEVATED-PER-RUN: `codex exec` on Windows")


def test_codex_exec_with_override_or_off_win32_is_allowed(monkeypatch):
    monkeypatch.delenv(codex_guard.OVERRIDE_KEY, raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    assert codex_guard.check(_payload('codex exec -c windows.sandbox="unelevated" --json x')) is None
    assert codex_guard.check(_payload("codex exec --help")) is None
    monkeypatch.setenv(codex_guard.OVERRIDE_KEY, "1")
    assert codex_guard.check(_payload("codex exec --json x")) is None
    monkeypatch.delenv(codex_guard.OVERRIDE_KEY)
    monkeypatch.setattr(sys, "platform", "linux")
    assert codex_guard.check(_payload("codex exec --json x")) is None


# registration -------------------------------------------------------------

def test_the_four_legs_are_registered_in_the_native_chain():
    chain = dispatch._build_guard_chain(
        cmd="echo hi",
        session_id="production-leg-ports",
        cwd="/tmp",
        payload=_payload("echo hi"),
        policy_file=None,
        host_is_windows=None,
    )
    names = {entry.name for entry in chain}
    assert {
        "guard-recursive-grep-repo-root",
        "guard-self-clone-into-repo",
        "guard-msys-ps-wait",
        "guard-codex-exec-windows-sandbox",
    } <= names
