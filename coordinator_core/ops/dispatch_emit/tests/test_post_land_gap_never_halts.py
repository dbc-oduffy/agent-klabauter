"""A ledger resume whose blocking row's only remaining gap is an EM post-land step lands and opens an owed item; any other unclosed gap still halts."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import land_run as lr
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import owed_leg_queue
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import terminal_commit_ledger
from coordinator_core.ops.dispatch_emit.ask_contract import HALT_GAP_UNCLOSED_REASON, RECORD_DIR_ROOT
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

RUN = "ask-20261201T000000-abc123"
HALTED = "ask-20261201T000100-638410"
REL = "state/sizings/2026-12-01-resume.yaml"
POST_LAND = "Live proof of the selector refusal on the installed build after the Mini roll (EM post-land step)"
OTHER = "verify-stage prompts do not carry the corpus-probe clause"


def _git(root, *a):
    return git_setup.run(
        ["git", *a], cwd=str(root), check=True, capture_output=True, text=True, **no_console_creationflags()
    ).stdout.strip()


def _verdict(status: str = "met"):
    return {"items": [{"id": "R1", "status": status, "wired": True, "evidence": "prod.py changed"}]}


def _resume(halt, *lines):
    return {"run_id": HALTED, "halt_sha": halt, "blocking": ["R1"], "remaining": {"R1": {"remaining": list(lines), "evidence": "e"}}}


@pytest.fixture
def run(tmp_path: Path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@t.example")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    doc = {
        "schema": "sizing-object", "intent": "x", "estimate": {"tshirt": "S", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "deliver the owed work"}],
    }
    (tmp_path / REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    (tmp_path / "prod.py").write_text("x = 1\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "halt")
    halt = _git(tmp_path, "rev-parse", "HEAD")
    rl.start(tmp_path, RUN)
    rl.bind(tmp_path, RUN, REL)
    run_dir = tmp_path / RECORD_DIR_ROOT / RUN
    manifest = run_dir / "manifest.json"
    manifest.write_text(json.dumps({"rows": [{"id": "C1", "writes": ["prod.py"]}]}), encoding="utf-8")
    (tmp_path / "prod.py").write_text("x = 2\n", encoding="utf-8")
    return tmp_path, run_dir, manifest, halt


def _gate(run, verdict, resume):
    root, run_dir, mpath, _ = run
    return terminal_commit_ledger._ledger_gate(root, run_dir, verdict, mpath, resume_ledger=resume)[0]


def test_pure_post_land_line_is_discharged_and_other_line_still_fails() -> None:
    gaps = {"R1": {"remaining": [POST_LAND]}}
    assert lr._unclosed_halt_gaps(_resume("x", POST_LAND), _verdict(), gaps) == []
    assert lr._unclosed_halt_gaps(_resume("x", POST_LAND), _verdict("post_commit"), gaps) == []
    mixed = {"R1": {"remaining": [POST_LAND, OTHER]}}
    out = lr._unclosed_halt_gaps(_resume("x"), _verdict(), mixed)
    assert out == [{"id": "R1", "reason": f"{HALT_GAP_UNCLOSED_REASON}: {OTHER}"}]


def test_commit_leg_lands_a_post_land_only_row_and_opens_an_owed_item(run) -> None:
    assert _gate(run, _verdict(), _resume(run[3], POST_LAND)) is None
    owed = owed_leg_queue.open_owed_legs(run[0])
    assert [(o["id"], o["reason"], o["detail"]) for o in owed] == [("R1-post-land-1", "post-land-gap", POST_LAND)]
    assert owed[0]["run_id"] == RUN


def test_commit_leg_still_refuses_a_non_post_land_gap_and_opens_nothing(run) -> None:
    refusal = _gate(run, _verdict(), _resume(run[3], OTHER))
    assert refusal["refused"] == "ledger-unmet"
    assert refusal["ledger_failures"] == [{"id": "R1", "reason": f"{HALT_GAP_UNCLOSED_REASON}: {OTHER}"}]
    assert owed_leg_queue.open_owed_legs(run[0]) == []
    mixed = _gate(run, _verdict(), _resume(run[3], POST_LAND, OTHER))
    assert mixed["refused"] == "ledger-unmet"
    assert owed_leg_queue.open_owed_legs(run[0]) == []


IN_REPO_POST_LAND = "add a post-land hook to terminal_commit.py"


def test_an_in_repo_line_that_only_mentions_post_land_is_not_discharged() -> None:
    gaps = {"R1": {"remaining": [IN_REPO_POST_LAND]}}
    out = lr._unclosed_halt_gaps(_resume("x", IN_REPO_POST_LAND), _verdict(), gaps)
    assert out == [{"id": "R1", "reason": f"{HALT_GAP_UNCLOSED_REASON}: {IN_REPO_POST_LAND}"}]


def test_a_second_gate_pass_leaves_one_owed_item_per_gap(run) -> None:
    resume = _resume(run[3], POST_LAND)
    assert _gate(run, _verdict(), resume) is None
    assert _gate(run, _verdict(), resume) is None
    assert [o["id"] for o in owed_leg_queue.open_owed_legs(run[0])] == ["R1-post-land-1"]


def _published_verdict():
    return {"items": [{"id": "R1", "status": "not_met", "wired": True, "evidence": "needs the published engine",
                       "remaining": ["published_check"]}]}


def test_published_check_lands_without_a_resume_ledger_and_is_owed(run) -> None:
    assert _gate(run, _published_verdict(), None) is None
    owed = owed_leg_queue.open_owed_legs(run[0])
    assert [(o["id"], o["reason"], o["detail"]) for o in owed] == [
        ("R1-published-check", "published-entry-check", "needs the published engine")
    ]
    assert (run[0] / "state" / "owed-legs" / f"{RUN}--R1-published-check.yaml").is_file()


def test_published_check_lands_with_a_resume_ledger_and_is_owed(run) -> None:
    assert _gate(run, _published_verdict(), _resume(run[3])) is None
    owed = owed_leg_queue.open_owed_legs(run[0])
    assert [o["id"] for o in owed] == ["R1-published-check"]
    assert owed[0]["reason"] == "published-entry-check"


def test_a_second_gate_pass_leaves_one_owed_published_check(run) -> None:
    assert _gate(run, _published_verdict(), None) is None
    assert _gate(run, _published_verdict(), None) is None
    assert [o["id"] for o in owed_leg_queue.open_owed_legs(run[0])] == ["R1-published-check"]


def test_a_failed_published_check_write_is_named_on_stderr(run, monkeypatch, capsys) -> None:
    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(owed_leg_queue, "write_owed_legs", boom)
    assert lr.record_published_checks(run[0], RUN, "", _published_verdict()) == []
    assert "disk full" in capsys.readouterr().err


def test_a_met_item_without_the_act_opens_no_published_check(run) -> None:
    assert _gate(run, _verdict(), None) is None
    assert owed_leg_queue.open_owed_legs(run[0]) == []
