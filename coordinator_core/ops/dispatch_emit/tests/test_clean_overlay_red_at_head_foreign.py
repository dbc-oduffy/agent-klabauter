"""A red whose failing ids are all attributed to a live peer's uncommitted dirt in the working tree is foreign (`pre_existing`); an id the attribution does not cover, or no attribution at all, leaves the run red."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit.tests.test_land_run_clean_overlay_verify import (
    READER,
    _SECOND,
    _isolated_system_temp,  # noqa: F401
    _two_commits,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.complete, pytest.mark.cadence]

_ID = f"{READER}::test_reads_data"
_SECOND_ID = f"{_SECOND}::test_reads_second"


def _attribute(monkeypatch, ids):
    monkeypatch.setattr(cov, "_peer_attributed_reds", lambda root, run_id, output, tmp: frozenset(ids))


def test_a_red_attributed_to_a_live_peer_is_pre_existing_and_names_the_attribution(tmp_path, monkeypatch):
    root, base, head = _two_commits(tmp_path, "broken\n", "broken\n")
    _attribute(monkeypatch, [_ID])

    out = cov.verify(root, "run1", head, [READER], base_sha=base)

    assert out.verdict == "pre_existing", out
    assert "live peer's uncommitted dirt in the working tree" in out.detail


def test_the_attribution_applies_when_base_equals_the_candidate(tmp_path, monkeypatch):
    root, _base, head = _two_commits(tmp_path, "broken\n", "broken\n")
    _attribute(monkeypatch, [_ID])

    assert cov.verify(root, "run1", head, [READER], base_sha=head).verdict == "pre_existing"


def test_only_the_ids_the_attribution_does_not_cover_decide_red(tmp_path, monkeypatch):
    root, base, head = _two_commits(tmp_path, "broken\n", "broken\n", second_data="bad\n")
    _attribute(monkeypatch, [_ID])

    out = cov.verify(root, "run1", head, [READER, _SECOND], base_sha=base)

    assert out.verdict == "red", out
    assert _SECOND_ID in out.failing


def test_a_red_with_no_attribution_stays_red(tmp_path, monkeypatch):
    root, base, head = _two_commits(tmp_path, "ok\n", "broken\n")
    _attribute(monkeypatch, [])

    assert cov.verify(root, "run1", head, [READER], base_sha=base).verdict == "red"
    assert cov.verify(root, "run2", head, [READER], base_sha=head).verdict == "red"
