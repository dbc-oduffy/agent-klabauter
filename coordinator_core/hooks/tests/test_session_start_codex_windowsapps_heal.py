"""hooks.session_start_codex_windowsapps_heal runs the engine heal and always answers nothing."""

from __future__ import annotations

import pytest

from coordinator_core.hooks import session_start_codex_windowsapps_heal as op
from coordinator_core.warm.env_forwarding import CALLER, FORWARDING_SET, EnvEntry
from coordinator_core.warm.hook_http import FORWARDED_ENV_NAMES, payload_from_event


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list:
    seen: list = []
    monkeypatch.setattr(op, "heal", lambda **kwargs: seen.append(kwargs))
    return seen


def test_session_start_runs_the_heal_silently(calls: list) -> None:
    assert op._handler({"payload": {"hook_event_name": "SessionStart"}}) == {}
    assert calls == [{}]


def test_codex_home_comes_from_the_payload_env(calls: list) -> None:
    assert op._handler({"env": {"CODEX_HOME": "payload-home"}}) == {}
    assert calls[0]["env"]["CODEX_HOME"] == "payload-home"


@pytest.mark.parametrize("payload", ["junk", {"payload": []}, {"env": "junk"}])
def test_malformed_payload_is_silent(calls: list, payload: object) -> None:
    assert op._handler(payload) == {}


def test_a_failing_heal_is_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(**kwargs: object) -> None:
        raise RuntimeError("x")

    monkeypatch.setattr(op, "heal", boom)
    assert op._handler({}) == {}


def test_a_callers_codex_home_reaches_the_heal(calls: list) -> None:
    event = {"hook_event_name": "SessionStart", "env": {"CODEX_HOME": "caller-home", "UNRELATED": "x"}}
    payload = payload_from_event(event, names=FORWARDED_ENV_NAMES)
    assert "UNRELATED" not in payload["env"]
    op._handler({"payload": payload})
    assert calls[0]["env"]["CODEX_HOME"] == "caller-home"
    assert EnvEntry("CODEX_HOME", CALLER) in FORWARDING_SET
