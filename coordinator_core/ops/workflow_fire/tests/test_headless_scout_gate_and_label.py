"""Headless scout prompts through codex_runner.workflow.run_agent: gate path, zero-research red, receipt label."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.codex_runner import workflow as agents
from coordinator_core.ops.dispatch_emit import engine_identity, scout_gate

SCOUT = "coordinator:repo-scout"
RUN_ID = "ask-20261216T000000-aaaaaa"


@pytest.fixture(autouse=True)
def hermetic(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir(exist_ok=True)
    host = SimpleNamespace(admission_file=lambda: "unused-test-ledger", read_recorded_peak=lambda *_a: None)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "01a1b63b-acfb-78d1-86f2-a74ad6ca4572")
    monkeypatch.setattr(agents.capacity, "_load_box_memory_host", lambda: host)
    monkeypatch.setattr(agents.capacity, "admit_before_spawn",
                        lambda key, peak, **kw: SimpleNamespace(admitted=True, peak_gib=peak, reason="test"))
    monkeypatch.setattr(agents.capacity, "release_spawn", lambda *a, **kw: None)
    monkeypatch.setattr(agents.admission_post, "post", lambda *a, **kw: {"delivered": True})
    monkeypatch.setattr(agents.slot_grant, "check_slot_grant", lambda *a, **kw: (False, None))
    monkeypatch.setattr(agents.slot_wait, "request_and_wait", lambda *a, **kw: {"admitted": False, "reason": "test"})
    monkeypatch.setattr(agents, "_persona", lambda _agent_type: "")


def fake_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, result: str) -> Path:
    """A real scratch CLI stands in for codex: it captures the stdin prompt and answers `result`."""
    script = tmp_path / "cli.py"
    script.write_text(
        "import sys,json\n"
        "args=sys.argv[1:]\n"
        "prompt=sys.stdin.buffer.read().decode('utf-8')\n"
        f"open({str(tmp_path / 'capture.json')!r},'w',encoding='utf-8').write(json.dumps({{'prompt':prompt}}))\n"
        f"open(args[args.index('-o')+1],'w',encoding='utf-8').write({result!r})\n"
        "print(json.dumps({'type':'turn.completed'}))\n", encoding="utf-8")
    monkeypatch.setattr(agents, "resolve_codex", lambda **_kw: [sys.executable, str(script)])
    monkeypatch.setattr(agents, "darwin_observed_exec", lambda prefix: prefix)
    monkeypatch.setattr(agents, "preflight_auth", lambda **_kw: None)
    return tmp_path / "capture.json"


def plugin_with_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, ship_script: bool = True) -> Path:
    root = tmp_path / "plugin"
    gate = root.joinpath(*scout_gate.GATE_REL)
    gate.parent.mkdir(parents=True)
    if ship_script:
        gate.write_text("# gate\n", encoding="utf-8")
    monkeypatch.setattr("coordinator_core.subagent_sandbox.plugin_root.resolve_plugin_root", lambda *a, **kw: str(root))
    return gate


def run_scout(tmp_path: Path, label: str, prompt: str = "Scout the repo for prior art.", **kw):
    return agents.run_agent(prompt, {"agentType": SCOUT, "label": label}, repo_root=tmp_path,
                            artifact_dir=tmp_path / label.replace(":", "_"), **kw)


def test_scout_prompt_names_an_existing_gate_path_chunk_files_and_output_path(tmp_path, monkeypatch) -> None:
    gate = plugin_with_gate(tmp_path, monkeypatch)
    capture = fake_cli(tmp_path, monkeypatch, result="Findings: nothing missing.")
    run_scout(tmp_path, "prevet:prior-art", prompt="Read docs/chunk-1.md and docs/chunk-2.md then report.")
    prompt = json.loads(capture.read_text())["prompt"]
    named = re.search(r'python "([^"]+research-rules-gate\.py)"', prompt)
    assert named and Path(named.group(1)) == gate and Path(named.group(1)).is_file()
    assert "docs/chunk-1.md" in prompt and "docs/chunk-2.md" in prompt
    assert "Output path:" in prompt and "last.txt" in prompt
    assert scout_gate.REFUSAL not in prompt


@pytest.mark.parametrize("ship_script", [None, False])
def test_unresolved_root_or_absent_script_gives_the_refusal_line(tmp_path, monkeypatch, ship_script) -> None:
    if ship_script is None:
        monkeypatch.setattr("coordinator_core.subagent_sandbox.plugin_root.resolve_plugin_root", lambda *a, **kw: None)
    else:
        plugin_with_gate(tmp_path, monkeypatch, ship_script=ship_script)
    capture = fake_cli(tmp_path, monkeypatch, result="Findings: nothing missing.")
    run_scout(tmp_path, "prevet:prior-art")
    prompt = json.loads(capture.read_text())["prompt"]
    assert scout_gate.REFUSAL in prompt
    assert "research-rules-gate.py\" brief" not in prompt
    assert ("plugin root unresolved" if ship_script is None else "not found under plugin root") in prompt


def test_scout_with_zero_research_fails_its_stage(tmp_path, monkeypatch) -> None:
    plugin_with_gate(tmp_path, monkeypatch)
    fake_cli(tmp_path, monkeypatch, result="Scout BLOCKED: research-rules-gate.py is missing from the repo")
    with pytest.raises(agents.AgentFailed, match="zero research"):
        run_scout(tmp_path, "prevet:prior-art")
    assert not (tmp_path / "prevet_prior-art" / "result.json").exists()


def test_scout_with_real_research_still_succeeds(tmp_path, monkeypatch) -> None:
    plugin_with_gate(tmp_path, monkeypatch)
    fake_cli(tmp_path, monkeypatch, result="Prior art: three hits, none blocking.")
    assert run_scout(tmp_path, "prevet:prior-art") == "Prior art: three hits, none blocking."


def test_two_scouts_receipts_each_carry_their_own_label(tmp_path, monkeypatch) -> None:
    plugin_with_gate(tmp_path, monkeypatch)
    capture = fake_cli(tmp_path, monkeypatch, result="Findings: ok.")
    prompts = {}
    for label in ("prevet:prior-art", "research:scout-b"):
        run_scout(tmp_path, label, run_id=RUN_ID, on_spawn=lambda pid: None)
        prompts[label] = json.loads(capture.read_text())["prompt"]
    for label, prompt in prompts.items():
        assert f'\\"stage_id\\":\\"{label}\\"' in prompt or f'"stage_id":"{label}"' in prompt
    for label in prompts:
        receipt = engine_identity.read_latest(tmp_path, RUN_ID, label)["receipt"]
        assert receipt and receipt["stage_id"] == label
    whole = engine_identity.read_latest(tmp_path, RUN_ID)
    assert whole["count"] == 2 and whole["receipt"]["stage_id"] == "research:scout-b"
