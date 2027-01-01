"""Deliverable-Id resolution does bounded work: tier 0 opens only Markdown
artifacts, reads only their head, omits past a candidate cap, and the whole
ladder runs under a wall-clock budget whose overrun omits the trailer, keeps
Session-Id, and does not make the next commit wait."""

from __future__ import annotations

import io
import threading
import time
from pathlib import Path

import pytest

from coordinator_core.git import commit_trailers as ct

SID = "11111111-2222-4333-8444-555555555555"
DLV = "dlv-2026-01-01-abcdef"


def _artifact(path: Path, deliverable_id: str = DLV, body: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\ndeliverable_id: {deliverable_id}\n---\n{body}", encoding="utf-8")


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> "list[str]":
    names: "list[str]" = []
    real = ct._read_frontmatter_head

    def _spy(full_path):
        names.append(Path(full_path).name)
        return real(full_path)

    monkeypatch.setattr(ct, "_read_frontmatter_head", _spy)
    return names


def test_tier0_opens_only_markdown(tmp_path: Path, opened: "list[str]") -> None:
    _artifact(tmp_path / "plan.md")
    _artifact(tmp_path / "module.py", "dlv-from-a-source-file")
    _artifact(tmp_path / "blob.bin", "dlv-from-a-binary")

    resolved = ct._resolve_deliverable_id_from_paths(
        ["module.py", "blob.bin", "plan.md"], tmp_path
    )

    assert resolved == DLV
    assert opened == ["plan.md"]


def test_tier0_with_no_markdown_opens_nothing(tmp_path: Path, opened: "list[str]") -> None:
    _artifact(tmp_path / "module.py")

    assert ct._resolve_deliverable_id_from_paths(["module.py"], tmp_path) == ""
    assert opened == []


def test_frontmatter_read_asks_for_the_head_only(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: "list[int]" = []

    class _Spy(io.BytesIO):
        def read(self, size: int = -1) -> bytes:
            asked.append(size)
            return super().read(size)

    payload = f"---\ndeliverable_id: {DLV}\n---\n".encode() + b"x" * (ct._FRONTMATTER_HEAD_BYTES * 4)
    monkeypatch.setattr(ct, "open", lambda *a, **k: _Spy(payload), raising=False)

    assert ct._read_deliverable_id_from_frontmatter("handoff.md") == DLV
    assert asked == [ct._FRONTMATTER_HEAD_BYTES]


def test_tier0_omits_past_the_artifact_cap(tmp_path: Path, opened: "list[str]") -> None:
    paths = [f"docs/{n}.md" for n in range(ct._TIER0_MAX_ARTIFACTS + 1)]
    for rel in paths:
        _artifact(tmp_path / rel)

    assert ct._resolve_deliverable_id_from_paths(paths, tmp_path) == ""
    assert opened == []


@pytest.fixture
def stalled_ladder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    release = threading.Event()

    def _never_in_time(*_args, **_kwargs) -> str:
        release.wait(30)
        return DLV

    monkeypatch.setattr(ct, "_resolve_deliverable_id", _never_in_time)
    monkeypatch.setattr(ct, "_DELIVERABLE_ID_BUDGET_SECS", 0.05)
    monkeypatch.setattr(ct, "_resolve_git_dir", lambda cwd: str(tmp_path / ".git"))
    message = tmp_path / "COMMIT_EDITMSG"
    message.write_text("subject\n", encoding="utf-8")
    yield message
    release.set()


def test_budget_overrun_omits_deliverable_id_and_keeps_session_id(
    tmp_path: Path, stalled_ladder: Path, capsys: pytest.CaptureFixture
) -> None:
    args = ct.compute_missing_trailer_args(
        str(stalled_ladder), tmp_path, ["plan.md"], session_id_override=SID
    )

    assert f"Session-Id: {SID}" in args
    assert not [arg for arg in args if arg.startswith("Deliverable-Id:")]
    assert "proceeds without a Deliverable-Id trailer" in capsys.readouterr().err


@pytest.mark.deliberate_wall_clock(reason="the resolution stands still; the next commit must not wait for it")
def test_a_stalled_resolution_does_not_make_the_next_commit_wait(
    tmp_path: Path, stalled_ladder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ct.compute_missing_trailer_args(
        str(stalled_ladder), tmp_path, ["plan.md"], session_id_override=SID
    )
    monkeypatch.setattr(ct, "_DELIVERABLE_ID_BUDGET_SECS", 30.0)

    started = time.monotonic()
    args = ct.compute_missing_trailer_args(
        str(stalled_ladder), tmp_path, ["plan.md"], session_id_override=SID
    )

    assert time.monotonic() - started < 5.0
    assert f"Session-Id: {SID}" in args
    assert not [arg for arg in args if arg.startswith("Deliverable-Id:")]


@pytest.mark.deliberate_wall_clock(reason="no time is left; the slow ladder must not be started")
def test_no_budget_left_in_the_dispatch_skips_the_ladder(
    tmp_path: Path, stalled_ladder: Path
) -> None:
    from coordinator_core import dispatch_abandon

    token = dispatch_abandon.DEADLINE.set(time.monotonic() + dispatch_abandon.REPLY_MARGIN_SECS / 2)
    try:
        started = time.monotonic()
        args = ct.compute_missing_trailer_args(
            str(stalled_ladder), tmp_path, ["plan.md"], session_id_override=SID
        )
    finally:
        dispatch_abandon.DEADLINE.reset(token)

    assert time.monotonic() - started < 1.0
    assert not [arg for arg in args if arg.startswith("Deliverable-Id:")]
