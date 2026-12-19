"""A command text is tokenized and resolved once per distinct text and option set, and each caller gets its own copy."""

from __future__ import annotations

import json
import os

import pytest

from coordinator_core.bash_guards import _command_tokenizer as tokenizer
from coordinator_core.bash_guards import dispatch

CORPUS = (
    "git status --short -- AGENTS.md",
    "git commit -m 'a; b' && echo $(git rev-parse HEAD)",
    "bash -c 'rm -rf /tmp/x; ls'",
    "ls -la\ncat file | grep x",
    "cat <<EOF\nhello\nEOF",
    "echo 'unterminated",
    "env FOO=1 nice -n 5 python3 -c 'print(1)'",
    "C:\\Users\\x\\tool.exe --flag",
    "",
)


@pytest.fixture(autouse=True)
def _cold_memo():
    tokenizer._tokenize_memo.cache_clear()
    tokenizer._resolve_memo.cache_clear()
    yield
    tokenizer._tokenize_memo.cache_clear()
    tokenizer._resolve_memo.cache_clear()


def _counting(monkeypatch: pytest.MonkeyPatch, name: str) -> list:
    calls: list = []
    real = getattr(tokenizer, name)

    def counted(text, *args, **kwargs):
        calls.append((text, args, tuple(sorted(kwargs.items()))))
        return real(text, *args, **kwargs)

    monkeypatch.setattr(tokenizer, name, counted)
    return calls


def test_the_same_text_is_tokenized_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _counting(monkeypatch, "_tokenize_full_command_uncached")
    first = tokenizer.tokenize_full_command("git status --short -- AGENTS.md")
    second = tokenizer.tokenize_full_command("git status --short -- AGENTS.md")
    assert first == second == ["git", "status", "--short", "--", "AGENTS.md"]
    assert len(calls) == 1


def test_a_different_text_or_dialect_is_tokenized_again(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _counting(monkeypatch, "_tokenize_full_command_uncached")
    tokenizer.tokenize_full_command("ls a\\b")
    tokenizer.tokenize_full_command("ls a\\b", preserve_windows_backslashes=True)
    tokenizer.tokenize_full_command("ls c")
    assert len(calls) == 3
    assert tokenizer.tokenize_full_command("ls a\\b") == ["ls", "ab"]
    assert tokenizer.tokenize_full_command("ls a\\b", preserve_windows_backslashes=True) == ["ls", "a\\b"]
    assert len(calls) == 3


def test_an_unparseable_text_is_remembered_as_unparseable(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _counting(monkeypatch, "_tokenize_full_command_uncached")
    assert tokenizer.tokenize_full_command("echo 'open") is None
    assert tokenizer.tokenize_full_command("echo 'open") is None
    assert len(calls) == 1


def test_a_caller_mutating_its_tokens_does_not_change_the_next_answer() -> None:
    first = tokenizer.tokenize_full_command("git status")
    first.append("--evil")
    first[0] = "rm"
    assert tokenizer.tokenize_full_command("git status") == ["git", "status"]


def test_the_ceiling_is_part_of_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    assert tokenizer.tokenize_full_command("echo hello") == ["echo", "hello"]
    monkeypatch.setattr(tokenizer, "_MAX_TOKENIZABLE_COMMAND_CHARS", 5)
    assert tokenizer.tokenize_full_command("echo hello") is None


def test_an_over_long_text_is_parsed_without_being_held(monkeypatch: pytest.MonkeyPatch) -> None:
    text = "echo " + "a" * (tokenizer._MEMO_MAX_TEXT_CHARS + 10)
    calls = _counting(monkeypatch, "_tokenize_full_command_uncached")
    tokenizer.tokenize_full_command(text)
    tokenizer.tokenize_full_command(text)
    assert len(calls) == 2
    assert tokenizer._tokenize_memo.cache_info().currsize == 0


def test_the_same_text_is_resolved_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _counting(monkeypatch, "_resolve_command_positions_uncached")
    tokenizer.resolve_command_positions("git status --short -- AGENTS.md")
    tokenizer.resolve_command_positions("git status --short -- AGENTS.md")
    assert len(calls) == 1


def test_a_caller_mutating_resolved_rows_does_not_change_the_next_answer() -> None:
    first = tokenizer.resolve_command_positions("git status --short")
    first[0].tokens.append("--evil")
    first[0].raw_tokens.clear()
    first.clear()
    again = tokenizer.resolve_command_positions("git status --short")
    assert [r.tokens for r in again] == [["git", "status", "--short"]]
    assert [r.raw_tokens for r in again] == [["git", "status", "--short"]]


@pytest.mark.parametrize("command", CORPUS)
@pytest.mark.parametrize("windows", [False, True])
def test_a_memoised_answer_equals_the_uncached_one(command: str, windows: bool) -> None:
    for _ in range(2):
        assert tokenizer.tokenize_full_command(command, preserve_windows_backslashes=windows) == (
            tokenizer._tokenize_full_command_uncached(command, preserve_windows_backslashes=windows)
        )
        assert tokenizer.resolve_command_positions(command, preserve_windows_backslashes=windows) == (
            tokenizer._resolve_command_positions_uncached(command, preserve_windows_backslashes=windows)
        )


def test_one_ordinary_call_tokenizes_each_distinct_text_and_dialect_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _counting(monkeypatch, "_tokenize_full_command_uncached")
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "git status --short -- AGENTS.md"},
        "session_id": "parsed-once",
        "cwd": os.getcwd(),
    }
    dispatch.evaluate_payload_json(json.dumps(payload), verdict_only=True)
    keys = [(text, kwargs) for text, _args, kwargs in calls]
    assert keys, "the chain tokenized nothing"
    assert len(keys) == len(set(keys)), [k for k in keys if keys.count(k) > 1]
