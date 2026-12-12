"""A residual ResearchRouteIneligible at emit halts as a hand-back naming the eligible route, through the CLI and the op entry."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

import coordinator_core.ops.dispatch_emit as _pkg
import coordinator_core.sizing_assemble as sa
from coordinator_core.ops.dispatch_emit import cli as cli_module
from coordinator_core.ops.dispatch_emit import op as op_module
from coordinator_core.ops.dispatch_emit import ue_research_route as ue_route_module
from coordinator_core.ops.dispatch_emit.sizing_fire import SizingHandBack
from coordinator_core.session import record_homes

_FIXTURE = Path(__file__).parent / "fixtures" / "pipeline_research"
_NAME = "2026-12-08-ri.yaml"
_UE_ROUTE = {"agent_type": "example-retrieval-repo-ue-addon:ue-research-belt", "source": "unreal"}
_DRAFT = """schema: sizing-object
intent: "Research Niagara emitter budgets in UE5"
estimate:
  tshirt: XS
  provisional: true
route: dispatch
detents: []
fork: null
xl_exit: null
status: draft
premise:
  provenance: unrecorded
  evidence: PLACEHOLDER - cite the evidence
deliverable_id: null
"""


class _Admitted:
    @staticmethod
    def await_admission(start_dir, *, hold_allowed):
        return {"verdict": "disabled"}


@pytest.fixture
def repo(monkeypatch, tmp_path):
    (tmp_path / ".git").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(_pkg, "admission", _Admitted, raising=False)
    monkeypatch.setattr(op_module, "_pipeline_content_root", lambda: _FIXTURE)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "sess-research")
    return tmp_path


def _write_web_only_sizing(repo: Path, monkeypatch, tshirt: str = "XS") -> str:
    """Written in a plain repo (the router would drop it in a UE one): a hand-written web-only research sizing."""
    monkeypatch.setattr(ue_route_module, "route_for", lambda root, **k: None)
    home = Path(record_homes.home_dir(str(repo), "sizings"))
    home.mkdir(parents=True, exist_ok=True)
    (home / _NAME).write_text(_DRAFT.replace("tshirt: XS", f"tshirt: {tshirt}"), encoding="utf-8")
    rel = Path(record_homes.record_path("", "sizings", _NAME)).as_posix()
    flags = ["--research-class", "corpus", "--research-source", "web"]
    assert sa.main(["--tshirt", tshirt, "--interaction-mode", "pm", "--write", rel, *flags]) == sa.EXIT_OK
    monkeypatch.setattr(ue_route_module, "route_for", lambda root, **k: dict(_UE_ROUTE))
    return rel


def test_cli_halts_with_a_hand_back_naming_the_eligible_route(repo, monkeypatch, capsys):
    rel = _write_web_only_sizing(repo, monkeypatch)
    capsys.readouterr()
    code = cli_module.main(["--from-sizing", rel])
    captured = capsys.readouterr()
    assert code == cli_module.EXIT_OK
    line = json.loads(captured.out)["hand_back"]
    assert "UE repo research composes no web pipeline" in line
    assert f"sizing-assemble --amend-route {rel} --route dispatch" in line


def test_op_entry_raises_the_same_hand_back_not_a_refusal(repo, monkeypatch):
    rel = _write_web_only_sizing(repo, monkeypatch)
    with pytest.raises(SizingHandBack) as halt:
        op_module._research_route_setup({}, repo, rel, None)
    assert f"sizing-assemble --amend-route {rel} --route dispatch" in halt.value.line


def test_the_dispatch_emit_op_entry_surfaces_the_hand_back(repo, monkeypatch):
    rel = _write_web_only_sizing(repo, monkeypatch)
    with pytest.raises(SizingHandBack) as halt:
        op_module._dispatch_emit({"from_sizing": rel}, repo_root=repo)
    assert "--route dispatch" in halt.value.line
    assert "--route plan" not in halt.value.line


def test_an_s_sizing_names_the_s_room_not_plan(repo, monkeypatch):
    rel = _write_web_only_sizing(repo, monkeypatch, "S")
    with pytest.raises(SizingHandBack) as halt:
        op_module._research_route_setup({}, repo, rel, None)
    assert f"sizing-assemble --amend-route {rel} --route spec-dispatch" in halt.value.line


def test_an_eligible_repo_sizing_still_emits(repo, monkeypatch, capsys):
    rel = _write_web_only_sizing(repo, monkeypatch)
    monkeypatch.setattr(ue_route_module, "route_for", lambda root, **k: None)
    capsys.readouterr()
    code = cli_module.main(["--from-sizing", rel])
    out = json.loads(capsys.readouterr().out)
    assert code == cli_module.EXIT_OK
    assert out["ok"] and out["pipelines"] == ["web"]
