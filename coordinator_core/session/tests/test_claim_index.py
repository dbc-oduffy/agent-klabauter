
import os
import sys
import textwrap
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

import pytest

from coordinator_core.benchmarks.process_time import batched_process_time_ms
from coordinator_core.session import claim_index, touch_record


pytestmark = pytest.mark.complete


def _write(path, content) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(content)


def _touch_line(verb, path, when: str = "2026-08-08T10:00:00.000000Z") -> str:
    return f"{verb} {when} {path}"


def _append_fixture_line(sink, session_id, agent_id, line) -> None:
    verb, ts_str, path = line.split(None, 2)
    ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00")).timestamp()
    touch_record.append_event(
        sink, session_id=session_id, agent_id=agent_id, verb=verb, path=path, timestamp=ts
    )


def _session_touched(base, sid, lines) -> None:
    sink = os.path.join(str(base), sid, "touch-record.jsonl")
    for line in lines:
        _append_fixture_line(sink, sid, None, line)


def _append_named_fixture_line(sink, session_id, agent_id, line, name) -> None:
    verb, ts_str, path = line.split(None, 2)
    ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00")).timestamp()
    touch_record.append_event(
        sink,
        session_id=session_id,
        agent_id=agent_id,
        verb=verb,
        path=path,
        timestamp=ts,
        name=name,
    )


def _session_touched_named(base, sid, lines_and_names) -> None:
    sink = os.path.join(str(base), sid, "touch-record.jsonl")
    for line, name in lines_and_names:
        _append_named_fixture_line(sink, sid, None, line, name)


def _agent_touched(base, agent_id, owner_sid, lines) -> None:
    agent_dir = os.path.join(str(base), ".agents", agent_id)
    sink = os.path.join(agent_dir, "touch-record.jsonl")
    for line in lines:
        _append_fixture_line(sink, owner_sid, agent_id, line)
    _write(os.path.join(agent_dir, "em-session-id.txt"), owner_sid + "\n")


def test_round_trip_claimed_path(tmp_path: Path) -> None:
    base = str(tmp_path)
    _session_touched(base, "sess-a", [_touch_line("T", "foo/bar.py")])

    result = claim_index.lookup(["foo/bar.py"], sessions_dir=base)

    assert result == {"foo/bar.py": ["sess-a"]}
    result_again = claim_index.lookup(["foo/bar.py"], sessions_dir=base)
    assert result_again == {"foo/bar.py": ["sess-a"]}


def test_round_trip_unclaimed_path(tmp_path: Path) -> None:
    base = str(tmp_path)
    _session_touched(base, "sess-a", [_touch_line("T", "foo/bar.py")])

    result = claim_index.lookup(["never/touched.py"], sessions_dir=base)

    assert result == {"never/touched.py": []}


def test_rebuild_returns_in_memory_state_only(tmp_path: Path) -> None:
    base = str(tmp_path)
    _session_touched(base, "sess-a", [_touch_line("T", "foo.py")])

    state = claim_index.rebuild(sessions_dir=base)

    assert state.complete is True
    assert state.claims == {"foo.py": ["sess-a"]}
    for _root, dirs, _files in os.walk(base):
        assert ".index" not in dirs


def test_torn_trailing_line_in_touch_record_is_discarded(tmp_path: Path) -> None:
    base = str(tmp_path)
    complete_line = touch_record.encode_line(
        session_id="sess-a", agent_id=None, verb="T", path="complete.py",
        timestamp=1723107600.0,
    ).decode("utf-8")
    torn = (
        complete_line
        + '{"v":1,"verb":"T","ts":1723107601.0,"sid":"sess-a",'
        '"agent":null,"path":"partial-wr"'
    )
    _write(os.path.join(base, "sess-a", "touch-record.jsonl"), torn)

    result = claim_index.lookup(["complete.py", "partial-wr"], sessions_dir=base)

    assert result["complete.py"] == ["sess-a"]
    assert result["partial-wr"] == []


# ---------------------------------------------------------------------------
# unconditional rebuild -- lookup() must see an append to an EXISTING
# claimant's touched.txt, not just a brand-new session dir landing
# ---------------------------------------------------------------------------


def test_lookup_sees_second_claim_appended_to_existing_session(tmp_path: Path) -> None:
    """C1b regression: appending a 2nd claim to an ALREADY-EXISTING
    session's touched.txt (what ``scope.py::touch`` does on every call
    after a session's first) changes that file's mtime, not any
    directory's. Under the deleted mtime-staleness probe this test would
    FAIL, because neither the top-level sessions-dir nor ``sess-a/``'s own
    mtime moves on an in-place append -- lookup() would keep serving the
    cached pre-append snapshot and report ``other.py`` unclaimed. Under
    unconditional rebuild it passes, because every lookup() call re-walks
    the substrate regardless of any mtime signal.
    """
    base = str(tmp_path)
    _session_touched(base, "sess-a", [_touch_line("T", "foo.py")])

    first = claim_index.lookup(["other.py"], sessions_dir=base)
    assert first == {"other.py": []}

    touched_path = os.path.join(base, "sess-a", "touch-record.jsonl")
    touch_record.append_event(
        touched_path, session_id="sess-a", agent_id=None, verb="T", path="other.py"
    )

    second = claim_index.lookup(["other.py"], sessions_dir=base)
    assert second == {"other.py": ["sess-a"]}


def test_lookup_unresolvable_sessions_dir_is_unanswerable(tmp_path: Path) -> None:
    result = claim_index.lookup(["foo.py"], sessions_dir="")
    assert result == {"foo.py": [claim_index.UNANSWERABLE]}
    assert result.abort_cause == claim_index.ABORT_CAUSE_EMPTY_BASE


def test_lookup_missing_sessions_dir_on_disk_is_unclaimed_not_unanswerable(tmp_path: Path) -> None:
    missing = os.path.join(str(tmp_path), "does-not-exist-yet")
    result = claim_index.lookup(["foo.py"], sessions_dir=missing)
    assert result == {"foo.py": []}
    assert result.complete is True
    assert result.abort_cause is None


# ---------------------------------------------------------------------------
# An I/O error reading a claim
# source (as opposed to that source genuinely not existing) must surface as
# UNANSWERABLE, never silently collapse to "unclaimed" -- that is the one
# answer that authorizes a write.
# ---------------------------------------------------------------------------


def test_lookup_permission_error_scanning_sessions_dir_is_unanswerable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = str(tmp_path)
    _session_touched(base, "sess-a", [_touch_line("T", "foo.py")])

    real_scandir = os.scandir

    def fake_scandir(path):
        if os.path.abspath(str(path)) == os.path.abspath(base):
            raise PermissionError("simulated I/O error")
        return real_scandir(path)

    monkeypatch.setattr(claim_index.os, "scandir", fake_scandir)

    result = claim_index.lookup(["foo.py"], sessions_dir=base)

    assert result == {"foo.py": [claim_index.UNANSWERABLE]}
    assert result.abort_cause == claim_index.ABORT_CAUSE_IO_ERROR


def test_lookup_permission_error_scanning_agents_subdir_is_unanswerable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = str(tmp_path)
    _session_touched(base, "sess-a", [_touch_line("T", "foo.py")])
    agents_base = os.path.join(base, claim_index._AGENTS_SUBDIR)

    real_scandir = os.scandir

    def fake_scandir(path):
        if os.path.abspath(str(path)) == os.path.abspath(agents_base):
            raise PermissionError("simulated I/O error")
        return real_scandir(path)

    monkeypatch.setattr(claim_index.os, "scandir", fake_scandir)

    result = claim_index.lookup(["foo.py", "never/touched.py"], sessions_dir=base)

    assert result["foo.py"] == ["sess-a"]
    assert result["never/touched.py"] == [claim_index.UNANSWERABLE]
    assert result.abort_cause == claim_index.ABORT_CAUSE_IO_ERROR


def test_lookup_permission_error_reading_agent_backpointer_is_unanswerable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = str(tmp_path)
    _agent_touched(base, "agent-1", "sess-owner", [_touch_line("T", "x.py")])
    backptr = os.path.join(base, ".agents", "agent-1", "em-session-id.txt")

    real_open = open

    def fake_open(path, *args, **kwargs):
        if os.path.abspath(str(path)) == os.path.abspath(backptr):
            raise PermissionError("simulated I/O error")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", fake_open)

    result = claim_index.lookup(["x.py"], sessions_dir=base)

    assert result == {"x.py": [claim_index.UNANSWERABLE]}
    assert result.abort_cause == claim_index.ABORT_CAUSE_IO_ERROR


def test_lookup_permission_error_reading_touch_record_body_is_unanswerable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bug backlog
    2026-08-11-an-io-error-reading-a-touched-txt-body-i-18abf7c6f3be (P3):
    an OSError raised while reading a claimant's record CONTENT (as opposed
    to enumerating it) must surface as UNANSWERABLE for the path that
    claimant would have claimed, never silently collapse to "unclaimed" --
    that is the one answer that authorizes a write over a live peer.

    C7b: ``touch_record._read_stream_claims`` reads via
    ``pathlib.Path.read_bytes``, not ``builtins.open`` -- patched
    accordingly (the pre-C7b version of this test patched ``open``, which
    is why it targeted ``touched.txt``, read by this module's own retired
    line-oriented reader)."""
    base = str(tmp_path)
    _session_touched(base, "sess-a", [_touch_line("T", "foo.py")])
    touched_path = os.path.join(base, "sess-a", "touch-record.jsonl")

    from pathlib import Path

    real_read_bytes = Path.read_bytes

    def fake_read_bytes(self) -> bytes:
        if os.path.abspath(str(self)) == os.path.abspath(touched_path):
            raise PermissionError("simulated I/O error reading body")
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", fake_read_bytes)

    result = claim_index.lookup(["foo.py"], sessions_dir=base)

    assert result == {"foo.py": [claim_index.UNANSWERABLE]}
    assert result.complete is False
    assert result.abort_cause == claim_index.ABORT_CAUSE_IO_ERROR


def test_torn_tail_content_read_still_reports_complete(tmp_path: Path) -> None:
    base = str(tmp_path)
    complete_line = touch_record.encode_line(
        session_id="sess-a", agent_id=None, verb="T", path="complete.py",
        timestamp=1723107600.0,
    ).decode("utf-8")
    torn = (
        complete_line
        + '{"v":1,"verb":"T","ts":1723107601.0,"sid":"sess-a",'
        '"agent":null,"path":"partial"'
    )
    _write(os.path.join(base, "sess-a", "touch-record.jsonl"), torn)

    state = claim_index.rebuild(sessions_dir=base)

    assert state.complete is True
    assert state.abort_cause is None


def test_empty_touch_record_still_reports_complete(tmp_path: Path) -> None:
    base = str(tmp_path)
    _write(os.path.join(base, "sess-a", "touch-record.jsonl"), "")

    state = claim_index.rebuild(sessions_dir=base)

    assert state.complete is True
    assert state.abort_cause is None
    assert state.claims == {}


def test_missing_touch_record_still_reports_complete(tmp_path: Path) -> None:
    base = str(tmp_path)
    os.makedirs(os.path.join(base, "sess-a"), exist_ok=True)
    touched_path = os.path.join(base, "sess-a", "touch-record.jsonl")
    _write(touched_path, "")
    os.remove(touched_path)

    claims, read_ok = claim_index._read_stream_claims(touched_path)

    assert claims == {}
    assert read_ok is True


def test_enumeration_io_error_wins_over_later_content_read_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = str(tmp_path)
    _agent_touched(base, "agent-1", "sess-owner", [_touch_line("T", "x.py")])
    backptr = os.path.join(base, ".agents", "agent-1", "em-session-id.txt")
    _session_touched(base, "sess-z", [_touch_line("T", "y.py")])
    content_path = os.path.join(base, "sess-z", "touch-record.jsonl")

    real_open = open

    def fake_open(path, *args, **kwargs):
        p = os.path.abspath(str(path))
        if p == os.path.abspath(backptr):
            raise PermissionError("simulated enumeration-time I/O error")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", fake_open)

    from pathlib import Path

    real_read_bytes = Path.read_bytes

    def fake_read_bytes(self) -> bytes:
        if os.path.abspath(str(self)) == os.path.abspath(content_path):
            raise PermissionError("simulated content-read I/O error")
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", fake_read_bytes)

    state = claim_index.rebuild(sessions_dir=base)

    assert state.complete is False
    assert state.abort_cause == claim_index.ABORT_CAUSE_IO_ERROR


def test_rebuild_cap_exceeded_mid_walk_marks_incomplete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = str(tmp_path)
    _session_touched(base, "sess-a", [_touch_line("T", "foo.py")])

    monkeypatch.setattr(claim_index, "REBUILD_PROCESS_TIME_CAP_SECS", -1.0)

    state = claim_index.rebuild(sessions_dir=base)

    assert state.complete is False
    assert state.abort_cause == claim_index.ABORT_CAUSE_CAP_EXCEEDED


def test_lookup_cap_exceeded_resolves_unanswerable_not_unclaimed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = str(tmp_path)
    _session_touched(base, "sess-a", [_touch_line("T", "foo.py")])

    monkeypatch.setattr(claim_index, "REBUILD_PROCESS_TIME_CAP_SECS", -1.0)

    result = claim_index.lookup(["foo.py"], sessions_dir=base)

    assert result == {"foo.py": [claim_index.UNANSWERABLE]}
    assert result.abort_cause == claim_index.ABORT_CAUSE_CAP_EXCEEDED


def test_rebuild_cap_exceeded_after_one_file_reports_cap_exceeded_not_empty_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Drives the cap-exceeded abort by patching ``time.process_time`` (per the
    worked construction in
    ``state/subagent-share/31106a01-e326-4ab8-a033-b4aa5d757cbd/
    repro-partial-positive-fail-open.py``), NOT by zeroing
    ``REBUILD_PROCESS_TIME_CAP_SECS`` — a zeroed cap breaks before the first
    read and yields an empty claims dict, which would look identical to the
    empty-base case (C1 AC6) if this test asserted only ``claims == {}``.
    This construction consumes ``sess-a``'s file before the deadline check
    trips, proving the walk genuinely started rather than never running."""
    base = str(tmp_path)
    _session_touched(base, "sess-a", [_touch_line("T", "foo.py")])
    _session_touched(base, "sess-b", [_touch_line("T", "bar.py")])

    ticks = iter([0.0, 0.0, 10_000.0] + [10_000.0] * 64)
    monkeypatch.setattr(claim_index.time, "process_time", lambda: next(ticks))

    state = claim_index.rebuild(sessions_dir=base)

    assert state.complete is False
    assert state.abort_cause == claim_index.ABORT_CAUSE_CAP_EXCEEDED
    assert state.claims == {"foo.py": ["sess-a"]}


def test_agent_dir_claim_attributed_to_owner_session(tmp_path: Path) -> None:
    base = str(tmp_path)
    _agent_touched(
        base, "agent-123", "sess-owner", [_touch_line("T", "engine/core.py")]
    )

    result = claim_index.lookup(["engine/core.py"], sessions_dir=base)

    assert result == {"engine/core.py": ["sess-owner"]}


def test_session_dir_and_agent_dir_claims_both_read_in_one_rebuild(tmp_path: Path) -> None:
    base = str(tmp_path)
    _session_touched(base, "sess-a", [_touch_line("T", "session_owned.py")])
    _agent_touched(base, "agent-1", "sess-b", [_touch_line("T", "agent_owned.py")])

    result = claim_index.lookup(
        ["session_owned.py", "agent_owned.py"], sessions_dir=base
    )

    assert result == {
        "session_owned.py": ["sess-a"],
        "agent_owned.py": ["sess-b"],
    }


def test_older_release_in_later_agent_sink_does_not_drop_newer_claim(tmp_path: Path) -> None:
    base = str(tmp_path)
    _session_touched(
        base, "sess-a", [_touch_line("T", "hot.py", "2026-08-08T12:00:00.000000Z")]
    )
    _agent_touched(
        base, "agent-z", "sess-a", [_touch_line("R", "hot.py", "2026-08-08T09:00:00.000000Z")]
    )

    result = claim_index.lookup(["hot.py"], sessions_dir=base)

    assert result == {"hot.py": ["sess-a"]}
    assert result.held_by == {"sess-a": ["hot.py"]}
    assert claim_index.rebuild(sessions_dir=base).claims == {"hot.py": ["sess-a"]}


def test_newer_release_in_later_agent_sink_still_drops_older_claim(tmp_path: Path) -> None:
    base = str(tmp_path)
    _session_touched(
        base, "sess-a", [_touch_line("T", "hot.py", "2026-08-08T09:00:00.000000Z")]
    )
    _agent_touched(
        base, "agent-z", "sess-a", [_touch_line("R", "hot.py", "2026-08-08T12:00:00.000000Z")]
    )

    assert claim_index.lookup(["hot.py"], sessions_dir=base) == {"hot.py": []}


def test_equal_ts_release_in_later_agent_sink_does_not_drop_touch(tmp_path: Path) -> None:
    base = str(tmp_path)
    ts = "2026-08-08T12:00:00.000000Z"
    _session_touched(base, "sess-a", [_touch_line("T", "hot.py", ts)])
    _agent_touched(base, "agent-z", "sess-a", [_touch_line("R", "hot.py", ts)])

    assert claim_index.lookup(["hot.py"], sessions_dir=base) == {"hot.py": ["sess-a"]}


def test_workflow_agent_session_dir_folds_to_dispatching_session(tmp_path: Path) -> None:
    base = str(tmp_path)
    _session_touched(base, "agent-sess", [_touch_line("T", "wf.py")])
    _write(os.path.join(base, "agent-sess", "em-session-id.txt"), "sess-em\n")

    state = claim_index.rebuild(sessions_dir=base)
    own = claim_index.classify_paths("sess-em", ["wf.py"], sessions_dir=base)
    other = claim_index.classify_paths("sess-x", ["wf.py"], sessions_dir=base)

    assert state.claims == {"wf.py": ["sess-em"]}
    assert own.by_path["wf.py"].verdict == claim_index.OWNERSHIP_MINE
    assert other.by_path["wf.py"].verdict == claim_index.OWNERSHIP_PEER
    assert other.by_path["wf.py"].peers == ["sess-em"]


def test_session_dir_without_backpointer_is_still_a_peer(tmp_path: Path) -> None:
    base = str(tmp_path)
    _session_touched(base, "peer-sess", [_touch_line("T", "p.py")])

    answer = claim_index.classify_paths("sess-em", ["p.py"], sessions_dir=base)

    assert answer.by_path["p.py"].verdict == claim_index.OWNERSHIP_PEER
    assert answer.by_path["p.py"].peers == ["peer-sess"]


def test_agent_dir_with_no_backpointer_contributes_no_claims(tmp_path: Path) -> None:
    base = str(tmp_path)
    agent_dir = os.path.join(base, ".agents", "orphan-agent")
    _write(
        os.path.join(agent_dir, "touched.txt"), _touch_line("T", "orphan.py") + "\n"
    )

    result = claim_index.lookup(["orphan.py"], sessions_dir=base)

    assert result == {"orphan.py": []}


def test_claim_then_release_resolves_unclaimed(tmp_path: Path) -> None:
    base = str(tmp_path)
    _session_touched(
        base,
        "sess-a",
        [
            _touch_line("T", "doc.md", when="2026-08-08T10:00:00.000000Z"),
            _touch_line("R", "doc.md", when="2026-08-08T10:05:00.000000Z"),
        ],
    )

    result = claim_index.lookup(["doc.md"], sessions_dir=base)

    assert result == {"doc.md": []}


def test_claim_release_reclaim_resolves_to_reclaimant(tmp_path: Path) -> None:
    base = str(tmp_path)
    _session_touched(
        base,
        "sess-a",
        [
            _touch_line("T", "doc.md", when="2026-08-08T10:00:00.000000Z"),
            _touch_line("R", "doc.md", when="2026-08-08T10:05:00.000000Z"),
        ],
    )
    _session_touched(
        base,
        "sess-b",
        [_touch_line("T", "doc.md", when="2026-08-08T10:06:00.000000Z")],
    )

    result = claim_index.lookup(["doc.md"], sessions_dir=base)

    assert result == {"doc.md": ["sess-b"]}


def test_same_session_reclaims_after_releasing(tmp_path: Path) -> None:
    base = str(tmp_path)
    _session_touched(
        base,
        "sess-a",
        [
            _touch_line("T", "doc.md", when="2026-08-08T10:00:00.000000Z"),
            _touch_line("R", "doc.md", when="2026-08-08T10:05:00.000000Z"),
            _touch_line("T", "doc.md", when="2026-08-08T10:06:00.000000Z"),
        ],
    )

    result = claim_index.lookup(["doc.md"], sessions_dir=base)

    assert result == {"doc.md": ["sess-a"]}


def test_lookup_backslashed_input_resolves_claimed_posix_key(tmp_path: Path) -> None:
    base = str(tmp_path)
    _session_touched(base, "sess-a", [_touch_line("T", "a/b/c.py")])

    result = claim_index.lookup(["a\\b\\c.py"], sessions_dir=base)

    assert result == {"a\\b\\c.py": ["sess-a"]}


def test_lookup_forward_slashed_input_resolves_backslashed_key(tmp_path: Path) -> None:
    base = str(tmp_path)
    _session_touched(base, "sess-a", [_touch_line("T", "a\\b\\c.py")])

    result = claim_index.lookup(["a/b/c.py"], sessions_dir=base)

    assert result == {"a/b/c.py": ["sess-a"]}


def test_lookup_mixed_separator_input_resolves_claimed(tmp_path: Path) -> None:
    base = str(tmp_path)
    _session_touched(base, "sess-a", [_touch_line("T", "a/b/c.py")])

    result = claim_index.lookup(["a\\b/c.py"], sessions_dir=base)

    assert result == {"a\\b/c.py": ["sess-a"]}


def test_lookup_dot_dot_normalizing_input_resolves_claimed(tmp_path: Path) -> None:
    base = str(tmp_path)
    _session_touched(base, "sess-a", [_touch_line("T", "a/b/c.py")])

    result = claim_index.lookup(["a/x/../b/./c.py"], sessions_dir=base)

    assert result == {"a/x/../b/./c.py": ["sess-a"]}


def test_lookup_edit_ts_carries_last_t_timestamp_for_claimant(tmp_path: Path) -> None:
    base = str(tmp_path)
    _session_touched(
        base, "sess-a", [_touch_line("T", "foo.py", when="2026-08-13T10:00:00.000000Z")]
    )

    result = claim_index.lookup(["foo.py"], sessions_dir=base)

    from datetime import datetime, timezone

    assert result.edit_ts["foo.py"] == {
        "sess-a": datetime(2026, 8, 13, 10, 0, 0, tzinfo=timezone.utc)
    }


def test_lookup_edit_ts_absent_for_unclaimed_path(tmp_path: Path) -> None:
    base = str(tmp_path)
    _session_touched(base, "sess-a", [_touch_line("T", "foo.py")])

    result = claim_index.lookup(["never/touched.py"], sessions_dir=base)

    assert result.edit_ts.get("never/touched.py") is None


def test_lookup_edit_ts_removed_on_release(tmp_path: Path) -> None:
    base = str(tmp_path)
    _session_touched(
        base,
        "sess-a",
        [
            _touch_line("T", "foo.py", when="2026-08-13T10:00:00.000000Z"),
            _touch_line("R", "foo.py", when="2026-08-13T10:00:05.000000Z"),
        ],
    )

    result = claim_index.lookup(["foo.py"], sessions_dir=base)

    assert result["foo.py"] == []
    assert result.edit_ts.get("foo.py") is None


def test_lookup_value_shape_is_byte_compatible_plain_dict_of_lists(tmp_path: Path) -> None:
    """The `.recorded_name` widening is ADDITIVE-ATTRIBUTE-ONLY -- it must
    never reshape `lookup()`'s own `{path: [sid, ...]}` value list into
    tuples or any other shape. `session.claims` (`claim_index.lookup([path],
    ...).get(path, [])`) and `ops.session.safe_commit_offer` both consume
    those list values directly; this pins the literal shape both depend on."""
    base = str(tmp_path)
    _session_touched(base, "sess-a", [_touch_line("T", "foo.py")])

    result = claim_index.lookup(["foo.py"], sessions_dir=base)

    assert result == {"foo.py": ["sess-a"]}
    assert type(result["foo.py"]) is list
    assert result["foo.py"] == ["sess-a"]
    assert all(isinstance(sid, str) for sid in result["foo.py"])


def test_lookup_recorded_name_carries_name_for_claimant(tmp_path: Path) -> None:
    base = str(tmp_path)
    _session_touched_named(
        base, "sess-a", [(_touch_line("T", "foo.py"), "agent-klabauter-57")]
    )

    result = claim_index.lookup(["foo.py"], sessions_dir=base)

    assert result.recorded_name["foo.py"] == {"sess-a": "agent-klabauter-57"}


def test_lookup_recorded_name_absent_when_event_carries_no_name(tmp_path: Path) -> None:
    base = str(tmp_path)
    _session_touched(base, "sess-a", [_touch_line("T", "foo.py")])

    result = claim_index.lookup(["foo.py"], sessions_dir=base)

    assert result["foo.py"] == ["sess-a"]
    assert result.recorded_name.get("foo.py") is None


def test_lookup_recorded_name_absent_for_unclaimed_path(tmp_path: Path) -> None:
    base = str(tmp_path)
    _session_touched_named(
        base, "sess-a", [(_touch_line("T", "foo.py"), "agent-klabauter-57")]
    )

    result = claim_index.lookup(["never/touched.py"], sessions_dir=base)

    assert result.recorded_name.get("never/touched.py") is None


def test_lookup_recorded_name_removed_on_release(tmp_path: Path) -> None:
    base = str(tmp_path)
    _session_touched_named(
        base,
        "sess-a",
        [
            (_touch_line("T", "foo.py", when="2026-08-13T10:00:00.000000Z"), "agent-klabauter-57"),
            (_touch_line("R", "foo.py", when="2026-08-13T10:00:05.000000Z"), None),
        ],
    )

    result = claim_index.lookup(["foo.py"], sessions_dir=base)

    assert result["foo.py"] == []
    assert result.recorded_name.get("foo.py") is None


def test_lookup_recorded_name_survives_reclaim_after_release_by_new_name(tmp_path: Path) -> None:
    base = str(tmp_path)
    _session_touched_named(
        base,
        "sess-a",
        [
            (_touch_line("T", "foo.py", when="2026-08-13T10:00:00.000000Z"), "agent-klabauter-57"),
            (_touch_line("R", "foo.py", when="2026-08-13T10:00:05.000000Z"), None),
            (_touch_line("T", "foo.py", when="2026-08-13T10:00:10.000000Z"), "agent-klabauter-99"),
        ],
    )

    result = claim_index.lookup(["foo.py"], sessions_dir=base)

    assert result["foo.py"] == ["sess-a"]
    assert result.recorded_name["foo.py"] == {"sess-a": "agent-klabauter-99"}


def test_lookup_recorded_name_no_extra_io_no_git_spawn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    def _forbid_spawn(*args, **kwargs):
        raise AssertionError("claim_index must never spawn a subprocess")

    monkeypatch.setattr(subprocess, "run", _forbid_spawn)
    monkeypatch.setattr(subprocess, "Popen", _forbid_spawn)

    base = str(tmp_path)
    _session_touched_named(
        base, "sess-a", [(_touch_line("T", "foo.py"), "agent-klabauter-57")]
    )

    result = claim_index.lookup(["foo.py"], sessions_dir=base)

    assert result.recorded_name["foo.py"] == {"sess-a": "agent-klabauter-57"}


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))


def test_commit_set_returns_this_sessions_outstanding_paths(tmp_path: Path) -> None:
    _session_touched(tmp_path, "sid-mine", [_touch_line("T", "a.py"), _touch_line("T", "b.py")])
    _session_touched(tmp_path, "sid-peer", [_touch_line("T", "c.py")])

    result = claim_index.commit_set("sid-mine", sessions_dir=str(tmp_path))

    assert result.paths == ["a.py", "b.py"]
    assert result.complete is True
    assert result.contested == {}


def test_commit_set_excludes_a_released_path(tmp_path: Path) -> None:
    _session_touched(
        tmp_path,
        "sid-mine",
        [
            _touch_line("T", "kept.py"),
            _touch_line("T", "committed.py"),
            _touch_line("R", "committed.py", when="2026-08-08T11:00:00.000000Z"),
        ],
    )

    result = claim_index.commit_set("sid-mine", sessions_dir=str(tmp_path))

    assert result.paths == ["kept.py"]


def test_commit_set_withholds_a_contested_path_but_names_it(tmp_path: Path) -> None:
    _session_touched(tmp_path, "sid-mine", [_touch_line("T", "shared.py"), _touch_line("T", "solo.py")])
    _session_touched(tmp_path, "sid-peer", [_touch_line("T", "shared.py")])

    result = claim_index.commit_set("sid-mine", sessions_dir=str(tmp_path))

    assert result.paths == ["solo.py"]
    assert result.contested == {"shared.py": ["sid-peer"]}


def test_commit_set_includes_paths_an_agent_touched_for_this_session(tmp_path: Path) -> None:
    """INVERTED (C3, docs/plans/2026-08-27-safe-commit-offer-excludes-a-
    live-agent.md): this test used to assert that a path claimed SOLELY
    through a dispatched agent's own touch record joined ``paths`` alongside
    the session's own direct claim -- the exact over-reach this plan exists
    to correct (the same defect ``test_commit_set_offers_a_live_agents_
    inflight_claim_as_the_ems_own`` pins in isolation, below). C2 already
    split that attribution out of ``paths`` into ``in_flight_agent_claims``;
    this test now asserts THAT split for a claim set that mixes both
    sources, so a future reader does not "restore" the old union."""
    _session_touched(tmp_path, "sid-mine", [_touch_line("T", "em.py")])
    _agent_touched(tmp_path, "agent-1", "sid-mine", [_touch_line("T", "worker.py")])

    result = claim_index.commit_set("sid-mine", sessions_dir=str(tmp_path))

    assert result.paths == ["em.py"]
    assert result.in_flight_agent_claims == {"worker.py": ["agent-1"]}


def test_commit_set_spawns_no_subprocess(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    def _explode(*args, **kwargs):  # pragma: no cover - must never run
        raise AssertionError("commit_set spawned a subprocess: %r" % (args,))

    monkeypatch.setattr(subprocess, "run", _explode)
    monkeypatch.setattr(subprocess, "Popen", _explode)
    monkeypatch.setattr(subprocess, "check_output", _explode)

    _session_touched(tmp_path, "sid-mine", [_touch_line("T", "a.py")])

    assert claim_index.commit_set("sid-mine", sessions_dir=str(tmp_path)).paths == ["a.py"]


def test_commit_set_propagates_an_unresolvable_base_as_incomplete(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(claim_index, "_resolve_base", lambda *a, **k: "")

    result = claim_index.commit_set("sid-mine", sessions_dir="/irrelevant")

    assert result.complete is False
    assert result.abort_cause == claim_index.ABORT_CAUSE_EMPTY_BASE
    assert result.paths == []


def test_commit_set_offers_a_live_agents_inflight_claim_as_the_ems_own(tmp_path: Path) -> None:
    """INVERTED (C3, docs/plans/2026-08-27-safe-commit-offer-excludes-a-
    live-agent.md): observed shape, that plan's Problem section -- during
    docs/plans/2026-08-27-the-fact-layer-is-measured-on-the-one-hot-path.md
    a dispatched executor was mid-write on a research artifact, still LIVE,
    when ``safe_commit_offer`` committed that same path as the EM's own --
    the EM session itself never touched it.

    THIS TEST USED TO PIN THAT OVER-REACH ON PURPOSE (the RED-FIRST
    reproduction C2/C3 fixed against). C2 corrected it AT THIS SURFACE:
    ``commit_set`` performs no liveness check of its own (module docstring)
    -- it now reports a path claimed SOLELY through a dispatched agent's own
    touch record via ``in_flight_agent_claims``, attribution without a
    verdict, and keeps it OUT of ``paths`` unconditionally regardless of
    whether that agent is live or dead. The liveness VERDICT (live agent ->
    stays excluded; dead/undetermined agent -> folds back into what the
    session may commit) is resolved one layer up, at
    ``safe_commit_offer.compute_offer`` -- see
    ``TestComputeOffer::test_a_dispatched_agents_inflight_claim_is_offered_
    as_the_ems_own`` (now the corrected assertion) in this repo's
    ``coordinator_core/ops/session/tests/test_safe_commit_offer.py``."""
    base = str(tmp_path)
    _agent_touched(
        base, "agent-live", "sess-em", [_touch_line("T", "docs/research/in-flight.md")]
    )

    result = claim_index.commit_set("sess-em", sessions_dir=base)

    assert result.paths == []
    assert result.in_flight_agent_claims == {"docs/research/in-flight.md": ["agent-live"]}
    assert result.contested == {}
    assert result.peers == {}


def test_commit_set_reports_attribution_only_no_liveness_verdict_for_an_agent_claim(
    tmp_path: Path,
) -> None:
    base = str(tmp_path)
    _agent_touched(
        base, "agent-1", "sess-em", [_touch_line("T", "docs/research/orphaned.md")]
    )

    result = claim_index.commit_set("sess-em", sessions_dir=base)

    assert result.paths == []
    assert result.in_flight_agent_claims == {"docs/research/orphaned.md": ["agent-1"]}
    assert result.contested == {}
    assert result.peers == {}


def test_classify_paths_separates_mine_from_peer_from_unclaimed(tmp_path: Path) -> None:
    _session_touched(tmp_path, "sid-mine", [_touch_line("T", "mine.py")])
    _session_touched(tmp_path, "sid-peer", [_touch_line("T", "theirs.py")])

    answer = claim_index.classify_paths(
        "sid-mine", ["mine.py", "theirs.py", "nobody.py"], sessions_dir=str(tmp_path)
    )

    assert answer.by_path["mine.py"].verdict == claim_index.OWNERSHIP_MINE
    assert answer.by_path["theirs.py"].verdict == claim_index.OWNERSHIP_PEER
    assert answer.by_path["theirs.py"].peers == ["sid-peer"]
    assert answer.by_path["nobody.py"].verdict == claim_index.OWNERSHIP_UNCLAIMED
    assert answer.complete is True


def test_classify_paths_denies_a_path_a_peer_also_holds(tmp_path: Path) -> None:
    _session_touched(tmp_path, "sid-mine", [_touch_line("T", "shared.py")])
    _session_touched(tmp_path, "sid-peer", [_touch_line("T", "shared.py")])

    answer = claim_index.classify_paths(
        "sid-mine", ["shared.py"], sessions_dir=str(tmp_path)
    )

    assert answer.by_path["shared.py"].verdict == claim_index.OWNERSHIP_PEER
    assert answer.by_path["shared.py"].peers == ["sid-peer"]


def _session_touched_kind(base, sid, path, kind) -> None:
    sink = os.path.join(str(base), sid, "touch-record.jsonl")
    touch_record.append_event(
        sink,
        session_id=sid,
        agent_id=None,
        verb="T",
        path=path,
        timestamp=1.0,
        kind=kind,
    )


def _touch_kind_at(base, sid, path, kind, timestamp) -> None:
    sink = os.path.join(str(base), sid, "touch-record.jsonl")
    touch_record.append_event(
        sink,
        session_id=sid,
        agent_id=None,
        verb="T",
        path=path,
        timestamp=timestamp,
        kind=kind,
    )


def test_lookup_held_by_keeps_a_path_written_then_read_without_release(tmp_path: Path) -> None:
    _touch_kind_at(tmp_path, "sid-a", "wr.py", touch_record.KIND_WRITE, 1.0)
    _touch_kind_at(tmp_path, "sid-a", "wr.py", touch_record.KIND_READ, 2.0)
    _touch_kind_at(tmp_path, "sid-a", "ro.py", touch_record.KIND_READ, 1.0)
    _touch_kind_at(tmp_path, "sid-a", "ro.py", touch_record.KIND_READ, 2.0)

    result = claim_index.lookup(["wr.py", "ro.py"], sessions_dir=str(tmp_path))

    assert result.held_by == {"sid-a": ["wr.py"]}


def test_classify_paths_admits_a_path_whose_only_foreign_claim_is_a_read(tmp_path: Path) -> None:
    _session_touched_kind(tmp_path, "sid-mine", "r.py", touch_record.KIND_WRITE)
    _session_touched_kind(tmp_path, "sid-peer", "r.py", touch_record.KIND_READ)
    _session_touched_kind(tmp_path, "sid-peer", "only-read.py", touch_record.KIND_READ)

    answer = claim_index.classify_paths(
        "sid-mine", ["r.py", "only-read.py"], sessions_dir=str(tmp_path)
    )

    assert answer.by_path["r.py"].verdict == claim_index.OWNERSHIP_MINE
    assert answer.by_path["only-read.py"].verdict == claim_index.OWNERSHIP_UNCLAIMED


def test_classify_paths_denies_a_path_a_peer_holds_for_write(tmp_path: Path) -> None:
    _session_touched_kind(tmp_path, "sid-mine", "w.py", touch_record.KIND_WRITE)
    _session_touched_kind(tmp_path, "sid-peer", "w.py", touch_record.KIND_WRITE)

    answer = claim_index.classify_paths("sid-mine", ["w.py"], sessions_dir=str(tmp_path))

    assert answer.by_path["w.py"].verdict == claim_index.OWNERSHIP_PEER
    assert answer.by_path["w.py"].peers == ["sid-peer"]


def test_classify_paths_denies_a_path_a_peer_holds_kindless(tmp_path: Path) -> None:
    _session_touched_kind(tmp_path, "sid-mine", "k.py", touch_record.KIND_WRITE)
    _session_touched_kind(tmp_path, "sid-peer", "k.py", None)

    answer = claim_index.classify_paths("sid-mine", ["k.py"], sessions_dir=str(tmp_path))

    assert answer.by_path["k.py"].verdict == claim_index.OWNERSHIP_PEER
    assert answer.by_path["k.py"].peers == ["sid-peer"]


def test_classify_paths_never_answers_mine_or_unclaimed_on_an_aborted_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _session_touched(tmp_path, "sid-mine", [_touch_line("T", "mine.py")])
    real_rebuild = claim_index.rebuild

    def _incomplete(*args, **kwargs):
        state = real_rebuild(*args, **kwargs)
        state.complete = False
        state.abort_cause = claim_index.ABORT_CAUSE_CAP_EXCEEDED
        return state

    monkeypatch.setattr(claim_index, "rebuild", _incomplete)

    answer = claim_index.classify_paths(
        "sid-mine", ["mine.py", "nobody.py"], sessions_dir=str(tmp_path)
    )

    assert answer.by_path["mine.py"].verdict == claim_index.OWNERSHIP_UNANSWERABLE
    assert answer.by_path["nobody.py"].verdict == claim_index.OWNERSHIP_UNANSWERABLE
    assert answer.abort_cause == claim_index.ABORT_CAUSE_CAP_EXCEEDED


def test_classify_paths_still_names_a_peer_found_before_the_abort(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _session_touched(tmp_path, "sid-peer", [_touch_line("T", "theirs.py")])
    real_rebuild = claim_index.rebuild

    def _incomplete(*args, **kwargs):
        state = real_rebuild(*args, **kwargs)
        state.complete = False
        state.abort_cause = claim_index.ABORT_CAUSE_IO_ERROR
        return state

    monkeypatch.setattr(claim_index, "rebuild", _incomplete)

    answer = claim_index.classify_paths(
        "sid-mine", ["theirs.py"], sessions_dir=str(tmp_path)
    )

    assert answer.by_path["theirs.py"].verdict == claim_index.OWNERSHIP_PEER


def test_classify_paths_credits_this_sessions_agent(tmp_path: Path) -> None:
    _agent_touched(tmp_path, "agent-1", "sid-mine", [_touch_line("T", "worker.py")])

    answer = claim_index.classify_paths(
        "sid-mine", ["worker.py"], sessions_dir=str(tmp_path)
    )

    assert answer.by_path["worker.py"].verdict == claim_index.OWNERSHIP_MINE


def test_classify_paths_normalizes_the_callers_path_dialect(tmp_path: Path) -> None:
    _session_touched(tmp_path, "sid-mine", [_touch_line("T", "pkg/mod.py")])

    answer = claim_index.classify_paths(
        "sid-mine", [r"pkg\mod.py"], sessions_dir=str(tmp_path)
    )

    assert answer.by_path[r"pkg\mod.py"].verdict == claim_index.OWNERSHIP_MINE


def test_classify_paths_spawns_no_subprocess(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    def _explode(*args, **kwargs):  # pragma: no cover - must never run
        raise AssertionError("classify_paths spawned a subprocess: %r" % (args,))

    monkeypatch.setattr(subprocess, "run", _explode)
    monkeypatch.setattr(subprocess, "Popen", _explode)
    monkeypatch.setattr(subprocess, "check_output", _explode)

    _session_touched(tmp_path, "sid-mine", [_touch_line("T", "a.py")])

    answer = claim_index.classify_paths(
        "sid-mine", ["a.py"], sessions_dir=str(tmp_path)
    )

    assert answer.by_path["a.py"].verdict == claim_index.OWNERSHIP_MINE


def test_commit_set_names_peer_only_claims_separately_from_contested(tmp_path: Path) -> None:
    _session_touched(tmp_path, "sid-mine", [_touch_line("T", "mine.py"), _touch_line("T", "shared.py")])
    _session_touched(tmp_path, "sid-peer", [_touch_line("T", "shared.py"), _touch_line("T", "theirs.py")])

    result = claim_index.commit_set("sid-mine", sessions_dir=str(tmp_path))

    assert result.paths == ["mine.py"]
    assert result.contested == {"shared.py": ["sid-peer"]}
    assert result.peers == {"theirs.py": ["sid-peer"]}


def test_commit_set_peers_excludes_a_path_nobody_holds(tmp_path: Path) -> None:
    _session_touched(tmp_path, "sid-mine", [_touch_line("T", "mine.py")])

    result = claim_index.commit_set("sid-mine", sessions_dir=str(tmp_path))

    assert result.peers == {}


def test_commit_set_peers_drops_a_released_peer_claim(tmp_path: Path) -> None:
    _session_touched(
        tmp_path,
        "sid-peer",
        [
            _touch_line("T", "theirs.py"),
            _touch_line("R", "theirs.py", when="2026-08-08T11:00:00.000000Z"),
        ],
    )

    result = claim_index.commit_set("sid-mine", sessions_dir=str(tmp_path))

    assert result.peers == {}


def test_ac18_rebuild_cap_is_immune_to_time_monotonic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """AC18's second half, pin (not redo): confirm
    ``REBUILD_PROCESS_TIME_CAP_SECS`` is read against ``time.process_time()``,
    never ``time.monotonic()``. Freezes ``time.monotonic`` at a value that
    would trip an old-style wall-clock deadline instantly (module-wide, for
    the whole rebuild) while leaving the real ``time.process_time()`` free
    to advance normally -- a rebuild that still completes proves nothing in
    this module reads the frozen clock at all, closing the exact gap the
    module docstring names (a wall-clock cap "measures PEER LOAD, not this
    index's cost" at 50-70 concurrent sessions)."""
    base = str(tmp_path)
    _session_touched(base, "sess-a", [_touch_line("T", "foo.py")])
    _session_touched(base, "sess-b", [_touch_line("T", "bar.py")])

    monkeypatch.setattr(claim_index.time, "monotonic", lambda: 1e12)

    state = claim_index.rebuild(sessions_dir=base)

    assert state.complete is True
    assert state.abort_cause is None
    assert state.claims == {"foo.py": ["sess-a"], "bar.py": ["sess-b"]}


def test_ac18_lookup_cap_withheld_returns_unanswerable_never_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """AC18's second half, other direction: a cap that withholds returns
    C3's typed ``UNANSWERABLE`` signal, never a silent empty set. Already
    exercised via ``REBUILD_PROCESS_TIME_CAP_SECS=-1.0`` above
    (``test_lookup_cap_exceeded_resolves_unanswerable_not_unclaimed``); this
    is the same property driven through the process-time construction
    instead, so the pin does not depend on the wall-clock-shaped patch
    surviving a future edit to that constant's own semantics."""
    base = str(tmp_path)
    _session_touched(base, "sess-a", [_touch_line("T", "foo.py")])
    _session_touched(base, "sess-b", [_touch_line("T", "bar.py")])

    ticks = iter([0.0, 0.0, 10_000.0] + [10_000.0] * 64)
    monkeypatch.setattr(claim_index.time, "process_time", lambda: next(ticks))

    result = claim_index.lookup(["foo.py", "bar.py"], sessions_dir=base)

    assert result.complete is False
    assert result.abort_cause == claim_index.ABORT_CAUSE_CAP_EXCEEDED
    # sess-a sorts first and is consumed before the deadline trips; sess-b
    # is never reached -- its resolved-known claim (`foo.py`) is NOT
    # downgraded to UNANSWERABLE by the abort (a peer claim the walk DID
    # reach is a fact the abort does not undo), while the path the walk
    # never reached comes back UNANSWERABLE, never a silent `[]`.
    assert result["foo.py"] == ["sess-a"]
    assert result["bar.py"] == [claim_index.UNANSWERABLE]


def _projected_depth(rank: int, claimant_count: int) -> int:
    """Events for the claimant at sorted position *rank* of
    *claimant_count*, reproducing the depth distribution MEASURED off the
    live corpus rather than a chosen number.

    See `_MEASURED_DEPTH_DECILES` for the measurement. The tail is
    reproduced explicitly because it is where a per-claimant read cost
    concentrates: p95, p99 and the single deepest claimant each get their
    measured value instead of being flattened into the top decile.
    """
    quantile = rank / claimant_count
    if quantile >= 1.0 - (1.0 / claimant_count):
        return _MEASURED_DEPTH_MAX
    if quantile >= 0.99:
        return _MEASURED_DEPTH_P99
    if quantile >= 0.95:
        return _MEASURED_DEPTH_P95
    return _MEASURED_DEPTH_DECILES[int(quantile * 10)]


def _write_projected_claimant(base: Path, index: int, depth: int) -> None:
    sid = f"projected-claimant-{index:05d}"
    sink = base / sid / "touch-record.jsonl"
    sink.parent.mkdir(parents=True, exist_ok=True)
    ts = 1_700_000_000.0
    lines = []
    for i in range(depth):
        verb = touch_record.VERB_RELEASE if i % 5 == 0 else touch_record.VERB_TOUCH
        lines.append(
            touch_record.encode_line(
                session_id=sid,
                agent_id=None,
                verb=verb,
                path=f"file_{i % 1000}.py",
                timestamp=ts + i * 0.01,
            )
        )
    sink.write_bytes(b"".join(lines))


def _write_projected_empty_dir(base: Path, index: int) -> None:
    """A session directory carrying NO touch record at all.

    WHY THIS DIRECTORY IS THE POINT, NOT PADDING. 221 of the live corpus's
    491 candidate directories are this shape, and each one is the EXPENSIVE
    case: `_has_claim_surface` short-circuits on `os.path.isfile` for a
    claimant that HAS a live sink, so only a sink-less directory falls
    through to `discover_family`, which `scandir`s it to look for rotated
    generations that (measured: zero anywhere on the box) are not there.
    That fall-through is 20.27ms of the live walk's ~33ms enumerate cost.

    Corpus C modelled 50 directories that ALL had live sinks -- zero
    fall-throughs -- which is why it reported a 0.39ms enumerate floor for
    a corpus whose real floor is two orders of magnitude higher.
    """
    (base / f"projected-empty-{index:05d}").mkdir(parents=True, exist_ok=True)


def _write_rebuild_driver(
    driver_path: Path, sessions_dir: Path, cap_secs: Optional[float] = None
) -> None:
    """Driver that times one `rebuild()` over `sessions_dir`.

    `cap_secs` lifts `REBUILD_PROCESS_TIME_CAP_SECS` out of the way so the
    WORK can be priced.

    WHY THAT IS NOT CHEATING, AND WHY THE DEFAULT WOULD BE. `rebuild()`
    self-aborts the moment its own cap is exceeded and returns
    `complete=False, abort_cause='cap_exceeded'`. Timing the capped call
    therefore measures the CAP, not the walk: at Corpus C it returns
    ~500ms whatever the corpus costs, because ~500ms is when it gives up
    (measured: 531ms capped, having reached 16 of 50 peers, vs 766ms for
    the complete walk). A number pinned to its own governor cannot answer
    "is this site under the bar" -- it can only ever say "the cap works".
    That is how a 541.48ms figure survived this whole workstream looking
    like a near-miss when the real cost is half again the brightline.
    """
    cap_line = (
        f"claim_index.REBUILD_PROCESS_TIME_CAP_SECS = {cap_secs!r}\n"
        if cap_secs is not None
        else ""
    )
    script = textwrap.dedent(
        f"""\
        import sys
        sys.path.insert(0, {str(Path(__file__).resolve().parents[3])!r})
        from coordinator_core.session import claim_index
        """
    ) + cap_line + textwrap.dedent(
        f"""\
        state = claim_index.rebuild(sessions_dir={str(sessions_dir)!r})
        print(state.complete, len(state.claims), state.abort_cause)
        """
    )
    driver_path.write_text(script, encoding="utf-8")


def _write_rebuild_floor_driver(driver_path: Path) -> None:
    """The AC18 driver with `rebuild()` removed and nothing else changed.

    NEGATIVE SPEC -- this must stay byte-identical to `_write_rebuild_driver`
    above its `rebuild()` call, imports included. Its whole job is to price
    the interpreter start and the `claim_index` import graph so they can be
    subtracted out; a floor that imports less than the real driver
    under-states the floor and over-states `rebuild()`, which is the same
    apples-to-oranges error in the opposite direction.
    """
    script = textwrap.dedent(
        f"""\
        import sys
        sys.path.insert(0, {str(Path(__file__).resolve().parents[3])!r})
        from coordinator_core.session import claim_index
        """
    )
    driver_path.write_text(script, encoding="utf-8")


#: THE LIVE CORPUS, MEASURED 2026-08-27 -- not a chosen width.
#: `.git/coordinator-sessions/` on this box, read through
#: `_enumerate_claim_sinks` itself (session dirs plus `.agents/`), after
#: 43.7 days of accumulation with NO retention prune of claimant dirs.
#: Re-measure with the probe recorded in
#: docs/research/spike-verdicts/2026-08-27-corpus-c-is-wrong-on-both-axes-
#: and-the-fingerprint-prize-collapses-at-real-width.md before changing any
#: figure below; none of them is an estimate.
_MEASURED_CANDIDATE_DIRS = 491
_MEASURED_CLAIMANTS = 270
_MEASURED_EVENTS = 2561
_MEASURED_WINDOW_DAYS = 43.7
_MEASURED_DEPTH_DECILES = (0, 1, 2, 3, 4, 5, 7, 10, 12, 16)
_MEASURED_DEPTH_P95 = 33
_MEASURED_DEPTH_P99 = 70
_MEASURED_DEPTH_MAX = 169

#: THE PROJECTION, and the one judgement call in this fixture: one year of
#: the SAME measured accumulation rate. Claimant directories are never
#: pruned (no retention mechanism exists -- see the problem doc's Item 0),
#: so the corpus grows monotonically and the only free variable is the
#: horizon. One year is stated, not derived; every other number here is
#: measured and scales from it.
_PROJECTION_HORIZON_DAYS = 365.0
_PROJECTION_FACTOR = _PROJECTION_HORIZON_DAYS / _MEASURED_WINDOW_DAYS
_PROJECTED_CLAIMANTS = round(_MEASURED_CLAIMANTS * _PROJECTION_FACTOR)
_PROJECTED_EMPTY_DIRS = (
    round(_MEASURED_CANDIDATE_DIRS * _PROJECTION_FACTOR) - _PROJECTED_CLAIMANTS
)

#: CORPUS C (50 peers x 5000 lines, and C0's 541.48ms against it) IS
#: RETIRED as a width, 2026-08-27, by measurement and NOT to make anything
#: green. Its constants are deleted rather than left unreferenced: it was
#: wrong on BOTH axes in OPPOSITE directions -- 5.2x UNDER on claimant
#: count (the axis the pre-parse floor scales with) and 35x OVER on
#: per-claimant depth -- and its 5000-line single sink is a shape no live
#: writer can emit, since `MAX_RECORD_BYTES` is 256KiB at a measured 197.5
#: bytes/event, so rotation fires near 1327 events per generation. Do not
#: reinstate it as a comparison baseline; a retired width is not a datum.
#:
#: `rebuild()` over the corpus that ACTUALLY exists today, cap lifted,
#: process time, two independent runs: 61.458ms both times -- 12.3% of the
#: brightline, `complete=True`, no cap abort. There is no LIVE breach at
#: this site. The gate below asserts against the PROJECTED width instead,
#: which is the honest question: does a year of unpruned accumulation
#: breach the bar.
_MEASURED_TODAY_MS = 61.458
_BRIGHTLINE_MS = 500.0


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_ac18_rebuild_at_projected_corpus_width_process_time_and_spawn_count(tmp_path: Path) -> None:
    """AC18's gate: `claim_index.rebuild()` at ONE YEAR of the corpus growth
    this box actually exhibits, as process time and spawn count via
    `batched_process_time_ms`, never wall clock.

    NO LONGER `designed_red`, and NOT because anything was narrowed to make
    it green. The width was CHANGED on 2026-08-27 and the assertion was
    not; the change WIDENED the axis that costs, 45x on claimant count
    (50 -> 2255) and 8.4x on directory count, and the site passes anyway at
    **390.625ms** -- 109ms under the bar. AC18 is MET at every width that
    can be defended. See `_MEASURED_*` / `_PROJECTED_*` above for the
    measurement that retired the old one.

    RE-MEASURED 2026-09-01, and the crossing has arrived. In-process, over
    a fresh fixture of this exact width (2255 claimants x 5 events + 1846
    sink-less dirs), best-of-3 `time.process_time`: **515.6ms** -- one
    Windows timer tick over the 500ms bar, against the 390.625ms this
    docstring recorded on 2026-08-27. So this gate is now legitimately RED,
    and it is red for the reason the paragraph below predicted rather than
    for any regression in `rebuild()` itself: nothing prunes claimant
    directories, and the corpus kept growing. It was NOT caused by the
    `recorded_name` field added to `rebuild()` on 2026-09-01 (plan
    `2026-09-01-the-claim-record-carries-the-name`) -- that is per-claimant
    dict work, and the same measurement with and without it does not move
    515.6ms by the 125ms the gap would require.

    DO NOT NARROW THIS ASSERTION TO MAKE IT GREEN. The bar is the bar; what
    is owed is bounding the corpus, per the paragraph below.

    Beware the subprocess harness's own number here: through
    `batched_process_time_ms` the same walk reported 687.5ms and 928.1ms on
    two runs the same hour, against 515.6ms measured in-process. The
    subprocess arm builds the fixture and pays disk cost on a box carrying
    dozens of concurrent sessions, and the floor subtraction does not remove
    it. Price the walk in-process before believing a number from this gate.

    THE FINDING THAT SURVIVES, and it is not this assertion. Two points on
    the growth curve -- 61.458ms at the corpus that exists (43.7d) and
    390.625ms at one year of the same accumulation -- put the brightline
    crossing at roughly **472 days, about 15.5 months**, and NOTHING PRUNES
    CLAIMANT DIRECTORIES. This gate going green does not retire the item;
    it re-dates it. What answers it is bounding the corpus (shape (c) in
    the problem doc), not making a large one cheaper to re-read.

    WHY THE WIDTH CHANGED. This gate used to assert at Corpus C -- 50 peers
    x 5000 lines -- inherited unexamined from C0 and never once validated
    against disk. Measured through this module's own enumerator, that width
    is wrong on BOTH axes in OPPOSITE directions: the live corpus carries
    **270 claimants, not 50** (5.2x MORE), each holding a median of **5**
    events and at most **169**, not 5000 (35x FEWER). `rebuild()`'s
    pre-parse floor scales with CLAIMANT COUNT, so the fixture was
    understating the axis that costs while overstating the one that does
    not.

    WHAT THAT COST. Corpus C's 50 directories all carry live sinks, so
    `_has_claim_surface` short-circuits on `isfile` for every one of them
    and the fixture reports a 0.39ms enumerate floor. The live corpus has
    **221 of 491 candidate directories with no sink at all**, and each
    falls through to `discover_family`, which `scandir`s it to find rotated
    generations that do not exist. Real enumerate floor: **21.5ms**, of
    which 20.27ms is that fall-through and 12.71ms is `em-session-id.txt`
    back-pointer opens, against a bare walk of 0.41ms. Two orders of
    magnitude, entirely invisible to the old fixture. `_write_projected_
    empty_dir` exists to stop that recurring.

    THERE IS NO LIVE BREACH AT THIS SITE. Cap lifted, over the corpus that
    exists today, twice: **61.458ms** -- 12.3% of the brightline,
    `complete=True`, no cap abort. The 541 / 537ms figures this workstream
    ran on were a capped call timing its own cap (see
    `_write_rebuild_driver`) at a width that has never existed here.

    WHAT THIS GATE THEREFORE ASKS: nothing prunes claimant directories --
    no retention mechanism exists -- so the corpus grows monotonically and
    the honest question is whether a year of the SAME accumulation breaches
    the bar. Measured answer: no, at 78% of it.

    Spawn count is 1.0 -- pure in-process CPU, so no batching or
    spawn-cutting fix reaches it. But the profile that follows from the
    corrected width is NOT the parse-bound one Corpus C showed (~72% in
    `decode_line`): at real proportions roughly half the walk is
    per-claimant syscalls before a byte is decoded. "Read less, do not
    parse faster" survives; WHAT to read less of has changed, and shape (c)
    -- bound the corpus -- is the shape that answers this gate, not the
    fingerprinted cache, whose own floor is 57% of the walk it replaces.

    NEGATIVE SPEC. Do not narrow the corpus and do not re-cap this driver
    to make this green. The width above moved on measurement, with the
    measurement recorded; that is the ONLY licence there is for touching
    it."""
    base = tmp_path / "projected-corpus"
    base.mkdir(parents=True, exist_ok=True)
    for rank in range(_PROJECTED_CLAIMANTS):
        _write_projected_claimant(
            base, rank, _projected_depth(rank, _PROJECTED_CLAIMANTS)
        )
    for index in range(_PROJECTED_EMPTY_DIRS):
        _write_projected_empty_dir(base, index)

    driver = tmp_path / "rebuild_driver.py"
    _write_rebuild_driver(driver, base, cap_secs=600.0)

    floor_driver = tmp_path / "rebuild_floor_driver.py"
    _write_rebuild_floor_driver(floor_driver)

    floor = batched_process_time_ms([sys.executable, str(floor_driver)], k=5)
    result = batched_process_time_ms([sys.executable, str(driver)], k=5)

    assert floor["rc"] == 0, f"floor driver failed: {floor!r}"
    assert result["rc"] == 0, f"rebuild driver failed: {result!r}"

    rebuild_only_ms = round(result["process_time_ms"] - floor["process_time_ms"], 3)
    delta_vs_today = round(rebuild_only_ms - _MEASURED_TODAY_MS, 3)
    delta_vs_bar = round(rebuild_only_ms - _BRIGHTLINE_MS, 3)
    verdict = "PASSES" if rebuild_only_ms <= _BRIGHTLINE_MS else "FAILS"
    procs_excess = round(result["procs_per_call"] - floor["procs_per_call"], 3)
    detail = (
        f"AC18 projected-width rebuild(): rebuild_only="
        f"{rebuild_only_ms}ms (total {result['process_time_ms']}ms minus "
        f"{floor['process_time_ms']}ms interpreter+import floor) "
        f"procs_per_call={result['procs_per_call']} (floor "
        f"{floor['procs_per_call']}, excess "
        f"{procs_excess}) (k={result['k']}) at "
        f"{_PROJECTED_CLAIMANTS} claimants + {_PROJECTED_EMPTY_DIRS} "
        f"sink-less dirs -- {_PROJECTION_HORIZON_DAYS:.0f}d of the growth "
        f"measured over {_MEASURED_WINDOW_DAYS}d "
        f"({_MEASURED_CLAIMANTS} claimants, {_MEASURED_EVENTS} events, "
        f"{_MEASURED_TODAY_MS}ms today, delta {delta_vs_today}ms) vs the "
        f"{_BRIGHTLINE_MS}ms brightline (delta {delta_vs_bar}ms) -- "
        f"AC18 {verdict}."
    )
    print(detail)
    # DIFFERENTIAL, not absolute -- for the same reason `rebuild_only_ms`
    # subtracts the floor rather than asserting against the total. Measured
    # 2026-09-01: a driver whose entire body is `print('x')`, importing no
    # coordinator module and calling no `rebuild()`, also reports
    # `procs_per_call=2.0` through this harness on Windows. The absolute
    # `== 1.0` form therefore priced the HARNESS, not the code under test,
    # and could not pass on this box whatever `rebuild()` did -- a live gate
    # red for a reason no change to `claim_index` could ever clear.
    #
    # What the assertion is actually for survives intact and is what is
    # asserted here: `rebuild()` must spawn NO subprocess BEYOND what
    # importing its own module graph already costs. The floor driver is
    # byte-identical to the real one above its `rebuild()` call (see
    # `_write_rebuild_floor_driver`'s negative spec), so any excess is
    # `rebuild()`'s and nothing else's. Independently corroborated the same
    # day by instrumenting `subprocess.run` across a live `rebuild()` over a
    # synthetic 30-session / 600-event corpus: zero calls.
    #
    # procs_per_call moves in exact 1/k steps under a job object -- no noise
    # for a tolerance to absorb; do not widen `abs=0.01`.
    assert procs_excess == pytest.approx(0.0, abs=0.01), (
        f"a pure-Python rebuild driver must spawn no subprocess of its own "
        f"BEYOND its import floor: driver={result['procs_per_call']} "
        f"floor={floor['procs_per_call']} excess={procs_excess}. {detail}"
    )
    assert rebuild_only_ms <= _BRIGHTLINE_MS, (
        f"AC18 UNMET: {detail}"
    )


def _spy_on_sink_reads(monkeypatch):
    reads = []
    real = claim_index._read_stream_claims

    def _spy(sink):
        reads.append(os.path.dirname(sink))
        return real(sink)

    monkeypatch.setattr(claim_index, "_read_stream_claims", _spy)
    return reads


def _count_walks(monkeypatch):
    walks = []
    real = claim_index._walk

    def _counting(*args, **kwargs):
        walks.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(claim_index, "_walk", _counting)
    return walks


def _bystanders(base, count: int = 6) -> None:
    for i in range(count):
        _session_touched(base, f"bystander-{i}", [_touch_line("T", f"other{i}.py")])


def test_indexed_lookup_reads_only_the_found_claimants_sinks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = str(tmp_path / "sessions")
    _bystanders(base)
    _session_touched(base, "peer", [_touch_line("T", "a.py")])
    assert claim_index.lookup(["a.py"], sessions_dir=base) == {"a.py": ["peer"]}

    reads = _spy_on_sink_reads(monkeypatch)
    walks = _count_walks(monkeypatch)
    result = claim_index.lookup(["a.py", "never-claimed.py"], sessions_dir=base)

    assert result == {"a.py": ["peer"], "never-claimed.py": []}
    assert set(reads) == {os.path.join(base, "peer")}
    assert walks == []


def test_indexed_lookup_drops_a_released_claim_and_sees_a_later_one(tmp_path: Path) -> None:
    base = str(tmp_path / "sessions")
    _session_touched(base, "peer", [_touch_line("T", "a.py")])
    assert claim_index.lookup(["a.py"], sessions_dir=base) == {"a.py": ["peer"]}

    _session_touched(base, "peer", [_touch_line("R", "a.py", "2026-08-08T10:00:01.000000Z")])
    assert claim_index.lookup(["a.py"], sessions_dir=base) == {"a.py": []}

    _session_touched(base, "late", [_touch_line("T", "a.py", "2026-08-08T10:00:02.000000Z")])
    assert claim_index.lookup(["a.py"], sessions_dir=base) == {"a.py": ["late"]}


def test_indexed_held_by_comes_from_the_found_claimants_sinks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = str(tmp_path / "sessions")
    _bystanders(base)
    _session_touched(base, "peer", [_touch_line("T", "a.py"), _touch_line("T", "b.py")])
    _agent_touched(base, "agent1", "peer", [_touch_line("T", "c.py")])
    assert claim_index.lookup(["a.py"], sessions_dir=base).held_by == {
        "peer": ["a.py", "b.py", "c.py"]
    }

    reads = _spy_on_sink_reads(monkeypatch)
    result = claim_index.lookup(["a.py"], sessions_dir=base)

    assert result.held_by == {"peer": ["a.py", "b.py", "c.py"]}
    assert set(reads) == {
        os.path.join(base, "peer"),
        os.path.join(base, ".agents", "agent1"),
    }


def test_missing_index_stamp_rebuilds_once_then_serves(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = str(tmp_path / "sessions")
    _session_touched(base, "peer", [_touch_line("T", "a.py")])
    claim_index.lookup(["a.py"], sessions_dir=base)
    index_dir = touch_record.claim_index_dir(base)
    os.remove(os.path.join(index_dir, touch_record.CLAIM_INDEX_COMPLETE))
    walks = _count_walks(monkeypatch)

    assert claim_index.lookup(["a.py"], sessions_dir=base) == {"a.py": ["peer"]}
    assert claim_index.lookup(["a.py"], sessions_dir=base) == {"a.py": ["peer"]}

    assert len(walks) == 1


def test_a_format_version_change_rebuilds_once_then_serves(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = str(tmp_path / "sessions")
    _session_touched(base, "peer", [_touch_line("T", "a.py")])
    claim_index.lookup(["a.py"], sessions_dir=base)
    monkeypatch.setattr(touch_record, "CLAIM_INDEX_VERSION", touch_record.CLAIM_INDEX_VERSION + 1)
    walks = _count_walks(monkeypatch)

    assert claim_index.lookup(["a.py"], sessions_dir=base) == {"a.py": ["peer"]}
    assert claim_index.lookup(["a.py"], sessions_dir=base) == {"a.py": ["peer"]}

    assert len(walks) == 1


def test_an_unreadable_path_stream_rebuilds_once_then_serves(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = str(tmp_path / "sessions")
    _session_touched(base, "peer", [_touch_line("T", "a.py")])
    claim_index.lookup(["a.py"], sessions_dir=base)
    stream = touch_record.claim_index_file(touch_record.claim_index_dir(base), "p", "a.py")
    os.remove(stream)
    os.mkdir(stream)
    walks = _count_walks(monkeypatch)

    assert claim_index.lookup(["a.py"], sessions_dir=base) == {"a.py": ["peer"]}
    assert claim_index.lookup(["a.py"], sessions_dir=base) == {"a.py": ["peer"]}

    assert len(walks) == 1


def test_a_failed_index_append_leaves_the_claim_written_and_the_next_lookup_correct(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = str(tmp_path / "sessions")
    _session_touched(base, "early", [_touch_line("T", "a.py")])
    claim_index.lookup(["a.py"], sessions_dir=base)
    real = touch_record.atomic_append.append_line

    def _fail_for_index(target, encoded, **kw):
        if "-claim-index" in str(target):
            raise OSError("index volume full")
        return real(target, encoded, **kw)

    monkeypatch.setattr(touch_record.atomic_append, "append_line", _fail_for_index)
    _session_touched(base, "late", [_touch_line("T", "b.py")])
    monkeypatch.setattr(touch_record.atomic_append, "append_line", real)
    stamp = os.path.join(
        touch_record.claim_index_dir(base), touch_record.CLAIM_INDEX_COMPLETE
    )
    assert not os.path.exists(stamp)
    walks = _count_walks(monkeypatch)

    assert claim_index.lookup(["a.py", "b.py"], sessions_dir=base) == {
        "a.py": ["early"],
        "b.py": ["late"],
    }
    assert claim_index.lookup(["b.py"], sessions_dir=base) == {"b.py": ["late"]}

    assert len(walks) == 1 and os.path.exists(stamp)


def test_an_incomplete_build_leaves_no_stamp_and_builds_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = str(tmp_path / "sessions")
    _session_touched(base, "peer", [_touch_line("T", "a.py")])
    real = claim_index._read_stream_claims

    def _unreadable(sink):
        read = claim_index._ClaimRead(({}, False))
        read.held_kind = {}
        return read

    monkeypatch.setattr(claim_index, "_read_stream_claims", _unreadable)
    result = claim_index.lookup(["a.py"], sessions_dir=base)
    assert result == {"a.py": [claim_index.UNANSWERABLE]} and not result.complete
    stamp = os.path.join(
        touch_record.claim_index_dir(base), touch_record.CLAIM_INDEX_COMPLETE
    )
    assert not os.path.exists(stamp)

    monkeypatch.setattr(claim_index, "_read_stream_claims", real)
    assert claim_index.lookup(["a.py"], sessions_dir=base) == {"a.py": ["peer"]}
    assert os.path.exists(stamp)


def test_a_claim_in_an_agent_sink_without_a_backpointer_is_found_once_one_appears(tmp_path: Path) -> None:
    base = str(tmp_path / "sessions")
    agent_dir = os.path.join(base, ".agents", "agent1")
    sink = os.path.join(agent_dir, "touch-record.jsonl")
    _append_fixture_line(sink, "owner", "agent1", _touch_line("T", "a.py"))
    _session_touched(base, "bystander", [_touch_line("T", "other.py")])
    assert claim_index.lookup(["a.py"], sessions_dir=base) == {"a.py": []}

    _write(os.path.join(agent_dir, "em-session-id.txt"), "owner\n")

    assert claim_index.lookup(["a.py"], sessions_dir=base) == {"a.py": ["owner"]}


def test_indexed_lookup_past_the_process_time_cap_is_unanswerable_not_negative(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = str(tmp_path / "sessions")
    _session_touched(base, "peer", [_touch_line("T", "a.py")])
    claim_index.lookup(["a.py"], sessions_dir=base)
    monkeypatch.setattr(claim_index, "REBUILD_PROCESS_TIME_CAP_SECS", -1.0)

    result = claim_index.lookup(["a.py"], sessions_dir=base)

    assert result.complete is False
    assert result.abort_cause == claim_index.ABORT_CAUSE_CAP_EXCEEDED
    assert result["a.py"] == [claim_index.UNANSWERABLE]


def test_a_build_whose_directory_was_reset_by_a_concurrent_build_is_not_stamped_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = str(tmp_path / "sessions")
    _session_touched(base, "peer", [_touch_line("T", "a.py")])
    index_dir = touch_record.claim_index_dir(base)
    real_walk = claim_index._walk

    def walk_then_concurrent_reset(*args, **kwargs):
        state = real_walk(*args, **kwargs)
        claim_index._begin_index(base, index_dir)
        return state

    monkeypatch.setattr(claim_index, "_walk", walk_then_concurrent_reset)

    claim_index.lookup(["a.py"], sessions_dir=base)

    assert not os.path.exists(os.path.join(index_dir, touch_record.CLAIM_INDEX_COMPLETE))


def test_an_uninterrupted_build_is_stamped_complete(tmp_path: Path) -> None:
    base = str(tmp_path / "sessions")
    _session_touched(base, "peer", [_touch_line("T", "a.py")])

    claim_index.lookup(["a.py"], sessions_dir=base)

    index_dir = touch_record.claim_index_dir(base)
    assert os.path.isfile(os.path.join(index_dir, touch_record.CLAIM_INDEX_COMPLETE))


def test_a_claim_is_reindexed_after_another_process_reset_erased_its_memoised_stream(tmp_path: Path) -> None:
    base = str(tmp_path / "sessions")
    _session_touched(base, "peer", [_touch_line("T", "a.py")])
    claim_index.lookup(["a.py"], sessions_dir=base)
    stream = touch_record.claim_index_file(touch_record.claim_index_dir(base), "p", "a.py")
    os.remove(stream)

    _session_touched(base, "peer", [_touch_line("T", "a.py", "2026-08-08T11:00:00.000000Z")])

    assert os.path.isfile(stream)


def test_index_names_unchanged_file_is_not_reread_and_change_is_seen(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import builtins

    claim_index._INDEX_NAMES_CACHE.clear()
    f = tmp_path / "p.idx"
    f.write_bytes(b"a/s1\n")
    assert claim_index._read_index_names(str(f)) == {"a/s1"}

    opened = []
    real_open = builtins.open

    def spy(p, *a, **k):
        opened.append(str(p))
        return real_open(p, *a, **k)

    monkeypatch.setattr(builtins, "open", spy)
    got = claim_index._read_index_names(str(f))
    got.add("mutated")
    assert claim_index._read_index_names(str(f)) == {"a/s1"}
    assert opened == []

    f.write_bytes(b"a/s1\nb/s2\n")
    assert claim_index._read_index_names(str(f)) == {"a/s1", "b/s2"}
    f.unlink()
    assert claim_index._read_index_names(str(f)) is None


def _count_decodes(monkeypatch):
    decoded = []
    real = touch_record.decode_line

    def spy(line):
        decoded.append(line)
        return real(line)

    monkeypatch.setattr(touch_record, "decode_line", spy)
    return decoded


def test_a_sink_that_only_grew_is_folded_from_its_previous_offset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = str(tmp_path / "sessions")
    _session_touched(
        base,
        "peer",
        [_touch_line("T", f"f{i}.py") for i in range(20)] + [_touch_line("R", "f0.py")],
    )
    touch_record._FOLD_CACHE.clear()
    assert claim_index.lookup(["f1.py", "f0.py"], sessions_dir=base) == {
        "f1.py": ["peer"],
        "f0.py": [],
    }

    decoded = _count_decodes(monkeypatch)
    assert claim_index.lookup(["f1.py"], sessions_dir=base) == {"f1.py": ["peer"]}
    assert decoded == []

    _session_touched(
        base,
        "peer",
        [_touch_line("R", "f1.py", "2026-08-08T11:00:00.000000Z"), _touch_line("T", "f0.py", "2026-08-08T11:00:01.000000Z")],
    )
    assert claim_index.lookup(["f1.py", "f0.py"], sessions_dir=base) == {
        "f1.py": [],
        "f0.py": ["peer"],
    }
    assert len(decoded) == 2


def test_a_grown_sink_with_a_torn_tail_folds_only_complete_lines_then_the_rest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = str(tmp_path / "sessions")
    _session_touched(base, "peer", [_touch_line("T", "a.py")])
    sink = os.path.join(base, "peer", "touch-record.jsonl")
    touch_record._FOLD_CACHE.clear()
    claim_index.lookup(["a.py"], sessions_dir=base)

    _session_touched(base, "donor", [_touch_line("R", "a.py", "2026-08-08T12:00:00.000000Z")])
    with open(os.path.join(base, "donor", "touch-record.jsonl"), "rb") as fh:
        line = fh.read()
    with open(sink, "ab") as fh:
        fh.write(line[:10])
    assert claim_index.lookup(["a.py"], sessions_dir=base) == {"a.py": ["peer"]}

    with open(sink, "ab") as fh:
        fh.write(line[10:])
    assert claim_index.lookup(["a.py"], sessions_dir=base)["a.py"] == []


def test_a_sink_rewritten_larger_than_its_folded_prefix_is_read_whole(tmp_path: Path) -> None:
    base = str(tmp_path / "sessions")
    _session_touched(base, "peer", [_touch_line("T", "a.py")])
    sink = os.path.join(base, "peer", "touch-record.jsonl")
    touch_record._FOLD_CACHE.clear()
    assert claim_index.lookup(["a.py"], sessions_dir=base) == {"a.py": ["peer"]}

    os.remove(sink)
    _session_touched(
        base,
        "peer",
        [_touch_line("T", "zzzzzz.py"), _touch_line("T", "yyyyyy.py"), _touch_line("R", "a.py", "2026-08-08T12:00:00.000000Z")],
    )
    assert claim_index.lookup(["a.py", "zzzzzz.py"], sessions_dir=base) == {
        "a.py": [],
        "zzzzzz.py": ["peer"],
    }


def test_held_by_is_folded_on_first_read_not_by_the_lookup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = str(tmp_path / "sessions")
    _session_touched(base, "peer", [_touch_line("T", "a.py")])
    agent_dir = os.path.join(base, ".agents", "ag1")
    _write(os.path.join(agent_dir, "em-session-id.txt"), "peer\n")
    _append_fixture_line(
        os.path.join(agent_dir, "touch-record.jsonl"), "ag1", "ag1", _touch_line("T", "other.py")
    )
    claim_index.lookup(["a.py"], sessions_dir=base)

    touch_record._FOLD_CACHE.clear()
    folded = []
    real = touch_record.read_stream_claims_and_held_kind

    def spy(sink):
        folded.append(os.path.basename(os.path.dirname(str(sink))))
        return real(sink)

    monkeypatch.setattr(touch_record, "read_stream_claims_and_held_kind", spy)
    result = claim_index.lookup(["a.py"], sessions_dir=base)

    assert result == {"a.py": ["peer"]}
    assert folded == ["peer"]
    assert result.held_by == {"peer": ["a.py", "other.py"]}
    assert "ag1" in folded
    assert result.held_by == {"peer": ["a.py", "other.py"]}


def test_concurrent_cold_lookups_fold_each_sink_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = str(tmp_path / "sessions")
    for i in range(4):
        _session_touched(base, f"s{i}", [_touch_line("T", "hot.py")])
    claim_index.lookup(["hot.py"], sessions_dir=base)
    touch_record._FOLD_CACHE.clear()

    reads = []
    real_read = Path.read_bytes

    def slow(self) -> bytes:
        if self.name == "touch-record.jsonl":
            reads.append(str(self))
            time.sleep(0.05)
        return real_read(self)

    monkeypatch.setattr(Path, "read_bytes", slow)
    barrier = threading.Barrier(8)
    answers = []

    def run() -> None:
        barrier.wait()
        answers.append(claim_index.lookup(["hot.py"], sessions_dir=base)["hot.py"])

    workers = [threading.Thread(target=run) for _ in range(8)]
    for w in workers:
        w.start()
    for w in workers:
        w.join()

    assert answers == [["s0", "s1", "s2", "s3"]] * 8
    assert len(reads) == 4 and len(set(reads)) == 4


def test_read_index_names_cache_serves_crlf_file(tmp_path: Path) -> None:
    index = tmp_path / "idx.txt"
    index.write_bytes(b"a/touch-record.jsonl\r\nb/touch-record.jsonl\r\n")
    claim_index._INDEX_NAMES_CACHE.clear()
    first = claim_index._read_index_names(str(index))
    assert first == {"a/touch-record.jsonl", "b/touch-record.jsonl"}
    assert str(index) in claim_index._INDEX_NAMES_CACHE
    assert claim_index._read_index_names(str(index)) == first


def test_dir_claim_listing_distinguishes_live_only_from_rotated(tmp_path: Path) -> None:
    live = tmp_path / "live"
    live.mkdir()
    (live / "touch-record.jsonl").write_bytes(b"")
    both = tmp_path / "both"
    both.mkdir()
    (both / "touch-record.jsonl").write_bytes(b"")
    (both / "touch-record.jsonl.rotated-1700000000000-1-1.jsonl").write_bytes(b"")
    empty = tmp_path / "empty"
    empty.mkdir()
    assert touch_record.dir_claim_listing(str(live)) == (True, False, True)
    assert touch_record.dir_claim_listing(str(both)) == (True, False, False)
    assert touch_record.dir_claim_listing(str(empty)) == (False, False, False)
    assert touch_record.dir_claim_listing(str(tmp_path / "missing")) == (False, False, False)


def test_served_lookup_cap_exceeded_in_key_loop_is_unanswerable_not_unclaimed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = str(tmp_path)
    _session_touched(base, "sess-a", [_touch_line("T", "foo.py")])
    assert claim_index.lookup(["foo.py"], sessions_dir=base) == {"foo.py": ["sess-a"]}

    monkeypatch.setattr(claim_index, "REBUILD_PROCESS_TIME_CAP_SECS", -1.0)
    result = claim_index.lookup(["foo.py", "bar.py"], sessions_dir=base)

    assert result == {"foo.py": [claim_index.UNANSWERABLE], "bar.py": [claim_index.UNANSWERABLE]}
    assert result.complete is False
    assert result.abort_cause == claim_index.ABORT_CAUSE_CAP_EXCEEDED
