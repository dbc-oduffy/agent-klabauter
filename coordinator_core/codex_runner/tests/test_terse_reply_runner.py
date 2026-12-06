"""Codex worker and persona runs hand the EM a terse reply; the full stdout lands in the sidecar."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.codex_runner import output, persona, worker
from coordinator_core.subagent_sandbox import terse_reply as tr

LONG = "STATUS ok\n" + ("finding detail line\n" * 200)


def _req(tmp_path: Path, **assignment) -> SimpleNamespace:
    task = tmp_path / "task.txt"
    task.write_text("Do the assigned work.", encoding="utf-8")
    persona_file = tmp_path / "persona.md"
    persona_file.write_text("---\nname: r\nmodel: opus\n---\nRole.", encoding="utf-8")
    return SimpleNamespace(repo_root=str(tmp_path), task_file=str(task), assignment=assignment,
                           persona=str(persona_file), tier_map=str(tmp_path / "map.json"), provider="openai")


@pytest.fixture
def shaping_on(monkeypatch):
    monkeypatch.setattr(tr, "SHAPING_ENABLED", True)


def test_reply_for_em_advisory_mode_logs_and_returns_full_text(tmp_path: Path, caplog) -> None:
    assert tr.SHAPING_ENABLED is False
    with caplog.at_level("WARNING"):
        reply = output.reply_for_em(LONG, tmp_path)
    sidecar = tmp_path / "report.md"
    assert reply == LONG
    assert LONG in sidecar.read_text(encoding="utf-8")
    assert f"in your sidecar at {sidecar}" in caplog.text
    assert "opinions and feedback" in caplog.text and "easy to share and act on" in caplog.text


def test_reply_for_em_inline_body_under_budget_is_advised(tmp_path: Path, caplog) -> None:
    body = "DONE\n## Findings\nx\n"
    with caplog.at_level("WARNING"):
        assert output.reply_for_em(body, tmp_path) == body
    assert "sidecar" in caplog.text


def test_reply_for_em_long_text_is_terse_and_sidecar_holds_full(tmp_path: Path, shaping_on) -> None:
    reply = output.reply_for_em(LONG, tmp_path)
    sidecar = tmp_path / "report.md"
    assert reply == tr.compose_terse_reply("STATUS ok", str(sidecar), True)
    assert len(reply) < tr.TERSE_REPLY_MAX_CHARS
    assert LONG in sidecar.read_text(encoding="utf-8")


def test_reply_for_em_short_text_passes_through_and_is_persisted(tmp_path: Path, shaping_on, caplog) -> None:
    assert output.reply_for_em("DONE", tmp_path) == "DONE"
    assert "sidecar" not in caplog.text
    assert "DONE" in (tmp_path / "report.md").read_text(encoding="utf-8")


def test_reply_for_em_appends_to_existing_sidecar(tmp_path: Path, shaping_on) -> None:
    sidecar = tmp_path / "s.md"
    sidecar.write_text("verdict: Ready\n", encoding="utf-8")
    reply = output.reply_for_em(LONG, tmp_path, sidecar)
    assert "sidecar verdict: blank" not in reply
    body = sidecar.read_text(encoding="utf-8")
    assert body.startswith("verdict: Ready") and "## Run Report" in body and LONG in body


def test_worker_run_returns_terse_output_and_brief_carries_invite(tmp_path: Path, monkeypatch, shaping_on) -> None:
    seen = {}

    def fake_launch(repo, task, assignment, *, stdout=None, on_spawn=None, **kw) -> int:
        seen["task"] = task
        stdout.write(LONG)
        return 0

    monkeypatch.setattr(worker, "launch", fake_launch)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    result = worker.run(_req(tmp_path), run_dir, lambda pid: None)
    sidecar = run_dir / "report.md"
    assert result.output == tr.compose_terse_reply("STATUS ok", str(sidecar), True)
    assert LONG in sidecar.read_text(encoding="utf-8")
    assert tr.SIDECAR_INVITE_TEXT in seen["task"] and f"Sidecar: {sidecar}" in seen["task"]


def test_worker_run_uses_caller_issued_sidecar(tmp_path: Path, monkeypatch, shaping_on) -> None:
    monkeypatch.setattr(worker, "launch", lambda *a, stdout=None, **kw: stdout.write(LONG) and 0)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    named = tmp_path / "agent-sidecar.md"
    result = worker.run(_req(tmp_path, sidecar_path=str(named)), run_dir, lambda pid: None)
    assert f"Sidecar: {named}" in result.output
    assert LONG in named.read_text(encoding="utf-8")
    assert not (run_dir / "report.md").exists()


def test_persona_run_returns_terse_output_and_brief_carries_invite(tmp_path: Path, monkeypatch, shaping_on) -> None:
    seen = {}
    monkeypatch.setattr(persona, "resolve", lambda *a: SimpleNamespace(argv=["x"]))
    monkeypatch.setattr(persona, "persona_prompt", lambda path, task, tier: seen.setdefault("task", task))

    def fake_supervise(repo, prompt, assignment, argv, *, stdout=None, **kw) -> int:
        stdout.write(LONG)
        return 0

    monkeypatch.setattr(persona, "supervise", fake_supervise)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    result = persona.run(_req(tmp_path), run_dir, lambda pid: None)
    sidecar = run_dir / "report.md"
    assert result.output == tr.compose_terse_reply("STATUS ok", str(sidecar), True)
    assert LONG in sidecar.read_text(encoding="utf-8")
    assert tr.SIDECAR_INVITE_TEXT in seen["task"]


def test_reply_for_em_shaped_reply_keeps_structured_fields(tmp_path: Path, shaping_on) -> None:
    text = LONG + "revise_items: [{\"id\": \"N1\"}]\ngate-blocker: x\n<exit-status>DONE</exit-status>\n"
    reply = output.reply_for_em(text, tmp_path)
    assert "revise_items: [" in reply and "gate-blocker: x" in reply and "<exit-status>DONE</exit-status>" in reply
    assert "finding detail line" not in reply


def test_brief_invite_names_sidecar_for_whatever_and_wants_feedback(tmp_path: Path) -> None:
    brief = output.brief_with_invite("Do the work.", tmp_path / "s.md")
    assert "whatever you want to say" in brief
    assert "opinions and feedback" in brief and "easy to share and act on" in brief
    assert f"Sidecar: {tmp_path / 's.md'}" in brief


def test_sidecar_marker_is_the_shared_constant() -> None:
    assert output.SIDECAR_MARKER is tr.SIDECAR_MARKER
