"""A watch tick reads the session registry once and judges every dead pid against that read."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest import mock

import pytest

from coordinator_core.group_em import low_disk, watch

pytestmark = pytest.mark.complete

REPO_ROOT = "/repo/root"
LOCAL = "boxL"
GONE = [f"gone-{i}" for i in range(6)]


def _row(sid: str, pid: int):
    return watch.session_registry.RegistryRow(sid, "n", pid, "/", "idle")


def _poll(read_rows, alive) -> list[str]:
    emitted: list[str] = []
    agents = [{"sessionId": "peer-1", "name": "p", "status": "idle", "cwd": REPO_ROOT}]
    with mock.patch.object(watch.box_registry, "local_box_id", return_value=LOCAL), mock.patch.object(
        watch.read_pass.box_registry, "local_box_id", return_value=LOCAL
    ), mock.patch.object(watch.read_pass, "read_remote_snapshot", return_value={}), mock.patch.object(
        watch.read_pass, "fetch_live_agents", return_value=agents
    ), mock.patch.object(
        watch.read_pass, "enumerate_repo_peers", side_effect=lambda a, sid: [x for x in a if x.get("sessionId") != sid]
    ), mock.patch.object(
        watch.read_pass, "classify_peer", return_value={"state": "PRODUCING", "reason": "x", "candidate": False}
    ), mock.patch.object(watch, "_inbox_counts", return_value=(0, 0, None)), mock.patch.object(
        watch, "_goal_board_drift", return_value=None
    ), mock.patch.object(watch, "_low_disk_tick", autospec=True), mock.patch.object(
        watch, "_session_ended", return_value=False
    ), mock.patch.object(
        watch, "_rehome_dead_session", wraps=lambda *a, **k: (False, None)
    ), mock.patch.object(
        watch.session_registry, "read_rows", read_rows
    ), mock.patch.object(
        watch.session_registry, "find_registry_row", side_effect=AssertionError("per-session registry read")
    ), mock.patch.object(
        watch.session_registry, "pid_alive", side_effect=lambda pid: pid in alive
    ):
        watch.poll_once(
            REPO_ROOT,
            "waker-1",
            {"peer-1": False, **{sid: False for sid in GONE}},
            now=datetime(2026, 12, 17, 12, 0, 0, tzinfo=timezone.utc),
            emit=emitted.append,
            group_em_session_id="group-em-1",
            prev_names={sid: {"name": sid, "last_seen": 1.0, "absent_ticks": 1} for sid in GONE},
        )
    return emitted


def test_many_dead_sessions_in_one_tick_read_the_registry_once() -> None:
    rows = [_row(sid, 4000 + i) for i, sid in enumerate(GONE)]
    reads = mock.Mock(side_effect=lambda directory=None: rows)
    _poll(reads, alive=())
    assert reads.call_count == 1


def test_each_tick_reads_the_registry_afresh() -> None:
    reads = mock.Mock(side_effect=lambda directory=None: [_row(sid, 4000) for sid in GONE])
    _poll(reads, alive=())
    _poll(reads, alive=())
    assert reads.call_count == 2


def test_a_pid_is_probed_for_life_on_every_lookup_within_the_tick() -> None:
    rows = [_row("gone-0", 4000)]
    probed = mock.Mock(return_value=False)
    with mock.patch.object(watch.session_registry, "read_rows", return_value=rows), mock.patch.object(
        watch.session_registry, "pid_alive", probed
    ):
        scoped = watch._per_tick_registry(lambda: [watch._pid_proven_dead("gone-0") for _ in range(3)])
        assert scoped() == [True, True, True]
    assert probed.call_count == 3


def test_outside_a_tick_the_lookup_is_the_single_row_read() -> None:
    row = _row("gone-0", 4000)
    with mock.patch.object(watch.session_registry, "find_registry_row", return_value=row) as find, mock.patch.object(
        watch.session_registry, "read_rows", side_effect=AssertionError("full scan outside a tick")
    ), mock.patch.object(watch.session_registry, "pid_alive", return_value=False):
        assert watch._pid_proven_dead("gone-0") is True
    find.assert_called_once_with("gone-0")


def test_the_real_low_disk_send_is_inert_in_an_ordinary_test_module() -> None:
    assert low_disk.fan_out(None, source="test").ident is None


def test_a_failed_registry_read_is_doubt_not_death() -> None:
    with mock.patch.object(watch.session_registry, "read_rows", side_effect=OSError("x")), mock.patch.object(
        watch.session_registry, "pid_alive", return_value=False
    ):
        scoped = watch._per_tick_registry(lambda: watch._pid_proven_dead("gone-0"))
        assert scoped() is False
