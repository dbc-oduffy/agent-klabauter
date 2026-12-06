import json
import os

import pytest

from coordinator_core.ops.dispatch_emit import ue_phase_map as m


@pytest.fixture(autouse=True)
def _no_installed_plugins(tmp_path_factory, monkeypatch):
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path_factory.mktemp("claude-home")))
    monkeypatch.delenv("COORDINATOR_PLUGIN_ROOTS", raising=False)


def _plugin(base, name, declarations):
    root = base / name
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": name}), encoding="utf-8")
    for filename, selects in declarations.items():
        schema = "plugin-pre-planning-stage" if filename == "pre-planning-stage.json" else "plugin-end-of-run-research-check"
        doc = {
            "schema": schema, "schema_version": 1, "selects": f"{name}:{selects}", "min_sizing": "M",
            "write_triggers": [{"kind": "ue-territory"}],
        }
        if filename != "pre-planning-stage.json":
            doc["aligns_against"] = "research-found-material"
        (root / filename).write_text(json.dumps(doc), encoding="utf-8")
    return root


PRE, END = "pre-planning-stage.json", "end-of-run-research-check.json"


def _install(monkeypatch, *roots):
    monkeypatch.setenv("COORDINATOR_PLUGIN_ROOTS", os.pathsep.join(str(r) for r in roots))


def test_no_domain_agent_is_in_the_core_map():
    assert not [k for k in m.AGENT_TYPE_PHASE if "ue-" in k]
    assert m.phase_of("game-dev:ue-corpus-checker") is None
    assert m.phase_of("ue-corpus-checker") is None


def test_declared_pre_planning_agent_is_planning_full_and_bare(tmp_path, monkeypatch):
    _install(monkeypatch, _plugin(tmp_path, "game-dev", {PRE: "ue-corpus-checker"}))
    assert m.phase_of("game-dev:ue-corpus-checker") == "planning"
    assert m.phase_of("ue-corpus-checker") == "planning"
    assert m.phase_of("other:ue-corpus-checker") is None


def test_declared_end_of_run_agent_is_review(tmp_path, monkeypatch):
    _install(monkeypatch, _plugin(tmp_path, "game-dev", {END: "ue-research-aligner"}))
    assert m.phase_of("game-dev:ue-research-aligner") == "review"
    assert m.phase_of("ue-research-aligner") == "review"


def test_two_plugins_sharing_a_bare_name_resolve_only_when_they_agree(tmp_path, monkeypatch):
    a = _plugin(tmp_path, "game-dev", {END: "ue-research-aligner"})
    b = _plugin(tmp_path, "ue-addon", {END: "ue-research-aligner"})
    _install(monkeypatch, a, b)
    assert m.phase_of("ue-research-aligner") == "review"
    assert m.phase_of("ue-addon:ue-research-aligner") == "review"


def test_two_plugins_disagreeing_on_a_bare_name_leave_it_unresolved(tmp_path, monkeypatch):
    a = _plugin(tmp_path, "game-dev", {END: "ue-research-aligner"})
    b = _plugin(tmp_path, "ue-addon", {PRE: "ue-research-aligner"})
    _install(monkeypatch, a, b)
    assert m.phase_of("ue-research-aligner") is None
    assert m.phase_of("game-dev:ue-research-aligner") == "review"
    assert m.phase_of("ue-addon:ue-research-aligner") == "planning"


def test_an_invalid_declaration_maps_nothing(tmp_path, monkeypatch):
    root = _plugin(tmp_path, "game-dev", {PRE: "ue-corpus-checker"})
    doc = json.loads((root / PRE).read_text(encoding="utf-8"))
    doc["selects"] = "foreign:ue-corpus-checker"
    (root / PRE).write_text(json.dumps(doc), encoding="utf-8")
    _install(monkeypatch, root)
    assert m.phase_of("foreign:ue-corpus-checker") is None
    assert m.phase_of("ue-corpus-checker") is None


def test_a_plugin_installed_after_the_first_call_is_seen_by_a_warm_process(tmp_path, monkeypatch):
    assert m.phase_of("game-dev:ue-corpus-checker") is None
    _install(monkeypatch, _plugin(tmp_path, "game-dev", {PRE: "ue-corpus-checker"}))
    assert m.phase_of("game-dev:ue-corpus-checker") == "planning"


def test_an_edited_declaration_is_seen_by_a_warm_process(tmp_path, monkeypatch):
    root = _plugin(tmp_path, "game-dev", {PRE: "ue-corpus-checker"})
    _install(monkeypatch, root)
    assert m.phase_of("game-dev:ue-corpus-checker") == "planning"
    (root / PRE).unlink()
    (root / END).write_text(json.dumps({
        "schema": "plugin-end-of-run-research-check", "schema_version": 1, "selects": "game-dev:ue-corpus-checker",
        "min_sizing": "M", "aligns_against": "research-found-material", "write_triggers": [{"kind": "ue-territory"}],
    }), encoding="utf-8")
    assert m.phase_of("game-dev:ue-corpus-checker") == "review"


@pytest.mark.parametrize(
    "agent_type,phase",
    [
        ("coordinator:sizing-scout", "sizing"),
        ("coordinator:plan-author", "planning"),
        ("coordinator:plan-reviewer", "review"),
        ("coordinator:code-reviewer", "review"),
        ("coordinator:staff-eng", "review"),
        ("coordinator:executor", "execution"),
        ("sizing-scout", "sizing"),
        ("staff-eng", "review"),
    ],
)
def test_mapped_types(agent_type, phase):
    assert m.phase_of(agent_type) == phase


@pytest.mark.parametrize("agent_type", [None, "", "  ", "general-purpose", "coordinator:general-purpose", "other:executor", 7])
def test_unmapped_is_none(agent_type):
    assert m.phase_of(agent_type) is None


def test_required_phases_and_frozen_map():
    assert m.REQUIRED_PHASES == ("sizing", "planning", "review")
    with pytest.raises(TypeError):
        m.AGENT_TYPE_PHASE["x"] = "sizing"


def _write(root, lines):
    d = root / ".coordinator-local"
    d.mkdir(parents=True)
    (d / "ue-research-gate-metrics.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _row(run_id, decision="retrieval", agent_type="coordinator:plan-author"):
    return json.dumps(
        {"ts": "t", "agent_id": "a", "run_id": run_id, "session_id": "s", "agent_type": agent_type, "decision": decision, "tool": "x"}
    )


def test_read_filters_run_and_skips_malformed(tmp_path):
    _write(tmp_path, [_row("r1"), "{not json", "[1]", _row("r2"), _row("r1", "deny", None), _row("r1", "bogus")])
    rows = m.read_gate_metrics(tmp_path, "r1")
    assert [r["decision"] for r in rows] == ["retrieval", "deny"]
    assert set(rows[0]) == set(m.GATE_METRICS_FIELDS)
    assert rows[1]["agent_type"] is None


def test_read_missing_file_is_empty(tmp_path):
    assert m.read_gate_metrics(tmp_path, "r1") == []


def test_read_tail_is_bounded(tmp_path):
    _write(tmp_path, [_row("r1", agent_type="old")] * 50 + [_row("r1", agent_type="new")])
    rows = m.read_gate_metrics(tmp_path, "r1", max_bytes=len(_row("r1")) * 3)
    assert rows and rows[-1]["agent_type"] == "new" and len(rows) < 51
