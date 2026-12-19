"""The refire `workflow.revise` prints on a run bound to a research sizing, a build sizing, a finished run, a staged
run or under a Codex host, parsed from the reply's own next.call and submitted to the real gate: every printed call
is accepted, and a research sizing is emitted from its sizing."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

import pytest
import yaml

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests.test_submit_engine_ask_resume_record import (
    HALTED_ID, SIZING_REL, _hso, _repo, seams,  # noqa: F401 (seams is a fixture)
)
from coordinator_core.hooks.tests.test_submit_engine_ask_revise_stop_after_named_refire import (
    NEW, RELAYED_ASK, refire_args,
)
from coordinator_core.ops import engine_ask_submit as op
from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr
from coordinator_core.ops.dispatch_emit import halted_run, requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import RELAYED_ASK_FILE, record_dir
from coordinator_core.ops.workflow_fire import authority
from coordinator_core.ops.workflow_fire import op as fire_op

pytestmark = pytest.mark.complete

REVISED = "also research the Windows launcher"
RESEARCH = {"value_class": "scouts", "appetite": "medium", "questions": ["what is x?"]}
SESSION = "11111111-2222-3333-4444-555555555555"
NATIVE_PREFIX = "coordinator-invoke engine_ask.submit "
STAGED_REL = "state/sizings/2026-10-01-staged.yaml"
STAGED_RUN = "run-one"
_HOST_ENV = ("COORDINATOR_AGENT_VENDOR", "COORDINATOR_AGENT_SESSION", "CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID")
_FIXTURE = Path(__file__).parents[2] / "ops" / "dispatch_emit" / "tests" / "fixtures" / "pipeline_research"


def _sizing_doc(research: dict | None) -> dict:
    doc = {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "M", "provisional": True},
        "route": "plan", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "build the op"}],
    }
    if research is not None:
        doc["research"] = research
    return doc


def _bound_run(root: Path, *, research: dict | None) -> Path:
    """The halted run `_repo` builds, bound to a sizing with or without a `research` block, its relayed ask recorded."""
    (root / SIZING_REL).write_text(yaml.safe_dump(_sizing_doc(research), sort_keys=False), encoding="utf-8")
    rd = record_dir(root, HALTED_ID)
    rl.start(root, HALTED_ID)
    rl.bind(root, HALTED_ID, SIZING_REL, ask_text="a raw ask")
    (rd / RELAYED_ASK_FILE).write_text(RELAYED_ASK + "\n", encoding="utf-8")
    return root


def _revise(root: Path, **extra) -> dict:
    return rl._handler({"run_id": HALTED_ID, "verbatim": REVISED, **extra}, repo_root=root)


def _fire(root: Path, args: dict) -> dict:
    return {
        "tool_name": "Workflow", "cwd": str(root), "session_id": "s1", "tool_use_id": "toolu_x",
        "tool_input": {"name": mod.SUBMIT_WORKFLOW_NAME, "args": args},
    }


@pytest.fixture(autouse=True)
def _clean_host(monkeypatch: pytest.MonkeyPatch):
    for key in _HOST_ENV:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(hrr, "engine_sha", lambda: NEW)
    monkeypatch.setattr(halted_run, "fire_live", lambda *a, **k: False)


def _submit(root: Path, reply: dict, emit) -> tuple[dict, dict]:
    args = refire_args(reply)
    return args, _hso(mod.evaluate(_fire(root, args), emit=emit))


@pytest.mark.parametrize("stop_after", [None, "plan"])
def test_a_halted_research_run_refires_by_its_sizing_and_the_gate_emits_from_it(
    tmp_path: Path, seams, stop_after: str | None  # noqa: F811
) -> None:
    _, emitted, emit = seams
    root = _bound_run(_repo(tmp_path), research=RESEARCH)
    reply = _revise(root, **({"stop_after": stop_after} if stop_after else {}))
    assert reply["run_live"] is False
    args, out = _submit(root, reply, emit)
    assert args == {"sizing": SIZING_REL, **({"stop_after": stop_after} if stop_after else {})}
    assert out["permissionDecision"] == "allow", out
    assert [p["from_sizing"] for p in emitted] == [SIZING_REL]
    assert all("ask" not in p and "sizing_path" not in p for p in emitted)


def test_a_halted_build_run_keeps_the_ask_form_and_the_gate_resumes_it(tmp_path: Path, seams) -> None:  # noqa: F811
    spawned, emitted, emit = seams
    root = _bound_run(_repo(tmp_path), research=None)
    args, out = _submit(root, _revise(root), emit)
    assert args == {"ask": RELAYED_ASK, "source": "relayed", "resume_run_id": HALTED_ID, "resume_in_place": True}
    assert out["permissionDecision"] == "allow", out
    assert out.get("resumed_from") == HALTED_ID or HALTED_ID in json.dumps(out)
    assert all("from_sizing" not in p for p in emitted)


def test_a_finished_research_run_refires_by_its_sizing_and_the_gate_emits_from_it(
    tmp_path: Path, seams  # noqa: F811
) -> None:
    _, emitted, emit = seams
    root = _bound_run(_repo(tmp_path), research=RESEARCH)
    (record_dir(root, HALTED_ID) / halted_run.HALTED_FILE).unlink()
    reply = _revise(root)
    assert reply["run_live"] is False and "run finished" in reply["note"]
    args, out = _submit(root, reply, emit)
    assert args == {"sizing": SIZING_REL}
    assert out["permissionDecision"] == "allow", out
    assert [p["from_sizing"] for p in emitted] == [SIZING_REL]


def test_a_staged_build_run_given_stop_after_plan_prints_the_parked_successor_the_gate_takes(
    tmp_path: Path, seams  # noqa: F811
) -> None:
    _, emitted, emit = seams
    (tmp_path / ".git").mkdir()
    (tmp_path / STAGED_REL).parent.mkdir(parents=True)
    (tmp_path / STAGED_REL).write_text(yaml.safe_dump(_sizing_doc(None), sort_keys=False), encoding="utf-8")
    rl.start(tmp_path, STAGED_RUN)
    rl.bind(tmp_path, STAGED_RUN, STAGED_REL, ask_text="first ask")
    (rl.run_dir(tmp_path, STAGED_RUN) / "manifest.json").write_text("{}", encoding="utf-8")
    reply = rl._handler({"run_id": STAGED_RUN, "stop_after": "plan", "from": "em-1"}, repo_root=tmp_path)
    successor = reply["successor"]
    args, out = _submit(tmp_path, reply, emit)
    assert args == {"sizing": STAGED_REL, "stop_after": "plan", "preminted_run_id": successor}
    assert out["permissionDecision"] == "allow", out
    assert len(emitted) == 1 and emitted[0]["stop_after"] == "plan" and emitted[0]["preminted_run_id"] == successor


@pytest.fixture
def codex(monkeypatch: pytest.MonkeyPatch):
    """An owner session through `engine_ask.submit`'s real gates; the emit and the fire call are recorded."""
    fired: list = []
    emitted: list = []

    def emit(params, root):
        emitted.append(params)
        script = Path(root) / "emitted.js"
        script.write_text("// research\n", encoding="utf-8")
        return {"path": str(script), "run_id": HALTED_ID, "fire_args": {}}

    monkeypatch.delenv("COORDINATOR_SESSION_ID", raising=False)
    monkeypatch.setenv("CODEX_THREAD_ID", SESSION)
    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal(SESSION, "em", {}))
    monkeypatch.setattr(authority, "require_submission_em", lambda *a, **k: None)
    monkeypatch.setattr(mod, "_spawn_recompose", lambda root, run_id: True)
    monkeypatch.setattr(mod, "_default_emit", emit)
    monkeypatch.setattr(
        fire_op, "_workflow_fire", lambda params, cwd: fired.append(params) or {"fire_id": "f1", "run_id": params.get("run_id")}
    )
    return fired, emitted


def test_a_halted_research_run_revised_under_codex_prints_a_command_engine_ask_submit_takes(
    tmp_path: Path, codex, monkeypatch: pytest.MonkeyPatch
) -> None:
    fired, emitted = codex
    root = _bound_run(_repo(tmp_path), research=RESEARCH)
    monkeypatch.setenv("COORDINATOR_AGENT_VENDOR", "codex")
    monkeypatch.setenv("COORDINATOR_AGENT_SESSION", SESSION)
    reply = _revise(root, stop_after="plan")
    monkeypatch.delenv("COORDINATOR_AGENT_VENDOR")
    monkeypatch.delenv("COORDINATOR_AGENT_SESSION")
    call = reply["next"]["call"]
    assert call.startswith(NATIVE_PREFIX) and "Workflow(" not in call, call
    params = json.loads(call[len(NATIVE_PREFIX):].strip().strip("'"))
    assert params["sizing"] == SIZING_REL and params["stop_after"] == "plan"
    assert "resume_run_id" not in params and "ask" not in params
    out = op._engine_ask_submit({**params, "session_id": SESSION, "cwd": str(root), "fire": False}, root)
    assert "refused" not in out, out
    assert [p["from_sizing"] for p in emitted] == [SIZING_REL]


def test_the_research_emit_run_for_the_revised_refire_carries_the_revised_requirement_mapped_to_a_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import coordinator_core.ops.dispatch_emit as pkg
    from coordinator_core.ops.dispatch_emit import op as op_module

    class _Admitted:
        @staticmethod
        def await_admission(start_dir, *, hold_allowed):
            return {"verdict": "disabled"}

    monkeypatch.setattr(pkg, "admission", _Admitted, raising=False)
    monkeypatch.setattr(op_module, "_pipeline_content_root", lambda: _FIXTURE)
    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
    monkeypatch.setenv("COORDINATOR_SESSION_ID", SESSION)
    root = _bound_run(_repo(tmp_path), research=RESEARCH)
    (root / ".git" / "objects").mkdir(exist_ok=True)
    (root / ".git" / "refs").mkdir(exist_ok=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    reply = _revise(root)
    args = refire_args(reply)
    assert args == {"sizing": SIZING_REL}
    start = time.process_time()
    out = _hso(mod.evaluate(_fire(root, args)))
    assert time.process_time() - start < 5.0
    assert out["permissionDecision"] == "allow", out["permissionDecisionReason"]
    assert Path(out["updatedInput"]["scriptPath"]).is_file()
    briefs = sorted(p for p in root.rglob("*.md") if p.name in ("brief.md", "ask.md") and ".git" not in p.parts)
    assert briefs, sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file() and ".git" not in p.parts)
    text = "\n".join(p.read_text(encoding="utf-8") for p in briefs)
    questions = dict(re.findall(r"^(\d+)\. (.+)$", text, re.M))
    number = next((n for n, q in questions.items() if q == REVISED), None)
    assert number, text
    revision_rows = [
        line for line in text.splitlines()
        if line.startswith("- R") and re.search(r"\| \d{4}-\d{2}-\d{2}T[\d:]+Z \|", line)
    ]
    assert len(revision_rows) == 1, text
    assert f"| question {number} |" in revision_rows[0] and "gap: none" in revision_rows[0], revision_rows[0]
