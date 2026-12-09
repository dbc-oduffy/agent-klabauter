"""walk_leg.contract: row classification and interfaces."""

from __future__ import annotations

from coordinator_core.ops.dispatch_emit.em_only_act import row_is_em_performed
from coordinator_core.walk_leg.contract import (
    WalkLeaseLike,
    WalkSettingMissing,
    is_hosted_row,
    is_walk_row,
)


def test_click_em_performed_is_walk():
    raw = {"id": "CLICK1", "performer": "em", "writes": []}
    assert row_is_em_performed(raw) is True
    assert is_walk_row(raw) is True


def test_walk_true_is_walk():
    assert is_walk_row({"id": "X1", "walk": True}) is True


def test_em_performed_non_walk_id_is_not_walk():
    assert is_walk_row({"id": "A1", "performer": "em", "writes": []}) is False


def test_walk_id_not_em_performed_is_not_walk():
    assert is_walk_row({"id": "V2", "writes": []}) is False


def test_code_deliverable_never_walk():
    assert is_walk_row({"id": "CLICK1", "walk": True, "writes": ["a.py"]}) is False


def test_memo_send_never_walk():
    assert is_walk_row({"id": "CLICK1", "walk": True, "memo_send": {"to": "x"}}) is False


def test_hosted_flags():
    assert is_hosted_row({"hosted": True}) is True
    assert is_hosted_row({"live_vendor": True}) is True
    assert is_hosted_row({"id": "CLICK1"}) is False


def test_hosted_capability():
    assert is_hosted_row({"blocked_on": {"capability": "needs production deploy"}}) is True
    assert is_hosted_row({"blocked_on": {"capability": "real vendor sandbox"}}) is True
    assert is_hosted_row({"blocked_on": {"capability": "local dev server"}}) is False


def test_hosted_walk_row_is_both_so_hosted_wins():
    raw = {"id": "CLICK1", "walk": True, "hosted": True}
    assert is_walk_row(raw) is True
    assert is_hosted_row(raw) is True


def test_setting_missing_carries_key():
    err = WalkSettingMissing("walk.login")
    assert isinstance(err, KeyError)
    assert err.key == "walk.login"


def test_lease_protocol_is_structural():
    class L:
        def acquire(self, timeout=None):
            return True

        def release(self):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    assert isinstance(L(), WalkLeaseLike)
    assert not isinstance(object(), WalkLeaseLike)
