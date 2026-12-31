"""Tests for the checkout inventory contract."""

from __future__ import annotations

import dataclasses
import json

import pytest

from coordinator_core.ops.fleet import checkout_inventory_contract as c


def _rec(**kw):
    base = dict(path="p", kind="em_duplicate", caller="unknown", disk_bytes=1, cpu_seconds=0.5,
                avoidable=True, head_sha=None, evidence=("a",))
    base.update(kw)
    return c.CheckoutRecord(**base)


def test_kinds_and_slot():
    assert c.KINDS == ("primary", "agent_worktree", "engine_snapshot", "em_duplicate")
    assert c.REUSE_SLOT_RELPATH == ("scratch", "checkout-reuse.noindex")


def test_slot_outside_reaper_scratch():
    from coordinator_core.benchmarks import isolated_clone

    assert c.REUSE_SLOT_RELPATH != isolated_clone._SCRATCH_RELPATH
    assert c.REUSE_SLOT_RELPATH[:2] != isolated_clone._SCRATCH_RELPATH[:2] or (
        c.REUSE_SLOT_RELPATH[1] != isolated_clone._SCRATCH_RELPATH[1]
    )


def test_to_json_roundtrips():
    out = _rec().to_json()
    assert out["evidence"] == ["a"]
    assert json.loads(json.dumps(out)) == out


def test_frozen():
    with pytest.raises(dataclasses.FrozenInstanceError):
        _rec().path = "x"  # type: ignore[misc]


def test_avoidable_only_em_duplicate():
    assert _rec(kind="engine_snapshot", avoidable=False).avoidable is False
    with pytest.raises(ValueError):
        _rec(kind="engine_snapshot", avoidable=True)
    with pytest.raises(ValueError):
        _rec(kind="em_duplicate", avoidable=False)


def test_unknown_kind_refused():
    with pytest.raises(ValueError):
        _rec(kind="bogus")


@pytest.mark.parametrize("prefix", ["measure-", "lrhl", "rp-dirty", "rp-peer", "lgrp-src"])
def test_clipped_clone_prefixes_resolve(prefix):
    from coordinator_core.benchmarks.isolated_clone import _short_clone_prefix

    assert c.caller_for_dirname(_short_clone_prefix(prefix) + "123-abcdef") is not None


def test_caller_prefixes():
    assert c.CALLER_PREFIXES["ccp-"] == "clean_clone_proof"
    assert c.caller_for_dirname("ccp-abc123") == "clean_clone_proof"
    assert c.caller_for_dirname("lgrp-m-xyz") == "land_gate_reach_profile"
    assert c.caller_for_dirname("random-dir") is None
    assert c.MIRROR_CALLER == "clean_overlay_verify"
