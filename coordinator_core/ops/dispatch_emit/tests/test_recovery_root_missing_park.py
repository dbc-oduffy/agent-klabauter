"""A missing or non-git repo_root yields no spool write, no claim and no directory, at the pending-oracle producer and the ask-spool drain."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ask_spool import drain, record
from coordinator_core.ops.dispatch_emit import pending_oracle
from coordinator_core.ops.dispatch_emit.tests._git_fixture import write_checkout_head

SIZING = "state/sizings/x.yaml"
RUN = "ask-20261110T203935-d860f8"
EVENT = {"repo": "r", "delivery_id": "d", "clearing_witness": {"kind": "run_landed", "ref": "ask-x", "sha": "a" * 40}}


@pytest.fixture(autouse=True)
def _settings(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))


def _checkout(path: Path) -> Path:
    return write_checkout_head(path)


def _tree(path: Path) -> list:
    return sorted(str(p.relative_to(path)) for p in path.rglob("*")) if path.exists() else []


def test_the_producer_refuses_a_missing_root_and_creates_nothing(tmp_path):
    missing = tmp_path / "deleted-checkout"
    result = pending_oracle._spool_entry(missing, RUN, SIZING, reason="r", recovery_event=EVENT)
    assert result is pending_oracle.REPO_ROOT_MISSING and not result and result.reason == "repo-root-missing"
    assert not missing.exists()


def test_the_producer_refuses_a_non_git_stub_root_and_writes_no_entry(tmp_path):
    stub = tmp_path / "stub"
    stub.mkdir()
    result = pending_oracle._spool_entry(stub, RUN, SIZING, reason="r", recovery_event=EVENT)
    assert result is pending_oracle.REPO_ROOT_MISSING
    assert _tree(stub) == []


def test_the_producer_proceeds_past_the_root_check_for_a_real_checkout(tmp_path, monkeypatch):
    root = _checkout(tmp_path / "repo")
    monkeypatch.setattr(pending_oracle, "recovery_identity", lambda *a, **k: None)
    reached: list = []
    monkeypatch.setattr(pending_oracle, "repo_root_is_checkout", lambda r: reached.append(r) or True)
    result = pending_oracle._spool_entry(root, RUN, SIZING, reason="r", recovery_event=EVENT)
    assert result is False and not isinstance(result, pending_oracle.SpoolRefusal)
    assert reached == [root]


def test_spool_refire_keeps_its_bool_contract_for_a_non_checkout_root(tmp_path, monkeypatch):
    monkeypatch.setattr(pending_oracle, "main_worktree_root", lambda p: p)
    monkeypatch.setattr(pending_oracle, "is_engine_served_root", lambda r: True)
    stub = tmp_path / "stub"
    stub.mkdir()
    assert pending_oracle.spool_refire(stub, RUN, SIZING, 1, recovery_event=EVENT) is False
    assert _tree(stub) == []


def _spool_one(root: Path) -> str:
    payload = json.dumps({"tool_name": "Workflow", "tool_input": {"name": "x", "args": {}}}).encode("utf-8")
    sid, _ = record.spool_ask(str(root), payload, session_id="s", tool_use_id="tu", reason="r")
    return sid


def test_the_drain_parks_a_non_git_stub_roots_entry_without_claiming_or_creating_a_directory(tmp_path, caplog):
    stub = tmp_path / "stub"
    stub.mkdir()
    sid = _spool_one(stub)
    before = _tree(stub)
    with caplog.at_level("WARNING", logger="coordinator_core.ask_spool.drain"):
        counts = drain.run(str(stub), evaluate=lambda payload: pytest.fail("a stub root entry is never evaluated"))
    assert sum(counts.values()) == 0
    assert "repo-root-missing" in caplog.text
    assert Path(record.entry_path(str(stub), sid)).exists()
    assert not Path(record.entry_path(str(stub), sid, record.CLAIMED_SUFFIX)).exists()
    assert not Path(record.entry_path(str(stub), sid, record.HOLDER_SUFFIX)).exists()
    assert not Path(record.entry_path(str(stub), sid, record.WITHDRAWN_SUFFIX)).exists()
    assert _tree(stub) == before


def test_a_transiently_missing_root_keeps_its_queued_entry_and_resumes_once_the_root_returns(tmp_path):
    root = _checkout(tmp_path / "repo")
    sid = _spool_one(root)
    moved = tmp_path / "unmounted"
    root.rename(moved)
    assert drain.run(str(root), evaluate=lambda payload: pytest.fail("a missing root is never drained")) == {
        "minted": 0, "skipped": 0, "failed": 0, "notified": 0, "coalesced": 0, "withdrawn": 0,
    }
    assert not root.exists()
    moved.rename(root)
    assert Path(record.entry_path(str(root), sid)).exists()
    assert not Path(record.entry_path(str(root), sid, record.WITHDRAWN_SUFFIX)).exists()
    seen: list = []
    drain.run(str(root), evaluate=lambda payload: seen.append(payload) or {"status": "refused"})
    assert len(seen) == 1


def test_the_drain_of_a_deleted_checkout_returns_empty_counts_and_creates_no_directory(tmp_path):
    missing = tmp_path / "deleted-checkout"
    counts = drain.run(str(missing))
    assert sum(counts.values()) == 0
    assert not missing.exists()


def test_the_drain_still_claims_an_entry_of_a_real_checkout(tmp_path):
    root = _checkout(tmp_path / "repo")
    _spool_one(root)
    before = _tree(root)
    drain.run(str(root), evaluate=lambda payload: {"status": "refused"})
    assert _tree(root) != before
