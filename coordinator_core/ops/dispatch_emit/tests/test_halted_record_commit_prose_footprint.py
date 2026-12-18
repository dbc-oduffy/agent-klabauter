"""A prose footprint entry is refused by name and the halt still records; it is never stat'ed."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import (  # noqa: F401
    LEDGER,
    PASSING,
    RUN,
    _call,
    _marker_script,
    _write_record,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

PROSE = (
    "coordinator_core/bash_guards/tests/test_guard_band_membership.py, test_guard_matchers_ratchet.py, ... "
    "test_folded_guard_transport_parity.py (enumeration/pin edits)"
)
LONG_PROSE = PROSE + " " + "x" * 300


@pytest.mark.parametrize("entry", [PROSE, LONG_PROSE, "z" * 300 + ".py"])
def test_a_prose_footprint_entry_is_refused_by_name_and_the_halt_records(repo, entry):
    _write_record(repo, RUN)
    _marker_script(repo, [("C1", [entry])], {"C1": "DONE: C1\n"})

    out = _call(repo, LEDGER, **PASSING)

    assert out["committed"] is True, out
    assert out["refused_footprint"], out
    assert all(isinstance(p, str) for p in out["refused_footprint"])
    assert all(p in entry for p in out["refused_footprint"])


def test_a_comma_joined_entry_splits_into_admitted_paths_and_refused_remainder(repo):
    _write_record(repo, RUN)
    _marker_script(repo, [("C1", [PROSE])], {"C1": "DONE: C1\n"})

    out = _call(repo, LEDGER, **PASSING)

    assert out["committed"] is True, out
    refused = out["refused_footprint"]
    assert "coordinator_core/bash_guards/tests/test_guard_band_membership.py" not in refused
    assert "test_guard_matchers_ratchet.py" in refused
    assert "... test_folded_guard_transport_parity.py (enumeration/pin edits)" in refused


def test_a_clean_footprint_names_no_refusal(repo):
    _write_record(repo, RUN)
    _marker_script(repo, [("C1", ["done.py"])], {"C1": "DONE: C1\n"})

    out = _call(repo, LEDGER, **PASSING)

    assert "OSError" not in str(out.get("error", "")), out
    assert "refused_footprint" not in out
