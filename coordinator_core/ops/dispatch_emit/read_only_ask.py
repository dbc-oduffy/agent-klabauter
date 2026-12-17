"""Predicate: does an ask's text rule out builds and launches.

Used so a read-only ask (critique, review) is never sized into a build child.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

_NEGATION_PATTERNS = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        # A descriptive "<verb> no builds" ("launches no builds of X") is not a directive.
        r"(?<!\blaunches\s)(?<!\bbuilds\s)(?<!\bruns\s)\bno\s+(?:builds?|launch(?:es)?)\b",
        r"\b(?:do\s+not|don'?t|don’t)\s+(?:build|launch)\b",
        r"\bwithout\s+(?:build(?:s|ing)?|launch(?:es|ing)?)\b",
        r"\bzero\s+(?:builds?|launch(?:es)?)\b",
        r"\bread-only\b[^.\n]{0,120}?\b(?:no|without)\s+(?:build|launch)",
    )
)


def rules_out_builds(text: str) -> bool:
    """True when `text` states that no build or launch is to happen."""
    if not isinstance(text, str) or not text:
        return False
    return any(p.search(text) for p in _NEGATION_PATTERNS)


_BUILD_REQUEST = re.compile(
    r"\b(?:build(?:s|ing)?|implement(?:s|ing|ation)?|(?:write|writes|writing)(?!\s+up\b)|fix|ship|deliver|"
    r"develop|refactor|patch)\b",
    re.IGNORECASE,
)


def requests_build(text: str) -> bool:
    """True when `text` explicitly asks for something to be built, implemented or written."""
    if not isinstance(text, str) or not text:
        return False
    return _BUILD_REQUEST.search(text) is not None


def sizing_requests_build(sizing: Mapping) -> bool:
    """True when a sizing's `intent` or any register row `source_text` explicitly requests a build."""
    if not isinstance(sizing, Mapping):
        return False
    if requests_build(sizing.get("intent") or ""):
        return True
    register = sizing.get("requirement_register")
    rows = register.get("rows") if isinstance(register, Mapping) else None
    if not isinstance(rows, (list, tuple)):
        return False
    return any(isinstance(row, Mapping) and requests_build(row.get("source_text") or "") for row in rows)


def sizing_rules_out_builds(sizing: Mapping) -> bool:
    """True when a sizing's `intent` or any register row `source_text` rules out builds."""
    if not isinstance(sizing, Mapping):
        return False
    if rules_out_builds(sizing.get("intent") or ""):
        return True
    register = sizing.get("requirement_register")
    rows = register.get("rows") if isinstance(register, Mapping) else None
    if not isinstance(rows, (list, tuple)):
        return False
    return any(
        isinstance(row, Mapping) and rules_out_builds(row.get("source_text") or "")
        for row in rows
    )
