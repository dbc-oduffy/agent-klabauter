"""
coordinator_core.ops.tests.test_fleet_mode_control -- tests for
coordinator_core.ops.fleet.mode_control ("fleet.mode_set" /
"fleet.mode_show").

Isolation is via ``COORDINATOR_SETTINGS_HOME`` (rung 0 of
``_settings_home.settings_home()``'s own precedence) pointed at a fresh
``tmp_path`` per test -- matching
``coordinator_core/session/tests/test_fleet_mode.py``'s own isolation
discipline for the record layer this module sits on top of.

Spec backlink: state/dispatch-briefs/2026-08-28-the-fleet-gets-one-file-and-the-floor-moves-to-the-reader/C4.md
"""

from __future__ import annotations

import subprocess

import pytest

from coordinator_core.ops.fleet import mode_control
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from types import ModuleType


@pytest.fixture
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    return tmp_path


def test_set_then_show_round_trip_bool_key(isolated_home) -> None:
    record = mode_control.set_fleet_mode_key("autonomous", "on")
    assert record["autonomous"] is True

    rendered = mode_control.show_fleet_mode()
    entry = _entry(rendered, "autonomous")
    assert entry["fleet_value"] is True
    assert entry["precedence"] == "session-wins"


def test_set_then_show_round_trip_enum_key(isolated_home) -> None:
    record = mode_control.set_fleet_mode_key("compaction_warnings", "informational")
    assert record["compaction_warnings"] == "informational"

    rendered = mode_control.show_fleet_mode()
    entry = _entry(rendered, "compaction_warnings")
    assert entry["fleet_value"] == "informational"
    assert entry["precedence"] == "fleet-wins"
    assert entry["variant_that_fires"] == "informational"


def test_set_preserves_other_keys(isolated_home) -> None:
    mode_control.set_fleet_mode_key("autonomous", "on")
    mode_control.set_fleet_mode_key("compaction_warnings", "informational")
    record = mode_control.set_fleet_mode_key("autonomous", "off")
    assert record == {"autonomous": False, "compaction_warnings": "informational"}


def test_bool_accepts_true_false_tokens(isolated_home) -> None:
    record = mode_control.set_fleet_mode_key("autonomous", "true")
    assert record["autonomous"] is True
    record = mode_control.set_fleet_mode_key("autonomous", "FALSE")
    assert record["autonomous"] is False


def test_set_unknown_key_rejected_with_known_key_list(isolated_home) -> None:
    with pytest.raises(ValueError) as exc_info:
        mode_control.set_fleet_mode_key("not_a_real_key", "on")
    message = str(exc_info.value)
    assert "not_a_real_key" in message
    assert "autonomous" in message
    assert "compaction_warnings" in message


def test_set_bad_bool_value_rejected(isolated_home) -> None:
    with pytest.raises(ValueError) as exc_info:
        mode_control.set_fleet_mode_key("autonomous", "maybe")
    assert "autonomous" in str(exc_info.value)


def test_set_bad_enum_value_rejected(isolated_home) -> None:
    with pytest.raises(ValueError) as exc_info:
        mode_control.set_fleet_mode_key("compaction_warnings", "silent")
    message = str(exc_info.value)
    assert "compaction_warnings" in message
    assert "standard" in message
    assert "informational" in message


def test_bad_set_does_not_write_anything(isolated_home) -> None:
    with pytest.raises(ValueError):
        mode_control.set_fleet_mode_key("not_a_real_key", "on")
    assert mode_control.read_fleet_mode() == {}


def test_failed_write_raises_oserror_and_leaves_no_partial_state(isolated_home, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mode_control, "write_fleet_mode", lambda record: False)
    with pytest.raises(OSError) as exc_info:
        mode_control.set_fleet_mode_key("autonomous", "on")
    assert "autonomous" in str(exc_info.value)
    assert mode_control.read_fleet_mode() == {}


def test_show_names_precedence_rule_per_key(isolated_home) -> None:
    rendered = mode_control.show_fleet_mode()
    keys = {entry["key"]: entry for entry in rendered["keys"]}
    assert keys["autonomous"]["precedence"] == "session-wins"
    assert "session" in keys["autonomous"]["wins"]
    assert keys["compaction_warnings"]["precedence"] == "fleet-wins"
    assert "fleet" in keys["compaction_warnings"]["wins"]


def test_show_names_variant_that_fires_and_declares_unsuppressible(isolated_home) -> None:
    rendered = mode_control.show_fleet_mode()
    entry = _entry(rendered, "compaction_warnings")
    assert entry["is_variant_selector"] is True
    assert entry["suppressible"] is False
    assert entry["variant_that_fires"] in ("standard", "informational")


def test_show_variant_that_fires_tracks_the_set_value(isolated_home) -> None:
    mode_control.set_fleet_mode_key("compaction_warnings", "informational")
    entry = _entry(mode_control.show_fleet_mode(), "compaction_warnings")
    assert entry["variant_that_fires"] == "informational"


def test_show_absent_file_still_renders_every_known_key(isolated_home) -> None:
    rendered = mode_control.show_fleet_mode()
    seen = {entry["key"] for entry in rendered["keys"]}
    assert seen == set(mode_control.known_keys())
    for entry in rendered["keys"]:
        assert entry["fleet_value"] is None


def test_set_spawns_no_subprocess(isolated_home, monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbidden(*args, **kwargs):
        raise AssertionError("mode_control must not spawn a subprocess")

    monkeypatch.setattr(subprocess, "run", _forbidden)
    monkeypatch.setattr(subprocess, "Popen", _forbidden)
    mode_control.set_fleet_mode_key("autonomous", "on")


def test_show_spawns_no_subprocess(isolated_home, monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbidden(*args, **kwargs):
        raise AssertionError("mode_control must not spawn a subprocess")

    monkeypatch.setattr(subprocess, "run", _forbidden)
    monkeypatch.setattr(subprocess, "Popen", _forbidden)
    mode_control.show_fleet_mode()


def test_module_resolves_no_session_list() -> None:
    import inspect

    source = inspect.getsource(mode_control)
    forbidden_terms = ("session_registry", "resolve_peer", "dispatch_message", "SessionRegistry")
    for term in forbidden_terms:
        assert term not in source, f"mode_control.py must not reference {term!r}"


def test_op_handler_set_requires_key_and_value(isolated_home) -> None:
    with pytest.raises(ValueError):
        mode_control._fleet_mode_set({}, repo_root=None)
    with pytest.raises(ValueError):
        mode_control._fleet_mode_set({"key": "autonomous"}, repo_root=None)


def test_op_handler_set_and_show_round_trip(isolated_home) -> None:
    result = mode_control._fleet_mode_set({"key": "autonomous", "value": "on"}, repo_root=None)
    assert result["autonomous"] is True

    shown = mode_control._fleet_mode_show({}, repo_root=None)
    entry = _entry(shown, "autonomous")
    assert entry["fleet_value"] is True


def test_set_then_show_round_trip_interaction_mode(isolated_home) -> None:
    record = mode_control.set_fleet_mode_key("interaction_mode", "ceo")
    assert record["interaction_mode"] == "ceo"

    rendered = mode_control.show_fleet_mode()
    entry = _entry(rendered, "interaction_mode")
    assert entry["fleet_value"] == "ceo"
    assert entry["precedence"] == "fleet-wins"
    assert entry["is_variant_selector"] is False


def test_set_bad_interaction_mode_value_rejected(isolated_home) -> None:
    with pytest.raises(ValueError) as exc_info:
        mode_control.set_fleet_mode_key("interaction_mode", "bogus")
    message = str(exc_info.value)
    assert "interaction_mode" in message
    assert "hands-on" in message
    assert "pm" in message
    assert "ceo" in message


def test_show_default_interaction_mode_is_hands_on_when_unset(isolated_home) -> None:
    rendered = mode_control.show_fleet_mode()
    entry = _entry(rendered, "interaction_mode")
    assert entry["fleet_value"] is None
    assert entry["declared_default"] == "hands-on"


def _entry(rendered: dict, key: str) -> dict:
    for entry in rendered["keys"]:
        if entry["key"] == key:
            return entry
    raise AssertionError(f"key {key!r} not found in show_fleet_mode() output")


class TestShowReportsTheVariantThatActuallyFires:
    """`show` misreporting is worse than no `show`: a session reads this
    (indirectly) to explain its own behaviour, so a stated variant that is not
    the one that fires defeats the op's purpose."""

    def test_environment_variant_is_reported_when_fleet_is_silent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from coordinator_core.ops.fleet import mode_control as MC

        monkeypatch.setattr(MC, "read_fleet_mode", lambda: {})
        # `ModeKey` is a NamedTuple, so the entry's callable cannot be
        # patched. It does not need to be: the registry stores a LATE-BOUND
        # lambda that resolves this name through module globals at call time,
        # which is what keeps the seam testable at all.
        monkeypatch.setattr(
            "coordinator_core.session.mode_resolution."
            "_compaction_default_for_environment",
            lambda env: "informational",
        )
        entry = next(e for e in MC.show_fleet_mode()["keys"]
                     if e["key"] == "compaction_warnings")
        assert entry["variant_that_fires"] == "informational"
        assert "environment" in entry["variant_source"]

    def test_the_environment_rung_is_called_with_the_arity_it_declares(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The registry stores `environment_default` as a ONE-POSITIONAL-ARG
        callable (`ModeKey.environment_default`: it takes the caller's env).
        `show` called it with no argument, so every real render raised
        `TypeError` into the fail-open `except` and reported the STATIC
        default — a `show` that misreports, which this module's own docstring
        calls worse than no `show`, and it was invisible because the test
        beside this one stubbed a zero-arg callable.

        The stub here accepts ONLY the declared shape, so a regression to a
        no-argument call fails rather than silently falling through.
        """
        from coordinator_core.ops.fleet import mode_control as MC

        monkeypatch.setattr(MC, "read_fleet_mode", lambda: {})
        seen = []

        def _environment_rung(env) -> str:
            seen.append(env)
            return "informational"

        monkeypatch.setattr(
            "coordinator_core.session.mode_resolution."
            "_compaction_default_for_environment",
            _environment_rung,
        )
        entry = _entry(MC.show_fleet_mode(), "compaction_warnings")
        assert seen == [None], (
            "`show` runs in the reader's own process and carries no caller "
            "env, so it must pass `None` explicitly — not omit the argument"
        )
        assert entry["variant_that_fires"] == "informational"
        assert "environment" in entry["variant_source"]

    def test_a_stated_fleet_value_is_reported_as_stated(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from coordinator_core.ops.fleet import mode_control as MC

        monkeypatch.setattr(MC, "read_fleet_mode",
                            lambda: {"compaction_warnings": "standard"})
        entry = next(e for e in MC.show_fleet_mode()["keys"]
                     if e["key"] == "compaction_warnings")
        assert entry["variant_that_fires"] == "standard"
        assert entry["variant_source"] == "fleet record"

    def test_falls_back_to_the_declared_default_when_resolution_is_unavailable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Lazy and fail-open: `show` must still render if the resolver cannot
        be reached."""
        from coordinator_core.ops.fleet import mode_control as MC

        monkeypatch.setattr(MC, "read_fleet_mode", lambda: {})
        import builtins

        real_import = builtins.__import__

        def _blocked(name, *a, **k) -> ModuleType:
            if "mode_resolution" in name:
                raise ImportError("blocked for test")
            return real_import(name, *a, **k)

        monkeypatch.setattr(builtins, "__import__", _blocked)
        variant, source = MC._unset_variant("compaction_warnings",
                                            ("standard", "informational"))
        assert variant == "standard"
        assert "declared default" in source

    def test_no_variant_selector_is_ever_reported_suppressible(self) -> None:
        from coordinator_core.ops.fleet import mode_control as MC

        for entry in MC.show_fleet_mode()["keys"]:
            if entry["is_variant_selector"]:
                assert entry["suppressible"] is False
