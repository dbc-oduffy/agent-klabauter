"""dispatch.record_halted_run_landed: a run that ended unrecorded but still holds a TTL-live token names the release op."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import halted_run, run_token
from coordinator_core.ops.dispatch_emit import halted_run_landed as op

RID = "ask-20261217T150000-abcdef"


def test_live_token_refusal_names_the_release_call(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(halted_run, "unrecorded_halt", lambda root, run_id, record_dir: {"halted": "run-ended-unrecorded"})
    monkeypatch.setattr(run_token, "is_live", lambda root, run_id: True)
    out = op._handler({"run_id": RID, "sha": "f" * 40}, tmp_path)
    assert not out["ok"]
    assert "still holds a live run token" in out["error"]
    assert f'dispatch.release_run_token {{"run_id": "{RID}"}}' in out["error"]
