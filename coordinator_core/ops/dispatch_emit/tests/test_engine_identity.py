"""Engine-identity receipts: one line per stage launch, and `run.engine_identity` reads them back."""
from __future__ import annotations

import json
import os

from coordinator_core.ops.dispatch_emit import engine_identity as ei

RUN = "warp-2026-11-20-identity-aaaaaa-20261120T000000-bbbbbb"


def _identity(head: str, stamp: str) -> dict:
    return {"engine_root": "R", "engine_head": head, "source_stamp": stamp}


def test_launch_writes_one_line_with_every_field(tmp_path, monkeypatch):
    monkeypatch.setattr(ei, "process_identity", lambda: _identity("a538eb621d", "2e31713580"))
    spawned = []
    on_spawn = ei.spawn_recorder(tmp_path, RUN, "execute", spawned.append)
    on_spawn(4242)
    path = ei._receipt_path(tmp_path, RUN)
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and spawned == [4242]
    row = json.loads(lines[0])
    assert tuple(row) == ei.FIELDS
    assert (row["run_id"], row["stage_id"], row["worker_pid"], row["engine_pid"]) == (RUN, "execute", 4242, os.getpid())
    assert (row["engine_head"], row["source_stamp"]) == ("a538eb621d", "2e31713580")
    assert row["ts"].endswith("Z")


def test_process_identity_names_this_checkout():
    got = ei.process_identity()
    assert set(got) == {"engine_root", "engine_head", "source_stamp"}
    assert got["engine_root"] and os.path.isdir(got["engine_root"])


def test_different_stamps_read_back_inconsistent(tmp_path, monkeypatch):
    monkeypatch.setattr(ei, "process_identity", lambda: _identity("a538eb621d", "2e31713580"))
    ei.append_receipt(tmp_path, RUN, "plan", 1)
    assert ei.read_latest(tmp_path, RUN)["consistent"] is True
    monkeypatch.setattr(ei, "process_identity", lambda: _identity("a538eb621d", "ffffffffff"))
    ei.append_receipt(tmp_path, RUN, "execute", 2)
    got = ei.read_latest(tmp_path, RUN)
    assert got["consistent"] is False and got["count"] == 2 and got["receipt"]["stage_id"] == "execute"


def test_no_receipt_is_not_consistent(tmp_path):
    got = ei.read_latest(tmp_path, RUN)
    assert got == {"run_id": RUN, "receipt": None, "count": 0, "consistent": False}


def test_op_is_registered_compute_only_and_returns_the_receipt(tmp_path, monkeypatch):
    from coordinator_core.authz.classification import OP_CLASSIFICATION, OpClass
    from coordinator_core.ipc import _REGISTRY
    from coordinator_core.ops._registry_map import OP_MODULE_MAP

    assert ei.OP in _REGISTRY and OP_MODULE_MAP[ei.OP] == ei.__name__
    assert OP_CLASSIFICATION[ei.OP] is OpClass.COMPUTE_ONLY
    monkeypatch.setattr(ei, "process_identity", lambda: _identity("h", "s"))
    ei.append_receipt(tmp_path, RUN, "execute", 7)
    reply = _REGISTRY[ei.OP]({"run_id": RUN}, tmp_path)
    assert reply["consistent"] is True and reply["receipt"]["worker_pid"] == 7
    assert "error" in _REGISTRY[ei.OP]({}, tmp_path)


def test_run_agent_records_receipt_and_briefs_prompt(tmp_path, monkeypatch):
    from coordinator_core.codex_runner import workflow

    monkeypatch.setattr(ei, "process_identity", lambda: _identity("h", "s"))
    seen = {}

    def spawn(argv, prompt, *, on_spawn, **_kw):
        seen["prompt"] = prompt
        on_spawn(99)
        raise OSError("stubbed spawn")

    monkeypatch.setattr(workflow, "_run_admitted", spawn)
    monkeypatch.setattr(workflow, "resolve_codex", lambda **_kw: ["codex"])
    monkeypatch.setattr(workflow, "preflight_auth", lambda **_kw: None)
    monkeypatch.setattr(workflow, "shape_codex_child", lambda *a, **k: None)
    try:
        workflow.run_agent("do it", {"label": "execute"}, repo_root=tmp_path, artifact_dir=tmp_path / "art",
                           parent_session_id="sid", run_id=RUN)
    except workflow.AgentFailed:
        pass
    assert f"run.engine_identity '{{\"run_id\":\"{RUN}\",\"stage_id\":\"execute\"}}'" in seen["prompt"]
    got = ei.read_latest(tmp_path, RUN)
    assert got["count"] == 1 and got["receipt"]["stage_id"] == "execute" and got["receipt"]["worker_pid"] == 99


def test_stage_id_read_returns_own_receipt_even_when_a_sibling_wrote_later(tmp_path, monkeypatch):
    monkeypatch.setattr(ei, "process_identity", lambda: _identity("h", "s"))
    ei.append_receipt(tmp_path, RUN, "scout-1", 1)
    ei.append_receipt(tmp_path, RUN, "scout-2", 2)
    own = ei.read_latest(tmp_path, RUN, "scout-1")
    assert own["receipt"]["stage_id"] == "scout-1" and own["receipt"]["worker_pid"] == 1
    assert own["count"] == 2 and own["consistent"] is True
    assert ei.read_latest(tmp_path, RUN)["receipt"]["stage_id"] == "scout-2"
    assert ei.read_latest(tmp_path, RUN, "absent")["receipt"] is None
    from coordinator_core.ipc import _REGISTRY

    assert _REGISTRY[ei.OP]({"run_id": RUN, "stage_id": "scout-1"}, tmp_path)["receipt"]["stage_id"] == "scout-1"
    assert _REGISTRY[ei.OP]({"run_id": RUN}, tmp_path)["receipt"]["stage_id"] == "scout-2"


def test_scout_prompt_names_existing_gate_chunks_and_output(tmp_path, monkeypatch):
    from pathlib import Path

    from coordinator_core.ops.dispatch_emit import scout_gate

    plugin = tmp_path / "plugin"
    gate = plugin.joinpath(*scout_gate.GATE_REL)
    gate.parent.mkdir(parents=True)
    gate.write_text("# gate\n", encoding="utf-8")
    monkeypatch.setattr("coordinator_core.subagent_sandbox.plugin_root.resolve_plugin_root", lambda: str(plugin))
    line = scout_gate.gate_line("coordinator:repo-scout", "inventory scratch/A-inventory.md", tmp_path / "art")
    named = line.split('python "', 1)[1].split('"', 1)[0]
    assert Path(named).is_file() and "scratch/A-inventory.md" in line and "last.txt" in line
    assert scout_gate.gate_line("coordinator:executor", "x", tmp_path) == ""


def test_scout_gate_unresolved_root_or_absent_script_is_a_refusal_line(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import scout_gate

    monkeypatch.setattr("coordinator_core.subagent_sandbox.plugin_root.resolve_plugin_root", lambda: None)
    assert scout_gate.REFUSAL in scout_gate.gate_line("coordinator:prior-art-checker", "p", tmp_path)
    monkeypatch.setattr("coordinator_core.subagent_sandbox.plugin_root.resolve_plugin_root", lambda: str(tmp_path))
    refused = scout_gate.gate_line("coordinator:prior-art-checker", "p", tmp_path)
    assert scout_gate.REFUSAL in refused and str(tmp_path) in refused


def test_zero_research_scout_reply_is_red_and_real_reply_is_not():
    from coordinator_core.ops.dispatch_emit import scout_gate

    assert scout_gate.zero_research_reason("coordinator:repo-scout", "Scout BLOCKED: gate is missing")
    assert scout_gate.zero_research_reason("coordinator:repo-scout", "Inventory written to x.md") is None
    assert scout_gate.zero_research_reason("coordinator:executor", "BLOCKED: x") is None


def test_run_agent_scout_prompt_carries_the_research_rules_line(tmp_path, monkeypatch):
    from coordinator_core.codex_runner import workflow

    monkeypatch.setattr(workflow, "_persona", lambda _t: "")
    monkeypatch.setattr(workflow, "_run_admitted", lambda *a, **k: (_ for _ in ()).throw(OSError("stubbed spawn")))
    monkeypatch.setattr(workflow, "resolve_codex", lambda **_kw: ["codex"])
    monkeypatch.setattr(workflow, "preflight_auth", lambda **_kw: None)
    monkeypatch.setattr(workflow, "shape_codex_child", lambda *a, **k: None)
    try:
        workflow.run_agent("scout it", {"label": "prior-art", "agentType": "coordinator:repo-scout"},
                           repo_root=tmp_path, artifact_dir=tmp_path / "art", parent_session_id="sid")
    except workflow.AgentFailed:
        pass
    prompt = (tmp_path / "art" / "prompt.txt").read_text(encoding="utf-8")
    assert "Research Rules:" in prompt


def test_ask_stage_with_no_worker_spawn_writes_one_receipt_run_engine_identity_reads(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit.ask_stage import _handler
    from coordinator_core.ops.dispatch_emit.tests.conftest import write_run_scripts

    plan_rel = "docs/plans/2026-10-16-ck.md"
    (tmp_path / ".git").mkdir()
    (tmp_path / "docs" / "plans").mkdir(parents=True)
    (tmp_path / plan_rel).write_text(
        "---\ntitle: fixture\n---\n# Fixture\n\n## Tasks\n\n```yaml plan-tasks\n"
        "- id: A1\n  title: row\n  change_kind: code-edit\n  surface: pkg/a.py\n  writes:\n    - pkg/a.py\n```\n",
        encoding="utf-8", newline="\n",
    )
    write_run_scripts(tmp_path, "r1")
    monkeypatch.setattr(ei, "process_identity", lambda: _identity("h", "s"))
    reply = _handler({"run_id": "r1", "plan_path": plan_rel}, repo_root=tmp_path)
    assert "error" not in reply
    lines = ei._receipt_path(tmp_path, "r1").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row["worker_pid"] is None and row["launcher"] == "workflow" and row["engine_pid"] == os.getpid()
    got = ei._engine_identity({"run_id": "r1"}, repo_root=tmp_path)
    assert got["count"] == 1 and got["consistent"] is True


def test_stage_start_receipt_does_not_double_write_after_a_spawn_receipt(tmp_path, monkeypatch):
    monkeypatch.setattr(ei, "process_identity", lambda: _identity("h", "s"))
    ei.append_receipt(tmp_path, RUN, "execute", 9)
    assert ei.append_stage_start_receipt(tmp_path, RUN, "ask_stage") is None
    assert ei.read_latest(tmp_path, RUN)["count"] == 1
