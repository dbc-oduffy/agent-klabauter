"""An XS ask composed through `dispatch.emit` stages only XS prompts and launches its executor from one brief."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.benchmarks import xs_staging_probe as probe
from coordinator_core.ops.dispatch_emit import ask_compose, ask_stage, sizing_assemble_scouted_op, xs_scout_values
from coordinator_core.ops.dispatch_emit.op import _dispatch_emit
from coordinator_core.ops.dispatch_emit.tests import test_ask_compose_stage_handle as stage
from coordinator_core.ops.dispatch_emit.tests._node_support import fill_gate, payload_file, slot_gate
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_stage_handle import stage_root  # noqa: F401  (fixture)
from coordinator_core.ops.dispatch_emit.tests.test_ask_xs_route_bound_regression import _FIXTURE

_VALUES = {"tshirt": "XS", "intent": "add --model", "name": "ladder", "premise_provenance": "read",
           "premise_evidence": "e", "exit_criterion": "c", "writes": ["ladder/launcher.py"]}
_SIZING = "state/sizings/x.yaml"


def _emit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, scouted, arm, sizing, launcher_child):
    (tmp_path / ".git").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.delenv("DELIVERABLE_ID", raising=False)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz",
                        lambda: "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n")
    monkeypatch.setattr(xs_scout_values, "xs_scout_values", lambda *_: _VALUES if scouted else None)
    if arm:
        monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: arm)
    if sizing:
        path = tmp_path / _SIZING
        path.parent.mkdir(parents=True)
        status = "draft" if launcher_child else "sized"  # a draft is the intake shape: unsettled at emit
        path.write_text(f"intent: add --model\nrelayed_ask: add --model to ladder/launcher.py\n"
                        f"estimate:\n  tshirt: XS\nstatus: {status}\nroute: dispatch\n", encoding="utf-8")
        params = {"sizing_path": _SIZING}
    else:
        params = {"ask": _FIXTURE["ask_text"]}
    if launcher_child:
        params["launcher_child"] = True
    reply = _dispatch_emit({**params, "repo_root": str(tmp_path)}, repo_root=tmp_path)
    assert "error" not in reply, reply
    scripts = [p for p in (tmp_path / "scratch" / "warp").glob("*.workflow.mjs") if ".staged-" not in p.name]
    assert len(scripts) == 1, reply
    return scripts[0].name[: -len(".workflow.mjs")], scripts[0].read_text(encoding="utf-8")


_SHAPES = {
    "native-raw-xs": dict(scouted=True, arm=None, sizing=False, launcher_child=False),
    "existing-xs-sizing": dict(scouted=False, arm="xs", sizing=True, launcher_child=False),
    "launcher-child-intake-sizing": dict(scouted=True, arm=None, sizing=True, launcher_child=True),
    "launcher-child-unsized": dict(scouted=False, arm=None, sizing=False, launcher_child=True),
}


def _stage_as_xs(tmp_path: Path, run_id: str) -> None:
    """The in-run stage of a run whose size the gate settled as XS."""
    path = tmp_path / _SIZING
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("intent: add --model\nexit_criterion:\n  statement: c\ndeliverable_id: dlv-x-abc123\n"
                    "estimate:\n  tshirt: XS\n", encoding="utf-8")
    manifest = tmp_path / "state" / "warp" / run_id / "prompts" / "manifest.json"
    before = set(json.loads(manifest.read_text(encoding="utf-8")))
    # The stage narrows before it judges the rows, and this run has no plan for it to stage.
    ask_stage._handler(
        {"run_id": run_id, "writes": ["ladder/launcher.py"], "sizing_path": _SIZING}, repo_root=tmp_path)
    assert set(json.loads(manifest.read_text(encoding="utf-8"))) < before


@pytest.mark.parametrize("shape", list(_SHAPES))
def test_the_emitted_xs_run_has_no_breach(tmp_path, monkeypatch, shape: str) -> None:
    run_id, _ = _emit(tmp_path, monkeypatch, **_SHAPES[shape])
    if shape.startswith("launcher-child"):  # neither child's size is settled at emit
        _stage_as_xs(tmp_path, run_id)
    assert probe.probe_run(tmp_path, run_id) == []


@pytest.mark.spawns_process
@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
@pytest.mark.parametrize("known_arm", ["xs", None], ids=["minimal", "two-form"])
def test_the_probe_s_operands_are_what_the_agent_receives(monkeypatch, stage_root, known_arm) -> None:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: known_arm)
    slot_gate(monkeypatch)
    script = ask_compose.compose_ask_script(
        repo_root="REPO", prompt=None, sizing_rel=_SIZING, run_id="run-1", session_id=None,
        wrap_stage=lambda _t: ("  async function planBlitz(args) {\n    return { ready: [] };\n  }", ["Plan"]),
        plan_blitz_text="stub", script_path="scratch/warp/x.mjs", in_run_commit=True, xs_native=True,
        writes=["pkg/f0.py"], staged_out={}, **REVIEW_KW,
    )
    manifest = stage.big_manifest(1)
    gate = {"arm": "xs", "halt": None, "baton": None, "resume_ledger": None, "tshirt": "XS",
            "route": "spec-dispatch", "stage_reply": stage.stage_reply(manifest)}
    cfg = {"token": stage._TOKEN, "verify": {"items": stage._MET["items"]}, "commit": stage._LANDED,
           "replies": {"blitz-stage-read": {"fast": "true", "verify": json.dumps(
               {"items": stage._MET["items"], "late_rows": []})}}, **stage.readers_cfg()}
    done = subprocess.run(
        [shutil.which("node"), "-"], input=stage._NODE_PROGRAM, capture_output=True, text=True, encoding="utf-8",
        timeout=60, env={**os.environ, "SRC_FILE": payload_file(fill_gate(script, gate)), "CFG": json.dumps(cfg)},
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert done.returncode == 0, done.stderr[-2000:]
    calls = json.loads(done.stdout.strip().splitlines()[-1])["calls"]
    received = next(c["prompt"] for c in calls if str(c["label"]).startswith("work:"))
    at = 0
    operands = probe.launch_operands(probe.Script(script))
    for kind, piece in operands:
        if kind != "static":
            continue
        pointer = re.match(r"Read (prompts/p-[0-9a-f]+\.md) ", piece)
        wanted = pointer.group(1) if pointer else piece
        assert wanted in received[at:], wanted[:120]
        at = received.index(wanted, at) + len(wanted)
    assert received.startswith(operands[0][1]) and "briefs/C0.md" in received
    assert set(re.findall(r"p-[0-9a-f]{8,}", received)) <= set(
        re.findall(r"p-[0-9a-f]{8,}", "".join(t for _, t in operands)))


def _intake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: str = "") -> Path:
    (tmp_path / ".git").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.delenv("DELIVERABLE_ID", raising=False)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz",
                        lambda: "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n")
    monkeypatch.setattr(xs_scout_values, "xs_scout_values", lambda *_: _VALUES)
    path = tmp_path / _SIZING

    def assemble(params, root):
        (Path(root) / params["write"]).write_text("status: sized\nestimate:\n  tshirt: XS\n", encoding="utf-8")
        return {"exit_code": 0, "sizing_present": True}

    monkeypatch.setattr(sizing_assemble_scouted_op, "_handler", assemble)
    path.parent.mkdir(parents=True)
    path.write_text("intent: add --model\nrelayed_ask: add --model to ladder/launcher.py\n"
                    f"estimate:\n  tshirt: XS\nstatus: draft\nroute: dispatch\n{extra}", encoding="utf-8")
    return path


def test_a_refused_compose_of_a_preminted_run_leaves_the_intake_sizing_as_it_was(tmp_path, monkeypatch) -> None:
    sizing = _intake(tmp_path, monkeypatch)
    before = sizing.read_bytes()
    seen: list[bytes] = []

    def refuse(**_kw):
        seen.append(sizing.read_bytes())
        raise ask_compose.AskComposeRefused("no")

    monkeypatch.setattr(ask_compose, "compose_ask_script", refuse)
    with pytest.raises(ask_compose.AskComposeRefused):
        _dispatch_emit({"sizing_path": _SIZING, "repo_root": str(tmp_path), "launcher_child": True,
                        "preminted_run_id": "ask-20261222T101112-abcdef"}, repo_root=tmp_path)
    assert seen and seen[0] != before
    assert (tmp_path / "state" / "warp" / "ask-20261222T101112-abcdef" / "halted.json").is_file()
    assert sizing.read_bytes() == before


def test_a_sizing_that_declares_review_only_is_not_settled_as_an_xs_build(tmp_path, monkeypatch) -> None:
    sizing = _intake(tmp_path, monkeypatch, "scope: review-only\n")
    before = sizing.read_bytes()
    seen: list[dict] = []

    def record(**kw):
        seen.append(kw)
        raise ask_compose.AskComposeRefused("no")

    monkeypatch.setattr(ask_compose, "compose_ask_script", record)
    with pytest.raises(ask_compose.AskComposeRefused):
        _dispatch_emit({"sizing_path": _SIZING, "repo_root": str(tmp_path)}, repo_root=tmp_path)
    assert (seen[0]["review_only"], seen[0]["xs_minimal"], seen[0]["preassembled_xs"]) == (True, False, False)
    assert sizing.read_bytes() == before
