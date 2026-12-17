"""The fire completion wake names a split halt's unfired reserved children (drives notify_terminal)."""

from __future__ import annotations

import json
import types
from pathlib import Path

import pytest

from coordinator_core.agent_pipe import notice_ledger
from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract
from coordinator_core.ops.workflow_fire import notify

PARENT = "parent-aa11"


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _repo(root: Path, statuses: dict[str, str]) -> None:
    runs = tuple(contract.SiblingRun(run_id=rid, label=f"label-{rid}") for rid in statuses)
    _write(root / contract.parent_record_rel(PARENT), contract.ParentRecord(PARENT, runs).to_json())
    for rid, status in statuses.items():
        _write(root / contract.status_rel(rid), {"status": status})


def _headless(repo: Path, **kw) -> dict:
    split = {"parent_id": PARENT, "runs": []}
    rec = {"fire_id": "f1", "state": "exited", "exit_code": 0, "outcome": "clean", "executor": "headless",
           "journal_path": "/tmp/j", "notify_to": "cl", "repo_root": str(repo),
           "result": {"halted_by": {"halted": "research_build_split", "split": split, "fire": {}}}}
    rec.update(kw)
    return rec


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    texts: list[str] = []

    def deliver(subject, from_identity, target, text, **kw):
        texts.append(text)
        return types.SimpleNamespace(status=notice_ledger.ALREADY_DELIVERED)

    monkeypatch.setattr(notice_ledger, "deliver", deliver)
    return texts


def test_wake_names_each_unfired_child_and_the_fire_call(tmp_path: Path, sent: list[str]) -> None:
    _repo(tmp_path, {"c-one": "ready", "c-two": "after", "c-done": "landed"})
    notify.notify_terminal(_headless(tmp_path))
    assert len(sent) == 1
    text = sent[0]
    assert PARENT in text and "c-one" in text and "c-two" in text
    assert "dispatch.fire_next_sibling" in text and f'"parent_id":"{PARENT}"' in text
    assert "c-done" not in text


def test_split_line_precedes_the_validation_line(tmp_path: Path) -> None:
    _repo(tmp_path, {"c-one": "ready"})
    rec = _headless(tmp_path)
    full, bare = notify._text(rec), notify._text(rec, validation=False)
    assert "c-one" in bare and full.startswith(bare)


def test_driver_done_branch_carries_the_line(tmp_path: Path) -> None:
    _repo(tmp_path, {"c-one": "ready"})
    rec = {"fire_id": "f1", "state": "exited", "exit_code": 0, "log_path": "/l", "repo_root": str(tmp_path),
           "result": {"split": {"parent_id": PARENT}, "fire": {}}}
    assert "c-one" in notify._text(rec, validation=False)


def test_missing_repo_root_or_non_split_adds_no_line(tmp_path: Path) -> None:
    _repo(tmp_path, {"c-one": "ready"})
    rec = _headless(tmp_path)
    del rec["repo_root"]
    assert "c-one" not in notify._text(rec)
    plain = _headless(tmp_path, result={})
    assert "c-one" not in notify._text(plain)


def test_unraisable_helper_adds_no_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import split_wake

    def boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(split_wake, "split_wake_line", boom)
    assert "Split" not in notify._text(_headless(tmp_path), validation=False)


def test_outcome_delivered_pre_validation_with_the_split_line_is_not_resent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo(tmp_path, {"c-one": "ready"})
    rec = _headless(tmp_path, notified_at="2026-12-17T00:00:00+00:00")
    pre = notify._text(rec, validation=False)
    monkeypatch.setattr(notice_ledger, "_path", lambda *a: tmp_path / "ledger.json")
    monkeypatch.setattr(notice_ledger, "_read", lambda p: {notice_ledger._sha(pre): {"state": notice_ledger.DELIVERED}})

    def deliver(*a, **k):
        raise AssertionError("resent")

    monkeypatch.setattr(notice_ledger, "deliver", deliver)
    out = notify.notify_terminal(rec)
    assert out == rec
