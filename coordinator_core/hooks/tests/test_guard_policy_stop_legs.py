"""Stop-leg hook gates resolve their deny at the guard-level policy point."""

from __future__ import annotations

import os

import pytest

from coordinator_core import machine_profile as mp
from coordinator_core.hooks import (
    watchdog_undischarged_next_move,
)
from coordinator_core.hooks._envelope import deny
from pathlib import Path

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


@pytest.fixture()
def reg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    d = tmp_path / "reg"
    d.mkdir()
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(d))
    for k in list(os.environ):
        if k.startswith("MACHINE_LOCAL_COORDINATOR_"):
            monkeypatch.delenv(k)
    mp.reset_cache()
    yield d
    mp.reset_cache()


def _write(reg, text) -> None:
    (reg / "registry.local.toml").write_text(text, encoding="utf-8")
    mp.reset_cache()


def _denies(result) -> bool:
    return result.get("decision") == "block" and "BLOCK-TEXT" in str(result.get("reason", ""))


def _gated(name):
    return mp.apply_guard_level(name, deny("Stop", "BLOCK-TEXT"))


def test_default_is_advisory_with_the_deny_text_as_context(reg) -> None:
    result = _gated(watchdog_undischarged_next_move.GUARD_NAME)
    assert not _denies(result)
    assert "BLOCK-TEXT" in result["systemMessage"]


def test_global_strict_stays_advisory(reg) -> None:
    _write(reg, '"coordinator.guard_level" = "strict"\n')
    result = _gated(watchdog_undischarged_next_move.GUARD_NAME)
    assert not _denies(result)
    assert result["guardLevel"] == "log"
    assert "BLOCK-TEXT" in result["systemMessage"]


def test_per_guard_strict_stays_advisory(reg) -> None:
    _write(
        reg,
        '"coordinator.guard_level" = "warn"\n'
        '"coordinator.guard_level.watchdog-undischarged-next-move" = "strict"\n',
    )
    assert not _denies(_gated(watchdog_undischarged_next_move.GUARD_NAME))


@pytest.mark.parametrize(
    "mod, name",
    [
        (watchdog_undischarged_next_move, "watchdog-undischarged-next-move"),
    ],
)
def test_guard_name_constant(mod, name) -> None:
    assert mod.GUARD_NAME == name
