"""Byte ceiling on the reader-facing brief of a bad-request, ledger-unmet and test_infra_failure refusal."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from coordinator_core.invoke import __main__ as cli
from coordinator_core.ops import refusal_brief
from coordinator_core.ops.dispatch_emit import halt_refire

RUN_ID = "warp-2026-12-11-6ee31a-10-bloat-engine-refusal-payloads-20261211T163822-26d260"
KEYS = {"refused", "fact", "next", "record"}


def _assert_brief(brief: dict) -> None:
    assert set(brief) == KEYS
    assert refusal_brief.size(brief) < refusal_brief.CEILING_BYTES


def test_bad_request_cli_stdout_is_under_the_ceiling(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    class _Exit(Exception):
        pass

    def fake_exit(code: int) -> None:
        raise _Exit(code)

    reply = {
        "refused": "bad-request",
        "reason": "session_id, caller are required.",
        "error": "session_id, caller are required.",
        "next_action": "Pass session_id and caller, then submit again. " + "Details follow. " * 150,
    }
    assert refusal_brief.size(reply) > 2000
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["coordinator-invoke", "engine_ask.submit", '{"ask":"x","ask_source":"relayed"}'])
    monkeypatch.setattr(cli, "_dispatch_argv", lambda *a, **k: (json.dumps(reply), "", 1))
    monkeypatch.setattr(cli.os, "_exit", fake_exit)
    with pytest.raises(_Exit):
        cli.main()
    out = capsys.readouterr().out
    brief = json.loads(out)
    _assert_brief(brief)
    assert brief["refused"] == "bad-request"
    assert brief["record"].endswith("refusal-engine_ask.submit.json")
    assert len(out.encode("utf-8")) < refusal_brief.CEILING_BYTES


def test_ledger_unmet_reply_is_under_the_ceiling() -> None:
    message = "ledger unmet: " + "; ".join(f"R{i} has no passing check ({'x' * 80})" for i in range(60))
    reply = {
        "committed": False, "sha": None, "error": message, "refused": "ledger-unmet",
        "ledger_failures": [{"id": f"R{i}", "reason": "y" * 200} for i in range(20)],
        "accountable_run": RUN_ID, "ledger_items": 20, "all_of_pm_ask": False, "awaiting_operator": [],
    }
    assert refusal_brief.size(reply) > 3000
    brief = refusal_brief.brief(reply)
    _assert_brief(brief)
    assert brief["refused"] == "ledger-unmet"
    assert brief["record"] == f"state/warp/{RUN_ID}"


def test_a_brief_that_returns_the_full_reply_fails_the_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    message = "ledger unmet: " + "; ".join(f"R{i} has no passing check ({'x' * 80})" for i in range(60))
    reply = {"refused": "ledger-unmet", "error": message, "accountable_run": RUN_ID}
    monkeypatch.setattr(refusal_brief, "brief", lambda r, record=None: r)
    with pytest.raises(AssertionError):
        _assert_brief(refusal_brief.brief(reply))


@pytest.mark.parametrize(
    "reply",
    [
        {"refused": "bad-request", "reason": "r", "next_action": "Details follow. " * 150},
        {"halted_by": {"halted": "test_infra_failure", "run_id": RUN_ID, "detail": "d" * 200,
                       "next_action": {"call": "c" * 800}}, "halt_commit": {"error": "z" * 1500}},
    ],
)
def test_a_full_reply_brief_fails_the_ceiling_for_the_other_kinds(
    monkeypatch: pytest.MonkeyPatch, reply: dict
) -> None:
    monkeypatch.setattr(refusal_brief, "brief", lambda r, record=None: r)
    with pytest.raises(AssertionError):
        _assert_brief(refusal_brief.brief(reply))


START = f'dispatch.minted_run {{"run_id":"{RUN_ID}","action":"start"}}'


@pytest.mark.parametrize(
    "reply,label",
    [
        ({"run_id": RUN_ID, "fire_error": "emit-pending: " + "x" * 600 + f"; start the run with {START}",
          "fire_state": "indeterminate", "next_action": f"Start the run with {START}.",
          "fire_args": {"k": "v" * 300}}, "fire-error"),
        ({"run_id": RUN_ID, "fire_error": "no-script: " + "y" * 300,
          "fire": {"refused": "no-script", "reason": "z" * 300}, "fire_params": {"script_path": "p" * 300},
          "next_action": f"Start the run with {START} once the refusal is resolved: " + "z" * 300 + "."}, "no-script"),
    ],
)
def test_a_fire_error_or_nested_fire_refusal_is_projected_under_the_ceiling(reply: dict, label: str) -> None:
    assert refusal_brief.size(reply) > 1000
    brief = refusal_brief.brief(reply)
    _assert_brief(brief)
    assert brief["refused"] == label and START in brief["next"]


def test_a_started_fire_without_an_error_is_not_a_refusal() -> None:
    assert refusal_brief.brief({"run_id": RUN_ID, "fire": {"fire_id": "f1", "state": "running"}, "fire_error": ""}) is None


def test_test_infra_failure_halt_is_under_the_ceiling() -> None:
    detail = "review reverify ran zero tests (collection_error): " + "ImportError " * 40
    envelope = halt_refire.refire_next_action(
        call=f"coordinator-invoke engine_ask.submit '{{\"sizing\":\"state/sizings/x.yaml\",\"run_id\":\"{RUN_ID}\"}}'",
        run_id=RUN_ID, sizing="state/sizings/2026-12/x.yaml", halted="test_infra_failure",
        input={"sizing": "state/sizings/2026-12/x.yaml", "ask_source": "relayed"}, detail=detail, host="claude",
    )
    reply = {"halted_by": {"halted": "test_infra_failure", "run_id": RUN_ID, "detail": detail, "next_action": envelope},
             "halt_commit": {"error": "z" * 1500, "committed": False}}
    assert refusal_brief.size(reply) > 1500
    brief = refusal_brief.brief(reply)
    _assert_brief(brief)
    assert brief["refused"] == "test_infra_failure"
    assert brief["record"] == f"state/warp/{RUN_ID}"
