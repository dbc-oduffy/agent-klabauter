"""Deny, advisory and allow pins for the four production Bash guard legs ported into the native bash guard set."""

from __future__ import annotations

import json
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


PROCESS_LOAD_STOP_FOR = {"recursive-grep": "test_an_unguarded_recursive_grep_put_back_turns_the_check_red"}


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


def test_an_unguarded_recursive_grep_put_back_turns_the_check_red(tmp_path, monkeypatch):
    monkeypatch.setattr(grep_guard, "check", lambda payload: None)
    with pytest.raises(AssertionError):
        test_recursive_grep_over_a_repo_root_is_denied(tmp_path, "Bash")


# quoted redirect characters -----------------------------------------------

@pytest.fixture()
def nested_repo(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "coordinator" / "hooks").mkdir(parents=True)
    (tmp_path / "vendor" / "inner" / ".git").mkdir(parents=True)
    return tmp_path


@pytest.mark.parametrize("command", [
    "rg -n -o '<foo>' coordinator/hooks",
    "rg -n '<a href' coordinator/hooks",
    'rg -n ">" coordinator/hooks',
    "rg -n \\<foo coordinator/hooks",
    "rg -n '&>x' coordinator/hooks",
    "grep -rn '<foo>' coordinator/hooks",
    "rg -n foo coordinator/hooks 2>/dev/null",
    "rg -n foo coordinator/hooks > out.txt",
])
def test_redirect_characters_leave_a_scoped_search_allowed(nested_repo, command):
    assert grep_guard.check(_payload(command, cwd=nested_repo)) is None


@pytest.mark.parametrize("command", [
    "rg '<foo>' vendor/inner",
    "rg '<foo>' ..",
    "grep -rn '<foo>' .",
    "grep -rn X '>' . ",
    "rg -n foo > out.txt vendor/inner",
])
def test_quoted_redirect_characters_do_not_hide_a_root_target(nested_repo, command):
    _em_text(grep_guard.check(_payload(command, cwd=nested_repo)))


# unscoped git grep in a very large repo -----------------------------------

def _make_index(git_dir, size):
    git_dir.mkdir(parents=True, exist_ok=True)
    with open(git_dir / "index", "wb") as handle:
        handle.truncate(size)


@pytest.fixture()
def big(monkeypatch, tmp_path):
    """A repo whose index is above a lowered threshold, beside a small one."""
    monkeypatch.setattr(grep_guard, "_LARGE_INDEX_BYTES", 100)
    root = tmp_path / "big"
    _make_index(root / ".git", 101)
    (root / "src" / "deep").mkdir(parents=True)
    (root / "README").write_text("r", encoding="utf-8")
    _make_index(tmp_path / "small" / ".git", 100)
    return root


def _advised(command, cwd, tool="Bash"):
    record = grep_guard.check(_payload(command, tool, cwd))
    if record is None:
        return False
    assert isinstance(record, AlternativeRecord)
    assert record.verdict_kind == "advisory"
    assert "project-rag" in record.em_text and "git grep <pattern> -- <paths>" in record.em_text
    return True


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("command", [
    "git grep X",
    "git.exe grep X",
    "GIT.EXE grep -n X",
    "git grep -n -i -C 3 X",
    "git grep -C3 -e X --and -e Y",
    "git grep -m 5 X",
    "git grep --max-depth 0 -n coordinator",
    "git grep -f README",
    "git grep -e README",
    "git grep -A README X",
    "git grep -- X",
    "git grep --cached X",
    "git grep X --",
    "git grep X HEAD",
    "git grep X HEAD~3 main",
    "git -c core.quotepath=off --no-pager grep X",
    "git -P grep X",
    "git grep X | head",
    "git log --oneline | git grep X",
    "echo hi && git grep X",
    "git grep X; git grep Y",
    "git grep X 2>/dev/null",
    "git grep X > out.txt",
    "bash -c 'git grep X'",
    "pwsh -Command 'git grep X'",
    "powershell -NoProfile -Command git grep X",
    "eval 'git grep X'",
    "$r = git grep X",
    "& git grep X",
])
def test_large_repo_git_grep_is_advised(big, command, tool):
    assert _advised(command, big, tool)


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("command", [
    "git grep X -- src",
    "git grep X -- .",
    "git grep --cached X -- src",
    "git grep X src",
    "git grep X README",
    "git grep X src\\deep",
    "git grep -e X src",
    "git grep X HEAD -- src",
    "git grep X HEAD:src",
    "git grep X '*.py'",
    "git grep X ':(exclude)vendor'",
    "git grep X \"$paths\"",
    "git grep --pathspec-from-file=list.txt X",
    "git grep X \\\n  -- src",
    "git grep X `\n  -- src",
    "git grep --help",
    "git status | grep X",
    "git log --grep X",
    "git ls-files | xargs git grep X",
    "echo 'git grep X'",
    "git commit -m 'never run git grep X'",
    "cat <<'EOF'\ngit grep X\nEOF",
    "cd \"$SOMEWHERE\" && git grep X",
    "git -C \"$SOMEWHERE\" grep X",
    "git -C nonexistent grep X",
    "cd nonexistent && git grep X",
    "git -C ../small grep X",
    "cd ../small && git grep X",
])
def test_large_repo_git_grep_stays_silent(big, command, tool):
    assert grep_guard.check(_payload(command, tool, big)) is None


@pytest.mark.parametrize("command", [
    "git -C {big} grep X",
    "git -C '{big}' grep X",
    "git -C {parent} -C big grep X",
    "cd {big} && git grep X",
    "cd {big}/src; git grep X | head",
    "Set-Location {big}; git grep X",
    "Set-Location -Path {big}\nif ($true) {{ git grep X }}",
    "bash -c 'cd {big} && git grep X'",
    "git --git-dir={big}/.git grep X",
])
def test_advice_measures_the_repo_the_command_runs_in(big, command):
    text = command.format(big=big.as_posix(), parent=big.parent.as_posix())
    assert _advised(text, big.parent / "small")


@pytest.mark.parametrize("command", [
    "(cd ../big && ls); git grep X",
    "root=$(cd ../big && pwd); git grep X",
    "sl ../big; sl ../small; git grep X",
])
def test_a_directory_change_that_does_not_reach_the_grep_is_ignored(big, command):
    assert not _advised(command, big.parent / "small")


@pytest.mark.parametrize("command", [
    "chdir ../big; git grep X",
    "sl ../big; git grep X",
    "Push-Location ../big; git grep X",
    "pushd ../big; git grep X",
    "(cd ../big && git grep X)",
])
def test_advice_follows_directory_aliases_and_a_subshell_grep(big, command):
    assert _advised(command, big.parent / "small")


def test_advice_from_below_the_root_and_with_backslash_dir(big):
    assert _advised("git grep X", big / "src" / "deep")
    assert _advised("git -C src\\deep grep X", big, "PowerShell")


def test_advice_follows_a_linked_worktree_pointer(big, tmp_path):
    git_dir = big / ".git" / "worktrees" / "wt"
    _make_index(git_dir, 101)
    linked = tmp_path / "wt"
    linked.mkdir()
    (linked / ".git").write_text(f"gitdir: {git_dir.as_posix()}\n", encoding="utf-8")
    assert _advised("git grep X", linked)
    _make_index(git_dir, 100)
    assert not _advised("git grep X", linked)


def test_no_advice_without_a_readable_index(big):
    (big / ".git" / "index").unlink()
    assert not _advised("git grep X", big)


def test_advice_failure_is_silent(big, monkeypatch):
    monkeypatch.setattr(grep_guard, "_index_size", lambda *a: 1 / 0)
    assert not _advised("git grep X", big)


def test_an_existing_deny_wins_over_the_advice(big):
    _em_text(grep_guard.check(_payload("git grep X; grep -rn X .", cwd=big)))


def test_advice_starts_no_process(big, monkeypatch):
    import os
    import subprocess

    def refuse(*args, **kwargs):
        raise AssertionError("the advice path started a process")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(os, "system", refuse)
    monkeypatch.setattr(os, "popen", refuse)
    assert _advised("git grep X", big)


def _dispatched(command, cwd):
    out = dispatch.evaluate_payload_json(json.dumps(_payload(command, cwd=cwd)))
    return (out or {}).get("hookSpecificOutput", {})


def test_dispatcher_advises_without_denying_at_the_default_threshold(tmp_path):
    assert grep_guard._LARGE_INDEX_BYTES == 25 * 1024 * 1024
    _make_index(tmp_path / ".git", grep_guard._LARGE_INDEX_BYTES + 1)
    spec = _dispatched("git grep needle", tmp_path)
    assert spec.get("permissionDecision") != "deny"
    assert "git grep <pattern> -- <paths>" in spec["additionalContext"]
    assert "project-rag" in spec["additionalContext"]
    assert "git grep <pattern> -- <paths>" not in _dispatched("git grep needle -- sub", tmp_path).get(
        "additionalContext", "")


def test_dispatcher_returns_a_later_guards_deny_over_the_advice(tmp_path):
    _make_index(tmp_path / ".git", grep_guard._LARGE_INDEX_BYTES + 1)
    spec = _dispatched("git grep needle; pytest -p adhoc_plugin tests/test_x.py", tmp_path)
    assert spec["permissionDecision"] == "deny"
    assert "adhoc_plugin" in spec["permissionDecisionReason"]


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


@pytest.mark.parametrize("command", [
    "bash -c '>/dev/null; until ! ps -ef; do sleep 1; done'",
    "bash -c '2>&1 echo x; while pgrep runner; do sleep 1; done'",
    "eval '>out.log; while ps; do sleep 1; done'",
])
def test_ps_wait_body_starting_with_a_quoted_redirect_is_still_read(monkeypatch, command):
    monkeypatch.setattr(sys, "platform", "win32")
    assert msys_guard.check(_payload(command)) is not None


def test_ps_wait_redirect_after_a_quoted_one_is_its_own_token():
    assert msys_guard._segments("eval '>a'>log") == [["eval", ">a", ">log"]]
    assert msys_guard._segments("echo 'x>'& ps") == [["echo", "x>"], ["ps"]]


def test_ps_wait_real_redirects_are_still_dropped(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    assert msys_guard.check(_payload("while true; do eval > ps.log; done")) is None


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
