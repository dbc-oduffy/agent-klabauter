"""A brief-granted claim the ledger holds, with jgate declined, is stamped and committed.

Drives the production `apply` entry against a real git repo: `d1` writes the
ledger claim, `d2` sits behind a declined `jgate`, so the comparator reads
`ledger-only`. Pins both sides: the reconcile stamps and exits 0, while a
shape that is not ledger-only-on-a-grant keeps the halt.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

import coordinator_core.claim_state as claim_state
import coordinator_core.pickup_assemble.apply as pa_apply
from coordinator_core.claim_state import compare_claim_state
from coordinator_core.pickup_assemble.tests._git_harness import git, init_repo

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_SID = "sid-ledger-only"
_H_REL = "state/handoffs/h1.md"


@pytest.fixture(autouse=True)
def _isolated_session(monkeypatch):
    for key in ("COORDINATOR_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(pa_apply._liveness, "session_live", lambda sid, cwd=None: False)
    monkeypatch.setattr(claim_state, "cs_claim_holder_live", lambda claim_dir: True)


@pytest.fixture()
def repo(tmp_path) -> Path:
    root = tmp_path / "repo"
    init_repo(root)
    handoff = root / _H_REL
    handoff.parent.mkdir(parents=True)
    handoff.write_text(
        '---\ntitle: "Handoff"\ncreated: 2026-01-01\nbranch: work/test/2026-01-01\n'
        'status: open\npredecessor: "none"\ndeployment_state: active\n---\n\n# Handoff\n',
        encoding="utf-8",
    )
    git(root, "add", _H_REL)
    git(root, "commit", "-m", "handoff")
    return root


def _gate_d2_behind_jgate(monkeypatch):
    real = pa_apply._execute_directives

    def _gated(directives, judgment_points, root, **kw):
        gated = [{**d, "depends_on": "jgate"} if d["id"] == "d2" else d for d in directives]
        jgate = {
            "id": "jgate",
            "dispositions": [
                {"value": "cleared", "resolves": ["d2"]},
                {"value": "not-cleared", "resolves": []},
            ],
        }
        return real(gated, [*judgment_points, jgate], root, **kw)

    monkeypatch.setattr(pa_apply, "_execute_directives", _gated)


def test_ledger_only_claim_on_a_granted_brief_is_stamped_and_committed(repo, monkeypatch):
    _gate_d2_behind_jgate(monkeypatch)

    exit_code, report = pa_apply.apply(
        _H_REL, session_id=_SID, repo_root=repo, decisions={"jgate": "not-cleared"}
    )

    assert exit_code == pa_apply.APPLY_EXIT_OK, report
    assert report["ledger_only_reconciled"] is True
    assert "d2" in report["landed"]
    text = (repo / _H_REL).read_text(encoding="utf-8")
    assert f"claimed_by: {_SID}" in text
    assert git(repo, "status", "--porcelain", "--", _H_REL).stdout.strip() == ""
    assert git(repo, "rev-parse", "HEAD").stdout.strip() == report["commit_sha"]
    assert compare_claim_state(repo / _H_REL, repo_root=repo).verdict == "agree"


def test_an_unanswered_jgate_keeps_the_halt(repo, monkeypatch):
    _gate_d2_behind_jgate(monkeypatch)

    exit_code, report = pa_apply.apply(_H_REL, session_id=_SID, repo_root=repo)

    assert exit_code == pa_apply.APPLY_EXIT_HALTED_AT_JUDGMENT, report
    assert "ledger_only_reconciled" not in report
    assert "claimed_by" not in (repo / _H_REL).read_text(encoding="utf-8")


def test_a_ledger_holder_that_is_not_this_session_is_not_stamped(repo, monkeypatch):
    _gate_d2_behind_jgate(monkeypatch)
    monkeypatch.setattr(
        pa_apply,
        "compare_claim_state",
        lambda *a, **k: SimpleNamespace(
            verdict="ledger-only",
            ledger_holder="sid-someone-else",
            mirror_holder=None,
            age=None,
            ledger_resolver_source="",
            bound_seconds=None,
            bound_exceeded=False,
        ),
    )

    exit_code, report = pa_apply.apply(
        _H_REL, session_id=_SID, repo_root=repo, decisions={"jgate": "not-cleared"}
    )

    assert exit_code == pa_apply.APPLY_EXIT_HALTED_AT_JUDGMENT, report
    assert "ledger_only_reconciled" not in report
    assert "claimed_by" not in (repo / _H_REL).read_text(encoding="utf-8")


def _halted_report():
    return {"declined_judgment_points": ["jgate"], "unresolved_judgment_points": [], "landed": []}


def _forbid_comparison(monkeypatch):
    def _boom(*a, **k):
        raise AssertionError("comparator reached past a refusal gate")

    monkeypatch.setattr(pa_apply, "compare_claim_state", _boom)


def test_a_grant_this_session_does_not_hold_is_not_stamped(repo, monkeypatch):
    _forbid_comparison(monkeypatch)
    report = _halted_report()
    d2 = {"id": "d2", "cli": "archive-stamp-cli", "args": []}

    code = pa_apply._reconcile_ledger_only_claim(
        repo,
        "handoff",
        _H_REL,
        [d2],
        lambda: {"verdict": "granted", "held_by_self": False, "holder": "sid-other"},
        pa_apply.APPLY_EXIT_HALTED_AT_JUDGMENT,
        report,
    )

    assert code == pa_apply.APPLY_EXIT_HALTED_AT_JUDGMENT
    assert "ledger_only_reconciled" not in report
    assert "ledger_only_reconcile_error" not in report


def test_an_already_satisfied_d2_is_not_stamped_again(repo, monkeypatch):
    _forbid_comparison(monkeypatch)
    report = _halted_report()
    d2 = {"id": "d2", "cli": "archive-stamp-cli", "args": [], "already_satisfied": True}

    code = pa_apply._reconcile_ledger_only_claim(
        repo,
        "handoff",
        _H_REL,
        [d2],
        lambda: {"verdict": "granted", "held_by_self": True, "holder": _SID},
        pa_apply.APPLY_EXIT_HALTED_AT_JUDGMENT,
        report,
    )

    assert code == pa_apply.APPLY_EXIT_HALTED_AT_JUDGMENT
    assert "ledger_only_reconciled" not in report
