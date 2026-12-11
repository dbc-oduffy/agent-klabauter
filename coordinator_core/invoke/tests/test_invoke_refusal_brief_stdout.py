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
