"""Pins for `guard_brief_prescribed_method.evaluate`: lint a brief against the route table."""

from __future__ import annotations

import inspect
import json

import pytest

from coordinator_core.hooks import guard_brief_prescribed_method as g
from pathlib import Path

_PATTERN = r"\bue_\w+_job\.py\b"
_BRIEF = "run ue_build_job.py to import the meshes"


def _table(root, level: str = "warn", lint: bool = True) -> None:
    data = {
        "schema_version": 1,
        "default_agent_type": "coordinator:executor",
        "work_classes": [
            {
                "id": "ue",
                "match": {"keywords": ["unreal"]},
                "agent_type": "holodeck-control:ue-asset",
                "on_mismatch": "refuse",
            }
        ],
    }
    if lint:
        data["brief_lint"] = {"prescribed_method_patterns": [_PATTERN], "level": level}
    (root / ".claude").mkdir(exist_ok=True)
    (root / ".claude" / "route-table.json").write_text(json.dumps(data), encoding="utf-8")


def _agent(prompt, subagent_type="Explore"):
    return {"tool_name": "Agent", "tool_input": {"prompt": prompt, "subagent_type": subagent_type}}


def _hso(result):
    return result["hookSpecificOutput"]


def test_signature_is_pinned() -> None:
    sig = inspect.signature(g.evaluate)
    assert list(sig.parameters) == ["payload", "env", "repo_root"]


def test_no_table_admits(tmp_path: Path) -> None:
    assert g.evaluate(_agent(_BRIEF), repo_root=tmp_path) == {}


def test_table_without_brief_lint_admits(tmp_path: Path) -> None:
    _table(tmp_path, lint=False)
    assert g.evaluate(_agent(_BRIEF), repo_root=tmp_path) == {}


def test_warn_returns_advisory_naming_span(tmp_path: Path) -> None:
    _table(tmp_path, "warn")
    hso = _hso(g.evaluate(_agent(_BRIEF), repo_root=tmp_path))
    assert hso["hookEventName"] == "PreToolUse"
    assert hso["permissionDecision"] == "allow"
    assert "ue_build_job.py" in hso["additionalContext"]
    assert "State the outcome" in hso["additionalContext"]


def test_strict_advises_naming_the_span(tmp_path: Path) -> None:
    _table(tmp_path, "strict")
    hso = _hso(g.evaluate(_agent(_BRIEF), repo_root=tmp_path))
    assert hso["permissionDecision"] == "allow"
    assert hso["additionalContext"].startswith("Advisory: ")
    assert "ue_build_job.py" in hso["additionalContext"]


def test_strict_deny_passes_through_guard_level(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _table(tmp_path, "strict")
    seen = []
    monkeypatch.setattr(g, "apply_guard_level", lambda name, env: seen.append(name) or None)
    assert g.evaluate(_agent(_BRIEF), repo_root=tmp_path) == {}
    assert seen == ["guard-brief-prescribed-method"]


def test_outcome_brief_admits(tmp_path: Path) -> None:
    _table(tmp_path, "strict")
    assert g.evaluate(_agent("import the meshes into the level"), repo_root=tmp_path) == {}


def test_workflow_inline_script_is_linted(tmp_path: Path) -> None:
    _table(tmp_path, "warn")
    payload = {"tool_name": "Workflow", "tool_input": {"script": f'agent({{prompt: "{_BRIEF}"}}, {{agentType: "Explore"}})'}}
    assert _hso(g.evaluate(payload, repo_root=tmp_path))["permissionDecision"] == "allow"


def test_workflow_script_path_is_not_linted(tmp_path: Path) -> None:
    _table(tmp_path, "strict")
    script = tmp_path / "s.mjs"
    script.write_text(_BRIEF, encoding="utf-8")
    payload = {"tool_name": "Workflow", "tool_input": {"scriptPath": str(script)}}
    assert g.evaluate(payload, repo_root=tmp_path) == {}


def test_other_tool_admits(tmp_path: Path) -> None:
    _table(tmp_path, "strict")
    payload = {"tool_name": "Bash", "tool_input": {"prompt": _BRIEF}}
    assert g.evaluate(payload, repo_root=tmp_path) == {}


def test_span_is_truncated(tmp_path: Path) -> None:
    (tmp_path / ".claude").mkdir()
    data = {
        "schema_version": 1,
        "default_agent_type": "coordinator:executor",
        "work_classes": [
            {"id": "c", "match": {"keywords": ["k"]}, "agent_type": "a:b", "on_mismatch": "refuse"}
        ],
        "brief_lint": {"prescribed_method_patterns": ["x{200}"], "level": "warn"},
    }
    (tmp_path / ".claude" / "route-table.json").write_text(json.dumps(data), encoding="utf-8")
    ctx = _hso(g.evaluate(_agent("x" * 200), repo_root=tmp_path))["additionalContext"]
    assert "..." in ctx and "x" * 81 not in ctx


def test_cwd_walk_up_finds_table(tmp_path: Path) -> None:
    _table(tmp_path, "warn")
    sub = tmp_path / "a" / "b"
    sub.mkdir(parents=True)
    payload = {**_agent(_BRIEF), "cwd": str(sub)}
    assert _hso(g.evaluate(payload))["permissionDecision"] == "allow"


def test_malformed_table_fails_open(tmp_path: Path) -> None:
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "route-table.json").write_text("{nope", encoding="utf-8")
    assert g.evaluate(_agent(_BRIEF), repo_root=tmp_path) == {}


def test_garbage_payload_fails_open() -> None:
    assert g.evaluate({"tool_name": "Agent", "tool_input": "x"}) == {}


def test_method_advisory_gains_the_type_text(tmp_path: Path) -> None:
    _table(tmp_path, "warn")
    hso = _hso(g.evaluate(_agent(_BRIEF, "general-purpose"), repo_root=tmp_path))
    assert hso["permissionDecision"] == "allow"
    assert "ue_build_job.py" in hso["additionalContext"] and "Explore" in hso["additionalContext"]


def test_method_deny_stands_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _table(tmp_path, "strict")
    monkeypatch.setattr(g, "apply_guard_level", lambda name, env: env)
    hso = _hso(g.evaluate(_agent(_BRIEF, "general-purpose"), repo_root=tmp_path))
    assert hso["permissionDecision"] == "deny"
    assert "Explore" not in hso["permissionDecisionReason"]


def test_type_text_alone_is_context_only(tmp_path: Path) -> None:
    hso = _hso(g.evaluate(_agent("import the meshes", "general-purpose"), repo_root=tmp_path))
    assert "permissionDecision" not in hso and "updatedInput" not in hso
    assert "Explore" in hso["additionalContext"]


def test_method_lint_raising_still_yields_type_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(g, "_method_lint", lambda *a: (_ for _ in ()).throw(RuntimeError("boom")))
    assert "Explore" in _hso(g.evaluate(_agent("x", ""), repo_root=tmp_path))["additionalContext"]


def test_type_check_raising_still_yields_method_advisory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _table(tmp_path, "warn")
    monkeypatch.setattr(g, "_all_tools_count", lambda *a: (_ for _ in ()).throw(RuntimeError("boom")))
    hso = _hso(g.evaluate(_agent(_BRIEF, "general-purpose"), repo_root=tmp_path))
    assert "ue_build_job.py" in hso["additionalContext"] and "Explore" not in hso["additionalContext"]


def test_method_lint_alone_ignores_the_agent_type(tmp_path: Path) -> None:
    assert g.evaluate_method_lint(_agent("import the meshes", ""), repo_root=tmp_path) == {}


_WRITE_BRIEF = "Edit coordinator_core/hooks/foo.py so the guard advises, then add a test."
_FRICTION = Path(".coordinator-local") / "engine-friction.jsonl"


def _rows(root):
    path = root / _FRICTION
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_em_agent_brief_writing_a_repo_file_draws_engine_ask_advisory_and_one_friction_row(tmp_path: Path) -> None:
    out = g.evaluate({**_agent(_WRITE_BRIEF, "coordinator:executor"), "session_id": "s1"}, repo_root=tmp_path)
    hso = _hso(out)
    assert hso.get("permissionDecision") != "deny"
    assert "engine-ask" in hso["additionalContext"]
    assert "hand-work is recorded" in hso["additionalContext"]
    rows = _rows(tmp_path)
    assert len(rows) == 1
    assert rows[0]["kind"] == "engine-friction" and rows[0]["session_id"] == "s1"


def test_hand_work_advisory_is_never_a_deny_at_strict_level(tmp_path: Path) -> None:
    _table(tmp_path, "strict")
    hso = _hso(g.evaluate(_agent(_WRITE_BRIEF, "coordinator:executor"), repo_root=tmp_path))
    assert hso.get("permissionDecision") != "deny"
    assert "engine-ask" in hso["additionalContext"]


def test_hand_work_advisory_composes_with_method_advisory(tmp_path: Path) -> None:
    _table(tmp_path, "warn")
    brief = f"{_BRIEF}. Edit src/a.py afterwards."
    ctx = _hso(g.evaluate(_agent(brief, "coordinator:executor"), repo_root=tmp_path))["additionalContext"]
    assert "ue_build_job.py" in ctx and "engine-ask" in ctx
    assert len(_rows(tmp_path)) == 1


def test_subagent_session_draws_no_hand_work_advisory(tmp_path: Path) -> None:
    payload = {**_agent(_WRITE_BRIEF, "coordinator:executor"), "agent_id": "a1"}
    assert g.evaluate(payload, repo_root=tmp_path) == {}
    assert _rows(tmp_path) == []


def test_brief_that_writes_nothing_draws_no_hand_work_advisory(tmp_path: Path) -> None:
    out = g.evaluate(_agent("Read foo.py and report what it does.", "coordinator:executor"), repo_root=tmp_path)
    assert out == {}
    assert _rows(tmp_path) == []


def test_read_only_agent_type_draws_no_hand_work_advisory(tmp_path: Path) -> None:
    assert g.evaluate(_agent(_WRITE_BRIEF, "Explore"), repo_root=tmp_path) == {}
    assert _rows(tmp_path) == []


def test_friction_write_failure_still_yields_advisory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(g, "_record_friction", lambda *a: (_ for _ in ()).throw(OSError("disk")))
    hso = _hso(g.evaluate(_agent(_WRITE_BRIEF, "coordinator:executor"), repo_root=tmp_path))
    assert "engine-ask" in hso["additionalContext"]


def test_registered_handler_emits_the_hand_work_advisory(tmp_path: Path) -> None:
    out = g._handler({**_agent(_WRITE_BRIEF, "coordinator:executor"), "env": {}}, repo_root=tmp_path)
    assert "engine-ask" in _hso(out)["additionalContext"]


def test_handler_delegates(tmp_path: Path) -> None:
    _table(tmp_path, "warn")
    out = g._handler({**_agent(_BRIEF), "env": {}}, repo_root=tmp_path)
    assert _hso(out)["permissionDecision"] == "allow"
