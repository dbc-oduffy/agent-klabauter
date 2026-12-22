"""gem_holder.resolve: a mirror a third box relays back is not a separate G-EM candidate beside a direct live row."""
import sys
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BIN))
from _unimatrix import gem_holder  # noqa: E402

pytestmark = pytest.mark.complete

NOW = 1_800_000_000.0
DIRECT_SID = "11111111-1111-4111-8111-111111111111"
RELAYED_SID = "22222222-2222-4222-8222-222222222222"


def _pushed(name, mirror_name, box, sid):
    return {"name": name, "sessionId": sid, "unimatrixMirror": True, "unimatrixMirrorName": mirror_name,
            "unimatrixBox": box, "unimatrixFarLiveAt": NOW - 5}


def _direct():
    return _pushed("group-em-5c.machine-a", "group-em-5c.machine-a", "machine-a", DIRECT_SID)


def _relayed():
    return _pushed("group-em-5c.machine-a", "group-em-5c.machine-a", "10-77-0-1", RELAYED_SID)


def test_relayed_mirror_beside_a_direct_row_is_not_a_candidate() -> None:
    got = gem_holder.resolve([_direct(), _relayed()], holder=False, now=NOW)
    assert got["state"] == "live"
    assert [c["session_id"] for c in got["candidates"]] == [DIRECT_SID]


def test_relayed_mirror_alone_still_resolves() -> None:
    got = gem_holder.resolve([_relayed()], holder=False, now=NOW)
    assert got["state"] == "live"
    assert [c["session_id"] for c in got["candidates"]] == [RELAYED_SID]


def test_two_direct_rows_stay_ambiguous() -> None:
    other = _pushed("group-em-7d.machine-a", "group-em-7d.machine-a", "machine-a", RELAYED_SID)
    got = gem_holder.resolve([_direct(), other], holder=False, now=NOW)
    assert got["state"] == "ambiguous"


def test_two_relayed_rows_stay_ambiguous() -> None:
    other = _pushed("group-em-7d.machine-a", "group-em-7d.machine-a", "10-77-0-1", DIRECT_SID)
    got = gem_holder.resolve([_relayed(), other], holder=False, now=NOW)
    assert got["state"] == "ambiguous"


def test_a_mirror_with_no_dotted_label_is_never_relayed() -> None:
    plain = _pushed("group-em-5c", "group-em-5c", "10-77-0-1", RELAYED_SID)
    got = gem_holder.resolve([_direct(), plain], holder=False, now=NOW)
    assert got["state"] == "ambiguous"
