"""Level behaviour of the converted write-bump and doctrine-surface guards.

The outside-repo bump is advisory-by-ruling (deny_registry.ADVISORY_BY_RULING): every guard level gives one
allow-plus-context line. The foreign-repo bump and the doctrine-surface guard are registered denies.
"""

from __future__ import annotations

import pytest

from coordinator_core import machine_profile
from coordinator_core.bash_guards import (
    bump_foreign_repo_write as foreign,
    bump_outside_repo_write as outside,
    guard_doctrine_surface_bash_write as doctrine,
)
from coordinator_core.bash_guards._write_bump_message import CROSS_REPO_WARN_RISK
from coordinator_core.guard_messages.alternative_record import AlternativeRecord

_MESSAGE = "Coordinator guard — instead: writing into `x` is refused.\n\nGuard: `g`."
_ADVISORY = "Advisory: " + CROSS_REPO_WARN_RISK


def _set_level(monkeypatch, level: str) -> None:
    monkeypatch.setattr(machine_profile, "guard_level", lambda name: level)
    monkeypatch.setattr(machine_profile, "out_of_repo_write_blocked", lambda: False)


def _foreign(monkeypatch, level: str, *, advisory: bool = False):
    _set_level(monkeypatch, level)
    return foreign._levelled_deny("bump-foreign-repo-write", _MESSAGE, advisory=advisory)


def _outside(monkeypatch, level: str):
    _set_level(monkeypatch, level)
    return outside._levelled_deny(
        "bump-outside-repo-write",
        _MESSAGE,
        outside.apply_cross_repo_level,
    )


def _foreign_advice(monkeypatch, level: str):
    return _foreign(monkeypatch, level, advisory=True)


_BOTH = pytest.mark.parametrize("advice", [_outside, _foreign_advice])


@_BOTH
def test_strict_returns_the_advisory_envelope_not_a_record(monkeypatch, advice):
    result = advice(monkeypatch, "strict")
    assert not isinstance(result, AlternativeRecord)
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert hso["additionalContext"] == _ADVISORY


@_BOTH
def test_advisory_offers_no_override_key(monkeypatch, advice):
    hso = advice(monkeypatch, "strict")["hookSpecificOutput"]
    assert set(hso) == {"hookEventName", "additionalContext", "permissionDecision"}


@_BOTH
def test_off_level_still_returns_the_advisory(monkeypatch, advice):
    result = advice(monkeypatch, "off")
    assert result["hookSpecificOutput"]["additionalContext"] == _ADVISORY


@_BOTH
def test_warn_level_returns_the_advisory_envelope_not_a_record(monkeypatch, advice):
    result = advice(monkeypatch, "warn")
    assert isinstance(result, dict)
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert "additionalContext" in hso


@pytest.mark.parametrize("level", ["strict", "warn", "off"])
def test_the_foreign_repo_bump_is_a_registered_deny_at_every_level(monkeypatch, level):
    result = _foreign(monkeypatch, level)
    assert isinstance(result, AlternativeRecord)
    assert result.verdict_kind == "deny"
    assert result.em_text == _MESSAGE


def test_class_write_deny_holds_the_floor_at_every_level(monkeypatch):
    from coordinator_core.write_guards import _doctrine_edit_sentinel as sentinel

    payload = {"tool_name": "Bash", "tool_input": {"command": "echo x > CLAUDE.md"}, "cwd": ""}
    monkeypatch.setattr(doctrine, "feature_enabled", lambda name: True)
    monkeypatch.setattr(doctrine, "_is_onboarding_write", lambda *a, **k: False)
    monkeypatch.setattr(doctrine, "sentinel_present", lambda *a, **k: False)

    monkeypatch.setattr(machine_profile, "doctrine_guard_level", lambda name: "strict")

    for level in ("strict", "warn", "off"):
        _set_level(monkeypatch, level)
        result = doctrine.check(payload, ["CLAUDE.md"])
        assert isinstance(result, AlternativeRecord), level
        assert result.verdict_kind == "deny", level
        assert sentinel.deny_reason(payload["cwd"]) == result.em_text, level


def test_doctrine_still_allows_an_unrelated_command(monkeypatch):
    monkeypatch.setattr(doctrine, "feature_enabled", lambda name: True)
    _set_level(monkeypatch, "strict")
    payload = {"tool_name": "Bash", "tool_input": {"command": "echo x > notes.txt"}, "cwd": ""}
    assert doctrine.check(payload, ["CLAUDE.md"]) is None


def test_doctrine_sizing_deny_is_an_advisory_envelope():
    payload = {"tool_name": "Bash", "tool_input": {"command": "echo x > state/sizings/a.yaml"}, "cwd": ""}
    result = doctrine.check(payload, [])
    assert isinstance(result, dict)
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert hso["additionalContext"].startswith("Advisory: this command writes the sizing")


def test_gate_off_leaves_a_class_write_quiet(monkeypatch):
    monkeypatch.setattr(doctrine, "feature_enabled", lambda name: False)
    monkeypatch.setattr(doctrine, "_is_onboarding_write", lambda *a, **k: False)
    _set_level(monkeypatch, "warn")
    payload = {"tool_name": "Bash", "tool_input": {"command": "echo x > CLAUDE.md"}, "cwd": ""}
    assert doctrine.check(payload, ["CLAUDE.md"]) is None


@pytest.fixture(autouse=True)
def _strict_doctrine_level(monkeypatch: pytest.MonkeyPatch) -> None:
    """Doctrine guards read only their own per-guard level (default warn); these tests assert the deny."""
    from coordinator_core import machine_profile

    for name in ("EDITS", "BASH-WRITE"):
        monkeypatch.setenv("MACHINE_LOCAL_COORDINATOR_GUARD_LEVEL_GUARD-DOCTRINE-SURFACE-" + name, "strict")
    machine_profile.reset_cache()
