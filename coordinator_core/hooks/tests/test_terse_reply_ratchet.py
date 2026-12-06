"""Ratchet: a long subagent reply is advised on every seam, shaped only on the switch, and never blocked.

Drives the SubagentStop handler and both codex_runner modes end to end; removing the advisory or the
shaping from any seam, or unregistering the hook module, fails here.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.codex_runner import persona, worker
from coordinator_core.session_hub_path import hub_for_common
from coordinator_core.subagent_sandbox import terse_reply as tr

LONG = "STATUS ok\n## Findings\n" + "".join(f"finding detail line {i}\n" for i in range(200))
OPINION = "We want your opinions and feedback"
SHARE = "easy to share and act on"


def _assert_welcoming(text: str) -> None:
    assert OPINION in text and SHARE in text


def _stop(tmp_path: Path, sid: str, agent_id: str) -> tuple[dict, Path]:
    from coordinator_core.hooks.subagent_zero_tool_use import _handler

    hub_for_common(tmp_path / ".git").mkdir(parents=True, exist_ok=True)
    rel = f".coordinator-local/subagent-share/{sid}/report.md"
    sidecar = tmp_path / rel
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    sidecar.write_text("---\nstatus: open\n---\n\n## Run notes\n\n", encoding="utf-8")
    pointer_dir = hub_for_common(tmp_path / ".git") / ".agent-sidecars" / "report"
    pointer_dir.mkdir(parents=True, exist_ok=True)
    (pointer_dir / agent_id).write_text(rel + "\n", encoding="utf-8")

    transcript = tmp_path / "transcript.jsonl"
    content = [{"type": "text", "text": LONG}, {"type": "tool_use", "name": "Bash", "input": {}}]
    transcript.write_text(
        json.dumps({"type": "assistant", "message": {"role": "assistant", "content": content}}) + "\n"
    )
    payload = {
        "session_id": sid,
        "agent_id": agent_id,
        "agent_type": "executor",
        "agent_transcript_path": str(transcript),
        "hook_event_name": "SubagentStop",
    }
    result = asyncio.run(_handler(payload, repo_root=str(tmp_path / ".git")))
    return result, sidecar


def _advisory_rows(tmp_path: Path) -> list[dict]:
    log = tmp_path / ".coordinator-local" / "hook-friction.jsonl"
    if not log.exists():
        return []
    rows = [json.loads(ln) for ln in log.read_text(encoding="utf-8").splitlines() if ln.strip()]
    return [r for r in rows if r.get("kind") == "terse_reply_advisory"]


def test_subagent_stop_switch_off_logs_advisory_and_returns_no_decision(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(tr, "SHAPING_ENABLED", False)
    result, sidecar = _stop(tmp_path, "sess-ratchet-off", "agent-ratchet-off")
    assert result == {}
    assert "finding detail line 199" in sidecar.read_text(encoding="utf-8")
    rows = _advisory_rows(tmp_path)
    assert len(rows) == 1 and rows[0]["shaping_enabled"] is False
    _assert_welcoming(rows[0]["advisory"])
    assert rows[0]["would_be_reply"]


def test_subagent_stop_switch_on_returns_shaped_reply_never_a_decision(tmp_path, monkeypatch) -> None:
    from coordinator_core.hooks.subagent_zero_tool_use import SHAPED_REPLY_KEY

    monkeypatch.setattr(tr, "SHAPING_ENABLED", True)
    result, _ = _stop(tmp_path, "sess-ratchet-on", "agent-ratchet-on")
    assert "decision" not in result
    assert set(result) == {SHAPED_REPLY_KEY}
    reply = result[SHAPED_REPLY_KEY]
    assert "Sidecar: .coordinator-local/subagent-share/sess-ratchet-on/report.md" in reply
    assert "finding detail line 199" not in reply
    _assert_welcoming(reply)
    rows = _advisory_rows(tmp_path)
    assert len(rows) == 1 and rows[0]["shaping_enabled"] is True


def test_shaping_switch_ships_off_and_guard_texts_welcome_feedback() -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("_terse_reply_fresh", tr.__file__)
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    assert fresh.SHAPING_ENABLED is False
    for text in (fresh.SHORTENING_GUARD_TEXT, fresh.ADVISORY_TEXT):
        _assert_welcoming(text)
    assert SHARE in fresh.SIDECAR_INVITE_TEXT and "opinions and feedback" in fresh.SIDECAR_INVITE_TEXT
    assert "whatever you want to say" in fresh.SIDECAR_INVITE_TEXT
    assert "{sidecar_path}" in fresh.SHORTENING_GUARD_TEXT


def test_shaped_reply_keeps_structured_fields_and_drops_prose() -> None:
    fields = [
        "<exit-status>DONE</exit-status>",
        'revise_items: [{"id": "N1", "status": "met", "evidence": "x"}]',
        "gate-blocker: outside-footprint: a.py::t",
    ]
    reply = tr.compose_terse_reply("STATUS ok", "p/report.md", False, tr.extract_structured_fields(
        LONG + "\n".join(fields)))
    assert tr.parse_sidecar_marker(reply) == "p/report.md"
    for f in fields:
        assert f in reply
    assert "finding detail line" not in reply


def test_zero_tool_use_hook_stays_eagerly_registered() -> None:
    from coordinator_core import hooks

    assert "coordinator_core.hooks.subagent_zero_tool_use" in hooks._EAGER_HOOK_MODULES


def test_agent_postuse_hook_stays_eagerly_registered() -> None:
    from coordinator_core import hooks

    assert "coordinator_core.hooks.agent_postuse_dispatch" in hooks._EAGER_HOOK_MODULES


SIDECAR_REL = "state/subagent-share/ratchet/report-a.md"


def _postuse(tmp_path: Path, monkeypatch) -> dict:
    from coordinator_core import lifecycle
    from coordinator_core.hooks import agent_postuse_dispatch as apd
    from coordinator_core.hooks._envelope import no_advisory
    from coordinator_core.subagent_sandbox import provision_report

    async def _quiet(params, repo_root=None):
        return no_advisory()

    monkeypatch.setattr(apd, "_LEGS", (("quiet", _quiet),))
    sidecar = tmp_path / SIDECAR_REL
    sidecar.parent.mkdir(parents=True)
    sidecar.write_text("---\nverdict: \n---\n", encoding="utf-8")
    monkeypatch.setattr(lifecycle, "git_common_dir", lambda _r: tmp_path)
    monkeypatch.setattr(lifecycle, "main_worktree_root", lambda _c: tmp_path)
    monkeypatch.setattr(provision_report, "_read_sidecar_pointer", lambda *_a, **_k: SIDECAR_REL)
    payload = {
        "session_id": "ratchet",
        "tool_name": "Agent",
        "tool_input": {"subagent_type": "coordinator:executor"},
        "tool_response": {"agentId": "agent-r", "status": "completed",
                          "content": [{"type": "text", "text": LONG}]},
    }
    return asyncio.run(apd._handler(payload, str(tmp_path)))


def test_agent_postuse_switch_off_advises_without_updated_tool_output(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(tr, "SHAPING_ENABLED", False)
    result = _postuse(tmp_path, monkeypatch)
    hso = result["hookSpecificOutput"]
    assert "decision" not in result and "updatedToolOutput" not in hso
    _assert_welcoming(hso["additionalContext"])
    assert SIDECAR_REL in hso["additionalContext"]
    assert "finding detail line 199" in (tmp_path / SIDECAR_REL).read_text(encoding="utf-8")


def test_agent_postuse_switch_on_replaces_the_agent_result_never_a_decision(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(tr, "SHAPING_ENABLED", True)
    result = _postuse(tmp_path, monkeypatch)
    shaped = result["hookSpecificOutput"]["updatedToolOutput"]
    assert "decision" not in result
    assert shaped["agentId"] == "agent-r" and shaped["status"] == "completed"
    (block,) = shaped["content"]
    assert f"Sidecar: {SIDECAR_REL}" in block["text"]
    assert "finding detail line 199" not in block["text"]
    _assert_welcoming(block["text"])


def _req(tmp_path: Path) -> SimpleNamespace:
    task = tmp_path / "task.txt"
    task.write_text("Do the assigned work.", encoding="utf-8")
    persona_file = tmp_path / "persona.md"
    persona_file.write_text("---\nname: r\nmodel: opus\n---\nRole.", encoding="utf-8")
    return SimpleNamespace(repo_root=str(tmp_path), task_file=str(task), assignment={},
                           persona=str(persona_file), tier_map=str(tmp_path / "map.json"), provider="openai")


def _stub_worker(monkeypatch) -> dict:
    seen: dict = {}

    def fake_launch(repo, task, assignment, *, stdout=None, on_spawn=None, **kw) -> int:
        seen["task"] = task
        stdout.write(LONG)
        return 0

    monkeypatch.setattr(worker, "launch", fake_launch)
    return seen


def _stub_persona(monkeypatch) -> dict:
    seen: dict = {}
    monkeypatch.setattr(persona, "resolve", lambda *a: SimpleNamespace(argv=["x"]))
    monkeypatch.setattr(persona, "persona_prompt", lambda path, task, tier: seen.setdefault("task", task))

    def fake_supervise(repo, prompt, assignment, argv, *, stdout=None, **kw) -> int:
        stdout.write(LONG)
        return 0

    monkeypatch.setattr(persona, "supervise", fake_supervise)
    return seen


_MODES = [("worker", worker, _stub_worker), ("persona", persona, _stub_persona)]


@pytest.mark.parametrize("name,module,stub", _MODES, ids=[m[0] for m in _MODES])
def test_codex_mode_switch_off_logs_advisory_and_keeps_full_reply(
    name, module, stub, tmp_path, monkeypatch, caplog
) -> None:
    monkeypatch.setattr(tr, "SHAPING_ENABLED", False)
    seen = stub(monkeypatch)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    with caplog.at_level("WARNING"):
        result = module.run(_req(tmp_path), run_dir, lambda pid: None)
    sidecar = run_dir / "report.md"
    assert result.output == LONG
    assert LONG in sidecar.read_text(encoding="utf-8")
    assert f"in your sidecar at {sidecar}" in caplog.text
    _assert_welcoming(caplog.text)
    assert tr.SIDECAR_INVITE_TEXT in seen["task"] and f"Sidecar: {sidecar}" in seen["task"]


@pytest.mark.parametrize("name,module,stub", _MODES, ids=[m[0] for m in _MODES])
def test_codex_mode_switch_on_returns_terse_reply_and_sidecar_holds_full(
    name, module, stub, tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(tr, "SHAPING_ENABLED", True)
    stub(monkeypatch)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    result = module.run(_req(tmp_path), run_dir, lambda pid: None)
    sidecar = run_dir / "report.md"
    assert result.output == tr.compose_terse_reply("STATUS ok", str(sidecar), True)
    assert len(result.output) < tr.TERSE_REPLY_MAX_CHARS
    assert "finding detail line 199" not in result.output
    assert LONG in sidecar.read_text(encoding="utf-8")
