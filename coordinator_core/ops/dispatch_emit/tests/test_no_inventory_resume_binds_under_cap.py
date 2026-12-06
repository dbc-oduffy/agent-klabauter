"""A bound script over the runner cap names a remedy its emit can take: an inventory split only when an inventory is named.

Entry point: `op._emit_script_file`, the one place an emitted script is checked, bound and written.
"""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import emit, op

_CAP = 1000


@pytest.fixture
def _over_cap(monkeypatch):
    monkeypatch.setattr(op, "resolve_script_agent_types", lambda script, **_k: (script, None))
    monkeypatch.setattr(op, "check_agent_types_resolve", lambda *_a, **_k: None)
    monkeypatch.setattr(op, "_run_checks_memoized", lambda _s: [])
    monkeypatch.setattr(op, "deliver_script", lambda s: s)
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", _CAP)


def _emit(tmp_path, script, params, **kw):
    return op._emit_script_file(
        tmp_path / "x.mjs", script, receipt_plan_path=None, params=params, receipt_extras=None,
        plan_findings=[], session_id="s", agent_type_host=None, before_write=lambda: None, **kw,
    )


def test_a_resume_naming_no_inventory_is_not_told_to_split_one(_over_cap, tmp_path):
    with pytest.raises(emit.ScriptOverCapError) as raised:
        _emit(tmp_path, "x" * (_CAP + 1), {"resume_run_id": "r1"})
    assert "split the inventory" not in str(raised.value)
    assert "names no inventory" in str(raised.value)
    assert not (tmp_path / "x.mjs").exists()


def test_an_inventory_emit_is_still_told_to_split_the_inventory(_over_cap, tmp_path):
    with pytest.raises(emit.ScriptOverCapError) as raised:
        _emit(tmp_path, "x" * (_CAP + 1), {"inventory_path": "state/mise-inventory/i.md"})
    assert "split the inventory into parts of fewer rows" in str(raised.value)


def test_a_script_at_the_cap_is_written(_over_cap, tmp_path):
    _emit(tmp_path, "x" * _CAP, {"resume_run_id": "r1"})
    assert (tmp_path / "x.mjs").exists()
