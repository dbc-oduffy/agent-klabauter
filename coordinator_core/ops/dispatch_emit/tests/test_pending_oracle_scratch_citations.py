"""`pending_oracle.write_pm_flag` names scratch files its flag record cites, in the
record and in the Group EM notice; a record citing none is unchanged.
"""

from __future__ import annotations

import json
import re

import pytest

from coordinator_core.ops.dispatch_emit import halt_split_tree, pending_oracle
from coordinator_core.session import scratch_citations


@pytest.fixture
def notices(tmp_path, monkeypatch) -> list:
    (tmp_path / ".git").mkdir()
    sent: list = []
    monkeypatch.setattr(halt_split_tree, "send_live_gem", lambda root, text: sent.append(text) or True)
    return sent


def _entry(citation: str) -> dict:
    return {
        "owner": "oracle-team",
        "closing_check": {"command": ["true"], "expect": ""},
        "requester_citation": citation,
    }


def test_cited_scratch_file_lands_in_the_record_and_the_notice(tmp_path, notices):
    (tmp_path / "scratch").mkdir()
    (tmp_path / "scratch" / "packet.md").write_text("decide\n", encoding="utf-8")

    path = pending_oracle.write_pm_flag(tmp_path, "run-1", "R1", _entry("PM: see scratch/packet.md"))

    record = json.loads(path.read_text(encoding="utf-8"))
    text = record["scratch_citations"]
    assert "scratch/packet.md" in text
    assert re.search(r'mkdir -p "state/run-evidence/\d{4}-\d{2}/run-1\.R1"', text) and "cp " in text
    assert len(notices) == 1
    assert text in notices[0]


def test_record_with_no_citation_is_unchanged_byte_for_byte(tmp_path, notices):
    path = pending_oracle.write_pm_flag(tmp_path, "run-1", "R1", _entry("PM 2026-11-23: yes"))

    expected = {
        "kind": "pending_oracle",
        "run_id": "run-1",
        "row": "R1",
        "owner": "oracle-team",
        "closing_check": {"command": ["true"], "expect": ""},
        "requester_citation": "PM 2026-11-23: yes",
        "refire": {"resume_run_id": "run-1"},
        "needs_pm": True,
    }
    assert path.read_bytes() == (json.dumps(expected, indent=2) + "\n").encode("utf-8")
    assert notices[0].endswith(f"Record: {path}")


def test_a_failing_finder_never_blocks_the_flag(tmp_path, notices, monkeypatch):
    def _boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(scratch_citations, "advisory", _boom)

    path = pending_oracle.write_pm_flag(tmp_path, "run-1", "R1", _entry("see scratch/packet.md"))

    assert "scratch_citations" not in json.loads(path.read_text(encoding="utf-8"))
    assert len(notices) == 1


def test_engine_resolved_row_writes_no_flag(tmp_path, notices):
    path = pending_oracle.write_pm_flag(tmp_path, "run-1", "blocker-x", _entry("see scratch/packet.md"))

    assert not path.exists()
    assert notices == []
