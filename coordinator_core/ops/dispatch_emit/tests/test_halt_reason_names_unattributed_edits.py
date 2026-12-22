"""A halt after review.prep names, in halted.json's reason, the files prep could not attribute."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops import review_prep as rp
from coordinator_core.ops.dispatch_emit import land_run
from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM, record_dir
from coordinator_core.ops.tests import test_review_prep_shell_edit_named as shell

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

SESSION = "11111111-2222-3333-4444-555555555555"
REVIEW_BLOCKED = {"halted": "review_blocked", "reason": "reviewer found R2 without a hunk"}
REFUSAL = {"halted": "refusal", "reason": "estimate L needs a PM touchpoint"}


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    shell._init(root)
    shell._isolate(monkeypatch, tmp_path / "claude")
    monkeypatch.setattr(shell, "SESSION", SESSION)
    return root


def _prep(repo: Path) -> dict:
    shell._build(repo, {shell.EXEC: [shell.PY_HEREDOC]})
    reply = rp._handler(shell._params(repo), repo)
    assert reply["unattributed_edits"], reply
    return reply


def _halt_reason(repo: Path, halted: dict) -> str:
    (repo / "run.mjs").write_text("// script\n", encoding="utf-8")
    params = {
        "script_path": "run.mjs", "run_id": shell.RUN, "session_id": SESSION,
        "run_base_sha": shell._params(repo)["base"], HALTED_RECORD_PARAM: dict(halted),
    }
    out = land_run._handler(params, repo)
    marker = record_dir(repo, shell.RUN) / "halted.json"
    assert marker.is_file(), out
    return json.loads(marker.read_text(encoding="utf-8"))["reason"]


@pytest.mark.parametrize("halted", [REVIEW_BLOCKED, REFUSAL], ids=["review-blocked", "refusal"])
def test_the_halt_reason_adds_each_file_and_its_hunk_lines(repo: Path, halted: dict) -> None:
    reply = _prep(repo)

    reason = _halt_reason(repo, halted)

    assert reason.startswith(halted["reason"]), reason
    for entry in reply["unattributed_edits"]:
        assert f"{entry['path']} lines {', '.join(h['lines'] for h in entry['hunks'])}" in reason, reason


def test_a_run_with_no_stored_prep_keeps_its_reason(repo: Path) -> None:
    shell._declare(repo, shell.HOOK)

    assert _halt_reason(repo, REFUSAL) == REFUSAL["reason"]


def test_a_prep_with_no_unattributed_edit_keeps_the_reason(repo: Path) -> None:
    shell._put(repo, shell.OTHER, shell.OTHER_TREE)
    shell._declare(repo, shell.OTHER)
    reply = rp._handler(shell._params(repo), repo)
    assert reply["sidecar_path"] and "unattributed_edits" not in reply, reply

    assert _halt_reason(repo, REFUSAL) == REFUSAL["reason"]


def test_an_unreadable_prep_record_does_not_stop_the_halt(repo: Path) -> None:
    reply = _prep(repo)
    (repo / reply["sidecar_path"]).write_bytes(b"\xff\xfe not a record")

    assert _halt_reason(repo, REVIEW_BLOCKED) == REVIEW_BLOCKED["reason"]
