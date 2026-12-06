"""workflow.fire: the engine sets the family from the EM session; a caller backend or executor off it is refused."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import em_family as ef
from coordinator_core.ops.workflow_fire import authority
from coordinator_core.ops.workflow_fire import op


@pytest.fixture
def fired(monkeypatch: pytest.MonkeyPatch) -> list:
    calls: list = []
    monkeypatch.setattr(authority, "require_fire_authority", lambda *a, **k: authority.Principal("sess-1", "em", {}))
    monkeypatch.setattr(op, "_fire_authorized", lambda params, root, principal, _plan=None: calls.append(params) or {"fire_id": "f1"})
    return calls


@pytest.fixture
def script(tmp_path: Path) -> Path:
    path = tmp_path / "workflow.mjs"
    path.write_text("// emitted workflow\n", encoding="utf-8")
    return path


def _family(monkeypatch: pytest.MonkeyPatch, family) -> None:
    monkeypatch.setattr(ef, "em_family", lambda repo_root=None: family)


@pytest.mark.parametrize("override", [
    {"backend": "mistral", "executor": "headless"},
    {"backend": "codex"},
    {"backend": "grok", "executor": "headless"},
])
def test_claude_em_backend_off_claude_is_refused(script, fired, monkeypatch: pytest.MonkeyPatch, override) -> None:
    _family(monkeypatch, "claude")
    result = op._workflow_fire({"script_path": str(script), **override}, None)
    assert result["refused"] == "bad-request" and "claude" in result["reason"] and "drop backend" in result["reason"]
    assert fired == []


@pytest.mark.parametrize("override", [
    {},
    {"backend": "claude"},
    {"backend": "claude", "executor": "claude"},
    {"backend": "claude", "executor": "headless"},
])
def test_claude_em_own_family_and_omitted_pass(script, fired, monkeypatch: pytest.MonkeyPatch, override) -> None:
    _family(monkeypatch, "claude")
    result = op._workflow_fire({"script_path": str(script), **override}, None)
    assert result == {"fire_id": "f1"} and len(fired) == 1


def test_non_claude_em_cannot_take_the_claude_executor(script, fired, monkeypatch: pytest.MonkeyPatch) -> None:
    _family(monkeypatch, "grok")
    result = op._workflow_fire({"script_path": str(script), "executor": "claude"}, None)
    assert result["refused"] == "bad-request" and "drop executor" in result["reason"]
    assert fired == []


def test_unresolved_em_family_imposes_none(script, fired, monkeypatch: pytest.MonkeyPatch) -> None:
    _family(monkeypatch, None)
    assert op._workflow_fire({"script_path": str(script), "backend": "codex", "executor": "headless"}, None) == {"fire_id": "f1"}


def test_sessionless_drain_keeps_the_recorded_family(script, monkeypatch: pytest.MonkeyPatch) -> None:
    _family(monkeypatch, "claude")
    from coordinator_core.ops.workflow_fire import headless

    seen: list = []
    monkeypatch.setattr(headless, "start", lambda *a, **k: seen.append(k) or {"fire_id": "f1"})
    queued = {"script_path": str(script), "backend": "codex", "executor": "headless"}
    op._fire_authorized(queued, None, authority.Principal("sess-1", "em", {}))
    assert len(seen) == 1
    assert seen[0]["backend"] == "codex"
