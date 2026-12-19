"""The plain op CLI writes a refusal reply as a brief and keeps the full reply in a record file."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.invoke import __main__ as cli
from coordinator_core.ops import refusal_brief


@pytest.fixture(autouse=True)
def _no_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    import coordinator_core.lifecycle as lifecycle

    def boom(cwd):
        raise RuntimeError("no repo")

    monkeypatch.setattr(lifecycle, "find_repo_root", boom)


def test_pre_run_refusal_is_briefed_and_full_reply_persisted(tmp_path: Path) -> None:
    reply = {"refused": "bad-request", "reason": "ask is required\n" + "detail " * 600,
             "error": "ask is required", "next_action": "Pass ask. Then retry."}
    stdout = json.dumps(reply)
    out = cli._project_refusal_stdout(stdout, ["engine_ask.submit", "{}"], str(tmp_path))
    brief = json.loads(out)
    assert set(brief) == {"refused", "fact", "next", "record"}
    assert refusal_brief.size(brief) < refusal_brief.CEILING_BYTES
    assert brief["record"] == ".coordinator-local/invoke-replies/refusal-engine_ask.submit.json"
    assert json.loads((tmp_path / brief["record"]).read_text(encoding="utf-8")) == reply


def test_run_scoped_refusal_writes_into_the_run_record_dir(tmp_path: Path) -> None:
    run_id = "warp-2026-12-11-6ee31a-10-bloat-engine-refusal-payloads-20261211T163822-26d260"
    reply = {"refused": "ledger-unmet", "reason": "r" * 3000, "run_id": run_id}
    out = cli._project_refusal_stdout(json.dumps(reply), ["dispatch.terminal_commit"], str(tmp_path))
    brief = json.loads(out)
    assert brief["record"] == f"state/warp/{run_id}/refusal-dispatch.terminal_commit.json"
    assert refusal_brief.size(brief) <= refusal_brief.CEILING_BYTES
    assert (tmp_path / brief["record"]).is_file()


@pytest.mark.parametrize("stdout", [
    "not json at all",
    json.dumps({"ok": True, "refused": ["a", "b"]}),
    json.dumps([1, 2]),
])
def test_non_refusal_and_unparseable_stdout_pass_through(stdout: str, tmp_path: Path) -> None:
    assert cli._project_refusal_stdout(stdout, ["op"], str(tmp_path)) == stdout
    assert not (tmp_path / ".coordinator-local").exists()


def test_enveloped_refusal_is_projected_and_full_envelope_persisted(tmp_path: Path) -> None:
    reply = {"refused": "bad-request", "reason": "session_id is required " * 100}
    stdout = json.dumps({"jsonrpc": "2.0", "id": 1, "result": reply})
    brief = json.loads(cli._project_refusal_stdout(stdout, ["engine_ask.submit", "{}"], str(tmp_path)))
    assert set(brief) == {"refused", "fact", "next", "record"}
    assert refusal_brief.size(brief) < refusal_brief.CEILING_BYTES
    assert (tmp_path / brief["record"]).read_text(encoding="utf-8") == stdout


def test_enveloped_non_refusal_passes_through(tmp_path: Path) -> None:
    stdout = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"ok": True, "refused": ["a"]}})
    assert cli._project_refusal_stdout(stdout, ["op"], str(tmp_path)) == stdout


def _run_main(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, argv: list, stdout: str) -> str:
    seen: list = []

    def fake(a, cwd, **kw):
        seen.append(list(a))
        return stdout, "", 0

    monkeypatch.setattr(cli, "_dispatch_argv", fake)
    monkeypatch.setattr(cli.os, "_exit", lambda code: None)
    monkeypatch.setattr(cli.sys, "argv", ["coordinator-invoke", *argv])
    cli.main()
    assert "--full-reply" not in seen[0]
    return capsys.readouterr().out


def test_main_projects_a_refusal_by_default(monkeypatch, capsys, tmp_path) -> None:
    monkeypatch.chdir(tmp_path)
    stdout = json.dumps({"refused": "bad-request", "reason": "x" * 3000})
    out = _run_main(monkeypatch, capsys, ["engine_ask.submit", "{}"], stdout)
    assert set(json.loads(out)) == {"refused", "fact", "next", "record"}
    assert len(out.encode()) < refusal_brief.CEILING_BYTES


def test_main_full_reply_flag_passes_a_refusal_through_byte_identical(monkeypatch, capsys, tmp_path) -> None:
    monkeypatch.chdir(tmp_path)
    stdout = json.dumps({"refused": "bad-request", "reason": "x" * 3000})
    out = _run_main(monkeypatch, capsys, ["engine_ask.submit", "{}", "--full-reply"], stdout)
    assert out == stdout


def test_fact_less_refusal_writes_no_record_and_names_the_op(tmp_path: Path) -> None:
    out = cli._project_refusal_stdout(json.dumps({"halted": "refusal"}), ["dispatch.land_run", "{}"], str(tmp_path))
    brief = json.loads(out)
    assert brief == {
        "refused": "refusal-fact-missing",
        "fact": "dispatch.land_run replied refusal with no fact; record not written",
        "next": "fix the op's reply to carry fact",
        "record": None,
    }
    assert not (tmp_path / ".coordinator-local").exists()


def test_reply_with_a_fact_key_is_written_and_projected(tmp_path: Path) -> None:
    reply = {"refused": "parked", "fact": "writes overlap live run X", "next": {"none": "wait"}}
    brief = json.loads(cli._project_refusal_stdout(json.dumps(reply), ["dispatch.land_run", "{}"], str(tmp_path)))
    assert brief["fact"] == "writes overlap live run X" and brief["next"] == "none: wait"
    assert json.loads((tmp_path / brief["record"]).read_text(encoding="utf-8")) == reply
