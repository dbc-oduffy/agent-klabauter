"""far_liveness_fresh and the Group EM roster read of a relay-pushed mirror's far-liveness stamp."""
import sys
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))

from _unimatrix import gem_holder, protocol  # noqa: E402

NOW = 1_800_000_000.0
FIELD = protocol.FAR_LIVE_AT_FIELD


def test_the_ttl_is_ninety_seconds_and_exported():
    assert protocol.FAR_LIVE_TTL_S == 90
    assert {"FAR_LIVE_TTL_S", "far_liveness_fresh"} <= set(protocol.__all__)


@pytest.mark.parametrize("entry,fresh", [
    ({FIELD: NOW}, True),
    ({FIELD: NOW - 60}, True),
    ({FIELD: NOW - protocol.FAR_LIVE_TTL_S}, True),
    ({FIELD: NOW - protocol.FAR_LIVE_TTL_S - 1}, False),
    ({FIELD: NOW + protocol.FAR_LIVE_TTL_S}, True),
    ({FIELD: NOW + protocol.FAR_LIVE_TTL_S + 1}, False),
    ({}, False),
    ({FIELD: None}, False),
    ({FIELD: "1800000000"}, False),
    ({FIELD: True}, False),
    ({FIELD: float("nan")}, False),
    (None, False),
])
def test_far_liveness_fresh_within_the_ttl_only(entry, fresh):
    assert protocol.far_liveness_fresh(entry, NOW) is fresh


def _gem(**extra):
    return {"name": "group-em-92.machine-a", "sessionId": "sid-92", "unimatrixMirror": True,
            "unimatrixBox": "machine-a", **extra}


def test_a_push_only_group_em_row_with_a_fresh_stamp_is_live_with_its_box_and_never_attested():
    out = gem_holder.resolve([_gem(**{FIELD: NOW - 10})], holder=False, now=NOW)
    assert out["state"] == "live"
    (cand,) = out["candidates"]
    assert cand["box"] == "machine-a" and cand["evidence"] == "roster-name"


def test_a_push_only_group_em_row_with_an_expired_or_absent_stamp_is_vacant():
    assert gem_holder.resolve([_gem(**{FIELD: NOW - 3600})], holder=False, now=NOW)["state"] == "vacant"
    assert gem_holder.resolve([_gem()], holder=False, now=NOW)["state"] == "vacant"


def test_a_fresh_stamp_on_a_bridge_mirror_does_not_stand_in_for_its_far_seen_stamp():
    row = _gem(unimatrixRemote="me@machine-a", **{FIELD: NOW})
    assert gem_holder.resolve([row], holder=False, now=NOW)["state"] == "vacant"
