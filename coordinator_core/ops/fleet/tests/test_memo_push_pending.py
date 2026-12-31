"""Durable push-pending records round-trip under the sender outbox."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.fleet import _memo_push_pending as pp
from coordinator_core.testing import git_setup
from coordinator_core.ops.fleet._outbox_enum import outbox_dir
from coordinator_core.win_portability import no_console_creationflags

_SHA_A = "a" * 40
_SHA_B = "b" * 40


def _record(sha: str = _SHA_A, **over) -> dict:
    row = {
        "receiver_root": "recv",
        "remote": "origin",
        "branch": "work/day",
        "path": "cross-repo/inbox/m.md",
        "blob_sha": "c" * 40,
        "message": "deliver\n",
        "commit_sha": sha,
        "parent_sha": "d" * 40,
    }
    row.update(over)
    return row


def test_round_trip_under_outbox_push_pending(tmp_path: Path) -> None:
    path = pp.write_pending(tmp_path, _record())

    assert path == outbox_dir(tmp_path) / "push-pending" / f"{_SHA_A}.json"
    rows = pp.list_pending(tmp_path)
    assert len(rows) == 1
    assert rows[0]["commit_sha"] == _SHA_A
    assert rows[0]["attempts"] == 0
    assert rows[0]["last_error"] == ""
    assert "record_path" not in json.loads(path.read_text(encoding="utf-8"))
    assert not list(path.parent.glob("*.tmp"))


def test_remove_deletes_and_reports_absence(tmp_path: Path) -> None:
    pp.write_pending(tmp_path, _record())

    assert pp.remove_pending(tmp_path, _SHA_A) is True
    assert pp.list_pending(tmp_path) == []
    assert pp.remove_pending(tmp_path, _SHA_A) is False


def test_list_on_missing_dir_is_empty(tmp_path: Path) -> None:
    assert pp.list_pending(tmp_path) == []


def test_bump_attempt_counts_and_keeps_record(tmp_path: Path) -> None:
    pp.write_pending(tmp_path, _record())

    first = pp.bump_attempt(pp.list_pending(tmp_path)[0], "rejected")
    second = pp.bump_attempt(pp.list_pending(tmp_path)[0], "unreachable")

    assert first["attempts"] == 1
    assert second["attempts"] == 2
    stored = pp.list_pending(tmp_path)[0]
    assert stored["attempts"] == 2
    assert stored["last_error"] == "unreachable"
    assert stored["commit_sha"] == _SHA_A


def test_bump_after_removal_does_not_resurrect(tmp_path: Path) -> None:
    pp.write_pending(tmp_path, _record())
    stale = pp.list_pending(tmp_path)[0]
    pp.remove_pending(tmp_path, _SHA_A)

    assert pp.bump_attempt(stale, "late") is None
    assert pp.list_pending(tmp_path) == []


def test_record_past_twenty_attempts_stays_pending_and_is_due_after_backoff(tmp_path: Path) -> None:
    pp.write_pending(tmp_path, _record(attempts=40, last_attempt_at=1000.0))
    row = pp.list_pending(tmp_path)[0]

    assert pp.is_due(row, 1000.0) is False
    assert pp.is_due(row, 1000.0 + pp.BACKOFF_CEILING_S) is True
    bumped = pp.bump_attempt(row, "still down")
    assert bumped["attempts"] == 41
    assert len(pp.list_pending(tmp_path)) == 1


def test_backoff_doubles_then_holds_at_the_ceiling() -> None:
    assert pp.backoff_s(0) == 0.0
    assert pp.backoff_s(2) == 2 * pp.backoff_s(1)
    assert pp.backoff_s(10_000) == pp.BACKOFF_CEILING_S


def test_record_without_a_timestamp_is_due(tmp_path: Path) -> None:
    pp.write_pending(tmp_path, _record(attempts=5))
    assert pp.is_due(pp.list_pending(tmp_path)[0], 0.0) is True


def test_held_notice_is_claimed_once_per_period(tmp_path: Path) -> None:
    pp.write_pending(tmp_path, _record(attempts=3, last_attempt_at=500.0))
    row = pp.list_pending(tmp_path)[0]

    assert pp.claim_held_notice(row, 600.0) is True
    row = pp.list_pending(tmp_path)[0]
    assert pp.claim_held_notice(row, 700.0) is False
    assert pp.claim_held_notice(row, 600.0 + pp.HELD_NOTICE_PERIOD_S) is True


def test_retarget_writes_new_and_removes_old(tmp_path: Path) -> None:
    pp.write_pending(tmp_path, _record(_SHA_A))

    pp.retarget_pending(tmp_path, _SHA_A, _record(_SHA_B, parent_sha="e" * 40))

    rows = pp.list_pending(tmp_path)
    assert [r["commit_sha"] for r in rows] == [_SHA_B]
    assert rows[0]["parent_sha"] == "e" * 40


def test_malformed_files_are_skipped(tmp_path: Path) -> None:
    pp.write_pending(tmp_path, _record())
    root = pp.pending_dir(tmp_path)
    (root / "junk.json").write_text("{not json", encoding="utf-8")
    (root / "partial.json").write_text('{"commit_sha": "x"}', encoding="utf-8")

    assert [r["commit_sha"] for r in pp.list_pending(tmp_path)] == [_SHA_A]


def test_missing_key_and_bad_sha_are_refused(tmp_path: Path) -> None:
    row = _record()
    del row["blob_sha"]
    with pytest.raises(ValueError, match="blob_sha"):
        pp.write_pending(tmp_path, row)
    with pytest.raises(ValueError, match="hex object id"):
        pp.write_pending(tmp_path, _record("../../evil"))
    assert pp.list_pending(tmp_path) == []


_INBOX_PATH = "cross-repo/inbox/m.md"


def _git(args: list[str], cwd: Path) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True,
        **no_console_creationflags(),
    ).stdout.strip()


@pytest.fixture
def homes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    base = tmp_path / "home"
    legacy = base / ".coordinator-claude-settings"
    current = base / ".agent-coordinator-settings"
    legacy.mkdir(parents=True)
    current.mkdir()
    monkeypatch.setenv("CLAUDE_HOME", str(base))
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    return {"base": base, "legacy": legacy, "current": current}


def test_retired_root_resolves_to_current_home(homes: dict) -> None:
    got = pp.resolve_receiver_root(homes["legacy"] / "group-em")

    assert got == homes["current"] / "group-em"


def test_root_outside_retired_home_is_unchanged(homes: dict, tmp_path: Path) -> None:
    other = tmp_path / "elsewhere" / "group-em"

    assert pp.resolve_receiver_root(other) == other
    assert pp.resolve_receiver_root(homes["current"] / "group-em") == homes["current"] / "group-em"


def test_retired_root_unchanged_when_current_home_missing(homes: dict) -> None:
    homes["current"].rmdir()
    root = homes["legacy"] / "group-em"

    assert pp.resolve_receiver_root(root) == root


def test_env_override_names_the_current_home(homes: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    custom = tmp_path / "custom-home"
    custom.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(custom))

    assert pp.resolve_receiver_root(homes["legacy"] / "group-em") == custom / "group-em"


def _receiver(homes: dict, *, pin: bool, remote_has_path: bool, remote_tip: bool = True) -> tuple[dict, str]:
    """A repo at the current home's group-em; the record names the retired root."""
    root = homes["current"] / "group-em"
    root.mkdir()
    _git(["init", "-q", "-b", "main"], root)
    _git(["config", "user.email", "t@example.com"], root)
    _git(["config", "user.name", "t"], root)
    (root / "seed.txt").write_text("s\n", encoding="utf-8")
    _git(["add", "seed.txt"], root)
    _git(["commit", "-q", "-m", "seed"], root)
    seed = _git(["rev-parse", "HEAD"], root)
    (root / "cross-repo" / "inbox").mkdir(parents=True)
    (root / _INBOX_PATH).write_text("memo\n", encoding="utf-8")
    _git(["add", _INBOX_PATH], root)
    _git(["commit", "-q", "-m", "deliver"], root)
    delivery = _git(["rev-parse", "HEAD"], root)
    if pin:
        _git(["update-ref", f"refs/coordinator/inbox-pin/{delivery}", delivery], root)
    if remote_tip:
        _git(["update-ref", "refs/remotes/origin/work/day", delivery if remote_has_path else seed], root)
    record = _record(delivery, receiver_root=str(homes["legacy"] / "group-em"))
    return record, delivery


def test_pinned_and_in_remote_tree_is_delivered(homes: dict) -> None:
    record, _ = _receiver(homes, pin=True, remote_has_path=True)

    got = pp.classify_pending(record)

    assert got["state"] == pp.STATE_DELIVERED_REMOTE
    assert got["receiver_root"] == str(homes["current"] / "group-em")


def test_pinned_with_path_absent_remote_is_local_pinned(homes: dict) -> None:
    record, _ = _receiver(homes, pin=True, remote_has_path=False)

    got = pp.classify_pending(record)

    assert got["state"] == pp.STATE_LOCAL_PINNED
    assert "absent" in got["reason"]


def test_pinned_without_remote_tip_is_local_pinned(homes: dict) -> None:
    record, _ = _receiver(homes, pin=True, remote_has_path=False, remote_tip=False)

    assert pp.classify_pending(record)["state"] == pp.STATE_LOCAL_PINNED


def test_unpinned_is_undelivered_even_when_remote_has_path(homes: dict) -> None:
    record, delivery = _receiver(homes, pin=False, remote_has_path=True)

    got = pp.classify_pending(record)

    assert got["state"] == pp.STATE_UNDELIVERED
    assert f"inbox-pin/{delivery}" in got["reason"]


def test_missing_receiver_repo_is_undelivered(homes: dict) -> None:
    record = _record(receiver_root=str(homes["legacy"] / "nowhere"))

    assert pp.classify_pending(record)["state"] == pp.STATE_UNDELIVERED


def test_injected_remote_tip_reader_is_used(homes: dict) -> None:
    record, delivery = _receiver(homes, pin=True, remote_has_path=False, remote_tip=False)
    seen: list[tuple] = []

    def reader(root, remote, branch):
        seen.append((str(root), remote, branch))
        return delivery

    got = pp.classify_pending(record, remote_tip_reader=reader)

    assert got["state"] == pp.STATE_DELIVERED_REMOTE
    assert seen == [(str(homes["current"] / "group-em"), "origin", "work/day")]


def test_set_state_keeps_retired_root_and_never_resurrects(tmp_path: Path) -> None:
    pp.write_pending(tmp_path, _record(receiver_root="/old/root"))
    row = pp.list_pending(tmp_path)[0]

    updated = pp.set_state(row, pp.STATE_LOCAL_PINNED, "why", "/new/root")

    assert updated["receiver_root"] == "/new/root"
    assert updated["retired_receiver_root"] == "/old/root"
    stored = pp.list_pending(tmp_path)[0]
    assert (stored["state"], stored["state_reason"]) == (pp.STATE_LOCAL_PINNED, "why")
    assert stored["attempts"] == 0

    pp.set_state(stored, pp.STATE_LOCAL_PINNED, "again", "/new/root")
    assert pp.list_pending(tmp_path)[0]["retired_receiver_root"] == "/old/root"

    pp.remove_pending(tmp_path, _SHA_A)
    assert pp.set_state(stored, pp.STATE_UNDELIVERED, "x", "/new/root") is None
    assert pp.list_pending(tmp_path) == []


def test_set_state_unchanged_writes_nothing(tmp_path: Path) -> None:
    pp.write_pending(tmp_path, _record(receiver_root="/old/root"))
    row = pp.list_pending(tmp_path)[0]
    first = pp.set_state(row, pp.STATE_UNDELIVERED, "why", "/new/root")
    stored = pp.list_pending(tmp_path)[0]
    target = Path(stored[pp.RECORD_PATH_KEY])
    before = (target.read_bytes(), target.stat().st_mtime_ns)

    again = pp.set_state(stored, pp.STATE_UNDELIVERED, "why", "/new/root")

    assert first["state"] == again["state"] == pp.STATE_UNDELIVERED
    assert (target.read_bytes(), target.stat().st_mtime_ns) == before


def test_retire_with_receipt_names_pin_roots_and_open_remote_then_removes_row(homes: dict, tmp_path: Path) -> None:
    record, delivery = _receiver(homes, pin=True, remote_has_path=False)
    outbox = tmp_path / "sender"
    pp.write_pending(outbox, record)
    row = pp.list_pending(outbox)[0]
    verdict = pp.classify_pending(row)
    assert verdict["state"] == pp.STATE_LOCAL_PINNED

    receipt_path = pp.retire_with_receipt(outbox, row, verdict, now=123.0)

    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt_path == pp.retired_dir(outbox) / f"{delivery}.json"
    assert receipt["retired_receiver_root"] == str(homes["legacy"] / "group-em")
    assert receipt["receiver_root"] == str(homes["current"] / "group-em")
    assert receipt["local_pin"]["commit_sha"] == delivery
    assert receipt["local_pin"]["blob_sha"] == record["blob_sha"]
    assert receipt["local_pin"]["ref"] == f"refs/coordinator/inbox-pin/{delivery}"
    assert receipt["remote_open_item"]["status"] == "open"
    assert (receipt["remote_open_item"]["remote"], receipt["remote_open_item"]["branch"]) == ("origin", "work/day")
    assert receipt["remote_open_item"]["tip"] == verdict["remote_tip"]
    assert pp.list_pending(outbox) == []


def test_retire_with_receipt_reads_blob_from_pinned_tree_when_record_lacks_it(homes: dict, tmp_path: Path) -> None:
    record, delivery = _receiver(homes, pin=True, remote_has_path=False)
    root = homes["current"] / "group-em"
    expected = _git(["rev-parse", f"{delivery}:{_INBOX_PATH}"], root)
    outbox = tmp_path / "sender"
    pp.write_pending(outbox, record)
    row = pp.list_pending(outbox)[0]
    row["blob_sha"] = ""

    receipt_path = pp.retire_with_receipt(outbox, row, pp.classify_pending(row))

    assert json.loads(receipt_path.read_text(encoding="utf-8"))["local_pin"]["blob_sha"] == expected


def test_retire_with_receipt_refuses_unmoved_unpinned_and_delivered_rows(homes: dict, tmp_path: Path) -> None:
    outbox = tmp_path / "sender"
    unpinned, _ = _receiver(homes, pin=False, remote_has_path=False)
    pp.write_pending(outbox, unpinned)
    row = pp.list_pending(outbox)[0]
    assert pp.retire_with_receipt(outbox, row, pp.classify_pending(row)) is None

    delivered = dict(row, receiver_root=str(homes["current"] / "group-em"))
    root_not_moved = {"state": pp.STATE_LOCAL_PINNED, "retired_receiver_root": None, "receiver_root": delivered["receiver_root"]}
    assert pp.retire_with_receipt(outbox, delivered, root_not_moved) is None
    assert pp.retire_with_receipt(outbox, row, {"state": pp.STATE_DELIVERED_REMOTE, "retired_receiver_root": "x"}) is None
    assert len(pp.list_pending(outbox)) == 1
    assert not pp.retired_dir(outbox).exists()
