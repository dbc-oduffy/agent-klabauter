"""Folded doctrine-surface and repository-setup check parity."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Optional

import pytest

from coordinator_core.bash_guards.dispatch import evaluate_payload_json
from coordinator_core.testing.content_root import resolve_content_root

pytestmark = [
    pytest.mark.cadence,
]

_CONTENT_ROOT = resolve_content_root() or None

_SKIP_REASON = (
    "opt-in fixture: no coordinator-content-repo sibling checkout resolved by "
    "resolve_content_root() -- the governed-authoring-surfaces manifest this "
    "case reads lives only in that sibling repo."
)

_DENY_TEXT = {
    "doctrine_surface": "writes a governed doctrine surface",
    "repo_setup": "scaffold cannot target ~/.claude",
}


def _fixture_plugin_root() -> Optional[str]:
    return str(Path(_CONTENT_ROOT) / "coordinator") if _CONTENT_ROOT else None


def _run_warm(payload: Dict[str, Any]) -> Any:
    return evaluate_payload_json(json.dumps(payload))


def _assert_warm_denies(*, case: str, family: str, payload: Dict[str, Any]) -> None:
    envelope = _run_warm(payload)
    assert isinstance(envelope, dict), f"{case}: engine did not deny this fixture (got {envelope!r})"
    hso = envelope.get("hookSpecificOutput") or {}
    # Three folded guards are ADVISORY_BY_RULING (b17ec35251; DR-475, 307ea22403); the doctrine
    # one defaults to the operator level `warn` (e775490f0c). Firing is an allow carrying the
    # guard's text as additionalContext.
    assert hso.get("permissionDecision") == "allow", f"{case}: engine envelope is not an advisory ({envelope!r})"
    reason = hso.get("additionalContext") or ""
    assert _DENY_TEXT[family] in reason, f"{case}: deny text lost its {family} prose: {reason!r}"


@pytest.mark.skipif(_CONTENT_ROOT is None, reason=_SKIP_REASON)
def test_case1_doctrine_surface_bash_write() -> None:
    """Fixture: a plain `>>` redirect targeting a surface only the manifest
    governs (`<plugin_root>/governed-authoring-surfaces.json`), run with `cwd`
    at the coordinator-content-repo repo root. A CLAUDE.md/AGENTS.md target is judged by the
    guard's fixed class leg and never reads the manifest. Not identity-gated --
    fires for every caller, no coordinator.local.md opt-in needed."""
    cwd = str(Path(_CONTENT_ROOT)) if _CONTENT_ROOT else None
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": 'echo "x" >> coordinator/snippets/em-operating-doctrine.md'},
        "cwd": cwd,
        # `plugin_root` rides the payload directly (C1) rather than being
        # left to the ambient ladder (env var / installed-plugin-dir /
        # content-root pointer): a payload whose `cwd` points at the
        # coordinator-content-repo checkout but omits `plugin_root` can still fail that
        # ladder on a host with no `CLAUDE_PLUGIN_ROOT` set and no installed
        # `coordinator-claude` plugin dir -- measured directly (2026-08-28)
        # under this exact fixture. `<content_root>/coordinator` is where
        # `governed-authoring-surfaces.json` actually lives, matching
        # `resolve_plugin_root_loud`'s own contract.
        "plugin_root": _fixture_plugin_root(),
    }
    _assert_warm_denies(
        case="doctrine_surface", family="doctrine_surface", payload=payload
    )


def test_case2_repo_setup_claude_home_refusal() -> None:
    win_home = r"C:\Users\example-operator"
    env = {"HOME": win_home, "USERPROFILE": win_home}
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": "python3 -m coordinator_core.install.scaffold_structure --manifest-root x"},
        "cwd": win_home + r"\.claude",
        "env": env,
    }
    _assert_warm_denies(
        case="repo_setup", family="repo_setup", payload=payload
    )
