"""plan.reapprove_reviewed_body: rebinds approved_body_sha only against a pin that
plan.readiness_verdict recorded for an approving review over exactly the live body bytes.

Fixtures are isolated tmp_path git repos; review sidecars are untracked, as in production.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core import ipc
from coordinator_core.testing import git_setup
from coordinator_core.frontmatter.primitives import (
    APPROVED_BODY_CHANGED,
    APPROVED_BODY_OK,
    approval_body_sha,
    check_approved_body,
    stamp_approved_body_sha,
)
from coordinator_core.ops import plan_reapprove_reviewed_body as mod
from coordinator_core.ops import plan_readiness_verdict
from coordinator_core.ops.dispatch_emit.op import _refuse_unapproved_body
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

REL = "docs/plans/2026-12-09-fixture.md"
SIDECAR = "scratch/review-patrik.md"
OP_KEY = "plan.reapprove_reviewed_body"
PINS = ".coordinator-local/plan-review-pins.jsonl"
WITNESS = "state/plan-approval-rebinds.jsonl"

_BODY = "\n# Fixture\n\nProse that review approved.\n"


def _git(root: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, **no_console_creationflags()
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "docs" / "plans").mkdir(parents=True)
    (tmp_path / REL).write_text(
        stamp_approved_body_sha(f"---\ntitle: t\nstatus: approved\nanchor_premises: []\n---{_BODY}"), encoding="utf-8"
    )
    _git(tmp_path, "add", REL)
    _git(tmp_path, "commit", "-q", "-m", "approve")
    return tmp_path


def _edit(repo: Path, extra: str = "Review-applied edit.\n") -> None:
    path = repo / REL
    path.write_text(path.read_text(encoding="utf-8") + extra, encoding="utf-8")


_RECEIPT = (
    "review_receipt:\n  session_id: s1\n  agent_id: a1\n  agent_type: coordinator:code-reviewer\n"
    "  stamped_at: '2026-12-09T00:00:00Z'\n"
)


def _sidecar(repo: Path, fm: str = "", receipt: str = _RECEIPT) -> None:
    (repo / SIDECAR).parent.mkdir(parents=True, exist_ok=True)
    (repo / SIDECAR).write_text(f"---\nagent_type: reviewer\n{receipt}{fm}---\n# R\n", encoding="utf-8")


def _verdict(repo: Path, verdict: str = "APPROVED", ledger: str = SIDECAR) -> dict:
    """A ``ready`` readiness verdict over the live plan text: the prep gate is a PREPPED pass."""
    reviews = [{"reviewer": "patrik", "verdict": verdict, "ledger": ledger}]
    real = plan_readiness_verdict.prep_gate_with_text

    def _prepped(raw_plan, repo_root):
        gate, text = real(raw_plan, repo_root)
        return {**gate, "verdict": "PREPPED", "withheld_rows": [], "classes": {}, "message": ""}, text

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(plan_readiness_verdict, "prep_gate_with_text", _prepped)
        return plan_readiness_verdict._handler({"plan": REL, "reviews": reviews}, repo)


def _call(repo: Path, sidecar=None) -> dict:
    params = {"plan": REL}
    if sidecar is not None:
        params["review_sidecar"] = sidecar
    return mod._handler(params, repo)


def _bytes(repo: Path) -> tuple:
    return tuple(
        (repo / p).read_bytes() if (repo / p).exists() else None for p in (REL, PINS, WITNESS)
    )


def _witness_rows(repo: Path) -> list:
    path = repo / WITNESS
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def test_op_resolves_through_the_real_dispatch_path():
    assert callable(ipc._REGISTRY.get(OP_KEY) or ipc._lazy_import_and_lookup(OP_KEY))


def test_approved_review_rebinds_with_a_witness_and_emit_accepts(repo):
    _edit(repo)
    old = (repo / REL).read_text(encoding="utf-8")
    assert check_approved_body(old)[0] == APPROVED_BODY_CHANGED
    _sidecar(repo)
    _verdict(repo)
    pins = [json.loads(x) for x in (repo / PINS).read_text(encoding="utf-8").splitlines()]
    assert len(pins) == 1 and pins[0]["body_sha"] == approval_body_sha(old)
    assert pins[0]["review_sidecar"] == SIDECAR

    reply = _call(repo)

    assert reply["outcome"] == "rebound"
    new = (repo / REL).read_text(encoding="utf-8")
    assert check_approved_body(new)[0] == APPROVED_BODY_OK
    assert reply["approved_body_sha_after"] == approval_body_sha(new)
    row = _witness_rows(repo)[0]
    assert row["old_sha"] == reply["approved_body_sha_before"]
    assert row["new_sha"] == reply["approved_body_sha_after"]
    assert row["review_sidecar"] == SIDECAR and reply["witness_row"] == row
    _refuse_unapproved_body(str(repo / REL))


def test_body_edited_after_the_pin_is_refused_and_nothing_changes(repo):
    _edit(repo)
    _sidecar(repo)
    _verdict(repo)
    _edit(repo, "Edited after the review.\n")
    before = _bytes(repo)

    reply = _call(repo)

    assert reply["outcome"] == "refused" and "changed after" in reply["message"]
    assert _bytes(repo) == before


def test_no_pin_is_refused(repo):
    _edit(repo)
    before = _bytes(repo)
    reply = _call(repo)
    assert reply["outcome"] == "refused" and "no approving review pin" in reply["message"]
    assert _bytes(repo) == before


def test_non_approving_verdict_writes_no_pin_and_refuses(repo):
    _edit(repo)
    _sidecar(repo)
    _verdict(repo, "BLOCKED")
    assert not (repo / PINS).exists()
    assert _call(repo)["outcome"] == "refused"
    assert check_approved_body((repo / REL).read_text(encoding="utf-8"))[0] == APPROVED_BODY_CHANGED


def test_pin_naming_a_missing_sidecar_is_never_written(repo):
    _edit(repo)
    _verdict(repo, ledger="scratch/absent.md")
    assert not (repo / PINS).exists()
    assert _call(repo)["outcome"] == "refused"


def test_pin_whose_sidecar_was_deleted_is_refused(repo):
    _edit(repo)
    _sidecar(repo)
    _verdict(repo)
    (repo / SIDECAR).unlink()
    before = _bytes(repo)
    reply = _call(repo)
    assert reply["outcome"] == "refused" and "no longer exists" in reply["message"]
    assert _bytes(repo) == before


def test_sidecar_outside_the_worktree_is_never_pinned_nor_honoured(repo, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside") / "r.md"
    outside.write_text(f"---\nagent_type: reviewer\n{_RECEIPT}---\n# R\n", encoding="utf-8")
    _edit(repo)
    _verdict(repo, ledger=str(outside))
    assert not (repo / PINS).exists()
    pin = {"plan": REL, "review_sidecar": outside.as_posix(), "reviewer": "p", "verdict": "APPROVED",
           "body_sha": approval_body_sha((repo / REL).read_text(encoding="utf-8")), "at": "t"}
    (repo / PINS).parent.mkdir(parents=True, exist_ok=True)
    (repo / PINS).write_text(json.dumps(pin) + "\n", encoding="utf-8")
    reply = _call(repo)
    assert reply["outcome"] == "refused" and "outside the worktree" in reply["message"]


def test_sidecar_reviewed_body_sha_mismatch_is_refused(repo):
    _edit(repo)
    _sidecar(repo, f"reviewed_body_sha: {'a' * 40}\n")
    _verdict(repo)
    before = _bytes(repo)
    reply = _call(repo)
    assert reply["outcome"] == "refused" and "reviewed_body_sha" in reply["message"]
    assert _bytes(repo) == before


def test_sidecar_reviewed_body_sha_match_rebinds(repo):
    _edit(repo)
    live = approval_body_sha((repo / REL).read_text(encoding="utf-8"))
    _sidecar(repo, f"reviewed_body_sha: {live}\n")
    _verdict(repo)
    assert _call(repo)["outcome"] == "rebound"


def test_review_sidecar_param_selects_the_pin(repo):
    _edit(repo)
    _sidecar(repo)
    _verdict(repo)
    assert _call(repo, "scratch/other.md")["outcome"] == "refused"
    assert _call(repo, SIDECAR)["outcome"] == "rebound"


def test_executing_plan_is_refused_toward_restamp(repo):
    path = repo / REL
    path.write_text(path.read_text(encoding="utf-8").replace("status: approved", "status: executing"), encoding="utf-8")
    _edit(repo)
    _sidecar(repo)
    _verdict(repo)
    before = _bytes(repo)
    reply = _call(repo)
    assert reply["outcome"] == "refused" and "review-exec-auth-stamp" in reply["message"]
    assert _bytes(repo) == before


def test_second_call_is_already_ok(repo):
    _edit(repo)
    _sidecar(repo)
    _verdict(repo)
    assert _call(repo)["outcome"] == "rebound"
    before = _bytes(repo)
    assert _call(repo)["outcome"] == "already-ok"
    assert _bytes(repo) == before
    assert len(_witness_rows(repo)) == 1


def test_unknown_param_and_missing_plan_are_errors(repo):
    with pytest.raises(ValueError):
        mod._handler({"plan": REL, "force": True}, repo)
    with pytest.raises(ValueError):
        mod._handler({"plan": "docs/plans/absent.md"}, repo)


def test_a_not_ready_verdict_records_no_pin(repo):
    _edit(repo)
    _sidecar(repo)
    reviews = [{"reviewer": "patrik", "verdict": "APPROVED", "ledger": SIDECAR}]
    reply = plan_readiness_verdict._handler({"plan": REL, "reviews": reviews}, repo)
    assert reply["verdict"] != "ready"
    assert not (repo / PINS).exists()


def test_only_the_last_approving_review_is_pinned(repo):
    _edit(repo)
    _sidecar(repo)
    (repo / "sc2.md").write_text("---\nagent_type: reviewer\n---\n", encoding="utf-8")
    reviews = [
        {"reviewer": "early", "verdict": "APPROVED", "ledger": "sc2.md"},
        {"reviewer": "last", "verdict": "APPROVED", "ledger": SIDECAR},
    ]
    real = plan_readiness_verdict.prep_gate_with_text

    def _prepped(raw_plan, repo_root):
        gate, text = real(raw_plan, repo_root)
        return {**gate, "verdict": "PREPPED", "withheld_rows": [], "classes": {}, "message": ""}, text

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(plan_readiness_verdict, "prep_gate_with_text", _prepped)
        plan_readiness_verdict._handler({"plan": REL, "reviews": reviews}, repo)
    rows = [json.loads(line) for line in (repo / PINS).read_text(encoding="utf-8").splitlines()]
    assert [r["reviewer"] for r in rows] == ["last"]


def test_a_failed_plan_write_leaves_the_plan_and_no_witness_row(repo, monkeypatch):
    _edit(repo)
    _sidecar(repo)
    _verdict(repo)
    real = mod.locked_rmw

    def _fail_after_mutate(target, mutate, **kw):
        mutate(Path(target).read_text(encoding="utf-8"))
        raise OSError("disk full")

    monkeypatch.setattr(mod, "locked_rmw", _fail_after_mutate)
    plan_before = (repo / REL).read_bytes()
    with pytest.raises(OSError):
        _call(repo)
    assert (repo / REL).read_bytes() == plan_before
    assert _witness_rows(repo) == []
    monkeypatch.setattr(mod, "locked_rmw", real)


@pytest.mark.parametrize(
    "receipt",
    ["", "review_receipt:\n  session_id: s1\n", "review_receipt:\n  agent_type: ''\n", "review_receipt: yes\n"],
)
def test_sidecar_without_a_receipted_agent_type_is_refused(repo, receipt):
    _edit(repo)
    _sidecar(repo, receipt=receipt)
    _verdict(repo)
    before = _bytes(repo)
    reply = _call(repo)
    assert reply["outcome"] == "refused" and "review_receipt" in reply["message"]
    assert _bytes(repo) == before
    assert _witness_rows(repo) == []


def test_sidecar_status_blocked_contradicting_an_approving_pin_is_refused(repo):
    _edit(repo)
    _sidecar(repo, fm="status: BLOCKED\n")
    _verdict(repo)
    before = _bytes(repo)
    reply = _call(repo)
    assert reply["outcome"] == "refused" and "contradicting" in reply["message"]
    assert _bytes(repo) == before
    assert _witness_rows(repo) == []


def test_a_failed_witness_append_rolls_the_rebind_back(repo, monkeypatch):
    _edit(repo)
    _sidecar(repo)
    _verdict(repo)
    before = _bytes(repo)

    def _boom(sink, row):
        raise OSError("ledger unwritable")

    monkeypatch.setattr(mod, "_append", _boom)
    reply = _call(repo)
    assert reply["outcome"] == "refused" and "witness" in reply["message"]
    assert reply["witness_row"] is None
    assert _bytes(repo) == before
    assert _witness_rows(repo) == []


def test_sidecar_status_approved_still_rebinds(repo):
    _edit(repo)
    _sidecar(repo, fm="status: APPROVED\n")
    _verdict(repo)
    assert _call(repo)["outcome"] == "rebound"
