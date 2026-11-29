"""A refire after a staged-prompt stall converges: a prompt already on disk with the same bytes is not
rewritten, so a write that would stall again never refuses the emit; differing bytes still stall."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr
from coordinator_core.ops.dispatch_emit import op


@pytest.fixture
def stalling(monkeypatch: pytest.MonkeyPatch) -> list:
    calls: list = []

    def stall(path, data, deadline_ms, **_kw):
        calls.append(path)
        return hrr.STALLED

    monkeypatch.setattr(hrr, "bounded_write", stall)
    return calls


def test_identical_prompt_on_disk_is_not_rewritten(tmp_path: Path, stalling: list) -> None:
    target = tmp_path / "halt-commit.md"
    target.write_bytes(b"brief\n")
    op._write_staged_prompt(target, b"brief\n")
    assert stalling == []


def test_changed_prompt_still_stalls(tmp_path: Path, stalling: list) -> None:
    target = tmp_path / "halt-commit.md"
    target.write_bytes(b"old\n")
    with pytest.raises(op.StagedPromptWriteIndeterminate):
        op._write_staged_prompt(target, b"new\n")
    assert stalling == [target]


def test_absent_prompt_still_stalls(tmp_path: Path, stalling: list) -> None:
    with pytest.raises(op.StagedPromptWriteIndeterminate):
        op._write_staged_prompt(tmp_path / "revise-notes.md", b"x\n")
