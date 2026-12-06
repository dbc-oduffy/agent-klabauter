"""The ask script turns a usage-limit failure at the terminal test agent into a resumable halt."""

from __future__ import annotations

import re
from pathlib import PurePath

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_compose import HALT_USAGE_LIMIT, compose_ask_script
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.session.record_homes import record_path

_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"


def _script(monkeypatch) -> str:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    return compose_ask_script(
        repo_root="REPO",
        prompt=None,
        sizing_rel=PurePath(record_path("", "sizings", "x.yaml")).as_posix(),
        run_id="run-1",
        session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]),
        plan_blitz_text="stub",
        **REVIEW_KW,
    )


def test_test_call_is_guarded_by_the_limit_catch(monkeypatch):
    script = _script(monkeypatch)
    assert HALT_USAGE_LIMIT in script
    assert re.search(
        r"try \{ .*?_verify = await .*?\} catch \(e\) \{[^}]*_USAGE_LIMIT_RE\.test\(_m\)\) \{ _haltOnUsageLimit\(e\); \}",
        script,
        re.S,
    )


_WEEKLY = "You've hit your weekly limit - resets Nov 17, 3am (Europe/London)"


def test_stop_rule_halt_routes_limit_text_before_stop_rule(monkeypatch):
    script = _script(monkeypatch)
    limit_at = script.index("_limitTextIn(..._stoppedBy.map")
    assert limit_at < script.index("'stop rule fired on '")


def _js_regex_to_py(js_literal: str) -> re.Pattern[str]:
    assert js_literal.startswith("/") and js_literal.endswith("/i")
    return re.compile(js_literal[1:-2], re.IGNORECASE)


def test_composed_script_embeds_resource_exhausted_and_relative_reset_regexes(monkeypatch):
    script = _script(monkeypatch)
    assert ask_compose._USAGE_LIMIT_RE in script
    assert ask_compose._USAGE_LIMIT_RESET_RE in script
    assert "resource_exhausted" in script


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('AGY_ERROR: {"code": 429, "status": "RESOURCE_EXHAUSTED"}', True),
        ("AGY_ERROR: 429 RESOURCE_EXHAUSTED: quota resets in 3h13m30s", True),
        ("Individual quota reached, reset in ~56h", True),
        ("resets in 45m", True),
        ("built index in 2s", False),
        ("step finished in 4s", False),
        ("syntax error in file.py", False),
    ],
)
def test_usage_limit_re_matches_resource_exhausted_and_relative_resets(text: str, expected: bool) -> None:
    pat = _js_regex_to_py(ask_compose._USAGE_LIMIT_RE)
    assert bool(pat.search(text)) is expected


@pytest.mark.parametrize(
    ("text", "expected_reset", "expected_zone"),
    [
        ("built index in 2s\nAGY_ERROR: 429 RESOURCE_EXHAUSTED: quota resets in 3h13m30s", "in 3h13m30s", None),
        ("RESOURCE_EXHAUSTED (code 429): Individual quota reached, resets in ~56h", "in ~56h", None),
        ("AGY_ERROR: 429 RESOURCE_EXHAUSTED (in 45m)", "in 45m", None),
        ("Rate limit reached, try again in 45m", "in 45m", None),
        ("AGY_ERROR: quota resets in 2h 15m", "in 2h 15m", None),
        ("AGY_ERROR: quota resets in 3h13m30.5s", "in 3h13m30.5s", None),
        (_WEEKLY, "Nov 17, 3am", "Europe/London"),
        ("You've hit your session limit - resets 3:00pm", "3:00pm", None),
        ('step finished in 4s\nAGY_ERROR: {"code": 429, "status": "RESOURCE_EXHAUSTED"}', None, None),
        ("resets in 2 files", None, None),
        ("resets in 10ms", None, None),
    ],
)
def test_usage_limit_reset_re_captures_relative_and_clock_resets(
    text: str, expected_reset: str | None, expected_zone: str | None
) -> None:
    pat = _js_regex_to_py(ask_compose._USAGE_LIMIT_RESET_RE)
    match = pat.search(text)
    if expected_reset is None:
        assert match is None
    else:
        assert match is not None
        assert match.group(1).strip() == expected_reset
        zone = match.group(2).strip() if match.group(2) else None
        assert zone == expected_zone
