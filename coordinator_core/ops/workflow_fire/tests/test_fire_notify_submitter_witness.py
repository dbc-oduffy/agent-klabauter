"""fire_workflow with a run_id and no notify_to reaches reserve_fire with the recorded submitter, bound once."""
from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.agent_pipe import roster
from coordinator_core.ops.dispatch_emit import failed_fire_halt
from coordinator_core.ops.workflow_fire import fire, notify


class _Reached(Exception):
    pass


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))


def _fire_with_intercepted_reserve(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, submitter, **kw) -> list:
    script = tmp_path / "run.workflow.js"
    script.write_text("// workflow\n", encoding="utf-8")
    seen: list = []

    def reserve(*args, **kwargs):
        seen.append(kwargs.get("notify_to"))
        raise _Reached

    monkeypatch.setattr(fire, "reserve_fire", reserve)
    monkeypatch.setattr(fire, "_resolve_target_repo", lambda s, c: str(tmp_path))
    monkeypatch.setattr(fire, "_assert_script_under_repo_root", lambda s, c: None)
    monkeypatch.setattr(failed_fire_halt, "submitter_of", lambda root, run_id: submitter)
    with pytest.warns(UserWarning), pytest.raises(_Reached):
        fire.fire_workflow(str(script), str(tmp_path), run_id="run-1", **kw)
    return seen


def test_recorded_submitter_reaches_reserve_fire_once_and_is_bound(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen = _fire_with_intercepted_reserve(monkeypatch, tmp_path, "sess-abc")
    assert seen == ["sess-abc"]
    assert roster.resolve("sess-abc") is not None


def test_no_recorded_submitter_reaches_reserve_fire_unbound(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen = _fire_with_intercepted_reserve(monkeypatch, tmp_path, None)
    assert seen == [None]


def test_explicit_notify_to_is_not_overridden(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen = _fire_with_intercepted_reserve(monkeypatch, tmp_path, "sess-abc", notify_to="explicit")
    assert seen == ["explicit"]
    assert roster.resolve("sess-abc") is None


def test_ensure_firer_binding_keeps_an_existing_binding_and_refuses_empty() -> None:
    roster.bind("peer", "agy", "conv-1")
    assert notify.ensure_firer_binding("peer") is True
    assert roster.resolve("peer") is not None
    assert notify.ensure_firer_binding(None) is False
    assert notify.ensure_firer_binding("") is False
