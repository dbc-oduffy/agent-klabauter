"""compose_ask_script in a declared UE repo dispatches a pre-planning researcher that queries the UE store, blank ask or not."""

from __future__ import annotations

from pathlib import Path

import pytest

import coordinator_core.ue_project_detection as ue_detection
from coordinator_core.ops.dispatch_emit import ask_compose, emit, research_belt_legs, research_belts, ue_mandatory_belt
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_research_belts import _STUB_KW, _plugin


def _compose(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, prompt: str, ue: bool) -> str:
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: [_plugin(tmp_path, "alpha-plug")])
    monkeypatch.setattr(research_belts, "declared_ue", lambda _root: False)
    monkeypatch.setattr(ue_mandatory_belt, "is_ue_repo", lambda _root: ue)
    monkeypatch.setattr(ue_detection, "declared_ue", lambda _root: ue)
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    monkeypatch.setattr(ask_compose, "_sizing_belt_ask", lambda *_: "")
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    kw = dict(
        repo_root="REPO", prompt=prompt, sizing_rel=None if prompt else "state/sizings/s.yaml", run_id="run-1", session_id=None,
        script_path="x.mjs", writes=["Source/Hook.cpp"], launcher_child=False,
    )
    return ask_compose.compose_ask_script(**kw, **_STUB_KW)


def test_declared_ue_repo_blank_task_text_still_carries_the_store_query_and_envelope_record(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    script = _compose(monkeypatch, tmp_path, prompt="", ue=True)
    assert research_belt_legs.BLANK_ASK_NOTE in script
    assert "query the example-retrieval-repo UE store" in script
    assert "ue-store-queries.json" in script
    assert "result envelope" in script and "empty or miss envelopes included" in script
    assert "never a reason to ABSTAIN" in script


def test_declared_ue_repo_task_text_is_preserved_verbatim_in_the_researcher_prompt(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    script = _compose(monkeypatch, tmp_path, prompt="wire the grapple hook", ue=True)
    assert "wire the grapple hook" in script
    assert research_belt_legs.BLANK_ASK_NOTE not in script
    assert "query the example-retrieval-repo UE store" in script


def test_non_ue_repo_carries_no_ue_store_query_clause(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    script = _compose(monkeypatch, tmp_path, prompt="", ue=False)
    assert "query the example-retrieval-repo UE store" not in script
    assert "ue-store-queries.json" not in script
