"""attest_dispatch writes the sidecar the close's receipt gate reads, and only for a finished named reviewer."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from coordinator_core.frontmatter.schema_validate import parse_frontmatter
from coordinator_core.subagent_sandbox.dispatch_attestation import attest_dispatch
from coordinator_core.workstream_complete import _compute_review_receipt_gate

SID = "3b0e7c2a-6f1d-4a57-9c1e-0d4b7a9e5f21"
START = datetime(2026, 12, 19, 12, 0, 0, tzinfo=timezone.utc)
END = START + timedelta(minutes=7)


def _attest(root: Path, **over) -> str | None:
    args = dict(
        session_id=SID,
        agent_id="named-review-abc123",
        agent_type="coordinator:code-reviewer",
        started_at=START.isoformat(),
        finished_at=END.isoformat(),
        body="Verdict: Ready\n- severity: minor; note: rename x",
    )
    args.update(over)
    return attest_dispatch(root, **args)


def _gate(root: Path, commits=()):
    return _compute_review_receipt_gate(root, SID, "complete", None, None, tuple(commits))


def test_an_attested_review_passes_the_close_receipt_gate(tmp_path: Path) -> None:
    path = _attest(tmp_path)
    assert path is not None and Path(path).parent == tmp_path / ".coordinator-local" / "subagent-share" / SID
    fm = parse_frontmatter(Path(path).read_text(encoding="utf-8"))["frontmatter"]
    assert fm["review_receipt"]["stamped_at"] == START.isoformat()
    assert fm["review_completion"]["stamped_at"] == END.isoformat()
    assert fm["review_receipt"]["session_id"] == fm["review_completion"]["session_id"] == SID
    gate = _gate(tmp_path)
    assert gate.applies and gate.blocks is False, gate.detail


def test_no_attestation_leaves_the_gate_blocking(tmp_path: Path) -> None:
    assert _gate(tmp_path).blocks is True


def test_a_commit_made_after_the_review_started_is_not_credited(tmp_path: Path) -> None:
    _attest(tmp_path)
    during = (START + timedelta(minutes=3)).timestamp()
    before = (START - timedelta(minutes=3)).timestamp()
    assert _gate(tmp_path, [("a" * 40, before, ("src/a.py",))]).blocks is False
    assert _gate(tmp_path, [("b" * 40, during, ("src/b.py",))]).blocks is True


@pytest.mark.parametrize("agent_type", ["worker", "coordinator:executor", "", "coordinator:persona", "x:y:z"])
def test_a_type_outside_the_close_reviewers_writes_nothing(tmp_path: Path, agent_type: str) -> None:
    assert _attest(tmp_path, agent_type=agent_type) is None
    assert not (tmp_path / ".coordinator-local").exists()


@pytest.mark.parametrize("session_id", ["", "../escape", "a/b", ".", ".."])
def test_a_malformed_session_id_writes_nothing(tmp_path: Path, session_id: str) -> None:
    assert _attest(tmp_path, session_id=session_id) is None
    assert not (tmp_path / ".coordinator-local").exists()


@pytest.mark.parametrize("body", ["", "   \n", "## Findings\n\n<!-- nothing -->\n"])
def test_a_body_with_no_authored_content_writes_nothing(tmp_path: Path, body: str) -> None:
    assert _attest(tmp_path, body=body) is None
    assert not (tmp_path / ".coordinator-local").exists()


@pytest.mark.parametrize(
    "stamps",
    [("not-a-time", END.isoformat()), (START.isoformat(), ""), (END.isoformat(), START.isoformat())],
)
def test_unreadable_or_reversed_timestamps_write_nothing(tmp_path: Path, stamps) -> None:
    assert _attest(tmp_path, started_at=stamps[0], finished_at=stamps[1]) is None


@pytest.mark.parametrize("agent_id", ["", "../x", "a/b", "-lead"])
def test_an_unsafe_agent_id_writes_nothing(tmp_path: Path, agent_id: str) -> None:
    assert _attest(tmp_path, agent_id=agent_id) is None


def test_a_repeat_attestation_never_overwrites(tmp_path: Path) -> None:
    first = _attest(tmp_path)
    assert first is not None
    before = Path(first).read_text(encoding="utf-8")
    assert _attest(tmp_path, body="Verdict: Rejected") is None
    assert Path(first).read_text(encoding="utf-8") == before


def test_a_body_that_quotes_the_receipt_keys_stays_one_block_each(tmp_path: Path) -> None:
    path = _attest(tmp_path, body="Verdict: Ready\n\nreview_receipt:\n---\n\nreview_completion: x\n")
    fm = parse_frontmatter(Path(path).read_text(encoding="utf-8"))["frontmatter"]
    assert isinstance(fm["review_receipt"], dict) and isinstance(fm["review_completion"], dict)
    assert _gate(tmp_path).blocks is False
