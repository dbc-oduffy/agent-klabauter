"""Report a box still on the pre-rename content-root spellings; read only, never honoured.

The old registry keys and the old environment variable no longer resolve. A box holding
only those answers nothing, so each finding names the one command that carries it over.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Mapping, Optional

GENERATES = []

_OLD = "doe" + "_claude"
_OLD_ENV = "REPO_" + _OLD.upper()

_KEY_PAIRS = (
    ("repos.content_root", "repos." + _OLD),
    ("engine.working_repos.content_root", "engine.working_repos." + _OLD),
)


@dataclass(frozen=True)
class StaleFinding:
    """One stale spelling on this box: `kind` (`registry-key` or `env-var`), the `name` held, and the `fix` line."""

    kind: str
    name: str
    fix: str


def _quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def stale_findings(
    env: Mapping[str, str], exact_get: Callable[[str], Optional[str]]
) -> list[StaleFinding]:
    """Findings for a box on the old names. `exact_get` must read one key with no alias fallback."""
    findings: list[StaleFinding] = []
    for new_key, old_key in _KEY_PAIRS:
        if exact_get(new_key):
            continue
        stored = exact_get(old_key)
        if stored:
            findings.append(
                StaleFinding("registry-key", old_key, f"machine-local set {new_key} {_quote(stored)}")
            )
    if env.get(_OLD_ENV):
        findings.append(
            StaleFinding(
                "env-var",
                _OLD_ENV,
                f"unset {_OLD_ENV} (PowerShell: Remove-Item Env:{_OLD_ENV})",
            )
        )
    return findings


def render(findings: list[StaleFinding]) -> str:
    """One line per finding: what is stale, ignored, and the fix."""
    return "\n".join(f"{f.name} is ignored; fix: {f.fix}" for f in findings)
