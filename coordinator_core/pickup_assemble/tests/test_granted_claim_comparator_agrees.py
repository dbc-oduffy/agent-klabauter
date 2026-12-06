"""A granted lineage handover leaves ledger and mirror naming one holder.

Pins both sides: the handover moves the ledger claim (comparator `agree`),
while a real divergence (mirror names a third session, or a denied grant)
is left untouched and still reports `holder-mismatch`.
"""
from __future__ import annotations

from pathlib import Path

import pytest

import coordinator_core.claim_state as claim_state
import coordinator_core.pickup_assemble.apply as apply_mod
from coordinator_core.session.core import SessionIdResolution

PRIOR = "01a2319b-prior"
SELF = "01a233fd-self"
BASENAME = "h1.md"


def _repo(tmp_path: Path, mirror_holder: str) -> tuple[Path, Path, Path]:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    handoff = repo / "state" / "handoffs" / BASENAME
    handoff.parent.mkdir(parents=True)
    handoff.write_text(
        f"---\nstatus: claimed\nclaimed_by: {mirror_holder}\nclaimed_at: 2026-12-01T10:00:00Z\n---\nbody\n",
        encoding="utf-8",
    )
    claim_dir = claim_state.handoff_claim_dir(repo / ".git", handoff)
    claim_dir.mkdir(parents=True)
    (claim_dir / "session_id").write_text(f"{PRIOR}\n", encoding="utf-8")
    (claim_dir / "claimed_at").write_text("2026-11-30T20:00:00Z\n", encoding="utf-8")
    (claim_dir / "stage").write_text("apply\n", encoding="utf-8")
    (claim_dir / "claim_stamped").write_text("1\n", encoding="utf-8")
    return repo, handoff, claim_dir


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(
        apply_mod,
        "attributable_session_id_with_source",
        lambda cwd=None: SessionIdResolution(SELF, "env:COORDINATOR_SESSION_ID", False, 1),
    )
    monkeypatch.setattr(apply_mod, "git_common_dir", lambda root: Path(root) / ".git")
    monkeypatch.setattr(claim_state, "cs_claim_holder_live", lambda claim_dir: True)


def _grant(**over):
    base = {"verdict": "granted", "holder": PRIOR, "holder_live": True, "held_by_self": False}
    base.update(over)
    return base


def _compare(repo: Path, handoff: Path):
    return claim_state.compare_claim_state(handoff, common_dir=repo / ".git")


def test_handover_before_alignment_is_a_mismatch(tmp_path):
    repo, handoff, _ = _repo(tmp_path, SELF)
    report = _compare(repo, handoff)
    assert report.verdict == "holder-mismatch"
    assert (report.ledger_holder, report.mirror_holder) == (PRIOR, SELF)


@pytest.mark.parametrize(
    "grant_over",
    [
        {},
        {"verdict": "granted-with-warning"},
        {"holder_live": False},
        {"verdict": "granted-with-warning", "holder_live": False},
    ],
)
def test_granted_handover_moves_ledger_so_comparator_agrees(tmp_path, capsys, grant_over):
    repo, handoff, claim_dir = _repo(tmp_path, SELF)
    assert apply_mod._hand_over_ledger_claim(
        repo, "handoff", BASENAME, "state/handoffs/h1.md", _grant(**grant_over)
    )
    report = _compare(repo, handoff)
    assert report.verdict == "agree"
    assert report.ledger_holder == report.mirror_holder == SELF
    assert report.ledger_resolver_source == "attributable_session_id:env:COORDINATOR_SESSION_ID"
    assert (claim_dir / "claim_stamped").exists()
    assert (claim_dir / "taken_from_session_id").read_text(encoding="utf-8").strip() == PRIOR
    apply_mod._report_claim_comparison(repo, "state/handoffs/h1.md")
    assert "holder-mismatch" not in capsys.readouterr().err


@pytest.mark.parametrize(
    "grant_over",
    [
        {},
        {"verdict": "granted-with-warning"},
        {"holder_live": False},
    ],
)
def test_real_divergence_still_reports(tmp_path, capsys, grant_over):
    repo, handoff, claim_dir = _repo(tmp_path, "01aaaaaa-third-session")
    assert not apply_mod._hand_over_ledger_claim(
        repo, "handoff", BASENAME, "state/handoffs/h1.md", _grant(**grant_over)
    )
    assert (claim_dir / "session_id").read_text(encoding="utf-8").strip() == PRIOR
    apply_mod._report_claim_comparison(repo, "state/handoffs/h1.md")
    assert "verdict=holder-mismatch" in capsys.readouterr().err


@pytest.mark.parametrize(
    "grant",
    [
        {"verdict": "denied"},
        {"held_by_self": True},
        {"holder": "01bbbbbb-other"},
        {"holder": ""},
        {"holder": None},
    ],
)
def test_non_handover_or_denied_grant_does_not_move_the_ledger(tmp_path, grant):
    repo, handoff, claim_dir = _repo(tmp_path, SELF)
    assert not apply_mod._hand_over_ledger_claim(
        repo, "handoff", BASENAME, "state/handoffs/h1.md", _grant(**grant)
    )
    assert (claim_dir / "session_id").read_text(encoding="utf-8").strip() == PRIOR
