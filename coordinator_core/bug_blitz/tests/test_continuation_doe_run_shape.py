"""The DoE bug-blitz run shape: 210 minted rows under max_agent_calls=200."""

from __future__ import annotations

from coordinator_core.bug_blitz import continuation
from coordinator_core.ops.dispatch_emit.grind_admission import ROW_TOTAL_TOKENS, admit

MINTED = 210
ADMITTED = 72
NOT_ADMITTED = 138
MAX_AGENT_CALLS = 200


def test_doe_run_20261129t172100z_210_minted_cap_200_admits_72_and_carries_138() -> None:
    rows = [f"r{i}" for i in range(MINTED)]
    budget = MINTED * ROW_TOTAL_TOKENS
    adm = admit(rows, max_agent_calls=MAX_AGENT_CALLS, budget_tokens=budget)
    assert len(adm.admitted) == ADMITTED
    assert len(adm.not_admitted) == NOT_ADMITTED
    record = continuation.carry(
        adm.not_admitted,
        parent_stamp="20261129T172100Z",
        run_tag="bug-blitz-20261129T172100Z",
        depth=0,
        appetite="sweep",
        budget_tokens=budget,
        target_ref="HEAD",
        session_id="coordinator-content-repo-5c",
        admitted_count=len(adm.admitted),
    )
    assert record is not None
    assert record["carried_row_ids"] == rows[ADMITTED:]
    assert len(adm.admitted) + len(record["carried_row_ids"]) == MINTED
