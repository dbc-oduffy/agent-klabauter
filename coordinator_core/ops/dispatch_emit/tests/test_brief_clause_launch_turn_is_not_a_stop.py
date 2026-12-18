"""A relayed PM turn about launching or holding is timing context, never a stop for the dispatched run.

Repro: example-stats-repo runs warp-...-eb2cf6-20261218T103653-616590 and its refire halted `refusal` at stage and land
because the newest PM chat turn "can we not launch it now?" read as an order not to proceed, and an EM note
answering it was ignored.
"""

from coordinator_core.ops.dispatch_emit.emit import _BRIEF_PRECEDENCE_CLAUSE as CLAUSE


def test_the_clause_names_a_launch_or_hold_turn_as_timing_context_not_a_stop() -> None:
    assert "can we not launch it now?" in CLAUSE
    assert "never an order not to proceed" in CLAUSE
    assert "the run is launched; do the task" in CLAUSE


def test_the_clause_ranks_an_em_note_answering_such_a_turn_over_it() -> None:
    assert "revise notes or `requirements.md` that answers such a turn binds over it" in CLAUSE


def test_the_launch_rule_precedes_the_missing_files_fallback() -> None:
    assert CLAUSE.index("never an order not to proceed") < CLAUSE.index("When none of those files is found")
