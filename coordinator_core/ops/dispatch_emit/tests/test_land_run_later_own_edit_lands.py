"""dispatch.land_run commits a run's journaled edit made after the measurement. A fix that only the measurement
saw, with no journal line, never reaches the commit."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import co_tenant_owner, own_edit_journal, run_write_prints
from coordinator_core.ops.dispatch_emit import measured_rev as mr
from coordinator_core.ops.dispatch_emit import write_baseline as wb
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests.test_land_run_committed_image_incidents import (
    _REPORT_TEXT,
    _declare,
    _land,
)
from coordinator_core.ops.dispatch_emit.tests.test_land_run_unclaimed_peer_dirt_own_hunks import (  # noqa: F401
    REPORT,
    RUN,
    SEED,
    TARGET,
    _author,
    _git,
    _write,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

OWN = SEED.replace("line10\n", "own10\n")
LATER = SEED.replace("line10\n", "fixed10\n")
PEER_RUN = "ask-20261211T000001-cccccc"


def _record(root, old: str, new: str) -> None:
    """The run's journal line and write print for the edit whose result is now in the worktree."""
    own_edit_journal.append(record_dir(root, RUN), TARGET, "edit", old, new)
    run_write_prints.record(root, RUN, [TARGET])


def _start(root) -> tuple:
    """The run edits line10, journaled and printed. Returns ``(run token, write baseline)``."""
    baseline = wb.capture(root, [TARGET])
    _write(root, REPORT, _REPORT_TEXT)
    _author(root, TARGET, OWN, journal=False)  # `_record` journals it once the record folder exists
    token = _declare(root, [TARGET], baseline)
    _record(root, "line10\n", "own10\n")
    return token, baseline


def _measure(root) -> None:
    mr.measured_rev(RUN, [TARGET, REPORT], repo_root=root)


def _assert_lands(root, token: str, expected: str) -> None:
    out = _land(root, token, [TARGET])
    assert out.get("committed") is True and not out.get("refused"), out
    assert _git(root, "show", f"{out['sha']}:{TARGET}").replace("\r\n", "\n") == expected


def _assert_refused(root, token: str) -> None:
    head = _git(root, "rev-parse", "HEAD")
    out = _land(root, token, [TARGET])
    assert out.get("committed") is False and out.get("refused"), out
    assert _git(root, "rev-parse", "HEAD") == head


def test_a_journaled_edit_after_the_measurement_lands_the_later_bytes(repo) -> None:  # noqa: F811
    token, _ = _start(repo)
    _measure(repo)
    _write(repo, TARGET, LATER)
    _record(repo, "own10\n", "fixed10\n")

    _assert_lands(repo, token, LATER)


def test_a_measured_fix_the_journal_lacks_never_reaches_the_commit(repo) -> None:  # noqa: F811
    token, _ = _start(repo)
    own_edit_journal.append(record_dir(repo, RUN), TARGET, "write", "", OWN)
    _write(repo, TARGET, LATER)
    _measure(repo)

    out = _land(repo, token, [TARGET])

    if out.get("committed"):
        assert _git(repo, "show", f"{out['sha']}:{TARGET}") == OWN, out
    else:
        assert out.get("refused"), out
    assert (repo / TARGET).read_text(encoding="utf-8") == LATER


def test_a_path_another_run_claims_is_not_credited_as_a_later_own_edit(repo, monkeypatch) -> None:  # noqa: F811
    token, _ = _start(repo)
    _measure(repo)
    _write(repo, TARGET, LATER)
    _record(repo, "own10\n", "fixed10\n")
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda root, path, *, exclude_run_id: (PEER_RUN,))

    _assert_refused(repo, token)


def test_an_unrecorded_edit_after_the_measurement_never_reaches_the_commit(repo) -> None:  # noqa: F811
    token, _ = _start(repo)
    _measure(repo)
    _write(repo, TARGET, OWN.replace("line2\n", "peer2\n"))

    out = _land(repo, token, [TARGET])

    if out.get("committed"):
        assert _git(repo, "show", f"{out['sha']}:{TARGET}") == OWN, out
    else:
        assert out.get("refused"), out


def test_a_dropped_recorded_hunk_still_refuses(repo) -> None:  # noqa: F811
    token, _ = _start(repo)
    _measure(repo)
    _write(repo, TARGET, SEED.replace("line2\n", "other2\n"))

    _assert_refused(repo, token)
