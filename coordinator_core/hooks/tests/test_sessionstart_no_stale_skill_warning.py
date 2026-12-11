"""Pins 0 bytes of stale-skill warning text from both session-start ops, for every source."""

from __future__ import annotations

import asyncio
import re

import pytest

from coordinator_core.hooks import sessionstart_async_dispatch as async_mod
from coordinator_core.hooks import sessionstart_dispatch as sync_mod

_SOURCES = ["startup", "resume", "clear", "compact", "fork"]
_STALE = re.compile(r"stale[ -]skill|re-read:\s*\S*skill", re.IGNORECASE)


def _context_of(result: dict) -> str:
    return result.get("hookSpecificOutput", {}).get("additionalContext", "") or ""


@pytest.fixture
def sync_legs_neutral(monkeypatch: pytest.MonkeyPatch) -> None:
    for _key, _srcs, fn_name in sync_mod._LEGS:
        monkeypatch.setattr(sync_mod, fn_name, lambda payload: "neutral leg text")
    for trailing in ("_leg_owed_legs", "_leg_paused_runs", "_leg_pm_rulings"):
        monkeypatch.setattr(sync_mod, trailing, lambda payload: None)


@pytest.fixture
def async_legs_neutral(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        async_mod,
        "_LEGS",
        tuple((k, s, (lambda params: None)) for k, s, _ in async_mod._LEGS),
    )


def test_pattern_matches_the_known_warning() -> None:
    assert _STALE.search("Stale skill, re-read: /x/skills/foo/SKILL.md")
    assert not _STALE.search("neutral leg text")


@pytest.mark.parametrize("source", _SOURCES)
def test_sync_dispatch_emits_no_stale_skill_text(sync_legs_neutral, tmp_path, source) -> None:
    result = asyncio.run(sync_mod._handler({"payload": {"source": source, "cwd": str(tmp_path)}}))
    ctx = _context_of(result)
    assert ctx
    assert not _STALE.search(ctx)


@pytest.mark.parametrize("source", _SOURCES)
def test_async_dispatch_emits_no_stale_skill_text(async_legs_neutral, tmp_path, source) -> None:
    result = asyncio.run(async_mod._handler({"payload": {"source": source, "cwd": str(tmp_path)}}))
    assert not _STALE.search(_context_of(result))


@pytest.mark.parametrize("source", ["bogus"])
def test_unmatched_source_breadcrumbs_carry_no_stale_skill_text(
    sync_legs_neutral, async_legs_neutral, tmp_path, source
) -> None:
    payload = {"payload": {"source": source, "cwd": str(tmp_path)}}
    for mod in (sync_mod, async_mod):
        ctx = _context_of(asyncio.run(mod._handler(payload)))
        assert ctx
        assert not _STALE.search(ctx)
