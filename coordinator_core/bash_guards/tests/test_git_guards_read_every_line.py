"""The three git guards judge every line of a command, and never the text of a message or a file.

Every git answer is a stand-in; the commands are only read, never run.
"""
from __future__ import annotations

import pytest

from coordinator_core.bash_guards import _dc_git_misc as guards
from coordinator_core.bash_guards import _dc_git_probe, block_stash_destruction, dispatch

COMMANDS = {
    "reset": "git reset --hard",
    "reset-ref": "git reset --hard origin/main",
    "clean": "git clean -fd",
    "checkout": "git checkout -- .",
    "restore": "git restore .",
    "stash": "git stash",
    "branch": "git branch -D main",
    "push": "git push --force origin main",
    "drop": "git stash drop",
}

RUNS = {
    "alone": "@",
    "line break": "date\n@",
    "blank line": "date\n\n@",
    "windows line end": "date\r\n@\r\n",
    "after cd": "cd /repo\n@",
    "comment before": "# don't do it\n@",
    "comment behind": "date # isn't it\n@",
    "line after it": "@\ndate",
}

RUNS_IN_BASH = {
    "heredoc before": "cat <<'EOF' > n.txt\nit's text\nEOF\n@",
    "heredoc with a space before": "cat << EOF > n.txt\nit's text\nEOF\n@",
    "heredoc with tabs before": "cat <<-EOF\n\ttext\n\tEOF\n@",
    "message of two lines before": 'git commit -m "two\nlines"\n@',
    "continued line before": "date \\\n -u\n@",
    "if block": "if true\nthen\n  @\nfi",
    "if on one line": "if true; then @; fi",
    "loop": "for i in 1 2; do\n@\ndone",
    "group": "{\n@\n}",
    "function": "f() {\n@\n}\nf",
    "subshell": "(\n@\n)",
    "subshell on one line": "(date; @)",
    "sudo": "date\nsudo @",
    "subshell that opens before a command": "(git status\n@\n)",
    "loop on one line": "for i in 1; do @; done",
    "case arm on one line": "case x in a) @;; esac",
    "case arm on its own line": "case x in\na) @;;\nesac",
    "function on one line": "f() { @; }; f",
    "after a comment that ends in a backslash": "# note \\\n@",
    "after a command with such a comment": "date # it's a note \\\n@",
    "after a quoted hash and a continuation": "echo 'a # b' \\\n c\n@",
    "after a here-string": "cat <<< hi\n@",
    "after a quoted open bracket": "grep -n 'def f(' a.py\n@",
    "after a quoted open bracket without a space": "grep -n 'f(' a.py\n@",
    "after an escaped bracket": "grep \\( a.py\n@",
    "after a quoted heredoc sign": "echo 'see <<EOF'\n@\nEOF",
    "bash -c": "bash -c 'date\n@'",
    "substitution": "x=$(date\n@)",
    "heredoc bash runs": "bash <<'EOF'\ndate\n@\nEOF",
    "heredoc bash runs, with a space": "bash << EOF\n@\nEOF",
    "heredoc piped into sh": "cat <<'EOF' | sh\n@\nEOF",
}

TEXT = {
    "message": 'git commit -m "fix\n\n@\n"',
    "message in single quotes": "git commit -m 'fix\n@'",
    "quoted output": 'echo "a\n@\nb"',
    "search": "date\ngrep -n '@' README.md",
    "comment": "date\n# @\ndate",
    "echo in quotes": "date\necho '@'",
}

TEXT_IN_BASH = {
    "file": "cat <<'EOF' > n.md\n@\nEOF",
    "file, with a space": "cat << 'EOF' > n.md\n@\nEOF",
    "file, with tabs": "cat <<- EOF\n\t@\n\tEOF",
    "message from a heredoc": "git commit -m \"$(cat <<'EOF'\nfix\n@\nEOF\n)\"",
    "message from a heredoc, with a space": "git commit -m \"$(cat << 'EOF'\nfix\n@\nEOF\n)\"",
    "message on stdin": "git commit -F - <<'EOF'\nfix\n@\nEOF",
    "python source": "python - <<'EOF'\nx = \"\"\"\n@\n\"\"\"\nEOF",
    "message on a continued line": "git commit \\\n  -m 'fix: @'",
    "two heredocs": "cat <<A <<B\n@\nA\n@\nB",
}


@pytest.fixture(autouse=True)
def _git_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    def answer(args, cwd=None, extra_env=None, **_kw):
        if "clean" in args:
            return 0, "Would remove state/handoffs/x.md\n"
        if "status" in args:
            return 0, " M state/a.md\n"
        if "for-each-ref" in args:
            return 0, "refs/heads/main\n" if "--contains" in args else "main\n"
        return 0, "3\n"

    monkeypatch.setattr(_dc_git_probe, "_run_git", answer)


def _is_refused(command: str, tool: str) -> bool:
    checks = (guards.check_destructive_git_revert, guards.check_destructive_git_clean, guards.check_destructive_git_orphan)
    return bool(block_stash_destruction.check({"tool_name": tool, "tool_input": {"command": command}})) or any(
        check(command, "s", {"tool_name": tool, "cwd": None}) is not None for check in checks
    )


def _refused(template: str, tool: str, mark: str = "@") -> dict:
    return {name: _is_refused(template.replace(mark, command), tool) for name, command in COMMANDS.items()}


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("form", RUNS)
def test_a_command_on_its_own_line_is_refused(form: str, tool: str) -> None:
    assert _refused(RUNS[form], tool) == dict.fromkeys(COMMANDS, True)


@pytest.mark.parametrize("form", RUNS)
def test_powershell_without_its_parser_reads_every_line_too(form: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(guards, "tokenize_command", lambda *_a, **_kw: None)
    monkeypatch.setattr(guards, "_ps_git_bypass_segments", lambda *_a, **_kw: None)
    assert _refused(RUNS[form], "PowerShell") == dict.fromkeys(COMMANDS, True)


@pytest.mark.parametrize("name", COMMANDS)
def test_a_line_continued_inside_a_word_is_read_as_the_shell_reads_it(name: str) -> None:
    command = COMMANDS[name]
    cut = command.index(" ") + 3
    assert _is_refused(command[:cut] + "\\\n" + command[cut:], "Bash")


def test_a_line_after_a_powershell_here_string_with_an_apostrophe_is_refused() -> None:
    assert _refused("$x = @\"\nit's text\n\"@\nCOMMAND", "PowerShell", "COMMAND") == dict.fromkeys(COMMANDS, True)


def test_a_line_of_a_script_that_could_start_a_process_is_judged_as_before() -> None:
    script = "python3 - <<'PY'\nimport subprocess\nx = \"\"\"\n@\n\"\"\"\nprint(x)\nPY"
    assert _refused(script, "Bash") == {name: name in ("branch", "push") for name in COMMANDS}


def test_an_escaped_backslash_and_a_powershell_path_end_their_line() -> None:
    assert _refused("echo a\\\\\n@", "Bash") == dict.fromkeys(COMMANDS, True)
    assert _refused("cd C:\\repo\\\n@", "PowerShell") == dict.fromkeys(COMMANDS, True)


@pytest.mark.parametrize("command", ["git re\\\nset --hard", "git sta\\\nsh drop", "gi\\\nt clean -fd"])
def test_the_preselection_keeps_the_guard_of_a_continued_word(command: str) -> None:
    variants = dispatch._crash_probe_variants(command)
    assert any("\\" not in v and "\n" not in v and v.startswith("git ") for v in variants)


@pytest.mark.parametrize("form", RUNS_IN_BASH)
def test_a_command_the_shell_reaches_is_refused(form: str) -> None:
    assert _refused(RUNS_IN_BASH[form], "Bash") == dict.fromkeys(COMMANDS, True)


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("form", TEXT)
def test_the_same_words_as_text_pass(form: str, tool: str) -> None:
    assert _refused(TEXT[form], tool) == dict.fromkeys(COMMANDS, False)


@pytest.mark.parametrize("form", TEXT_IN_BASH)
def test_the_same_words_in_a_heredoc_nobody_runs_pass(form: str) -> None:
    assert _refused(TEXT_IN_BASH[form], "Bash") == dict.fromkeys(COMMANDS, False)
