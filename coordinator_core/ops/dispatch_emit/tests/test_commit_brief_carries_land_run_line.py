"""A commit brief that carries the params line also carries the land_run command ahead of it."""

from __future__ import annotations

import re

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_compose import (
    AskComposeRefused,
    _commit_stage_call,
    _halt_record_commit_fn,
    roadmap_commit_lines,
)
from coordinator_core.ops.dispatch_emit.land_run_contract import OP_NAME

_ROOT = "/mnt/other-repo"
_RUN = "run-1"
_PARAMS_CALL = "_terminalCommitParamsLine("
_COMMAND = re.compile(
    rf"coordinator-invoke {re.escape(OP_NAME)} --params-file \S+ --repo \S+"
)
_MISSING = f"coordinator-invoke {OP_NAME} --params-file <path> --repo <root>"


@pytest.fixture(autouse=True)
def _writer_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ask_compose, "params_writer_bound", lambda *_a, **_k: True)


def _ahead(text: str) -> re.Match[str] | None:
    at = text.index(_PARAMS_CALL)
    return _COMMAND.search(text[:at])


def test_each_composer_puts_land_run_ahead_of_the_params_line() -> None:
    commit = _commit_stage_call(head="h", anchor="a", repo_root=_ROOT, run_id=_RUN)
    halt = _halt_record_commit_fn(
        head="h", anchor="a", script_path=None, repo_root=_ROOT, run_id=_RUN
    )
    roadmap = "\n".join(
        roadmap_commit_lines(head="h", anchor="a", repo_root=_ROOT, run_id=_RUN)
    )
    for text in (commit, halt, roadmap):
        assert _ahead(text), text
    # The halt brief is the one whose params name owed chunks; the command stays ahead of that carrier.
    assert "incomplete_chunks" in halt
    assert _ahead(halt)


def test_composers_pass_the_shared_check(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    real = ask_compose._check_commit_brief_carries_land_run

    def _wrap(composed: str) -> str:
        seen.append(composed)
        return real(composed)

    monkeypatch.setattr(ask_compose, "_check_commit_brief_carries_land_run", _wrap)
    _commit_stage_call(head="h", anchor="a", repo_root=_ROOT, run_id=_RUN)
    _halt_record_commit_fn(head="h", anchor="a", script_path=None, repo_root=_ROOT, run_id=_RUN)
    roadmap_commit_lines(head="h", anchor="a", repo_root=_ROOT, run_id=_RUN)
    assert len(seen) == 3
    for composed in seen:
        assert _ahead(composed)


def test_params_only_prompt_is_refused() -> None:
    prompt = "phase: commit\n" + _PARAMS_CALL + "{ run_id: 'x' })"
    with pytest.raises(AskComposeRefused, match=re.escape(_MISSING)):
        ask_compose._check_commit_brief_carries_land_run(prompt)


def test_command_only_after_the_params_line_is_refused() -> None:
    prompt = (
        _PARAMS_CALL + "{ run_id: 'x' })\n"
        f"coordinator-invoke {OP_NAME} --params-file {_ROOT}/p.json --repo {_ROOT}"
    )
    with pytest.raises(AskComposeRefused, match=re.escape(_MISSING)):
        ask_compose._check_commit_brief_carries_land_run(prompt)


def test_command_ahead_of_the_params_line_is_kept() -> None:
    prompt = (
        f"coordinator-invoke {OP_NAME} --params-file {_ROOT}/p.json --repo {_ROOT}\n"
        + _PARAMS_CALL + "{ run_id: 'x' })"
    )
    assert ask_compose._check_commit_brief_carries_land_run(prompt) == prompt


def test_a_brief_without_the_params_line_passes() -> None:
    text = "not a commit brief"
    assert ask_compose._check_commit_brief_carries_land_run(text) == text
