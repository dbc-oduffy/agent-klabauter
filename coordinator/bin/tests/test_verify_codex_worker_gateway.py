"""verify-codex-worker-gateway drives the engine's real run_agent; these tests pin both sides of each gateway decision."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
from pathlib import Path

import pytest

from coordinator_core.codex_runner import workflow

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / "coordinator" / "bin" / "verify-codex-worker-gateway.py"

pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="node unavailable")


@pytest.fixture(scope="module")
def harness_module():
    spec = importlib.util.spec_from_file_location("verify_codex_worker_gateway", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _receipt(harness_module, capsys) -> tuple[int, dict]:
    code = harness_module.main(["--engine-root", str(REPO), "--json"])
    return code, json.loads(capsys.readouterr().out)


def test_every_scenario_reports_its_expected_status_with_the_serving_fingerprint(harness_module, capsys):
    code, receipt = _receipt(harness_module, capsys)
    assert code == 0 and receipt["ok"] is True
    assert {name: receipt[name] for name in harness_module.EXPECTED} == harness_module.EXPECTED
    served = REPO / "coordinator_core" / "codex_runner" / "workflow.py"
    assert receipt["workflow_sha256"] == hashlib.sha256(served.read_bytes()).hexdigest()
    assert receipt["workflow_py"] == str(served)
    assert receipt["details"]["capped_child"]["bound_to_issued_gateway"] is True
    assert receipt["details"]["capped_child"]["native_spawns"] == 1
    assert receipt["details"]["retry"]["native_spawns"] == 2
    for refusal in ("missing_gateway", "unusable_gateway"):
        assert "native_spawns=0, on_spawn_calls=0" in receipt["details"][refusal]


def test_an_empty_budget_binding_for_a_capped_allocation_fails_the_harness(harness_module, capsys, monkeypatch):
    monkeypatch.setattr(workflow, "_budget_gateway_argv", lambda capture_root, endpoint: [])
    code, receipt = _receipt(harness_module, capsys)
    assert code == 1 and receipt["ok"] is False
    assert receipt["capped_child"] == "FAIL"
    assert receipt["retry"] == "FAIL"
    assert receipt["missing_gateway"] == "FAIL"
    assert receipt["unusable_gateway"] == "FAIL"
    assert receipt["uncapped"] == "ok"


def test_a_refusal_that_reaches_the_native_spawn_is_reported_as_a_failure(harness_module, capsys, monkeypatch):
    real = workflow._budget_gateway_argv

    def refuse_late(capture_root, endpoint):
        try:
            return real(capture_root, endpoint)
        except workflow.AgentFailed:
            return ["-c", "model_providers.local_fixture.supports_websockets=false"]

    monkeypatch.setattr(workflow, "_budget_gateway_argv", refuse_late)
    code, receipt = _receipt(harness_module, capsys)
    assert code == 1
    assert receipt["missing_gateway"] == "FAIL"
    assert receipt["unusable_gateway"] == "FAIL"


def test_engine_root_ladder_reads_the_door_pointer_and_demands_a_stamp(harness_module, tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "bin").mkdir(parents=True)
    engine = tmp_path / "engine"
    (engine / "coordinator_core" / "codex_runner").mkdir(parents=True)
    (engine / "coordinator_core" / "codex_runner" / "workflow.py").write_text("", encoding="utf-8")
    (home / "bin" / "door.engine-root.txt").write_text(str(engine), encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    if harness_module._is_stamped(REPO):
        pytest.skip("this checkout is itself a stamped engine, so the unstamped refusal cannot be shown")
    with pytest.raises(harness_module.VerifyError, match="no stamped installed engine"):
        harness_module.resolve_engine_root()
    (engine / "coordinator_core" / "_engine_stamp").write_text("sha:abc\n", encoding="utf-8")
    assert harness_module.resolve_engine_root() == (engine.resolve(), True)
    assert harness_module.resolve_engine_root(str(REPO)) == (REPO, False)
    with pytest.raises(harness_module.VerifyError, match="not an engine root"):
        harness_module.resolve_engine_root(str(tmp_path / "nothing"))
