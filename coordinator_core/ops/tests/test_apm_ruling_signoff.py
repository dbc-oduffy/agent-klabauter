"""A done apm.consult result is accepted as `apm_ruling` + `ruling_ref` by plan.signoff and sizing.accept_exit_criterion.

The consult runs through the worker with a canned claude envelope; its returned verdict and ruling_ref are then
fed to both signoff ops on tmp fixtures.
"""
import json
import subprocess
import sys

import pytest
import yaml

from coordinator_core import run_scratch
from coordinator_core.codex_runner import workflow
from coordinator_core.ops import apm_consult
from coordinator_core.ops.ceremony import detached_spawn
from coordinator_core.ops.dispatch_emit import em_family as em_family_mod
from coordinator_core.ops.tests import test_sizing_accept_exit_criterion as sizing_fx
from coordinator_core.ops.tests.test_plan_signoff import _call, _text, root  # noqa: F401 -- root is a fixture
from coordinator_core.session import core as session_core

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

VERDICT = "Proceed with the narrower cut"


@pytest.fixture
def consult(tmp_path, monkeypatch):
    """Run one consult to done in a repo of its own and return its result."""
    repo = tmp_path / "consult-repo"
    repo.mkdir()
    scratch = tmp_path / "scratch"

    def run_admitted(argv, prompt, *, env, repo_root, stdout, stderr, **_kw):
        stdout.write(json.dumps({"is_error": False, "structured_output": {
            "verdict": VERDICT, "rationale": "multi\nline rationale"}}).encode())
        stdout.flush()
        child = subprocess.Popen([sys.executable, "-c", "raise SystemExit(0)"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        child.wait()
        return child

    monkeypatch.setattr(em_family_mod, "em_family", lambda repo_root: "claude")
    monkeypatch.setattr(run_scratch, "configured", lambda key: str(scratch))
    monkeypatch.setattr(session_core, "attributable_session_id", lambda cwd=None: "sid-1")
    monkeypatch.setattr(detached_spawn, "spawn_detached", lambda *a, **k: True)
    monkeypatch.setattr(workflow, "_run_admitted", run_admitted)
    monkeypatch.setattr(workflow, "_persona", lambda _agent_type: "")
    monkeypatch.setattr(workflow.shutil, "which", lambda name, path=None: f"/bin/{name}")
    consult_id = apm_consult._apm_consult({"verb": "submit", "question": "Which cut?"}, repo)["consult_id"]
    assert apm_consult.run_worker(scratch / "apm-consult" / f"{consult_id}.request.json") == 0
    out = apm_consult._apm_consult({"verb": "result", "consult_id": consult_id})
    assert out["status"] == "done"
    return out


def test_plan_signoff_accepts_the_consult_verdict_and_ruling_ref(root, consult):  # noqa: F811
    _call(root, {"rows": ["A1"]}, source="apm", apm_ruling=consult["verdict"], ruling_ref=consult["ruling_ref"])
    text = _text(root)
    assert VERDICT in text and consult["ruling_ref"] in text


def test_plan_signoff_still_refuses_an_absolute_ruling_ref(root, consult):  # noqa: F811
    with pytest.raises(ValueError, match="ruling_ref"):
        _call(root, {"rows": ["A1"]}, source="apm", apm_ruling=consult["verdict"], ruling_ref="/tmp/" + consult["ruling_ref"])


def test_sizing_accept_exit_criterion_accepts_the_consult_verdict_and_ruling_ref(tmp_path, consult):
    repo, sizing = sizing_fx._setup(tmp_path, sizing_fx._CEO)
    result = sizing_fx._run(sizing_fx._apm(apm_ruling=consult["verdict"], ruling_ref=consult["ruling_ref"]), repo)
    assert result["exit_code"] == 0 and result["applied"] is True, result
    accepted = yaml.safe_load(sizing.read_text(encoding="utf-8"))["exit_criterion"]["accepted"]
    assert accepted["source"] == "apm" and accepted["apm_ruling"] == VERDICT
    assert accepted["ruling_ref"] == consult["ruling_ref"]


def test_sizing_accept_exit_criterion_still_refuses_an_absolute_ruling_ref(tmp_path, consult):
    repo, _ = sizing_fx._setup(tmp_path, sizing_fx._CEO)
    result = sizing_fx._run(sizing_fx._apm(apm_ruling=consult["verdict"], ruling_ref="/scratch/apm-consult/x.json"), repo)
    assert result["exit_code"] == 1 and "ruling_ref must be a run id or repo-relative path" in result["error"]
