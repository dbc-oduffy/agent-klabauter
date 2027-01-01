"""`_rag_predicate` reads the index the contract names; `predicate_only` invokes no op."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

GATE_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "survey-consume-gate.py"


@pytest.fixture
def gate():
    spec = importlib.util.spec_from_file_location("survey_consume_gate_rag_predicate", GATE_SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["survey_consume_gate_rag_predicate"] = mod
    spec.loader.exec_module(mod)
    return mod


def _rag_dir(tmp_path: Path) -> Path:
    d = tmp_path / ".project-rag"
    d.mkdir()
    return d


def test_index_present_with_no_manifest_is_present(gate, tmp_path):
    (_rag_dir(tmp_path) / "graph.db").write_bytes(b"x")

    out = gate._rag_predicate(str(tmp_path))

    assert out["rag_present"] is True
    assert "no readable manifest" in out["reason"]


def test_malformed_manifest_falls_back_to_graph_db(gate, tmp_path):
    d = _rag_dir(tmp_path)
    (d / "manifest.json").write_text("{not json", encoding="utf-8")
    (d / "graph.db").write_bytes(b"x")

    assert gate._rag_predicate(str(tmp_path))["rag_present"] is True


def test_manifest_naming_another_artifact_is_present_when_it_exists(gate, tmp_path):
    d = _rag_dir(tmp_path)
    (d / "manifest.json").write_text(json.dumps({"structural_index_lite": "lite.db"}), encoding="utf-8")
    (d / "lite.db").write_bytes(b"x")

    out = gate._rag_predicate(str(tmp_path))

    assert out["rag_present"] is True
    assert out["checked_path"].endswith("lite.db")


def test_manifest_naming_a_missing_artifact_is_absent_even_with_graph_db(gate, tmp_path):
    d = _rag_dir(tmp_path)
    (d / "manifest.json").write_text(json.dumps({"structural_index_lite": "lite.db"}), encoding="utf-8")
    (d / "graph.db").write_bytes(b"x")

    assert gate._rag_predicate(str(tmp_path))["rag_present"] is False


def test_zero_byte_index_is_absent(gate, tmp_path):
    (_rag_dir(tmp_path) / "graph.db").write_bytes(b"")

    out = gate._rag_predicate(str(tmp_path))

    assert out["rag_present"] is False
    assert "zero bytes" in out["reason"]


def test_no_project_rag_dir_is_absent(gate, tmp_path):
    assert gate._rag_predicate(str(tmp_path))["rag_present"] is False


def test_predicate_only_on_a_rag_absent_tree_invokes_no_op(gate, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(gate, "_invoke_op", lambda *a, **k: calls.append(a) or (0, {}, None))

    out = gate.run_gate(
        {
            "repo_root": str(tmp_path),
            "agent_klabauter_root": str(tmp_path),
            "run_id": "r",
            "mode": "refresh",
            "census_buckets": [{"bucketId": "a", "dirs": ["a"]}],
            "predicate_only": True,
        }
    )

    assert calls == []
    assert out["rag_present"] is False
    assert out["chunk_table"] is None
    assert out["churn_result"] is None
    assert out["coverage"] is None


def _detected(monkeypatch, tmp_path, registry_roots):
    """Fakes only the interpreter resolver and the registry file; detection and the default path run for real."""
    from coordinator_core.install.provisioned_interpreter import ProvisionedInterpreter

    base = tmp_path / "settings"
    (base / "project-rag").mkdir(parents=True)
    (base / "project-rag" / "projects.json").write_text(
        json.dumps({"sources": [{"path": str(r)} for r in registry_roots]}), encoding="utf-8"
    )
    monkeypatch.delenv("PROJECT_RAG_REGISTRY_PATH", raising=False)
    monkeypatch.delenv("PROJECT_RAG_DATA_HOME", raising=False)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(base))
    monkeypatch.setattr(
        "coordinator_core.install.provisioned_interpreter.resolve_provisioned_interpreter",
        lambda *a, **k: ProvisionedInterpreter("py", "", str(base)),
    )


def test_unregistered_repo_with_rag_detected_carries_defect(gate, tmp_path, monkeypatch):
    _detected(monkeypatch, tmp_path, [])

    out = gate.run_gate({"repo_root": str(tmp_path), "agent_klabauter_root": str(tmp_path), "run_id": "r", "predicate_only": True})

    pred = out["rag_predicate"]
    assert pred["rag_registered"] is False
    assert pred["defect"]["kind"] == "unregistered-repo"
    from coordinator_core.install.rag_fleet_registration import remedy_line

    assert pred["defect"]["fix"] == remedy_line(tmp_path.name)


def test_registered_repo_with_rag_detected_has_no_defect(gate, tmp_path, monkeypatch):
    _detected(monkeypatch, tmp_path, [tmp_path])

    pred = gate._rag_predicate(str(tmp_path))

    assert pred["rag_registered"] is True
    assert "defect" not in pred


def test_rag_absent_on_box_leaves_predicate_unchanged(gate, tmp_path, monkeypatch):
    from coordinator_core.install import rag_fleet_registration as reg

    monkeypatch.setattr(reg, "detect_project_rag", lambda: None)

    pred = gate._rag_predicate(str(tmp_path))

    assert set(pred) == {"rag_present", "checked_path", "reason"}


def test_failed_registration_check_says_why(gate, tmp_path, monkeypatch):
    from coordinator_core.install import rag_fleet_registration as reg

    def _boom():
        raise RuntimeError("resolver broke")

    monkeypatch.setattr(reg, "detect_project_rag", _boom)

    pred = gate._rag_predicate(str(tmp_path))

    assert pred["rag_registration_error"] == "RuntimeError: resolver broke"
    assert "rag_registered" not in pred
    assert "defect" not in pred


def test_rag_present_tree_fills_the_census_slot_without_invoking_an_op(gate, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(gate, "_invoke_op", lambda *a, **k: calls.append(a) or (1, None, "boom"))
    monkeypatch.setattr(gate, "_rag_registration", lambda repo_root: {})
    monkeypatch.setattr(gate, "_fetch_structure", lambda config: {"structure_path": None})
    (_rag_dir(tmp_path) / "graph.db").write_bytes(b"x")
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "f.py").write_text("x\n", encoding="utf-8")
    from coordinator_core.architecture_survey import tree_census
    from coordinator_core.git.run import GitResult

    monkeypatch.setattr(
        tree_census, "run_git", lambda argv, **k: GitResult(0, "", "", False, stdout_bytes=b"a/f.py\0")
    )

    out = gate.run_gate(
        {
            "repo_root": str(tmp_path),
            "agent_klabauter_root": str(Path(__file__).resolve().parents[3]),
            "run_id": "r",
            "census_buckets": [{"bucketId": "a", "dirs": ["a"]}],
        }
    )

    assert calls == []
    assert out["rag_present"] is True
    assert out["chunk_table"]["ok"] is True
    assert out["chunk_table"]["source"] == "tree"


def test_without_predicate_only_a_rag_absent_tree_still_runs_extraction(gate, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(gate, "_invoke_op", lambda *a, **k: calls.append(a) or (1, None, "boom"))

    out = gate.run_gate(
        {
            "repo_root": str(tmp_path),
            "agent_klabauter_root": str(tmp_path),
            "run_id": "r",
            "census_buckets": [{"bucketId": "a", "dirs": ["a"]}],
        }
    )

    assert len(calls) == 1
    assert out["chunk_table"]["ok"] is False
