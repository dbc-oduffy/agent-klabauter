"""A predecessor session of the same EM (named by the baton the caller claims) is self, not a peer, in `_peer_claim_warnings`."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from coordinator_core.ops.ceremony import commit_v2
from coordinator_core.session import claims as session_claims

PRED = "801757db-f159-4a3e-a524-df7c23bcacf5"
OWN = "d0b591a0-cf5a-4ec5-a326-e3503f3165a6"
STRANGER = "99999999-aaaa-bbbb-cccc-dddddddddddd"
PATH = "coordinator_core/ops/dispatch_emit/own_hunk_candidate.py"


class _Lookup(dict):
    recorded_kind: dict = {}


def _setup(monkeypatch, tmp_path: Path, claimants: list, baton_author: str = PRED) -> None:
    handoffs = tmp_path / "state" / "handoffs"
    handoffs.mkdir(parents=True)
    (handoffs / "baton-x.md").write_text(
        f"---\nauthoring_session: {baton_author}\npredecessor: none\n---\nbody\n", encoding="utf-8"
    )
    result = _Lookup({PATH: claimants})
    monkeypatch.setattr(commit_v2.session_claim_index, "lookup", lambda paths, cwd=None: result)
    monkeypatch.setattr(commit_v2.session_liveness, "session_live", lambda sid, cwd: True)
    monkeypatch.setattr(commit_v2.session_liveness, "session_abandoned", lambda sid, cwd: False)
    monkeypatch.setattr(
        session_claims,
        "list_claims_by_session_checked",
        lambda sid, cwd=None, classes=None: (
            ([("handoff-claims", "baton-x.md")] if sid == OWN else []),
            [],
        ),
    )


def test_predecessor_lineage_claim_is_not_withheld(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path, [PRED])
    holds: list = []
    warnings = commit_v2._peer_claim_warnings(tmp_path, [PATH], holds, own_sid=OWN)
    assert holds == [] and warnings == []


def test_unrelated_session_claim_is_still_withheld(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path, [STRANGER])
    holds: list = []
    warnings = commit_v2._peer_claim_warnings(tmp_path, [PATH], holds, own_sid=OWN)
    assert holds == [(PATH, STRANGER)] and len(warnings) == 1


def test_no_linking_record_leaves_predecessor_a_peer(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path, [PRED], baton_author=STRANGER)
    holds: list = []
    commit_v2._peer_claim_warnings(tmp_path, [PATH], holds, own_sid=OWN)
    assert holds == [(PATH, PRED)]
