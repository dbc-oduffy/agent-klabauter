"""Tests for the published-engine-mirror write advisory."""

from __future__ import annotations

import pytest

from coordinator_core import engine_root
from coordinator_core.write_guards import block_published_engine_mirror_write as guard
from pathlib import Path

MIRROR = "/fake/agent-klabauter"
SOURCE = "/fake/agent-klabauter"
REL = "coordinator_core/ops/dispatch_emit/plan_blitz_args.py"


@pytest.fixture
def roots(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(engine_root, "published_engine_mirror_path", lambda: MIRROR)
    monkeypatch.setattr(engine_root, "engine_source_root", lambda: SOURCE)


def _payload(path, tool: str = "Edit"):
    key = "notebook_path" if tool == "NotebookEdit" else "file_path"
    return {"tool_name": tool, "tool_input": {key: path}}


def _context(envelope):
    return envelope["hookSpecificOutput"]["additionalContext"]


def test_class_is_advisory() -> None:
    assert guard.CLASS == "advisory"


def test_mirror_write_names_source_twin_and_does_not_deny(roots) -> None:
    out = guard.check(_payload(f"{MIRROR}/{REL}"))
    hso = out["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert f"{SOURCE}/{REL}" in hso["additionalContext"]


def test_backslash_and_case_variants_still_match(roots) -> None:
    out = guard.check(_payload("\\FAKE\\agent-klabauter\\" + REL.replace("/", "\\"), tool="Write"))
    assert out is not None
    assert f"{SOURCE}/{REL}" in _context(out)


def test_notebook_path_is_read(roots) -> None:
    assert guard.check(_payload(f"{MIRROR}/x.ipynb", tool="NotebookEdit")) is not None


def test_path_outside_mirror_is_silent(roots) -> None:
    assert guard.check(_payload(f"{SOURCE}/{REL}")) is None


def test_sibling_prefix_is_not_the_mirror(roots) -> None:
    assert guard.check(_payload(f"{MIRROR}-extra/{REL}")) is None


def test_no_mirror_registered_is_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(engine_root, "published_engine_mirror_path", lambda: None)
    assert guard.check(_payload(f"{MIRROR}/{REL}")) is None


def test_no_source_root_names_relative_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(engine_root, "published_engine_mirror_path", lambda: MIRROR)
    monkeypatch.setattr(engine_root, "engine_source_root", lambda: None)
    out = guard.check(_payload(f"{MIRROR}/{REL}"))
    assert out is not None
    assert f"{REL} in the source repo checkout" in _context(out)


def test_malformed_payload_is_silent(roots) -> None:
    assert guard.check({}) is None
    assert guard.check({"tool_input": "nope"}) is None
    assert guard.check({"tool_input": {"file_path": 7}}) is None


def test_registry_error_is_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom():
        raise RuntimeError("registry unreadable")

    monkeypatch.setattr(engine_root, "published_engine_mirror_path", boom)
    assert guard.check(_payload(f"{MIRROR}/{REL}")) is None


def test_engine_dispatch_surfaces_advisory_for_mirror_write(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Roots live under tmp_path: a fake top-level folder would trip the drive-root guard's
    demoted advisory, which the engine returns ahead of an advisory-class guard."""
    from coordinator_core.write_guards import engine

    mirror = (tmp_path / "agent-klabauter").as_posix()
    source = (tmp_path / "agent-klabauter").as_posix()
    monkeypatch.setattr(engine_root, "published_engine_mirror_path", lambda: mirror)
    monkeypatch.setattr(engine_root, "engine_source_root", lambda: source)

    out = engine.evaluate(_payload(f"{mirror}/{REL}"), cwd=str(tmp_path))
    assert out is not None
    hso = out["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert f"{source}/{REL}" in hso["additionalContext"]
