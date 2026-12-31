"""Tests for the standing watch (`coordinator_core/group_em/watch.py`, chunk C2).

Covers: `transitions`' pure not-parked->parked/parked->parked/spawn/exit
table, the obligation-names annotation (`no ledger` vs `none` vs named
records), the cooldown suppression that stops a re-flag of an answered peer,
the POLL-ERROR coverage path, and the measured poll-interval derivation.
"""

from __future__ import annotations

import contextlib
import dataclasses
import io
import json
import os
import pathlib
import sys
import time

import pytest

from datetime import datetime, timedelta, timezone
from unittest import mock

from coordinator_core.group_em import watch
from pathlib import Path


pytestmark = pytest.mark.complete

REPO_ROOT = "/repo/root"

_REAL_PUBLISH_DUE = watch.remote_roster.publish_due
_REAL_BOX_WIDE_SESSIONS = watch.read_pass.box_wide_sessions


@pytest.fixture(autouse=True)
def _no_box_lines(monkeypatch):
    """The box lines after the events read this machine; test_watch_box_room.py covers them."""
    monkeypatch.setattr(watch, "_box_room_lines", lambda: [])


@pytest.fixture(autouse=True)
def _no_real_box_roster(monkeypatch: pytest.MonkeyPatch) -> None:
    """A tick reads no real box roster: `None` leaves the poll on the patched `fetch_live_agents`; the one-build cases patch their own."""
    monkeypatch.setattr(watch.read_pass, "box_wide_sessions", lambda: None)


@pytest.fixture(autouse=True)
def _no_real_snapshot_publish(monkeypatch: pytest.MonkeyPatch) -> None:
    """A tick never writes this box's real remote-roster snapshot; the publish cases patch their own."""
    monkeypatch.setattr(watch.remote_roster, "publish_due", lambda *a, **k: False)


@pytest.fixture(autouse=True)
def _no_real_remote_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(watch.read_pass, "read_remote_snapshot", lambda directory=None: {})


@pytest.fixture(autouse=True)
def _quiet_host_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    """A tick never reads this host's RAM or process table; memory cases patch these seams."""
    from coordinator_core.group_em import proc_storm

    monkeypatch.setattr(proc_storm, "sample", lambda *a, **k: None)
    monkeypatch.setattr(watch, "_memory_floor_mb", lambda: None)
    monkeypatch.setattr(watch, "_process_census", lambda: None)
    monkeypatch.setattr(watch, "_reap_orphans", lambda: [])
    from coordinator_core.group_em import capacity_record, cpu_saturation

    monkeypatch.setattr(watch.box_load, "read_load5", lambda: None)
    monkeypatch.setattr(watch.box_load, "cpu_busy_pct", lambda prev, **k: (None, {}))
    monkeypatch.setattr(capacity_record, "saturated_boxes", lambda *a, **k: [])
    monkeypatch.setattr(
        cpu_saturation,
        "thresholds",
        lambda registry=None: {"busy_pct": 90.0, "ticks": 3, "proc_core_pct": 80.0, "protected": ()},
    )


@pytest.fixture(autouse=True)
def _no_real_fleet_resolve(monkeypatch: pytest.MonkeyPatch) -> None:
    """The held loop resolves the network holder through `who_fleet`, which ssh's; cases supply a row."""
    from coordinator_core.group_em import nomination

    monkeypatch.setattr(nomination, "who_fleet", lambda *a, **k: None)
    watch._reset_network_holder()


@pytest.fixture(autouse=True)
def _no_real_goal_board(monkeypatch: pytest.MonkeyPatch) -> None:
    """A tick never reads this box's goal board; the DRIFT cases below patch the board home themselves."""
    monkeypatch.setattr(watch, "_goal_board_flags", lambda now: None)


def test_armed_line_names_the_watched_repo_not_a_literal(tmp_path: Path) -> None:
    """The ARMED label tracks --repo-root, and a hardcoded repo name is the defect.

    Regression for a live miss measured against the PUBLISHED engine 2026-08-31 by
    coordinator-content-repo-80: the line read `agent-klabauter peers` for every --repo-root,
    because the source carried the literal `agent-klabauter` and the publish transform
    rewrites that token on the way into the mirror. So the label was wrong in BOTH
    trees at once and wrong differently in each.

    The counts were correct throughout -- 3 for coordinator-content-repo, 14 for agent-klabauter --
    which is what makes it worth a pin rather than a cosmetic edit. A Group EM arming
    for one repo reads a plausible count beside a FOREIGN repo name, and the honest
    reading is that the watch is pointed at the wrong tree: the failure lands as an
    operator stand-down, not an error. Same family as the guard-messaging rule that
    agent-facing text is a register -- mechanism right, text an operator reads wrong.

    Two roots, because one root cannot distinguish "derived from repo_root" from
    "happens to match this one literal".
    """
    for name in ("alpha-repo", "beta-repo"):
        root = tmp_path / name
        root.mkdir()
        lines: list[str] = []

        class _Stream:
            def write(self, text) -> None:
                if text.strip():
                    lines.append(text.strip())

            def flush(self):
                pass

        with mock.patch.object(
            watch, "_measure_snapshot_ms", return_value=(2.0, [{"sessionId": f"p{i}"} for i in range(7)])
        ), mock.patch.object(watch, "poll_once", return_value=({}, [], {}, 0)):
            watch.main(
                str(root),
                caller_session_id="caller-1",
                stream=_Stream(),
                sleep_fn=lambda _s: None,
                max_iterations=1,
            )

        assert lines[0].startswith(f"ARMED peer_count=7 {name} peers at "), lines[0]
        label = lines[0].split(" peers at ")[0]
        assert "agent-klabauter" not in label
        assert "klabauter" not in label


# ---------------------------------------------------------------------------
# transitions -- pure function over two boolean maps
# ---------------------------------------------------------------------------


def test_not_parked_to_parked_transitions() -> None:
    prev = {"peer-1": False}
    cur = {"peer-1": True}
    assert watch.transitions(prev, cur) == ["peer-1"]


def test_parked_to_parked_emits_nothing() -> None:
    prev = {"peer-1": True}
    cur = {"peer-1": True}
    assert watch.transitions(prev, cur) == []


def test_not_parked_to_not_parked_emits_nothing() -> None:
    prev = {"peer-1": False}
    cur = {"peer-1": False}
    assert watch.transitions(prev, cur) == []


def test_spawn_already_parked_emits_nothing() -> None:
    prev: dict[str, bool] = {}
    cur = {"peer-1": True}
    assert watch.transitions(prev, cur) == []


def test_exit_is_not_a_parked_transition() -> None:
    """An exit is `gone`'s event, never `transitions`'.

    The two predicates must not both fire on one departure: a peer that was
    parked last tick and is absent now would otherwise read as PARKED (it is
    still `True` where it is mentioned) AND GONE in the same tick.
    `transitions` requires membership in `cur`; this pins that.
    """
    prev = {"peer-1": True}
    cur: dict[str, bool] = {}
    assert watch.transitions(prev, cur) == []
    assert watch.gone(prev, cur) == ["peer-1"]


def test_multiple_peers_only_the_transitioning_one_is_named() -> None:
    prev = {"peer-1": False, "peer-2": True, "peer-3": False}
    cur = {"peer-1": True, "peer-2": True, "peer-3": False}
    assert watch.transitions(prev, cur) == ["peer-1"]


def test_transitions_result_is_sorted() -> None:
    prev = {"peer-b": False, "peer-a": False}
    cur = {"peer-b": True, "peer-a": True}
    assert watch.transitions(prev, cur) == ["peer-a", "peer-b"]


# ---------------------------------------------------------------------------
# obligation-names annotation
# ---------------------------------------------------------------------------


def test_obligation_summary_no_ledger() -> None:
    with mock.patch.object(watch.obligations, "for_peer", return_value=None):
        assert watch._obligation_summary(REPO_ROOT, "peer-1") == "no ledger"


def test_obligation_summary_empty_ledger() -> None:
    with mock.patch.object(watch.obligations, "for_peer", return_value=[]):
        assert watch._obligation_summary(REPO_ROOT, "peer-1") == "none"


def test_obligation_summary_names_records() -> None:
    records = [{"obligation_id": "ob-1"}, {"obligation_id": "ob-2"}]
    with mock.patch.object(watch.obligations, "for_peer", return_value=records):
        assert watch._obligation_summary(REPO_ROOT, "peer-1") == "ob-1,ob-2"


def test_obligation_summary_falls_back_to_next_action() -> None:
    records = [{"next_action": "ping peer-4a"}]
    with mock.patch.object(watch.obligations, "for_peer", return_value=records):
        assert watch._obligation_summary(REPO_ROOT, "peer-1") == "ping peer-4a"


# ---------------------------------------------------------------------------
# poll_once: end-to-end wiring, cooldown suppression, PARKED line contents
# ---------------------------------------------------------------------------


def _agent(session_id: str = "peer-1", status: str = "idle", cwd=REPO_ROOT, name=None):
    return {"sessionId": session_id, "status": status, "cwd": cwd, "name": name, "role": "em"}


def test_poll_once_emits_parked_line_on_transition() -> None:
    now = datetime(2026, 8, 31, 12, 0, 0, tzinfo=timezone.utc)
    emitted = []

    with mock.patch.object(
        watch.read_pass, "fetch_live_agents", return_value=[_agent()]
    ), mock.patch.object(
        watch.read_pass, "enumerate_repo_peers", side_effect=lambda agents, sid: agents
    ), mock.patch.object(
        watch.read_pass,
        "classify_peer",
        return_value={"state": "PAUSED", "reason": "turn-ended", "candidate": True},
    ), mock.patch.object(
        watch, "_cooldown_active", return_value=False
    ), mock.patch.object(
        watch, "_stamped_age_seconds", return_value=42.0
    ), mock.patch.object(
        watch, "_transcript_idle_seconds", return_value=None
    ), mock.patch.object(
        watch.obligations, "for_peer", return_value=None
    ):
        result, _declinations, _notes, _inbox_open = watch.poll_once(REPO_ROOT, "caller-1", prev_parked={"peer-1": False}, now=now, emit=emitted.append)

    assert result == {"peer-1": True}
    assert len(emitted) == 1
    line = emitted[0]
    assert line.startswith("PARKED session=peer-1")
    assert "reason=turn-ended" in line
    assert "stamped_age=42s" in line
    assert "transcript_idle=unknown" in line
    assert "obligations=no ledger" in line


def test_poll_once_stays_silent_on_first_sighting() -> None:
    now = datetime(2026, 8, 31, 12, 0, 0, tzinfo=timezone.utc)
    emitted = []

    with mock.patch.object(
        watch.read_pass, "fetch_live_agents", return_value=[_agent()]
    ), mock.patch.object(
        watch.read_pass, "enumerate_repo_peers", side_effect=lambda agents, sid: agents
    ), mock.patch.object(
        watch.read_pass,
        "classify_peer",
        return_value={"state": "PAUSED", "reason": "turn-ended", "candidate": True},
    ):
        result, _declinations, _notes, _inbox_open = watch.poll_once(REPO_ROOT, "caller-1", prev_parked={}, now=now, emit=emitted.append)

    assert result == {"peer-1": True}
    assert emitted == []


def test_poll_once_suppresses_when_cooldown_active() -> None:
    now = datetime(2026, 8, 31, 12, 0, 0, tzinfo=timezone.utc)
    emitted = []

    with mock.patch.object(
        watch.read_pass, "fetch_live_agents", return_value=[_agent()]
    ), mock.patch.object(
        watch.read_pass, "enumerate_repo_peers", side_effect=lambda agents, sid: agents
    ), mock.patch.object(
        watch.read_pass,
        "classify_peer",
        return_value={"state": "PAUSED", "reason": "turn-ended", "candidate": True},
    ), mock.patch.object(
        watch, "_cooldown_active", return_value=True
    ):
        result, _declinations, _notes, _inbox_open = watch.poll_once(REPO_ROOT, "caller-1", prev_parked={"peer-1": False}, now=now, emit=emitted.append)

    assert result == {"peer-1": True}
    assert emitted == []


def test_poll_once_steady_state_emits_nothing() -> None:
    now = datetime(2026, 8, 31, 12, 0, 0, tzinfo=timezone.utc)
    emitted = []

    with mock.patch.object(
        watch.read_pass, "fetch_live_agents", return_value=[_agent()]
    ), mock.patch.object(
        watch.read_pass, "enumerate_repo_peers", side_effect=lambda agents, sid: agents
    ), mock.patch.object(
        watch.read_pass,
        "classify_peer",
        return_value={"state": "PAUSED", "reason": "turn-ended", "candidate": True},
    ):
        result, _declinations, _notes, _inbox_open = watch.poll_once(REPO_ROOT, "caller-1", prev_parked={"peer-1": True}, now=now, emit=emitted.append)

    assert result == {"peer-1": True}
    assert emitted == []


def test_cooldown_active_reads_send_pass_log() -> None:
    records = [{"offer_key": watch.send_pass.offer_key("caller-1", "peer-1"), "offered_at": 1000.0}]
    with mock.patch.object(watch.send_pass, "read_send_log", return_value=records):
        active = watch._cooldown_active(REPO_ROOT, "caller-1", "peer-1", now=1000.0 + 60.0)
    assert active is True


def test_cooldown_inactive_when_no_offer_recorded() -> None:
    with mock.patch.object(watch.send_pass, "read_send_log", return_value=[]):
        active = watch._cooldown_active(REPO_ROOT, "caller-1", "peer-1", now=1000.0)
    assert active is False


# ---------------------------------------------------------------------------
# poll-error coverage: a raising poll must never end the watch
# ---------------------------------------------------------------------------


def test_main_emits_poll_error_and_continues(tmp_path: Path) -> None:
    """The repo root is a tmp_path, not the module-level `REPO_ROOT` sentinel:
    `main` now writes this repo's heartbeat every tick, so a test driving it
    against `/repo/root` creates that directory on the real filesystem."""
    stream_lines = []

    class _Stream:
        def write(self, text) -> None:
            if text.strip():
                stream_lines.append(text.strip())

        def flush(self):
            pass

    with mock.patch.object(
        watch, "_measure_snapshot_ms", return_value=(1.0, [{"sessionId": f"p{i}"} for i in range(3)])
    ), mock.patch.object(
        watch, "poll_once", side_effect=RuntimeError("boom")
    ):
        watch.main(
            str(tmp_path),
            caller_session_id="caller-1",
            stream=_Stream(),
            sleep_fn=lambda _s: None,
            max_iterations=2,
        )

    assert any(line.startswith("ARMED peer_count=3") for line in stream_lines)
    assert sum(1 for line in stream_lines if line.startswith("POLL-ERROR")) == 2


def test_main_arms_and_reports_measured_interval(tmp_path: Path) -> None:
    stream_lines = []

    class _Stream:
        def write(self, text) -> None:
            if text.strip():
                stream_lines.append(text.strip())

        def flush(self):
            pass

    with mock.patch.object(
        watch, "_measure_snapshot_ms", return_value=(2.0, [{"sessionId": f"p{i}"} for i in range(5)])
    ), mock.patch.object(
        watch, "poll_once", return_value=({}, [], {}, 0)
    ):
        watch.main(
            str(tmp_path),
            caller_session_id="caller-1",
            stream=_Stream(),
            sleep_fn=lambda _s: None,
            max_iterations=1,
        )

    armed_line = stream_lines[0]
    # The repo name is READ OFF repo_root, so it is tmp_path's basename here rather
    # than a literal. Pinned that way on purpose -- see the regression test below.
    assert armed_line.startswith(f"ARMED peer_count=5 {tmp_path.name} peers at ")
    assert "snapshot=2.0ms" in armed_line
    # interval = max(floor, 1000 * snapshot_s) = max(5.0, 1000 * 0.002) = 5.0
    assert "interval=5.0s" in armed_line


def test_armed_line_names_its_population_and_the_instant_it_was_struck(tmp_path: Path) -> None:
    """C5 falsifier leg 1: `peer_count` includes the caller (`_current_agents`'s
    docstring), the OPPOSITE population from the heartbeat's `subscribed_peers`
    -- one word, two definitions, is the gap this line closes. The ARMED line
    must name which population it counted and when, not just print a bare int.
    """
    stream_lines = []

    class _Stream:
        def write(self, text) -> None:
            if text.strip():
                stream_lines.append(text.strip())

        def flush(self):
            pass

    with mock.patch.object(
        watch, "_measure_snapshot_ms", return_value=(2.0, [{"sessionId": "p1"}])
    ), mock.patch.object(watch, "poll_once", return_value=({}, [], {}, 0)):
        watch.main(
            str(tmp_path),
            caller_session_id="caller-1",
            stream=_Stream(),
            sleep_fn=lambda _s: None,
            max_iterations=1,
            now_epoch=1_000_000.0,
        )

    armed_line = stream_lines[0]
    assert "peers seen including this caller" in armed_line
    assert "as_of=1970-01-12T13:46:40Z" in armed_line


# ---------------------------------------------------------------------------
# poll interval derivation
# ---------------------------------------------------------------------------


def test_poll_interval_floors_at_5_seconds_for_a_fast_snapshot() -> None:
    assert watch._poll_interval_seconds(0.1) == 5.0


def test_poll_interval_scales_with_measured_cost_above_the_floor() -> None:
    # 1000x multiplier: 10ms measured -> 10s interval.
    assert watch._poll_interval_seconds(10.0) == 10.0


def test_poll_interval_ceilings_a_transient_arm_time_spike() -> None:
    # A single bad arm-time sample (e.g. 2000ms) must not commit the watch
    # to a ~33-minute cadence for the whole session.
    assert watch._poll_interval_seconds(2000.0) == watch._POLL_INTERVAL_CEILING_SECONDS


def test_poll_interval_ceiling_is_well_above_a_normal_measurement() -> None:
    assert watch._POLL_INTERVAL_CEILING_SECONDS > 30.0


# ---------------------------------------------------------------------------
# ARMABILITY -- the watch must be nameable in a `Monitor` command line, or the
# whole mechanism is inert however green its unit tests are.
# ---------------------------------------------------------------------------


def test_module_has_a_command_line_entrypoint() -> None:
    """`Monitor` takes a COMMAND, so a module with only an importable `main()`
    cannot be armed. This test exists because that is exactly how this module
    first shipped: fully tested, fully inert."""
    import coordinator_core.group_em.watch as watch_mod

    assert hasattr(watch_mod, "_cli")
    source = pathlib.Path(watch_mod.__file__).read_text(encoding="utf-8")
    assert '__name__ == "__main__"' in source


def test_cli_requires_repo_root_rather_than_guessing_cwd(capsys: pytest.CaptureFixture[str]) -> None:
    """The watch runs under a harness tool whose working directory is not ours,
    so a cwd default would silently watch the wrong tree."""
    with pytest.raises(SystemExit) as excinfo:
        watch._cli([])
    assert excinfo.value.code != 0
    assert "--repo-root" in capsys.readouterr().err


def test_cli_runs_a_bounded_watch_and_emits_armed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """End to end through the entrypoint an operator would actually type."""
    monkeypatch.setattr(watch, "_measure_snapshot_ms", lambda repo_root, **_kw: (4.6, [{"sessionId": f"p{i}"} for i in range(3)]))
    monkeypatch.setattr(watch, "_current_agents", lambda repo_root, sid: [])
    rc = watch._cli(
        ["--repo-root", str(tmp_path), "--caller-session-id", "sid-cli", "--max-iterations", "1"]
    )
    assert rc == 0
    assert "ARMED" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# two ids: the watching process is not always the Group-EM
# (cross-repo/inbox/2026-08-31-coordinator-content-repo-em-fleet-watch-needs-engine-side-
# transition-events.md, question 1 -- DoE stands up a teammate to hold this
# watch so the Group-EM's context stays free for adjudicating)
# ---------------------------------------------------------------------------


def test_roster_excludes_both_the_watcher_and_the_group_em() -> None:
    """A teammate sitting in a `Monitor` poll presents exactly like a parked
    peer, and the Group-EM is the recipient of every line -- neither belongs in
    the watched set."""
    agents = [
        {"sessionId": "watcher-1", "status": "idle", "cwd": REPO_ROOT, "role": "em"},
        {"sessionId": "group-em-1", "status": "idle", "cwd": REPO_ROOT, "role": "em"},
        {"sessionId": "peer-1", "status": "idle", "cwd": REPO_ROOT, "role": "em"},
    ]
    with mock.patch.object(watch.read_pass, "fetch_live_agents", return_value=agents):
        peers = watch._current_agents(REPO_ROOT, "watcher-1", "group-em-1")
    assert [p["sessionId"] for p in peers] == ["peer-1"]


def test_cooldown_is_read_off_the_group_ems_send_log_not_the_watchers() -> None:
    """The offer log is per-session on disk, so a watcher reading its own
    empty log would re-flag every peer the Group-EM already answered."""
    seen = {}

    def _fake_read_send_log(repo_root, caller_session_id):
        seen["caller"] = caller_session_id
        return []

    agents = [{"sessionId": "peer-1", "status": "idle", "cwd": REPO_ROOT, "role": "em"}]
    verdict = {"session_id": "peer-1", "candidate": True, "reason": "turn-ended"}
    with mock.patch.object(
        watch.read_pass, "fetch_live_agents", return_value=agents
    ), mock.patch.object(
        watch.read_pass, "classify_peer", return_value=verdict
    ), mock.patch.object(
        watch.send_pass, "read_send_log", side_effect=_fake_read_send_log
    ), mock.patch.object(
        watch, "_parked_line", return_value="PARKED session=peer-1"
    ):
        watch.poll_once(
            REPO_ROOT,
            "watcher-1",
            {"peer-1": False},
            emit=lambda _line: None,
            group_em_session_id="group-em-1",
        )

    assert seen["caller"] == "group-em-1"


def test_group_em_session_id_defaults_to_the_calling_session() -> None:
    """The ordinary case -- the Group-EM holds the poller itself -- keeps
    working with one id, unchanged."""
    seen = {}

    def _fake_read_send_log(repo_root, caller_session_id):
        seen["caller"] = caller_session_id
        return []

    agents = [{"sessionId": "peer-1", "status": "idle", "cwd": REPO_ROOT, "role": "em"}]
    verdict = {"session_id": "peer-1", "candidate": True, "reason": "turn-ended"}
    with mock.patch.object(
        watch.read_pass, "fetch_live_agents", return_value=agents
    ), mock.patch.object(
        watch.read_pass, "classify_peer", return_value=verdict
    ), mock.patch.object(
        watch.send_pass, "read_send_log", side_effect=_fake_read_send_log
    ), mock.patch.object(
        watch, "_parked_line", return_value="PARKED session=peer-1"
    ):
        watch.poll_once(REPO_ROOT, "caller-1", {"peer-1": False}, emit=lambda _line: None)

    assert seen["caller"] == "caller-1"


# ---------------------------------------------------------------------------
# the presence stamp: arming this watch must not read as no watch at all
# (same memo, question 2)
# ---------------------------------------------------------------------------


def test_declinations_record_the_gate_that_stopped_each_peer() -> None:
    agents = [
        {"sessionId": "parked-1", "status": "idle", "cwd": REPO_ROOT, "role": "em"},
        {"sessionId": "busy-1", "status": "busy", "cwd": REPO_ROOT, "role": "em"},
    ]
    verdicts = {
        "parked-1": {"session_id": "parked-1", "candidate": True, "reason": "turn-ended"},
        "busy-1": {"session_id": "busy-1", "candidate": False, "reason": "producing"},
    }
    with mock.patch.object(
        watch.read_pass, "fetch_live_agents", return_value=agents
    ), mock.patch.object(
        watch.read_pass, "classify_peer", side_effect=lambda repo_root, peer, **kw: verdicts[peer["sessionId"]]
    ), mock.patch.object(
        watch, "_cooldown_active", return_value=True
    ):
        _parked, declinations, _notes, _inbox_open = watch.poll_once(
            REPO_ROOT,
            "caller-1",
            {"parked-1": False, "busy-1": False},
            emit=lambda _line: None,
        )

    rows = {row["session_id"]: row for row in declinations}
    assert rows["parked-1"]["gate"] == "cooldown"
    assert rows["busy-1"]["gate"] == "not-a-candidate"
    assert rows["busy-1"]["reason"] == "producing"
    assert all(row["name"] is None for row in declinations)


def test_main_stamps_the_watch_presence_record_every_tick(tmp_path: Path) -> None:
    """A Group-EM that arms this runnable and stops hand-stamping must not read
    to the rest of the fleet as a repo nobody is watching."""
    with mock.patch.object(
        watch, "_measure_snapshot_ms", return_value=(2.0, [{"sessionId": f"p{i}"} for i in range(5)])
    ), mock.patch.object(
        watch, "poll_once", return_value=({}, [], {}, 0)
    ):
        watch.main(
            str(tmp_path),
            caller_session_id="watcher-1",
            group_em_session_id="group-em-1",
            stream=io.StringIO(),
            sleep_fn=lambda _s: None,
            max_iterations=1,
        )

    with open(watch.watch_heartbeat.watch_path(str(tmp_path)), encoding="utf-8") as fh:
        record = json.load(fh)
    assert record["holder_session_id"] == "group-em-1"
    assert record["tick_source"] == "monitor"


# --- Item 1 (2026-09-19 memo): displaced-watch teardown. A successor takes
# this repo's record at entry (E1); the displaced watch's next `stamp()`
# declines. Before this fix the decline was silent and the loop polled on
# forever -- E2, the reproduced defect (`A/A/monitor/4 prior=B`, `B arm+90s
# REFUSED`). Teardown fires on a HOLDER mismatch only; a same-holder writer
# or `tick_source` mismatch is the same crown's other instrument and must
# stay a quiet decline (constraint named explicitly in the memo).


def _injecting_sleep(repo_root, record):
    """A `sleep_fn` that, on its FIRST call only, writes a rival record --
    simulating a successor (or the same crown's other instrument) taking the
    record BETWEEN this watch's iterations, since `sleep_fn` runs after one
    tick's `poll_once`+`stamp` and before the next's. Firing only once keeps
    a `max_iterations` run from re-injecting on every iteration and mirrors
    the memo's E1/E2 shape: the successor writes ONE takeover stamp at entry.

    Written via `write_atomic` directly, UNCONDITIONALLY -- never through
    THIS module's own `watch_heartbeat.stamp()`, which is itself gated by
    `is_fresh_and_foreign` and would decline to overwrite an already-fresh
    record (this watch's own tick 1 write). The memo's own entry writer
    (`coordinator/skills/group-em/watch_heartbeat.py::_stamp_watch` on the
    DoE plane, not in this tree) is exactly this: an unconditional takeover
    stamp at entry -- entry always wins, which is WHY the old watch's next
    `stamp()` is the one that discovers it is now foreign, not the other way
    round (memo: `E1 takeover: entry True B/B/entry/0 prior=None`)."""
    from coordinator_core.group_em import watch_heartbeat

    fired = []

    def _sleep(_seconds) -> None:
        if fired:
            return
        fired.append(True)
        watch_heartbeat.write_atomic(
            watch_heartbeat.watch_path(str(repo_root)), record
        )

    return _sleep


def _rival_record(
    holder_session_id, writer_session_id, tick_source, holder_name=None,
    declinations=None, now_epoch=None,
):
    """A well-formed heartbeat record, the shape `write_atomic` writes and
    `stamp` would produce -- built by hand so `_injecting_sleep` can write it
    unconditionally (see that function's docstring for why `stamp()` itself
    cannot be used here)."""
    from coordinator_core.group_em import watch_heartbeat

    now_epoch = time.time() if now_epoch is None else now_epoch
    return {
        "holder_session_id": holder_session_id,
        "holder_name": holder_name,
        "last_tick_at": watch_heartbeat.iso_instant(now_epoch),
        "tick_source": tick_source,
        "next_expected_by": watch_heartbeat.next_expected_by(now_epoch, 1380.0),
        "subscribed_peers": 0,
        "declinations": list(declinations or []),
        "writer_session_id": writer_session_id,
        "pid": None,
        "pid_start_epoch": None,
    }


def test_main_tears_down_and_stops_when_a_successor_takes_the_record(tmp_path: Path) -> None:
    from coordinator_core.group_em import watch_heartbeat

    # A successor enters and stamps its own takeover BETWEEN this watch's
    # first and second ticks -- a long interval so its record is still FRESH
    # (and therefore foreign) when the second tick's own `stamp()` runs.
    sleep_fn = _injecting_sleep(
        tmp_path,
        _rival_record(
            holder_session_id="successor-em",
            writer_session_id="successor-w",
            tick_source="entry",
            holder_name="agent-klabauter-successor",
        ),
    )

    with mock.patch.object(
        watch, "_measure_snapshot_ms", return_value=(1.0, [])
    ), mock.patch.object(
        watch, "poll_once", return_value=({}, [], {}, 0)
    ) as poll_mock:
        watch.main(
            str(tmp_path),
            caller_session_id="displaced-watcher",
            group_em_session_id="displaced-em",
            stream=io.StringIO(),
            sleep_fn=sleep_fn,
            max_iterations=5,
        )

    # Tick 1 armed cleanly (nothing held the record yet); the successor's
    # write lands in the sleep between ticks 1 and 2; tick 2's own `stamp()`
    # is declined on the holder mismatch and the loop exits THERE -- never
    # reaching a third tick, which is the E2 orphan-retake shape.
    assert poll_mock.call_count == 2

    # The successor's record survives, untouched by the displaced watch.
    with open(watch_heartbeat.watch_path(str(tmp_path)), encoding="utf-8") as fh:
        record = json.load(fh)
    assert record["holder_session_id"] == "successor-em"


def test_main_teardown_line_names_the_successor(tmp_path: Path) -> None:
    from coordinator_core.group_em import watch_heartbeat

    sleep_fn = _injecting_sleep(
        tmp_path,
        _rival_record(
            holder_session_id="successor-em",
            writer_session_id="successor-w",
            tick_source="entry",
            holder_name="agent-klabauter-successor",
        ),
    )

    stream = io.StringIO()
    with mock.patch.object(
        watch, "_measure_snapshot_ms", return_value=(1.0, [])
    ), mock.patch.object(
        watch, "poll_once", return_value=({}, [], {}, 0)
    ):
        watch.main(
            str(tmp_path),
            caller_session_id="displaced-watcher",
            group_em_session_id="displaced-em",
            stream=stream,
            sleep_fn=sleep_fn,
            max_iterations=5,
        )

    lines = stream.getvalue().splitlines()
    displaced = [line for line in lines if line.startswith("DISPLACED")]
    assert len(displaced) == 1
    assert "agent-klabauter-successor" in displaced[0]
    assert "successor-em" in displaced[0]


def test_main_does_not_tear_down_on_a_same_holder_writer_only_decline(tmp_path: Path) -> None:
    """The measured cron-vs-monitor case (`watch_heartbeat`'s own C1 note):
    same holder, different writer/tick_source -- the same crown's other
    instrument, not a displacement. The loop must keep running."""
    from coordinator_core.group_em import watch_heartbeat

    sleep_fn = _injecting_sleep(
        tmp_path,
        _rival_record(
            holder_session_id="group-em-1",
            writer_session_id="cron-writer",
            tick_source="cron",
            declinations=["cron-row"],
        ),
    )

    stream = io.StringIO()
    with mock.patch.object(
        watch, "_measure_snapshot_ms", return_value=(1.0, [])
    ), mock.patch.object(
        watch, "poll_once", return_value=({}, [], {}, 0)
    ) as poll_mock:
        watch.main(
            str(tmp_path),
            caller_session_id="monitor-writer",
            group_em_session_id="group-em-1",
            stream=stream,
            sleep_fn=sleep_fn,
            max_iterations=3,
        )

    # Never tore down -- ran every iteration the caller asked for, including
    # the ticks after the cron writer's mid-loop stamp declined this watch's
    # own write.
    assert poll_mock.call_count == 3
    assert "DISPLACED" not in stream.getvalue()

    # The cron writer's record survives declined, exactly as before this fix
    # -- this watch's own holder ("group-em-1") never got to overwrite it,
    # but it also never tore itself down over it.
    with open(watch_heartbeat.watch_path(str(tmp_path)), encoding="utf-8") as fh:
        record = json.load(fh)
    assert record["writer_session_id"] == "cron-writer"


def _fleet_row(**over) -> dict:
    return {
        "box_id": "box-far", "session_id": "successor-em", "peer_name": "far-successor",
        "nominated_at": "2026-11-30T10:00:00Z", "remote": True, "live": True,
        "entry_status": "verified", **over,
    }


def _joining_sleep(_seconds: float) -> None:
    thread = watch._network_holder_thread
    if thread is not None:
        thread.join(5)


def _run_watch_against_fleet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, row, iterations: int = 4):
    from coordinator_core.group_em import nomination

    stood_down = mock.Mock()
    monkeypatch.setattr(nomination, "who_fleet", lambda *a, **k: row)
    monkeypatch.setattr(nomination, "stand_down", stood_down)
    monkeypatch.setattr(watch, "_local_box_id", lambda: "box-near")
    stream = io.StringIO()
    with mock.patch.object(
        watch, "_measure_snapshot_ms", return_value=(1.0, [])
    ), mock.patch.object(
        watch, "poll_once", return_value=({}, [], {}, 0)
    ) as poll_mock:
        watch.main(
            str(tmp_path),
            caller_session_id="own-watcher",
            group_em_session_id="own-em",
            stream=stream,
            sleep_fn=_joining_sleep,
            max_iterations=iterations,
        )
    return stream.getvalue(), poll_mock.call_count, stood_down


def test_main_stands_down_and_exits_when_the_network_holder_is_on_another_box(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, ticks, stood_down = _run_watch_against_fleet(tmp_path, monkeypatch, _fleet_row())

    displaced = [line for line in out.splitlines() if line.startswith("DISPLACED")]
    assert len(displaced) == 1
    assert "far-successor [successor-em] on box box-far" in displaced[0]
    assert ticks in (1, 2)
    stood_down.assert_called_once_with(str(tmp_path), "own-em")


def test_main_keeps_polling_when_the_network_holder_is_this_watchs_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = _fleet_row(box_id="box-near", session_id="own-em", remote=False)
    out, ticks, stood_down = _run_watch_against_fleet(tmp_path, monkeypatch, row)

    assert "DISPLACED" not in out
    assert ticks == 4
    stood_down.assert_not_called()


def test_main_keeps_polling_when_no_row_resolves_or_the_claim_is_unverified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for row in (None, _fleet_row(entry_status="pending"), _fleet_row(entry_status="rejected")):
        watch._reset_network_holder()
        out, ticks, stood_down = _run_watch_against_fleet(tmp_path, monkeypatch, row)
        assert "DISPLACED" not in out
        assert ticks == 4
        stood_down.assert_not_called()


def test_an_unset_caller_id_resolves_from_the_session_resolver(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.session import core

    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setattr(core, "attributable_session_id", lambda cwd=None: "registry-sid")
    assert watch._resolve_caller_and_gem_ids(None, None) == ("registry-sid", "registry-sid")
    assert watch._resolve_caller_and_gem_ids("given", None) == ("given", "given")


def test_read_pass_caller_id_prefers_env_then_registry_and_an_explicit_env_skips_the_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from coordinator_core.group_em import read_pass
    from coordinator_core.session import core

    monkeypatch.setattr(core, "attributable_session_id", lambda cwd=None: "registry-sid")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "env-sid")
    assert read_pass.caller_session_id() == "env-sid"
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    assert read_pass.caller_session_id() == "registry-sid"
    assert read_pass.caller_session_id({}) is None
    monkeypatch.setattr(core, "attributable_session_id", lambda cwd=None: "")
    assert read_pass.caller_session_id() is None


def test_an_unresolvable_caller_id_is_a_named_refusal_not_the_stamp_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    from coordinator_core.session import core

    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setattr(core, "attributable_session_id", lambda cwd=None: "")
    with pytest.raises(watch.WatchCallerUnresolvedError):
        watch.tick_once(str(tmp_path), stream=io.StringIO())
    rc = watch._cli(["--repo-root", str(tmp_path), "--once"])
    err = capsys.readouterr().err
    assert rc == 2 and "no caller session id resolvable" in err and "writer_session_id" not in err


def test_main_without_a_holder_session_never_resolves_the_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.group_em import nomination

    who_fleet = mock.Mock(return_value=_fleet_row())
    monkeypatch.setattr(nomination, "who_fleet", who_fleet)
    with mock.patch.object(
        watch, "_measure_snapshot_ms", return_value=(1.0, [])
    ), mock.patch.object(watch, "poll_once", return_value=({}, [], {}, 0)):
        watch.main(
            str(tmp_path), caller_session_id="", group_em_session_id=None,
            stream=io.StringIO(), sleep_fn=lambda s: None, max_iterations=2,
        )
    who_fleet.assert_not_called()


def test_kick_network_holder_is_single_flight_rate_gapped_and_off_the_caller_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    from coordinator_core.group_em import nomination

    gate = threading.Event()
    seen_threads = []

    def slow(repo_root, *a, **k):
        seen_threads.append(threading.current_thread())
        gate.wait(5)
        return _fleet_row()

    monkeypatch.setattr(nomination, "who_fleet", slow)
    watch._reset_network_holder()
    first = watch.kick_network_holder("/r", now=100.0)
    assert watch.kick_network_holder("/r", now=101.0) is first
    gate.set()
    first.join(5)
    assert seen_threads == [first] and first is not threading.current_thread()
    assert watch.kick_network_holder("/r", now=110.0) is None
    again_at = 100.0 + watch._NETWORK_HOLDER_MIN_GAP_S
    watch.kick_network_holder("/r", now=again_at).join(5)
    assert watch.take_network_holder(now=again_at + 1)["session_id"] == "successor-em"
    assert watch.take_network_holder(now=again_at + watch._NETWORK_HOLDER_FRESH_S + 1) is None


def test_kick_network_holder_never_raises_when_resolution_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.group_em import nomination

    monkeypatch.setattr(nomination, "who_fleet", mock.Mock(side_effect=RuntimeError("ssh down")))
    watch._reset_network_holder()
    watch.kick_network_holder("/r", now=1.0).join(5)
    assert watch.take_network_holder(now=2.0) is None


def test_displacement_record_is_none_when_nothing_declined(tmp_path: Path) -> None:
    from coordinator_core.group_em import watch_heartbeat

    assert (
        watch_heartbeat.displacement_record(str(tmp_path), "me", "my-writer")
        is None
    )


def test_displacement_record_is_none_on_a_same_holder_decline(tmp_path: Path) -> None:
    from coordinator_core.group_em import watch_heartbeat

    watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="me", declinations=[],
        interval_seconds=1380.0, writer_session_id="writer-a",
        tick_source="cron",
    )
    assert (
        watch_heartbeat.displacement_record(str(tmp_path), "me", "writer-b")
        is None
    )


def test_displacement_record_names_the_new_holder_on_a_foreign_decline(tmp_path: Path) -> None:
    from coordinator_core.group_em import watch_heartbeat

    watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="them", declinations=[],
        interval_seconds=1380.0, writer_session_id="their-writer",
        holder_name="the-successor",
    )
    record = watch_heartbeat.displacement_record(str(tmp_path), "me", "my-writer")
    assert record is not None
    assert record["holder_session_id"] == "them"
    assert record["holder_name"] == "the-successor"


def test_parked_line_reuses_the_verdicts_epoch_and_reads_no_second_time() -> None:
    """The transcript was already reduced once by `classify_peer` this tick;
    re-deriving the same number here was a duplicate seek-from-EOF read
    (coordinator:code-reviewer, P2)."""
    now = datetime(2026, 8, 31, 16, 0, 0, tzinfo=timezone.utc)
    verdict = {
        "session_id": "peer-1",
        "candidate": True,
        "reason": "turn-ended",
        "activity_epoch": now.timestamp() - 300.0,
    }

    with mock.patch.object(
        watch.read_pass, "transcript_activity_epoch", side_effect=AssertionError("re-read")
    ), mock.patch.object(
        watch, "_stamped_age_seconds", return_value=None
    ), mock.patch.object(
        watch, "_obligation_summary", return_value="none"
    ):
        line = watch._parked_line(REPO_ROOT, "peer-1", verdict, REPO_ROOT, now)

    assert "transcript_idle=300s" in line


def test_parked_line_still_reads_when_the_verdict_carries_no_epoch() -> None:
    """The reader leg reduces no tail, so there is nothing to reuse -- paying
    one read there is a first read, not a second."""
    now = datetime(2026, 8, 31, 16, 0, 0, tzinfo=timezone.utc)
    verdict = {"session_id": "peer-1", "candidate": True, "reason": "turn-ended"}

    with mock.patch.object(
        watch.read_pass,
        "transcript_activity_epoch",
        return_value=(now.timestamp() - 120.0, True),
    ), mock.patch.object(
        watch, "_stamped_age_seconds", return_value=None
    ), mock.patch.object(
        watch, "_obligation_summary", return_value="none"
    ):
        line = watch._parked_line(REPO_ROOT, "peer-1", verdict, REPO_ROOT, now)

    assert "transcript_idle=120s" in line


def test_parked_line_carries_a_wall_clock_stamp() -> None:
    """The stamp is the pipe's delivery instrument: a reader compares it to
    now to tell a silent pipe from a quiet fleet."""
    now = datetime(2026, 8, 31, 16, 0, 0, tzinfo=timezone.utc)
    verdict = {"session_id": "peer-1", "candidate": True, "reason": "turn-ended",
               "activity_epoch": now.timestamp() - 60.0}
    with mock.patch.object(watch, "_stamped_age_seconds", return_value=None), \
            mock.patch.object(watch, "_obligation_summary", return_value="none"):
        line = watch._parked_line(REPO_ROOT, "peer-1", verdict, REPO_ROOT, now)
    assert f" at={watch.watch_heartbeat.iso_instant(now.timestamp())} " in line


# --- the single-tick wake (`--once` / `tick_once`) -------------------------
#
# The mode exists because a watch that must HOLD a process to be watching has
# one failure mode and no signal for it: a subprocess that never started, or
# exited, or an agent that returned instead of blocking, reads from outside
# exactly like a quiet fleet. Measured live 2026-09-01 from
# example-game-workbench-repo (cross-repo memo group-em-fleet-watch-wake-on-session-state).
# What these pin is the ONE thing the held loop got for free and a stateless
# wake has to earn: the prior tick to diff against.


def _parked_once(repo_root, prev_on_disk, candidate, emitted, now=None) -> int:
    """Drive one `tick_once` over a single peer with a fixed verdict.

    The prior map is stamped with the tick's OWN `now`, never the wall clock:
    a real `time.time()` here makes the staleness gate a function of what
    hour the suite runs in, and these cases are about the parked transition,
    not about how old the carried state is.
    """
    now = now or datetime(2026, 9, 1, 12, 0, 0, tzinfo=timezone.utc)
    watch.save_prev_parked(str(repo_root), prev_on_disk)
    with mock.patch.object(
        watch.read_pass, "fetch_live_agents", return_value=[_agent()]
    ), mock.patch.object(
        watch.read_pass, "enumerate_repo_peers", side_effect=lambda agents, sid: agents
    ), mock.patch.object(
        watch.read_pass,
        "classify_peer",
        return_value={"state": "PAUSED", "reason": "turn-ended", "candidate": candidate},
    ), mock.patch.object(
        watch, "_cooldown_active", return_value=False
    ), mock.patch.object(
        watch, "_stamped_age_seconds", return_value=42.0
    ), mock.patch.object(
        watch, "_transcript_idle_seconds", return_value=None
    ), mock.patch.object(
        watch.obligations, "for_peer", return_value=None
    ):
        stream = io.StringIO()
        rc = watch.tick_once(
            str(repo_root),
            caller_session_id="waker-1",
            group_em_session_id="group-em-1",
            stream=stream,
            now=now,
        )
    emitted.extend(l for l in stream.getvalue().splitlines() if l.strip())
    return rc


def test_tick_once_carries_the_prior_tick_across_two_separate_wakes(tmp_path: Path) -> None:
    """Two processes, no shared memory, one transition -- reported once.

    This is the whole contract. Wake one sees an unparked peer and says
    nothing; wake two, a different process entirely, sees it parked and emits
    the line, because the first wrote down what it saw.
    """
    emitted: list[str] = []
    assert _parked_once(tmp_path, {}, candidate=False, emitted=emitted) == 0
    assert emitted == []

    assert _parked_once(tmp_path, watch.load_prev_parked(str(tmp_path)), candidate=True, emitted=emitted) == 0
    assert len(emitted) == 1
    assert emitted[0].startswith("PARKED session=peer-1")


def test_tick_once_is_silent_when_the_peer_was_already_parked_last_wake(tmp_path: Path) -> None:
    """Steady state emits nothing -- the firehose that gets a watch muted."""
    emitted: list[str] = []
    _parked_once(tmp_path, {"peer-1": True}, candidate=True, emitted=emitted)
    assert emitted == []


def test_tick_once_stamps_the_presence_record_with_the_cron_word(tmp_path: Path) -> None:
    """A reader must be able to tell a wake-driven watch from a held poller:
    what happens next if nobody fires again is a different question for each."""
    _parked_once(tmp_path, {}, candidate=False, emitted=[])
    with open(watch.watch_heartbeat.watch_path(str(tmp_path)), encoding="utf-8") as fh:
        record = json.load(fh)
    assert record["tick_source"] == "cron"
    assert record["holder_session_id"] == "group-em-1"


def test_tick_once_deadline_follows_the_callers_cadence_not_the_poll_interval(tmp_path: Path) -> None:
    """A wake that stamped the poll loop's few-second interval would read STALE
    within the minute -- the watch reporting itself absent while working."""
    with mock.patch.object(watch, "poll_once", return_value=({}, [], {}, 0)):
        watch.tick_once(str(tmp_path), caller_session_id="w", group_em_session_id="c", stream=io.StringIO())
    with open(watch.watch_heartbeat.watch_path(str(tmp_path)), encoding="utf-8") as fh:
        record = json.load(fh)
    last = datetime.strptime(record["last_tick_at"], "%Y-%m-%dT%H:%M:%SZ")
    nxt = datetime.strptime(record["next_expected_by"], "%Y-%m-%dT%H:%M:%SZ")
    assert (nxt - last).total_seconds() >= watch._CRON_FLOOR_INTERVAL_SECONDS


_T0 = 1_800_000_000.0
_MAC_TOP = [{"pid": 7, "comm": "node", "pcpu": 300.0, "session": "abcd1234", "repo": "agent-klabauter"}]
_MAC_LINE = (
    "SATURATION box=mini busy=380% load5=38.0 cores=10 ticks=3 "
    "top: node[7](300%) abcd1234@agent-klabauter -- decide what to kill"
)


def _far_row(box: str, at: float, load5: float = 38.0, stale: bool = False, alias: str | None = None) -> dict:
    return {
        "box_id": box,
        "alias": alias or box,
        "stale": stale,
        "sampled_at": at,
        "os": "Darwin",
        "cpu_pct": None,
        "load5": load5,
        "cores": 10,
        "top_cpu": _MAC_TOP,
    }


class _Fleet:
    """The rows `saturated_boxes` serves, swapped per poll; `kicks` counts fleet refreshes."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from coordinator_core.group_em import capacity_record

        self.rows: list = []
        self.kicks = 0
        monkeypatch.setattr(capacity_record, "saturated_boxes", lambda *a, **k: list(self.rows))
        monkeypatch.setattr(watch, "kick_fleet_refresh", self._kick)
        monkeypatch.setattr(watch, "poll_once", lambda *a, **k: ({}, [], {}, 0))

    def _kick(self):
        self.kicks += 1
        return None


class _Clock(datetime):
    now_s = _T0

    @classmethod
    def now(cls, tz=None):
        return datetime.fromtimestamp(cls.now_s, tz)


def _once(tmp_path: Path, capsys: pytest.CaptureFixture) -> list[str]:
    assert watch._cli([
        "--repo-root", str(tmp_path), "--caller-session-id", "sid-cli",
        "--group-em-session-id", "g", "--once",
    ]) == 0
    return [line for line in capsys.readouterr().out.splitlines() if line.startswith("SATURATION")]


def test_cli_once_remote_mac_fires_one_line_at_n_samples_and_a_repeat_read_adds_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    fleet = _Fleet(monkeypatch)
    seen = []
    for at in (_T0, _T0 + 120, _T0 + 240):
        fleet.rows = [_far_row("mini", at), _far_row("gipsy", at, load5=1.0)]
        seen.append(_once(tmp_path, capsys))
    assert seen == [[], [], [_MAC_LINE]]
    assert _once(tmp_path, capsys) == []
    assert fleet.kicks == 4


def test_cli_once_does_not_wait_on_a_slow_fleet_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    from coordinator_core.group_em import fleet_live

    _Fleet(monkeypatch)
    timeouts: list = []

    class _Slow:
        def join(self, timeout=None):
            timeouts.append(timeout)

    monkeypatch.setattr(watch, "kick_fleet_refresh", lambda: _Slow())
    assert _once(tmp_path, capsys) == []
    assert timeouts == [fleet_live.GATHER_MAX_S]


def test_cli_once_counts_the_row_the_joined_refresh_installs_in_the_same_invocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    fleet = _Fleet(monkeypatch)
    pending = [[_far_row("mini", _T0 + 120 * i)] for i in range(3)]

    class _Joiner:
        def join(self, timeout=None):
            fleet.rows = pending.pop(0)

    monkeypatch.setattr(watch, "kick_fleet_refresh", lambda: _Joiner())
    seen = [_once(tmp_path, capsys) for _ in range(3)]
    assert seen == [[], [], [_MAC_LINE]]


def test_cli_once_repeated_read_of_one_sample_never_advances_the_streak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    fleet = _Fleet(monkeypatch)
    fleet.rows = [_far_row("mini", _T0)]
    assert [_once(tmp_path, capsys) for _ in range(5)] == [[]] * 5


def test_cli_once_stale_or_unmeasured_rows_never_fire_or_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    fleet = _Fleet(monkeypatch)
    for i in range(4):
        fleet.rows = [_far_row("mini", _T0 + 120 * i, stale=True), {**_far_row("pi", _T0 + 120 * i), "load5": None}]
        assert _once(tmp_path, capsys) == []
    fleet.rows = [_far_row("mini", _T0 + 600)]
    assert _once(tmp_path, capsys) == []


def test_cli_once_below_threshold_rearms_the_streak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    fleet = _Fleet(monkeypatch)
    loads = [38.0, 38.0, 1.0, 38.0, 38.0, 38.0]
    out = []
    for i, load in enumerate(loads):
        fleet.rows = [_far_row("mini", _T0 + 120 * i, load5=load)]
        out.append(_once(tmp_path, capsys))
    assert out[:5] == [[]] * 5
    assert out[5] == [_MAC_LINE]


def test_cli_once_local_posix_box_fires_and_reads_top_processes_only_on_fire(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    from coordinator_core.group_em import fleet_live, gpu_sample

    _Fleet(monkeypatch)
    monkeypatch.setattr(fleet_live, "box_alias", lambda *a, **k: "machine-a")
    monkeypatch.setattr(gpu_sample, "host_system", lambda: "Linux")
    monkeypatch.setattr(watch, "datetime", _Clock)
    monkeypatch.setattr(watch.box_load, "cpu_busy_pct", lambda prev, **k: (95.0, {}))
    monkeypatch.setattr(watch.box_load, "core_count", lambda: 8)
    calls = []
    monkeypatch.setattr(
        watch.box_load,
        "top_attributed",
        lambda *a, **k: calls.append(1) or [{"pid": 9, "comm": "cc1", "pcpu": 99.0, "session": "s1", "repo": "r"}],
    )
    out = []
    for i in range(3):
        _Clock.now_s = _T0 + 120 * i
        out.append(_once(tmp_path, capsys))
        assert len(calls) == (1 if i == 2 else 0)
    assert out == [[], [], ["SATURATION box=machine-a busy=95% load5=? cores=8 ticks=3 top: cc1[9](99%) s1@r -- decide what to kill"]]


def test_saturation_local_row_is_marked_local_and_judged_on_its_measured_cpu(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from coordinator_core.group_em import cpu_saturation, fleet_live, gpu_sample

    monkeypatch.setattr(fleet_live, "box_alias", lambda *a, **k: "mini")
    monkeypatch.setattr(gpu_sample, "host_system", lambda: "Darwin")
    monkeypatch.setattr(watch.box_load, "cpu_busy_pct", lambda prev, **k: (12.0, {}))
    monkeypatch.setattr(watch.box_load, "read_load5", lambda: 38.0)
    monkeypatch.setattr(watch.box_load, "core_count", lambda: 10)
    row, _ = watch._saturation_local_row(None, None, 1000.0)
    assert row["local"] is True
    assert cpu_saturation.box_busy_pct(row) == 12.0
    assert cpu_saturation.box_busy_pct({**row, "local": False}) == 380.0


def test_cli_once_windows_box_fires_from_the_spawn_free_sampler_and_never_runs_ps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    from coordinator_core.group_em import capacity_probe, fleet_live, gpu_sample

    _Fleet(monkeypatch)
    monkeypatch.setattr(fleet_live, "box_alias", lambda *a, **k: "machine-a")
    monkeypatch.setattr(gpu_sample, "host_system", lambda: "Windows")
    monkeypatch.setattr(watch, "datetime", _Clock)
    monkeypatch.setattr(watch.box_load, "cpu_busy_pct", lambda prev, **k: (97.0, {"idle": 1, "total": 2}))
    monkeypatch.setattr(watch.box_load, "core_count", lambda: 24)
    monkeypatch.setattr(watch.box_load, "top_attributed", lambda *a, **k: pytest.fail("ps on Windows"))
    monkeypatch.setattr(
        capacity_probe, "_top_cpu", lambda: [{"pid": 4, "comm": "UnrealEditor", "pcpu": 800.0, "session": "w1", "repo": "game"}]
    )
    calls = _stub_storm(monkeypatch, _STORM)
    out = []
    for i in range(3):
        _Clock.now_s = _T0 + 120 * i
        out.append(_once(tmp_path, capsys))
        assert len(calls) == (1 if i == 2 else 0)
    assert out[2] == [
        f"SATURATION box=machine-a busy=97% load5=? cores=24 ticks=3 {_STORM_TXT} "
        "top: UnrealEditor[4](800%) w1@game -- decide what to kill"
    ]
    assert json.loads(open(watch.parked_state_path(str(tmp_path)), encoding="utf-8").read())["load"]["cpu"] == {
        "idle": 1,
        "total": 2,
    }


_STORM = {
    "window_s": 3.0,
    "starts_per_s": 53.0,
    "short_lived_pct": 23.0,
    "kernel_pct": 51.0,
    "unattributed_pct": 16.0,
    "kinds": [{"kind": "git.exe status", "count": 120, "cpu_pct": 9.0, "session": "8c9b80f1", "repo": "agent-klabauter"}],
}
_STORM_TXT = (
    "storm: 3s starts>=53.0/s short-lived=23% kernel=51% unattributed=16% "
    "kinds: git.exe status x120 9% 8c9b80f1@agent-klabauter"
)


def _stub_storm(monkeypatch: pytest.MonkeyPatch, result: object) -> list:
    """Replace the sampler; an exception instance is raised. Returns the list of calls made."""
    from coordinator_core.group_em import proc_storm

    calls: list = []

    def _sample(*a: object, **k: object) -> object:
        calls.append(1)
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(proc_storm, "sample", _sample)
    return calls


def _windows_box(monkeypatch: pytest.MonkeyPatch, host: str = "Windows") -> "_Fleet":
    """A local box at 97% busy by the OS counter whose live processes sum to almost nothing."""
    import itertools

    from coordinator_core.group_em import capacity_probe, fleet_live, gpu_sample

    fleet = _Fleet(monkeypatch)
    monkeypatch.setattr(fleet_live, "box_alias", lambda *a, **k: "machine-a")
    monkeypatch.setattr(gpu_sample, "host_system", lambda: host)
    monkeypatch.setattr(watch.box_load, "cpu_busy_pct", lambda prev, **k: (97.0, {}))
    monkeypatch.setattr(watch.box_load, "core_count", lambda: 24)
    live = [{"pid": 4, "comm": "idle", "pcpu": 1.0}]
    monkeypatch.setattr(capacity_probe, "_top_cpu", lambda: live)
    monkeypatch.setattr(watch.box_load, "top_attributed", lambda *a, **k: live)
    clock = itertools.count(_T0, 120.0)
    monkeypatch.setattr(watch.time, "time", lambda: next(clock))
    return fleet


def _win_line(storm: str) -> str:
    return (
        f"SATURATION box=machine-a busy=97% load5=? cores=24 ticks=3 {storm}"
        "top: idle[4](1%) -- decide what to kill"
    )


def _held(tmp_path: Path) -> list[str]:
    stream = io.StringIO()
    with mock.patch.object(watch, "_measure_snapshot_ms", return_value=(1.0, [])):
        watch.main(str(tmp_path), caller_session_id="c", stream=stream, sleep_fn=lambda _s: None, max_iterations=3)
    return [l for l in stream.getvalue().splitlines() if l.startswith("SATURATION")]


def test_held_loop_storm_box_still_fires_and_carries_the_storm_segment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live-process sums miss processes that already ended, so a storm box fires on the OS counter."""
    _windows_box(monkeypatch)
    calls = _stub_storm(monkeypatch, _STORM)
    assert _held(tmp_path) == [_win_line(f"{_STORM_TXT} ")]
    assert len(calls) == 1


def test_until_event_windows_line_carries_the_storm_segment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _windows_box(monkeypatch)
    calls = _stub_storm(monkeypatch, _STORM)
    stream = io.StringIO()
    watch.until_event(
        str(tmp_path), caller_session_id="w", group_em_session_id="c", stream=stream, sleep_fn=lambda _s: None,
        max_iterations=3,
    )
    assert stream.getvalue().splitlines() == [_win_line(f"{_STORM_TXT} ")]
    assert len(calls) == 1


@pytest.mark.parametrize("result", [None, RuntimeError("sampler")])
def test_a_failed_storm_sample_keeps_the_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, result: object
) -> None:
    _windows_box(monkeypatch)
    _stub_storm(monkeypatch, result)
    assert _held(tmp_path) == [_win_line("storm: unmeasured ")]


def test_a_linux_or_remote_row_never_samples(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.group_em import capacity_record

    _windows_box(monkeypatch, host="Linux")
    calls = _stub_storm(monkeypatch, _STORM)
    ats = iter(range(3))
    monkeypatch.setattr(
        capacity_record,
        "saturated_boxes",
        lambda *a, **k: [{**_far_row("mini", _T0 + 120 * next(ats)), "os": "Windows", "cpu_pct": 97.0}],
    )
    lines = _held(tmp_path)
    assert [l.split()[1] for l in lines] == ["box=machine-a", "box=mini"]
    assert not any("storm:" in l for l in lines)
    assert calls == []


def test_between_ticks_keeps_a_record_written_during_the_sample(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.group_em import proc_storm

    _windows_box(monkeypatch)
    repo = str(tmp_path)
    watch.save_prev_parked(repo, {})
    for _ in range(2):
        assert watch._saturation_between_ticks(repo, 120.0) == []

    def _concurrent_wake(*a: object, **k: object) -> dict:
        watch.save_prev_parked(
            repo, {"peer": True}, peers={"peer": {"name": "n"}}, load=watch._load_prev_record(repo)["load"]
        )
        return _STORM

    monkeypatch.setattr(proc_storm, "sample", _concurrent_wake)
    assert watch._saturation_between_ticks(repo, 120.0) == [_win_line(f"{_STORM_TXT} ")]
    record = watch._load_prev_record(repo)
    assert record["parked"] == {"peer": True}
    assert record["peers"] == {"peer": {"name": "n"}}
    assert record["load"]["boxes"]


def test_cli_once_reports_the_local_box_once_despite_an_alias_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    from coordinator_core.group_em import fleet_live, gpu_sample

    fleet = _Fleet(monkeypatch)
    monkeypatch.setattr(fleet_live, "box_alias", lambda *a, **k: "machine-a")
    monkeypatch.setattr(gpu_sample, "host_system", lambda: "Linux")
    monkeypatch.setattr(watch, "datetime", _Clock)
    monkeypatch.setattr(watch.box_load, "cpu_busy_pct", lambda prev, **k: (95.0, {}))
    monkeypatch.setattr(watch.box_load, "top_attributed", lambda *a, **k: [])
    out = []
    for i in range(3):
        _Clock.now_s = _T0 + 120 * i
        fleet.rows = [_far_row("machine-a-lan", _Clock.now_s, alias="machine-a"), _far_row("mini", _Clock.now_s)]
        out.append(_once(tmp_path, capsys))
    assert [l.split()[1] for l in out[2]] == ["box=machine-a", "box=mini"]


def test_a_failing_saturation_read_never_fails_the_wake_and_keeps_the_carried_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    from coordinator_core.group_em import capacity_record

    fleet = _Fleet(monkeypatch)
    fleet.rows = [_far_row("mini", _T0)]
    _once(tmp_path, capsys)
    carried = watch._load_prev_record(str(tmp_path))["load"]
    monkeypatch.setattr(capacity_record, "saturated_boxes", mock.Mock(side_effect=RuntimeError("x")))
    assert _once(tmp_path, capsys) == []
    assert watch._load_prev_record(str(tmp_path))["load"] == carried


def test_main_held_loop_emits_the_saturation_line_with_an_in_memory_carry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet = _Fleet(monkeypatch)
    polls = iter(range(3))

    def _rows(*a, **k):
        return [_far_row("mini", _T0 + 120 * next(polls))]

    from coordinator_core.group_em import capacity_record

    monkeypatch.setattr(capacity_record, "saturated_boxes", _rows)
    stream = io.StringIO()
    with mock.patch.object(watch, "_measure_snapshot_ms", return_value=(1.0, [])):
        watch.main(str(tmp_path), caller_session_id="c", stream=stream, sleep_fn=lambda _s: None, max_iterations=3)
    assert [l for l in stream.getvalue().splitlines() if l.startswith("SATURATION")] == [_MAC_LINE]
    assert fleet.kicks == 3


def test_until_event_at_the_default_interval_fires_for_a_remote_mac_within_n_samples_of_120s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.group_em import capacity_record

    fleet = _Fleet(monkeypatch)
    reads = iter(range(10))
    monkeypatch.setattr(
        capacity_record, "saturated_boxes", lambda *a, **k: [_far_row("mini", _T0 + 120 * next(reads))]
    )
    sleeps: list = []
    stream = io.StringIO()
    rc = watch.until_event(
        str(tmp_path), caller_session_id="w", group_em_session_id="c", stream=stream, sleep_fn=sleeps.append
    )
    assert rc == 0
    assert stream.getvalue().splitlines() == [_MAC_LINE]
    assert sleeps == [120.0, 120.0]
    assert fleet.kicks == 3
    assert watch._load_prev_record(str(tmp_path))["load"]["boxes"]["mini"]["count"] == 3


def test_until_event_keeps_a_short_interval_as_one_sleep(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fleet = _Fleet(monkeypatch)
    sleeps: list = []
    watch.until_event(
        str(tmp_path), caller_session_id="w", group_em_session_id="c", stream=io.StringIO(),
        tick_interval_seconds=30.0, sleep_fn=sleeps.append, max_iterations=2,
    )
    assert sleeps == [30.0]
    assert fleet.kicks == 2


class _Reading:
    def __init__(self, avail_mb, trusted: bool = True) -> None:
        self.avail_mb = avail_mb
        self.trusted = trusted


_UNIT = 10_000_000
_NOW = 10_000 * _UNIT
_AGED_CTIME = _NOW - 3600 * _UNIT
_YOUNG_CTIME = _NOW - 60 * _UNIT


class _Proc:
    def __init__(self, name, ctime=_AGED_CTIME) -> None:
        self.name = name
        self.pid = id(self) % 1_000_000 + 10
        self.ppid = 999_999_999
        self.ctime = ctime


class _DeadHost:
    @staticmethod
    def creation_time(pid) -> None:
        return None


def _memory_tick_lines(tmp_path, monkeypatch, avail_mb=None, floor: int | None = 4096, procs=(), reaped=(), trusted: bool = True,
                       ctime=_AGED_CTIME) -> list[str]:
    from coordinator_core.bash_guards import _host_probe
    from coordinator_core.box_memory import pressure

    monkeypatch.setattr(_host_probe, "ctime_units_per_second", lambda: _UNIT)
    monkeypatch.setattr(pressure, "now_ctime", lambda: _NOW)
    monkeypatch.setattr(watch, "_host_primitives", lambda: _DeadHost)
    monkeypatch.setattr(watch, "_read_memory", lambda: _Reading(avail_mb, trusted))
    monkeypatch.setattr(watch, "_memory_floor_mb", lambda: floor)
    monkeypatch.setattr(watch, "_process_census", lambda: [_Proc(n, ctime) for n in procs])
    monkeypatch.setattr(watch, "_reap_orphans", lambda: list(reaped))
    stream = io.StringIO()
    with mock.patch.object(watch, "poll_once", return_value=({}, [], {}, 0)):
        assert watch.tick_once(str(tmp_path), caller_session_id="w", group_em_session_id="c", stream=stream) == 0
    return [l for l in stream.getvalue().splitlines() if l.startswith("MEMORY")]


def test_tick_once_below_floor_emits_memory_line_naming_the_trim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lines = _memory_tick_lines(tmp_path, monkeypatch, avail_mb=1000)
    assert len(lines) == 1
    assert lines[0].startswith("MEMORY low-memory")
    assert "trim-file-cache.py" in lines[0] and "--apply" in lines[0]


def test_tick_once_above_floor_emits_no_memory_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _memory_tick_lines(tmp_path, monkeypatch, avail_mb=9000) == []


def test_tick_once_memory_line_fires_once_per_transition_and_rearms(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert len(_memory_tick_lines(tmp_path, monkeypatch, avail_mb=1000)) == 1
    assert _memory_tick_lines(tmp_path, monkeypatch, avail_mb=900) == []
    assert _memory_tick_lines(tmp_path, monkeypatch, avail_mb=9000) == []
    assert len(_memory_tick_lines(tmp_path, monkeypatch, avail_mb=1000)) == 1


def test_tick_once_untrusted_reading_neither_fires_nor_clears(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert len(_memory_tick_lines(tmp_path, monkeypatch, avail_mb=1000)) == 1
    assert _memory_tick_lines(tmp_path, monkeypatch, avail_mb=None, trusted=False) == []
    assert _memory_tick_lines(tmp_path, monkeypatch, avail_mb=1000) == []


def test_tick_once_unconfigured_floor_is_silent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _memory_tick_lines(tmp_path, monkeypatch, avail_mb=1, floor=None) == []


def test_tick_once_storm_emits_grep_storm_line_naming_the_reap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lines = _memory_tick_lines(tmp_path, monkeypatch, avail_mb=9000, procs=["grep.exe"] * 9 + ["python.exe"])
    assert len(lines) == 1
    assert lines[0].startswith("MEMORY grep-storm")
    assert "orphan_reap" in lines[0]
    assert "30 min" in lines[0]


def test_tick_once_young_dead_parent_searches_do_not_storm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _memory_tick_lines(tmp_path, monkeypatch, avail_mb=9000, procs=["grep.exe"] * 9,
                              ctime=_YOUNG_CTIME) == []


def test_tick_once_below_storm_threshold_stays_quiet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _memory_tick_lines(tmp_path, monkeypatch, avail_mb=9000, procs=["grep.exe"] * 2) == []


def test_tick_once_low_with_storm_names_both_remedies_in_one_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lines = _memory_tick_lines(tmp_path, monkeypatch, avail_mb=1000, procs=["find.exe"] * 9)
    low = [l for l in lines if l.startswith("MEMORY low-memory")]
    assert len(low) == 1 and "--apply" in low[0] and "orphan_reap" in low[0]


def test_tick_once_reports_reaped_pids_while_pressured_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lines = _memory_tick_lines(tmp_path, monkeypatch, avail_mb=1000, reaped=[11, 12])
    assert any(l == "MEMORY reaped orphaned grep/find pids=11,12" for l in lines)
    calm = tmp_path / "calm"
    calm.mkdir()
    called = []
    monkeypatch.setattr(watch, "_reap_orphans", lambda: called.append(1) or [1])
    monkeypatch.setattr(watch, "_read_memory", lambda: _Reading(9000))
    with mock.patch.object(watch, "poll_once", return_value=({}, [], {}, 0)):
        watch.tick_once(str(calm), caller_session_id="w", group_em_session_id="c", stream=io.StringIO())
    assert called == []


def test_tick_once_memory_probe_failure_never_fails_the_wake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(watch, "_read_memory", mock.Mock(side_effect=RuntimeError("probe")))
    monkeypatch.setattr(watch, "_memory_floor_mb", lambda: 4096)
    with mock.patch.object(watch, "poll_once", return_value=({"p": True}, [], {}, 0)):
        assert watch.tick_once(str(tmp_path), caller_session_id="w", group_em_session_id="c", stream=io.StringIO()) == 0
    assert watch.load_prev_parked(str(tmp_path)) == {"p": True}


def test_tick_once_exits_nonzero_and_loud_when_the_poll_raises(tmp_path: Path) -> None:
    """No loop to carry on into: a wake that failed must not exit 0. A silent
    zero here rebuilds the exact indistinguishability this mode removes."""
    stream = io.StringIO()
    with mock.patch.object(watch, "poll_once", side_effect=RuntimeError("registry gone")):
        rc = watch.tick_once(str(tmp_path), caller_session_id="w", group_em_session_id="c", stream=stream)
    assert rc == 1
    assert "POLL-ERROR" in stream.getvalue()


def test_load_prev_parked_answers_empty_for_absent_and_malformed_state(tmp_path: Path) -> None:
    """An unreadable prior map must read as a first tick, never as a roster to
    flag wholesale."""
    assert watch.load_prev_parked(str(tmp_path)) == {}
    state = pathlib.Path(watch.parked_state_path(str(tmp_path)))
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text("{not json", encoding="utf-8")
    assert watch.load_prev_parked(str(tmp_path)) == {}
    state.write_text('{"parked": "everyone"}', encoding="utf-8")
    assert watch.load_prev_parked(str(tmp_path)) == {}


# ---------------------------------------------------------------------------
# GONE -- the departure event, added 2026-09-01.
#
# Until this landed, a session disappearing from the roster emitted nothing on
# the surface that ticks: the `exited` list exists, but only inside
# `baseline.diff_and_persist`, reached from the once-per-`/group-em` entry op.
# So the only working detector of a departed peer was failing to send to it,
# measured twice in this repo on 2026-09-01 -- `agent-klabauter-c7` listed by
# `ListAgents` and refusing a `SendMessage` seconds later, and
# `agent-klabauter-3e` vanishing mid-workstream with nothing announced.
# ---------------------------------------------------------------------------


def test_gone_names_only_peers_that_left() -> None:
    prev = {"peer-a": False, "peer-b": True, "peer-c": False}
    cur = {"peer-a": False, "peer-c": True}
    assert watch.gone(prev, cur) == ["peer-b"]


def test_gone_is_sorted_and_ignores_the_prior_parked_value() -> None:
    """Parked-when-last-seen is not part of the predicate: a peer that was
    working when it left has left exactly as much as one that was parked."""
    assert watch.gone({"peer-b": False, "peer-a": True}, {}) == ["peer-a", "peer-b"]


def test_gone_says_nothing_about_a_spawn() -> None:
    assert watch.gone({}, {"peer-1": True}) == []


def test_gone_line_carries_the_name_and_the_gap() -> None:
    """The name is the one field a reader cannot recover afterwards -- the
    roster row that held it is gone by the time this fires, and `SendMessage`
    takes a name, not a uuid."""
    now = datetime(2026, 9, 1, 12, 5, 0, tzinfo=timezone.utc)
    line = watch._gone_line(
        "sid-c7",
        "agent-klabauter",
        now,
        name="agent-klabauter-c7",
        last_seen_epoch=datetime(2026, 9, 1, 12, 0, 0, tzinfo=timezone.utc).timestamp(),
    )
    assert line.startswith("GONE session=agent-klabauter-c7 [sid-c7]")
    assert "last_seen=2026-09-01T12:00:00Z" in line
    assert "gap=300s" in line
    assert "agent-klabauter's roster" in line
    assert "do not send" in line


def test_gone_line_says_unknown_rather_than_inventing_a_last_seen() -> None:
    """A record written before `last_seen` existed must not render as a fresh
    exit -- `now` here would be a default wearing a measurement's clothes."""
    now = datetime(2026, 9, 1, 12, 5, 0, tzinfo=timezone.utc)
    line = watch._gone_line("sid-1", "repo", now, name=None, last_seen_epoch=None)
    assert "last_seen=unknown" in line
    assert "gap=" not in line
    assert line.startswith("GONE session=sid-1 ")


def _gone_poll(prev_parked, agents, prev_names=None, emitted=None, **kwargs):
    """Drive one `poll_once` over a fixed roster with everything not-parked."""
    emitted = emitted if emitted is not None else []
    now = kwargs.pop("now", datetime(2026, 9, 1, 12, 5, 0, tzinfo=timezone.utc))
    with mock.patch.object(
        watch.read_pass, "fetch_live_agents", return_value=agents
    ), mock.patch.object(
        watch.read_pass, "enumerate_repo_peers", side_effect=lambda a, sid: [x for x in a if x.get("sessionId") != sid]
    ), mock.patch.object(
        watch.read_pass,
        "classify_peer",
        return_value={"state": "PRODUCING", "reason": "tool-use", "candidate": False},
    ):
        result = watch.poll_once(
            REPO_ROOT,
            "waker-1",
            prev_parked,
            now=now,
            emit=emitted.append,
            group_em_session_id="group-em-1",
            prev_names=prev_names,
            **kwargs,
        )
    return result, emitted


def test_poll_once_reports_a_departed_peer_by_name() -> None:
    last_seen = datetime(2026, 9, 1, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    (_parked, _decl, notes, _inbox_open), emitted = _gone_poll(
        prev_parked={"peer-1": False, "peer-gone": False},
        agents=[_agent("peer-1")],
        prev_names={"peer-gone": {"name": "agent-klabauter-3e", "last_seen": last_seen, "absent_ticks": 1}},
    )
    assert len(emitted) == 1
    assert emitted[0].startswith("GONE session=agent-klabauter-3e [peer-gone]")
    assert "gap=300s" in emitted[0]
    # The surviving peer's note is carried forward for the NEXT tick to name.
    assert set(notes) == {"peer-1", "peer-gone"}
    assert notes["peer-gone"]["gone_reported"] is True
    assert notes["peer-1"]["last_seen"] == pytest.approx(
        datetime(2026, 9, 1, 12, 5, 0, tzinfo=timezone.utc).timestamp()
    )


SANDBOX_ID = "16ebfad5-0000-4000-8000-000000000001"


@pytest.mark.parametrize(
    "cwd",
    [
        "exp\\w-774f66365f5e",
        "EXP\\W-774F66365F5E\\sub",
        "exp/w-774f66365f5e",
    ],
)
def test_eval_sandbox_session_is_never_a_peer(cwd) -> None:
    flapping = _agent(SANDBOX_ID, cwd=cwd, name="w-774f66365f5e-9e")
    (parked, decl, notes, _io), emitted = _gone_poll(
        prev_parked={"peer-1": False}, agents=[_agent("peer-1"), flapping]
    )
    assert SANDBOX_ID not in parked and SANDBOX_ID not in notes
    assert all(d["session_id"] != SANDBOX_ID for d in decl)
    assert not any("PARKED" in l for l in emitted)
    assert all(SANDBOX_ID not in l for l in emitted)


def test_non_sandbox_lookalike_dirs_stay_peers() -> None:
    for cwd in (REPO_ROOT, REPO_ROOT + "/w-774f66365f5", REPO_ROOT + "/w-774f66365f5e0", REPO_ROOT + "/xw-774f66365f5e"):
        assert not watch.read_pass.is_eval_sandbox_peer(_agent("p", cwd=cwd))


def test_gone_fires_once_per_session_id_across_a_name_flip() -> None:
    """Replay of w-774f66365f5e-9e -> w-774f66365f5e-84 on one session id."""
    t0 = datetime(2026, 9, 1, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    prev_names = {SANDBOX_ID: {"name": "w-774f66365f5e-9e", "last_seen": t0, "absent_ticks": 1}}
    (parked, _d, notes, _io), emitted = _gone_poll(
        prev_parked={SANDBOX_ID: False}, agents=[], prev_names=prev_names
    )
    assert len(emitted) == 1 and "w-774f66365f5e-9e" in emitted[0]
    # Re-enters under a new name, then leaves again.
    (parked, _d, notes, _io), emitted = _gone_poll(
        prev_parked=parked,
        agents=[_agent(SANDBOX_ID, name="w-774f66365f5e-84")],
        prev_names=notes,
    )
    assert emitted == [] and SANDBOX_ID in parked
    assert notes[SANDBOX_ID]["gone_reported"] is True
    (parked, _d, notes, _io), emitted = _gone_poll(
        prev_parked=parked, agents=[], prev_names=notes
    )
    assert emitted == []


def test_a_different_real_peer_leaving_still_fires_one_gone() -> None:
    (parked, _d, notes, _io), emitted = _gone_poll(
        prev_parked={SANDBOX_ID: False, "peer-2": False},
        agents=[],
        prev_names={
            SANDBOX_ID: {"gone_reported": True, "gone_at": 1.0},
            "peer-2": {"absent_ticks": 1},
        },
    )
    assert len(emitted) == 1 and "peer-2" in emitted[0]


def test_one_tick_absence_emits_no_gone_and_carries_the_session() -> None:
    (parked, _d, notes, _io), emitted = _gone_poll(
        prev_parked={"peer-1": False, "peer-x": False},
        agents=[_agent("peer-1")],
        prev_names={"peer-x": {"name": "agent-klabauter-x", "last_seen": 1.0}},
    )
    assert emitted == []
    assert parked["peer-x"] is False
    assert notes["peer-x"]["absent_ticks"] == 1 and notes["peer-x"]["name"] == "agent-klabauter-x"


def test_a_session_back_after_one_absent_tick_resets_and_a_later_blip_is_silent_again() -> None:
    (parked, _d, notes, _io), emitted = _gone_poll(
        prev_parked={"peer-x": False}, agents=[], prev_names={}
    )
    assert emitted == []
    (parked, _d, notes, _io), emitted = _gone_poll(
        prev_parked=parked, agents=[_agent("peer-x")], prev_names=notes
    )
    assert emitted == [] and "absent_ticks" not in notes["peer-x"]
    (parked, _d, notes, _io), emitted = _gone_poll(prev_parked=parked, agents=[], prev_names=notes)
    assert emitted == []


def test_two_consecutive_absent_ticks_emit_exactly_one_gone() -> None:
    (parked, _d, notes, _io), emitted = _gone_poll(prev_parked={"peer-x": False}, agents=[], prev_names={})
    assert emitted == []
    (parked, _d, notes, _io), emitted = _gone_poll(prev_parked=parked, agents=[], prev_names=notes)
    assert len(emitted) == 1 and "peer-x" in emitted[0]
    (parked, _d, notes, _io), emitted = _gone_poll(prev_parked=parked, agents=[], prev_names=notes)
    assert emitted == []


@pytest.mark.parametrize("key", ["peer-codex-codex-01a1b601-38da-71791", "box-b:peer-codex-codex-01a1b601-38da-71791"])
def test_transient_codex_peer_departure_emits_no_gone(key) -> None:
    (_p, _d, _n, _io), emitted = _gone_poll(
        prev_parked={key: False},
        agents=[],
        prev_names={key: {"name": "codex-01a1b601-38da", "last_seen": 1.0}},
    )
    assert emitted == []


@pytest.mark.parametrize(
    "key",
    [
        "coordinator-content-repo-codex-machine-a-2454",
        "box-b:coordinator-content-repo-codex-machine-a-2455",
        "coordinator-content-repo-codex-machine-a-u81",
        "coordinator-content-repo-codex-machine-a-8bd",
        "box-b:coordinator-content-repo-codex-machine-a-8bd",
        "coordinator-content-repo-codex-machine-a-abc",
        "coordinator-content-repo-codex-machine-a-000",
        "coordinator-content-repo-codex-machine-a-008",
        "coordinator-content-repo-agy-machine-a-7",
        "coordinator-content-repo-grok-machine-a-12",
        "coordinator-content-repo-mistral-machine-a-13",
        "coordinator-content-repo-muse-machine-a-14",
    ],
)
def test_engine_worker_address_departure_emits_no_gone(key) -> None:
    (_p, _d, _n, _io), emitted = _gone_poll(
        prev_parked={key: False},
        agents=[],
        prev_names={key: {"name": "w", "last_seen": 1.0, "absent_ticks": 1}},
    )
    assert emitted == []


@pytest.mark.parametrize("provider", ["codex", "agy", "grok", "mistral", "muse"])
def test_registry_minted_worker_address_is_transient(provider, tmp_path) -> None:
    from coordinator_core.session import host_session_registry

    name = host_session_registry._allocate_address(tmp_path, str(tmp_path / "Some Repo"), provider=provider)["name"]
    assert host_session_registry._valid_address_name(name, provider)
    assert watch._is_transient_worker_peer(name, "local-box")
    assert watch._is_transient_worker_peer(f"box-b:{name}", "local-box")


@pytest.mark.parametrize(
    "key",
    [
        "3e0f6c1a-1111-4222-8333-444455556666", "agent-klabauter-em", "codex-lead",
        "coordinator-content-repo-codex-machine-a", "my-codex-box-x", "my-codex-box-0",
        "my-codex-box-u8", "my-codex-box-u811", "my-codex-box-U81", "my-codex-box-é81",
        "my-grok-box-u81",
    ],
)
def test_named_em_departure_still_emits_gone(key) -> None:
    (_p, _d, _n, _io), emitted = _gone_poll(
        prev_parked={key: False},
        agents=[],
        prev_names={key: {"name": "em", "last_seen": 1.0, "absent_ticks": 1}},
    )
    assert len(emitted) == 1 and f"[{key}]" in emitted[0]


def test_named_session_departure_still_emits_gone_beside_a_transient_codex_peer() -> None:
    (_p, _d, _n, _io), emitted = _gone_poll(
        prev_parked={"peer-codex-codex-x-1": False, "peer-gone": False},
        agents=[],
        prev_names={"peer-gone": {"name": "agent-klabauter-3e", "last_seen": 1.0, "absent_ticks": 1}},
    )
    assert len(emitted) == 1 and "[peer-gone]" in emitted[0]


def test_poll_once_still_reports_a_departure_it_cannot_name() -> None:
    """An unnameable departure is still worth a line -- silence was the defect,
    and the uuid at least tells a reader which roster row to drop."""
    (_p, _d, _n, _io), emitted = _gone_poll(
        prev_parked={"peer-gone": True}, agents=[], prev_names={"peer-gone": {"absent_ticks": 1}}
    )
    assert len(emitted) == 1
    assert emitted[0].startswith("GONE session=peer-gone ")
    assert "last_seen=unknown" in emitted[0]


def test_poll_once_never_reports_the_watcher_or_the_group_em_as_gone() -> None:
    """Both are excluded from every roster this module builds, so neither can
    legitimately appear -- but a wake handed a DIFFERENT --group-em-session-id
    than the last one changes the exclusion set, and reporting the Group-EM as
    gone to the Group-EM is the worst possible way to say a flag changed."""
    (_p, _d, _n, _io), emitted = _gone_poll(
        prev_parked={"waker-1": False, "group-em-1": False, "peer-1": False},
        agents=[],
        prev_names={"peer-1": {"absent_ticks": 1}},
    )
    assert len(emitted) == 1
    assert "peer-1" in emitted[0]


def test_an_unreadable_registry_raises_rather_than_reporting_the_fleet_gone() -> None:
    """THE worst false positive this line can produce, and it fires exactly
    when the box is least healthy: `fetch_live_agents` degrades an unreadable
    registry to `[]`, which a differ reads as a simultaneous mass exit. The
    watch reads with `raise_on_failure=True` so the failure becomes a
    POLL-ERROR line and the prior map is left unwritten -- the next tick diffs
    against the last GOOD roster, not against a hole.
    """
    emitted: list[str] = []
    with mock.patch.object(
        watch.read_pass.peer_roster.harness_registry,
        "snapshot",
        side_effect=OSError("registry unreadable"),
    ):
        with pytest.raises(OSError):
            watch.poll_once(
                REPO_ROOT,
                "waker-1",
                {"peer-1": False, "peer-2": False},
                emit=emitted.append,
            )
    assert emitted == []


def test_an_empty_box_wide_snapshot_raises_rather_than_reading_as_a_drained_fleet() -> None:
    """THE FAILURE THAT ACTUALLY FIRES, and the first version of this guard
    missed it.

    `harness_registry.snapshot()` catches every internal failure at its own
    boundary -- an absent or unresolvable registry directory included -- and
    answers `{}` by explicit contract. It structurally cannot raise, so
    `raise_on_failure` alone (which only re-raises exceptions) never sees the
    outage: it arrives as an empty dict and reads as an empty box.

    Established by `example-game-workbench-repo-95`, 2026-09-01: their fleet
    instrument armed into a registry outage and reported a healthy `peers: 0`
    every heartbeat for 22 minutes while `ListAgents` showed 36 sessions
    throughout. This drives the REAL chain -- no patch on `fetch_live_agents`
    or `build_roster` -- so it fails if the flag stops being threaded.
    """
    emitted: list[str] = []
    with mock.patch.object(
        watch.read_pass.peer_roster.harness_registry, "snapshot", return_value={}
    ):
        with pytest.raises(watch.read_pass.peer_roster.EmptySnapshotError):
            watch.poll_once(REPO_ROOT, "waker-1", {"peer-1": False}, emit=emitted.append)
    assert emitted == []


def test_an_empty_snapshot_is_still_a_quiet_empty_list_for_everyone_else() -> None:
    """The refusal is opt-in and box-wide-only. Every existing caller keeps
    the degrade-to-`[]` contract, and a repo with no peers is not an outage."""
    with mock.patch.object(
        watch.read_pass.peer_roster.harness_registry, "snapshot", return_value={}
    ):
        assert watch.read_pass.peer_roster.build_roster(repo_root=REPO_ROOT) == []
        assert watch.read_pass.fetch_live_agents(REPO_ROOT) == []


def test_a_blind_tick_stamps_no_heartbeat_and_keeps_the_last_good_prior(tmp_path: Path) -> None:
    """A FAILED READ MUST NOT BE PUBLISHED AS A COVERAGE FIGURE.

    The same defect one level up, and the more dangerous half: a heartbeat
    carrying `peers: 0` says "I looked and the fleet is empty" in the voice of
    "all well", and it retires the suspicion that would have caught it.
    95 found out by reading the file by hand, 17 minutes after the instrument
    should have told them.

    Two assertions, because the stamp and the prior map are two separate ways
    to publish a blind tick as truth: nothing is stamped at all (so the record
    ages and `--status` answers STALE rather than a confident zero), and the
    carried map still holds the last GOOD roster, so the next tick diffs
    against a fleet rather than against a hole.
    """
    now = datetime(2026, 9, 1, 12, 0, 0, tzinfo=timezone.utc)
    watch.save_prev_parked(
        str(tmp_path),
        {"peer-1": False, "peer-2": False},
        peers={"peer-1": {"name": "agent-klabauter-01", "last_seen": now.timestamp()}},
    )
    stream = io.StringIO()
    with mock.patch.object(
        watch.read_pass.peer_roster.harness_registry, "snapshot", return_value={}
    ):
        rc = watch.tick_once(
            str(tmp_path),
            caller_session_id="waker-1",
            group_em_session_id="group-em-1",
            stream=stream,
            now=now,
        )

    assert rc == 1
    assert "POLL-ERROR" in stream.getvalue()
    assert "GONE" not in stream.getvalue()
    assert not pathlib.Path(watch.watch_heartbeat.watch_path(str(tmp_path))).exists()
    assert watch.load_prev_parked(str(tmp_path)) == {"peer-1": False, "peer-2": False}


def test_no_spawn_event_exists_so_a_mass_arrival_cannot_be_reported() -> None:
    """The mirror of a mass exit is a mass spawn -- an empty `prev` meeting a
    recovered `cur` -- and it is the worse alarm, because a fleet that just
    got busy reads as healthy and nobody looks.

    This module emits no NEW event at all, so there is nothing to guard
    rather than a guard that was skipped. Pinned so that anything adding a
    spawn line here has to come back and set the same refusals: with 36 peers
    arriving against an empty prior, the correct output is still silence.
    """
    (_p, _d, _n, _io), emitted = _gone_poll(
        prev_parked={}, agents=[_agent(f"sid-{i}") for i in range(36)]
    )
    assert emitted == []


def test_a_genuinely_empty_repo_still_reports_its_departures() -> None:
    """The flag must separate "unreadable" from "empty", not collapse both into
    a raise -- a fleet that really did drain is exactly what GONE is for."""
    (_p, _d, _n, _io), emitted = _gone_poll(
        prev_parked={"peer-1": False}, agents=[], prev_names={"peer-1": {"absent_ticks": 1}}
    )
    assert len(emitted) == 1
    assert "peer-1" in emitted[0]


def test_the_carried_state_round_trips_names(tmp_path: Path) -> None:
    watch.save_prev_parked(
        str(tmp_path),
        {"peer-1": True},
        peers={"peer-1": {"name": "agent-klabauter-01", "last_seen": 1000.0}},
    )
    assert watch.load_prev_parked(str(tmp_path)) == {"peer-1": True}
    assert watch.load_prev_peers(str(tmp_path))["peer-1"]["name"] == "agent-klabauter-01"


def test_a_pre_2026_09_01_record_degrades_to_no_names_not_to_no_gone(tmp_path: Path) -> None:
    """The parked map alone is a sufficient prior peer SET. A record without
    `peers` must still yield its departures, unnamed."""
    state = pathlib.Path(watch.parked_state_path(str(tmp_path)))
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text('{"parked": {"peer-1": false}}', encoding="utf-8")
    assert watch.load_prev_parked(str(tmp_path)) == {"peer-1": False}
    assert watch.load_prev_peers(str(tmp_path)) == {}


def _gone_tick(repo_root, agents, emitted, now, tick_interval_seconds=None) -> int:
    """Drive one `tick_once` over a fixed roster, everything not-parked."""
    kwargs = {} if tick_interval_seconds is None else {"tick_interval_seconds": tick_interval_seconds}
    with mock.patch.object(
        watch.read_pass, "fetch_live_agents", return_value=agents
    ), mock.patch.object(
        watch.read_pass, "enumerate_repo_peers", side_effect=lambda a, sid: [x for x in a if x.get("sessionId") != sid]
    ), mock.patch.object(
        watch.read_pass,
        "classify_peer",
        return_value={"state": "PRODUCING", "reason": "tool-use", "candidate": False},
    ):
        stream = io.StringIO()
        rc = watch.tick_once(
            str(repo_root),
            caller_session_id="waker-1",
            group_em_session_id="group-em-1",
            stream=stream,
            now=now,
            **kwargs,
        )
    emitted.extend(l for l in stream.getvalue().splitlines() if l.strip())
    return rc


def test_two_stateless_wakes_report_a_departure_by_the_name_the_first_one_saw() -> None:
    """The end-to-end contract, across two processes with no shared memory.

    This is the case the fleet actually runs: wake one sees a peer and writes
    its name down; wake two, a different process, sees it absent and can still
    say WHO left -- which the roster it is reading no longer knows.
    """
    import tempfile

    with tempfile.TemporaryDirectory() as root:
        emitted: list[str] = []
        t0 = datetime(2026, 9, 1, 12, 0, 0, tzinfo=timezone.utc)
        assert _gone_tick(root, [_agent("sid-3e", name="agent-klabauter-3e")], emitted, t0) == 0
        assert emitted == []

        assert _gone_tick(root, [], emitted, t0 + timedelta(minutes=5)) == 0
        assert emitted == []

        assert _gone_tick(root, [], emitted, t0 + timedelta(minutes=10)) == 0
        assert len(emitted) == 1
        assert emitted[0].startswith("GONE session=agent-klabauter-3e [sid-3e]")
        assert "last_seen=2026-09-01T12:00:00Z" in emitted[0]
        assert "gap=600s" in emitted[0]


def test_a_wake_diffing_against_a_long_dead_watchs_map_reports_every_departure() -> None:
    """A watch restarted after an outage diffs against a map from before it --
    every peer that turned over in the gap is a real, truthful departure.

    STALE-PRIOR (a per-tick suppression of these lines, keyed off the prior
    map's on-disk age) was deleted -- overengineering-reviewer finding #1,
    accepted: GONE is terminal and self-limiting (each session id can only
    ever be reported gone once, module docstring), so a burst after an outage
    is N truthful lines, once, never the repeating firehose the Monitor
    auto-stop guards against. Nothing replaces the suppression; this test
    pins that the burst is reported in full rather than collapsed.
    """
    import tempfile

    with tempfile.TemporaryDirectory() as root:
        emitted: list[str] = []
        t0 = datetime(2026, 9, 1, 2, 0, 0, tzinfo=timezone.utc)
        _gone_tick(root, [_agent(f"sid-{i}") for i in range(3)], emitted, t0, tick_interval_seconds=60.0)
        emitted.clear()

        # Ten hours later: the prior map is old, but every departure is real.
        dead = {f"sid-{i}": watch.session_registry.RegistryRow(f"sid-{i}", "n", 4000 + i, "/", "idle") for i in range(3)}
        with mock.patch.object(
            watch.session_registry, "read_rows", side_effect=lambda directory=None: list(dead.values())
        ), mock.patch.object(watch.session_registry, "pid_alive", return_value=False):
            _gone_tick(root, [], emitted, t0 + timedelta(hours=10), tick_interval_seconds=60.0)
            assert len(emitted) == 3
            _gone_tick(root, [], emitted, t0 + timedelta(hours=10, minutes=1), tick_interval_seconds=60.0)
        assert len(emitted) == 3
        assert all(line.startswith("GONE") for line in emitted)
        assert not any(line.startswith("STALE-PRIOR") for line in emitted)

        # And the very next tick is clean, as it always was.
        emitted.clear()
        _gone_tick(root, [_agent("sid-new")], emitted, t0 + timedelta(hours=10, minutes=2), tick_interval_seconds=60.0)
        assert emitted == []


def test_a_departure_across_two_wakes_is_reported_whatever_the_cadence() -> None:
    """Renamed when STALE-PRIOR was deleted (overengineering review, finding 1).

    It was `..._inside_its_own_cadence_is_not_stale`, naming a staleness gate
    that no longer exists -- a test named for a deleted mechanism reads as
    coverage of it. The behaviour it actually pins survived the deletion and
    is worth keeping: two stateless wakes, a peer present then absent, one
    GONE line. `tick_interval_seconds` is now only the heartbeat's staleness
    deadline and no longer gates whether the departure is reported at all,
    which is the simplification this test now documents by passing unchanged.
    """
    import tempfile

    with tempfile.TemporaryDirectory() as root:
        emitted: list[str] = []
        t0 = datetime(2026, 9, 1, 2, 0, 0, tzinfo=timezone.utc)
        _gone_tick(root, [_agent("sid-1")], emitted, t0, tick_interval_seconds=60.0)
        emitted.clear()
        _gone_tick(root, [], emitted, t0 + timedelta(seconds=90), tick_interval_seconds=60.0)
        assert emitted == []
        _gone_tick(root, [], emitted, t0 + timedelta(seconds=150), tick_interval_seconds=60.0)
        assert len(emitted) == 1
        assert emitted[0].startswith("GONE session=sid-1")


def test_gone_emits_even_when_persistence_raises(tmp_path: Path) -> None:
    """Pins
    the emit-then-persist ordering as deliberate, not incidental.

    `poll_once` emits its GONE line INSIDE the call, before `save_prev_parked`
    ever runs. If persistence then raises, the departed peer is never retired
    from the on-disk prior map, so the SAME departure is reported again next
    tick -- a duplicate, not a loss. This is the accepted-by-design tradeoff:
    a duplicate GONE is noise a reader can discard; the rejected alternative
    (persist-then-emit) would instead retire the peer from the map before any
    line was printed, so the same failure would silently DROP the departure
    instead -- the exact failure this module exists to remove. This test
    proves only the half that matters for `tick_once`'s own contract: emission
    does not depend on persistence succeeding.
    """
    now = datetime(2026, 9, 1, 12, 0, 0, tzinfo=timezone.utc)
    watch.save_prev_parked(str(tmp_path), {"peer-1": False}, peers={"peer-1": {"absent_ticks": 1}})

    stream = io.StringIO()
    with mock.patch.object(
        watch.read_pass, "fetch_live_agents", return_value=[]
    ), mock.patch.object(
        watch.read_pass, "enumerate_repo_peers", side_effect=lambda a, sid: a
    ), mock.patch.object(
        watch, "save_prev_parked", side_effect=OSError("disk full")
    ):
        with pytest.raises(OSError):
            watch.tick_once(
                str(tmp_path),
                caller_session_id="waker-1",
                group_em_session_id="group-em-1",
                stream=stream,
                now=now,
            )

    assert "GONE session=peer-1" in stream.getvalue()


def test_cli_once_runs_one_tick_and_returns_its_code(tmp_path: Path) -> None:
    """`--once` must not fall through into the held loop -- the flag IS the mode."""
    with mock.patch.object(watch, "tick_once", return_value=0) as ticker, mock.patch.object(
        watch, "main", side_effect=AssertionError("--once must not arm the poll loop")
    ):
        rc = watch._cli([
            "--repo-root", str(tmp_path), "--caller-session-id", "sid-cli",
            "--group-em-session-id", "group-em-1", "--once",
        ])
    assert rc == 0
    assert ticker.call_args.kwargs["group_em_session_id"] == "group-em-1"


# --- what the heartbeat says about itself ----------------------------------


def test_the_record_names_the_holder_and_the_coverage_it_actually_had(tmp_path: Path) -> None:
    """Two facts a reader could not get from the record before.

    `holder_name` was hardcoded null, so a reader that could not reach this
    box's registry -- another machine, the record read cold -- had a session
    id and nothing else, exactly when self-description is all that is left.
    `subscribed_peers` was the default 1 on every tick: the Group-EM of this repo
    read `subscribed_peers: 1` against a live population of 10-18 on
    2026-09-01, and a watch covering one peer looked identical to a healthy
    one on every artifact on disk.
    """
    agents = [{"sessionId": "group-em-1", "name": "agent-klabauter-65"}]
    with mock.patch.object(
        watch, "_measure_snapshot_ms", return_value=(2.0, agents)
    ), mock.patch.object(
        watch, "poll_once", return_value=({"p1": True, "p2": False, "p3": False}, [], {}, 0)
    ):
        watch.main(
            str(tmp_path),
            caller_session_id="watcher-1",
            group_em_session_id="group-em-1",
            stream=io.StringIO(),
            sleep_fn=lambda _s: None,
            max_iterations=1,
        )

    with open(watch.watch_heartbeat.watch_path(str(tmp_path)), encoding="utf-8") as fh:
        record = json.load(fh)
    assert record["holder_name"] == "agent-klabauter-65"
    assert record["subscribed_peers"] == 3


def test_the_holder_name_is_resolved_once_at_arm_not_per_tick(tmp_path: Path) -> None:
    """A name on a heartbeat is self-description, not an address. Paying a
    registry read every tick to keep a string fresh puts the load norm's cost
    on the cheapest thing the watch does."""
    agents = [{"sessionId": "group-em-1", "name": "agent-klabauter-65"}]
    with mock.patch.object(
        watch, "_measure_snapshot_ms", return_value=(2.0, agents)
    ) as measured, mock.patch.object(watch, "poll_once", return_value=({}, [], {}, 0)):
        watch.main(
            str(tmp_path),
            caller_session_id="watcher-1",
            group_em_session_id="group-em-1",
            stream=io.StringIO(),
            sleep_fn=lambda _s: None,
            max_iterations=4,
        )
    assert measured.call_count == 1


def test_a_nameless_wake_carries_the_armed_pollers_name_rather_than_blanking_it(tmp_path: Path) -> None:
    """`--once` makes no enumeration, so it has no name to write. Writing null
    would make the record oscillate between describing itself and not,
    depending on which clock last fired."""
    watch.watch_heartbeat.stamp(
        str(tmp_path),
        holder_session_id="group-em-1",
        declinations=[],
        interval_seconds=5.0,
        holder_name="agent-klabauter-65",
        writer_session_id="w",
        tick_source="cron",
    )
    with mock.patch.object(watch, "poll_once", return_value=({}, [], {}, 0)):
        watch.tick_once(
            str(tmp_path), caller_session_id="w", group_em_session_id="group-em-1", stream=io.StringIO()
        )
    with open(watch.watch_heartbeat.watch_path(str(tmp_path)), encoding="utf-8") as fh:
        record = json.load(fh)
    assert record["holder_name"] == "agent-klabauter-65"
    assert record["tick_source"] == "cron"


def test_a_new_holders_stamp_does_not_inherit_the_old_holders_name(tmp_path: Path) -> None:
    """A stale name beside a new id is worse than no name: it is an address
    that resolves to the wrong session."""
    watch.watch_heartbeat.stamp(
        str(tmp_path),
        holder_session_id="group-em-1",
        declinations=[],
        interval_seconds=5.0,
        holder_name="agent-klabauter-65",
        writer_session_id="w1",
        now_epoch=1_000_000.0,
    )
    watch.watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="Group-EM-2", declinations=[], interval_seconds=5.0,
        writer_session_id="w1", now_epoch=1_000_100.0,
    )
    with open(watch.watch_heartbeat.watch_path(str(tmp_path)), encoding="utf-8") as fh:
        record = json.load(fh)
    assert record["holder_session_id"] == "Group-EM-2"
    assert record["holder_name"] is None


def test_the_parked_line_names_the_peer_and_frames_the_name_as_provenance() -> None:
    """A reader cannot act on a session uuid -- `SendMessage` takes a name --
    so a line carrying only the uuid asks the Group-EM to resolve one from a
    registry this tick already read. The name goes on, framed as how the peer
    was known THIS TICK, with `verify before sending` rather than
    `re-resolve from this id`: in the case that matters the printed id is
    exactly the one that no longer resolves."""
    now = datetime(2026, 9, 1, 12, 0, 0, tzinfo=timezone.utc)
    emitted = []
    agent = dict(_agent(), name="agent-klabauter-65")

    with mock.patch.object(
        watch.read_pass, "fetch_live_agents", return_value=[agent]
    ), mock.patch.object(
        watch.read_pass, "enumerate_repo_peers", side_effect=lambda agents, sid: agents
    ), mock.patch.object(
        watch.read_pass,
        "classify_peer",
        return_value={"state": "PAUSED", "reason": "turn-ended", "candidate": True},
    ), mock.patch.object(
        watch, "_cooldown_active", return_value=False
    ), mock.patch.object(
        watch, "_stamped_age_seconds", return_value=42.0
    ), mock.patch.object(
        watch, "_transcript_idle_seconds", return_value=None
    ), mock.patch.object(
        watch.obligations, "for_peer", return_value=None
    ):
        watch.poll_once(
            REPO_ROOT, "caller-1", prev_parked={"peer-1": False}, now=now, emit=emitted.append
        )

    line = emitted[0]
    assert "session=agent-klabauter-65 [peer-1]" in line
    assert "verify before sending" in line
    assert "re-resolve" not in line


def test_a_nameless_peer_still_gets_a_line() -> None:
    """A missing name degrades to the bare id -- never to silence, and never
    to an invented address."""
    now = datetime(2026, 9, 1, 12, 0, 0, tzinfo=timezone.utc)
    emitted = []

    with mock.patch.object(
        watch.read_pass, "fetch_live_agents", return_value=[_agent()]
    ), mock.patch.object(
        watch.read_pass, "enumerate_repo_peers", side_effect=lambda agents, sid: agents
    ), mock.patch.object(
        watch.read_pass,
        "classify_peer",
        return_value={"state": "PAUSED", "reason": "turn-ended", "candidate": True},
    ), mock.patch.object(
        watch, "_cooldown_active", return_value=False
    ), mock.patch.object(
        watch, "_stamped_age_seconds", return_value=None
    ), mock.patch.object(
        watch, "_transcript_idle_seconds", return_value=None
    ), mock.patch.object(
        watch.obligations, "for_peer", return_value=None
    ):
        watch.poll_once(
            REPO_ROOT, "caller-1", prev_parked={"peer-1": False}, now=now, emit=emitted.append
        )

    assert emitted[0].startswith("PARKED session=peer-1 ")


# --- the root the process stands on ----------------------------------------


def test_the_cli_refuses_a_root_that_does_not_exist(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    """`peer_count=0` is what a quiet repo and an unreadable one both printed,
    and the run exited 0. A watcher reported `armed and standing by` four times
    across fifty minutes while watching nothing, through nine live peer
    transitions (example-game-repo-em, 2026-09-01)."""
    rc = watch._cli(["--repo-root", str(tmp_path / "no-such-repo-anywhere")])
    assert rc == 2
    err = capsys.readouterr().err
    assert "not an existing directory" in err
    assert "no-such-repo-anywhere" in err


def test_the_cli_refuses_a_drive_relative_root(capsys: pytest.CaptureFixture[str]) -> None:
    """The mangling that actually happened: a Windows backslash path through a
    shell loses its separators, leaving `X:name` -- drive-relative, so it binds
    to wherever the process was standing. A type check cannot see it; only
    `isabs` can, and it must refuse even when the directory it would resolve to
    happens to exist."""
    rc = watch._cli(["--repo-root", "X:example-game-workbench-repo"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "not an absolute, drive-anchored path" in err
    assert "resolves to" in err


@pytest.mark.skipif(
    sys.platform != "win32", reason="a rooted, driveless path is absolute off Windows"
)
def test_the_cli_refuses_a_driveless_rooted_posix_style_path(capsys: pytest.CaptureFixture[str]) -> None:
    """`ntpath.isabs('/foo/bar')` is True with no drive component -- `abspath`
    then resolves it against the process's CURRENT DRIVE, the same "binds to
    wherever the process happens to be standing" hazard as the drive-relative
    case, just swapping drive for directory (coordinator:code-reviewer,
    a1574022171f8f1cc, P2)."""
    rc = watch._cli(["--repo-root", "/foo/bar"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "not an absolute, drive-anchored path" in err


def test_the_armed_line_names_the_resolved_path_not_only_the_repo_name(tmp_path: Path) -> None:
    """The display name SURVIVES the mangling -- it is the tail of the mangled
    path too -- so the name alone made a broken arm look healthy. The resolved
    path is what makes the line self-diagnosing."""
    lines: list[str] = []

    class _Stream:
        def write(self, text) -> None:
            if text.strip():
                lines.append(text.strip())

        def flush(self):
            pass

    with mock.patch.object(
        watch, "_measure_snapshot_ms", return_value=(2.0, [])
    ), mock.patch.object(watch, "poll_once", return_value=({}, [], {}, 0)):
        watch.main(
            str(tmp_path),
            caller_session_id="sid",
            stream=_Stream(),
            sleep_fn=lambda _s: None,
            max_iterations=1,
        )

    armed = lines[0]
    assert armed.startswith("ARMED ")
    assert str(pathlib.Path(tmp_path).resolve()) in armed


def test_cli_status_answers_alive_for_a_fresh_record_and_exits_zero(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from coordinator_core.group_em import watch_heartbeat

    watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=[],
        interval_seconds=30.0, holder_name="agent-klabauter-ad", writer_session_id="w1",
        subscribed_peers=3,
    )
    rc = watch._cli(["--repo-root", str(tmp_path), "--status"])
    assert rc == 0
    assert capsys.readouterr().out.startswith("ALIVE")


def test_cli_status_reports_unwatched_box_sessions_with_zero_repo_peers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from coordinator_core.group_em import watch_heartbeat

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    cfg = tmp_path / "cfg"
    (cfg / "sessions").mkdir(parents=True)
    for i, name in enumerate(["a", "a", "b"]):
        other = tmp_path / name
        (other / ".git").mkdir(parents=True, exist_ok=True)
        (cfg / "sessions" / f"{i}.json").write_text(
            json.dumps({"sessionId": f"s{i}", "cwd": str(other)}), encoding="utf-8"
        )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))
    watch_heartbeat.stamp(
        str(repo), holder_session_id="group-em-1", declinations=[],
        interval_seconds=30.0, holder_name="gem", writer_session_id="w1",
        subscribed_peers=0,
    )
    watch._cli(["--repo-root", str(repo), "--status"])
    out = capsys.readouterr().out
    assert "Subscribed 0/0 in this repo" in out
    assert "box: 3 live sessions (3 in 2 other repos), 3 unwatched" in out
    watch._cli(["--repo-root", str(repo), "--status", "--json"])
    box = json.loads(capsys.readouterr().out)["box"]
    assert box["unwatched"] == 3 and box["other_repos"] == {"a": 2, "b": 1}


def test_cli_status_exits_two_when_the_process_cannot_be_confirmed_running(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Item 2 (2026-09-19 memo): staleness arithmetic alone must not read
    ALIVE. A fresh, well-formed record whose writer process is CONFIRMED
    gone (not merely unknown) reads UNKNOWN, never ALIVE -- exit 2, not 0."""
    from coordinator_core.group_em import watch_heartbeat

    watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=[],
        interval_seconds=30.0, holder_name="agent-klabauter-ad", writer_session_id="w1",
        subscribed_peers=3,
    )
    with mock.patch.object(
        watch_heartbeat, "process_confirmed_alive", return_value=False
    ):
        rc = watch._cli(["--repo-root", str(tmp_path), "--status"])
    assert rc == 2
    out = capsys.readouterr().out
    assert out.startswith("ALIVE")  # the record's own staleness read is unchanged...
    assert "cannot be confirmed running" in out  # ...but the exit code is not 0


def test_cli_status_exits_two_when_the_process_cannot_be_confirmed_either_way(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A fresh record recorded before this fix shipped (or one whose pid
    could not be captured) carries no usable pid witness --
    `process_confirmed_alive` answers `None`, and `None` must not be
    promoted to ALIVE."""
    from coordinator_core.group_em import watch_heartbeat

    watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=[],
        interval_seconds=30.0, holder_name="agent-klabauter-ad", writer_session_id="w1",
        subscribed_peers=3,
    )
    with mock.patch.object(
        watch_heartbeat, "process_confirmed_alive", return_value=None
    ):
        rc = watch._cli(["--repo-root", str(tmp_path), "--status"])
    assert rc == 2


def test_cli_status_alive_without_unknown_for_a_fresh_cron_stamp(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from coordinator_core.group_em import watch_heartbeat

    watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=[],
        interval_seconds=30.0, tick_source="cron", writer_session_id="w1",
    )
    with mock.patch.object(
        watch_heartbeat, "process_confirmed_alive", return_value=False
    ):
        rc = watch._cli(["--repo-root", str(tmp_path), "--status"])
    out = capsys.readouterr().out
    assert rc == 0
    assert out.startswith("ALIVE")
    assert "UNKNOWN" not in out and "cannot be confirmed" not in out


def test_cli_status_reports_stale_for_an_overdue_cron_stamp(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import time as _time

    from coordinator_core.group_em import watch_heartbeat

    watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=[],
        interval_seconds=30.0, tick_source="cron", now_epoch=_time.time() - 3600,
        writer_session_id="w1",
    )
    assert watch._cli(["--repo-root", str(tmp_path), "--status"]) == 1
    assert capsys.readouterr().out.startswith("NOT RUNNING")


def test_cli_status_after_tick_once_is_alive_exit_zero(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with mock.patch.object(
        watch, "_measure_snapshot_ms", return_value=(2.0, [])
    ), mock.patch.object(watch, "poll_once", return_value=({}, [], {}, 0)):
        watch.tick_once(
            str(tmp_path), caller_session_id="c1", group_em_session_id="group-em-1",
            tick_interval_seconds=30.0,
        )
    capsys.readouterr()
    assert watch._cli(["--repo-root", str(tmp_path), "--status"]) == 0
    assert "UNKNOWN" not in capsys.readouterr().out


def test_cli_status_exits_two_on_a_repo_no_watch_ever_covered(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # UNKNOWN gets its own code: a caller that reads 0 as "fine" must not read
    # "nobody ever looked" as fine, which is the collapse this flag exists for.
    rc = watch._cli(["--repo-root", str(tmp_path), "--status"])
    assert rc == 2
    assert capsys.readouterr().out.startswith("UNKNOWN")


def test_cli_status_exits_one_when_the_watch_stopped_ticking(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import time as _time

    from coordinator_core.group_em import watch_heartbeat

    watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=[],
        interval_seconds=30.0, now_epoch=_time.time() - 3600, writer_session_id="w1",
    )
    rc = watch._cli(["--repo-root", str(tmp_path), "--status"])
    assert rc == 1
    assert capsys.readouterr().out.startswith("NOT RUNNING")


# --- C12: arming refuses when a fresh foreign holder already holds the watch
#
# `cross-repo/inbox/2026-08-31-coordinator-content-repo-em-watch-arm-refusal-yes-please.md`
# accepts our own proposal: a half handover -- crown and watcher both armed,
# each believing the other holds it -- is worse than neither. DISTINCT from
# C1 (`watch_heartbeat.stamp`'s own fresh-and-foreign decline): C1 stops a
# WRITE from clobbering a newer record once two watches are already both
# running; this stops the second ARM from ever starting.


def _stamp_holder(tmp_path, holder_session_id, writer_session_id, now_epoch, interval_seconds: float = 30.0) -> None:
    from coordinator_core.group_em import watch_heartbeat

    watch_heartbeat.stamp(
        str(tmp_path),
        holder_session_id=holder_session_id,
        declinations=[],
        interval_seconds=interval_seconds,
        writer_session_id=writer_session_id,
        now_epoch=now_epoch,
    )


def test_arming_refuses_against_a_fresh_foreign_holder(tmp_path: Path) -> None:
    now = 1_000_000.0
    _stamp_holder(tmp_path, "foreign-holder", "foreign-writer", now_epoch=now)

    with mock.patch.object(
        watch, "_measure_snapshot_ms", return_value=(2.0, [])
    ), mock.patch.object(watch, "poll_once", return_value=({}, [], {}, 0)):
        with pytest.raises(watch.WatchAlreadyHeldError) as excinfo:
            watch.main(
                str(tmp_path),
                caller_session_id="me",
                group_em_session_id="me",
                stream=io.StringIO(),
                sleep_fn=lambda _s: None,
                max_iterations=1,
                now_epoch=now + 5.0,
            )
    assert "foreign-holder" in str(excinfo.value)


def test_arming_names_the_holders_display_name_when_carried(tmp_path: Path) -> None:
    from coordinator_core.group_em import watch_heartbeat

    now = 1_000_000.0
    watch_heartbeat.stamp(
        str(tmp_path),
        holder_session_id="foreign-holder",
        declinations=[],
        interval_seconds=30.0,
        writer_session_id="foreign-writer",
        holder_name="agent-klabauter-65",
        now_epoch=now,
    )

    with mock.patch.object(
        watch, "_measure_snapshot_ms", return_value=(2.0, [])
    ), mock.patch.object(watch, "poll_once", return_value=({}, [], {}, 0)):
        with pytest.raises(watch.WatchAlreadyHeldError) as excinfo:
            watch.main(
                str(tmp_path),
                caller_session_id="me",
                group_em_session_id="me",
                stream=io.StringIO(),
                sleep_fn=lambda _s: None,
                max_iterations=1,
                now_epoch=now + 5.0,
            )
    assert "agent-klabauter-65" in str(excinfo.value)


def test_arming_proceeds_against_a_stale_foreign_holder(tmp_path: Path) -> None:
    """The previous watcher is gone -- this is the case that must not be
    blocked, or a dead watch could never be replaced."""
    now = 1_000_000.0
    _stamp_holder(tmp_path, "foreign-holder", "foreign-writer", now_epoch=now, interval_seconds=1.0)

    armed_lines = []

    class _Stream:
        def write(self, text) -> None:
            if text.strip():
                armed_lines.append(text.strip())

        def flush(self):
            pass

    # `next_expected_by` is floored at 60s even for a 1s interval, so land
    # well past it.
    with mock.patch.object(
        watch, "_measure_snapshot_ms", return_value=(2.0, [])
    ), mock.patch.object(watch, "poll_once", return_value=({}, [], {}, 0)):
        watch.main(
            str(tmp_path),
            caller_session_id="me",
            group_em_session_id="me",
            stream=_Stream(),
            sleep_fn=lambda _s: None,
            max_iterations=1,
            now_epoch=now + 3600.0,
        )
    assert any(line.startswith("ARMED") for line in armed_lines)


def test_arming_proceeds_against_its_own_holder(tmp_path: Path) -> None:
    """A tick this same crown wrote is not a foreign holder -- re-arming over
    its own record must not be blocked."""
    now = 1_000_000.0
    _stamp_holder(tmp_path, "me", "me", now_epoch=now)

    armed_lines = []

    class _Stream:
        def write(self, text) -> None:
            if text.strip():
                armed_lines.append(text.strip())

        def flush(self):
            pass

    with mock.patch.object(
        watch, "_measure_snapshot_ms", return_value=(2.0, [])
    ), mock.patch.object(watch, "poll_once", return_value=({}, [], {}, 0)):
        watch.main(
            str(tmp_path),
            caller_session_id="me",
            group_em_session_id="me",
            stream=_Stream(),
            sleep_fn=lambda _s: None,
            max_iterations=1,
            now_epoch=now + 5.0,
        )
    assert any(line.startswith("ARMED") for line in armed_lines)


def test_arming_proceeds_against_no_record_at_all(tmp_path: Path) -> None:
    armed_lines = []

    class _Stream:
        def write(self, text) -> None:
            if text.strip():
                armed_lines.append(text.strip())

        def flush(self):
            pass

    with mock.patch.object(
        watch, "_measure_snapshot_ms", return_value=(2.0, [])
    ), mock.patch.object(watch, "poll_once", return_value=({}, [], {}, 0)):
        watch.main(
            str(tmp_path),
            caller_session_id="me",
            group_em_session_id="me",
            stream=_Stream(),
            sleep_fn=lambda _s: None,
            max_iterations=1,
        )
    assert any(line.startswith("ARMED") for line in armed_lines)


# --- C3(b) HARD CONSTRAINT: a behavioural pin at the SHARED arm-time call
# site (`_refuse_if_already_armed`, which reads `is_fresh_and_foreign`
# through the same record `stamp` writes). `next_expected_by`'s basis change
# from the declared interval to the measured cadence must never lengthen a
# peer-crown lockout past what the declared interval's own grace would have
# produced, and must never lock a same-crown holder out of its own record --
# driven at the 18s/~80s and 23min cadences the plan row names.


def test_arm_time_refusal_self_holder_never_locked_out_at_measured_cadences(tmp_path: Path) -> None:
    """No self-lockout: a same-holder/same-writer record, restamped at the
    18s, ~80s, and 23min cadences the row names, must never trip
    `_refuse_if_already_armed` for its own holder."""
    from coordinator_core.group_em import watch_heartbeat

    now = 1_000_000.0
    for interval in (18.0, 80.0, 23 * 60.0):
        watch_heartbeat.stamp(
            str(tmp_path), holder_session_id="me", declinations=[],
            interval_seconds=interval, now_epoch=now, writer_session_id="me",
            tick_source="monitor",
        )
        # Immediately after the stamp -- well inside any deadline this
        # basis could produce -- re-arming as the SAME holder must not
        # refuse.
        watch._refuse_if_already_armed(str(tmp_path), "me", "me", now_epoch=now + 1.0)


def test_arm_time_refusal_peer_lockout_never_exceeds_the_declared_grace(tmp_path: Path) -> None:
    """A peer crown's lockout window, sized off the MEASURED cadence, must
    never outlast what the DECLARED interval's own grace would have
    produced -- the capped basis is the fix; an uncapped one would run the
    dangerous direction (a slow observed delta widening the window)."""
    from coordinator_core.group_em import watch_heartbeat

    for declared_interval, observed_gap in ((18.0, 80.0), (80.0, 18.0), (23 * 60.0, 80.0)):
        now = 1_000_000.0
        # First tick: no observed delta exists yet, basis is declared only.
        watch_heartbeat.stamp(
            str(tmp_path), holder_session_id="crown-A", declinations=[],
            interval_seconds=declared_interval, now_epoch=now,
            writer_session_id="crown-A-writer", tick_source="monitor",
        )
        # Second tick, same crown, `observed_gap` seconds later -- this is
        # the delta `stamp` will measure and feed to `next_expected_by`.
        second_now = now + observed_gap
        watch_heartbeat.stamp(
            str(tmp_path), holder_session_id="crown-A", declinations=[],
            interval_seconds=declared_interval, now_epoch=second_now,
            writer_session_id="crown-A-writer", tick_source="monitor",
        )
        declared_only_grace = max(
            watch_heartbeat._GRACE_FLOOR_SECONDS,
            declared_interval * watch_heartbeat._GRACE_TICKS,
        )
        declared_only_deadline = second_now + declared_only_grace

        # A foreign holder probing right at (or just past) the
        # declared-only deadline must not still be refused: the measured
        # basis is capped at the declared interval, so it can only be
        # tighter than -- never wider than -- `declared_only_deadline`.
        try:
            watch._refuse_if_already_armed(
                str(tmp_path), "foreign-holder", "foreign-writer",
                now_epoch=declared_only_deadline + 1.0,
            )
        except watch.WatchAlreadyHeldError:
            raise AssertionError(
                f"peer lockout outlasted the declared interval's own grace "
                f"(declared={declared_interval}, observed_gap={observed_gap})"
            )

        # Clean up so the next cadence in the loop starts from no record.
        os.remove(watch_heartbeat.watch_path(str(tmp_path)))


def test_cli_exits_nonzero_and_names_the_holder_on_a_refused_arm(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Refusal is a non-zero exit with the holder named, not a silent no-op --
    an arm that quietly does nothing is indistinguishable from one that
    worked."""
    now = 1_000_000.0
    _stamp_holder(tmp_path, "foreign-holder", "foreign-writer", now_epoch=now)

    with mock.patch.object(watch.time, "time", return_value=now + 5.0):
        rc = watch._cli(
            [
                "--repo-root",
                str(tmp_path),
                "--caller-session-id",
                "me",
                "--group-em-session-id",
                "me",
                "--max-iterations",
                "1",
            ]
        )
    assert rc == 1
    err = capsys.readouterr().err
    assert "foreign-holder" in err
    assert "group-em-watch:" in err


def test_cli_once_is_not_gated_by_the_arm_time_refusal(tmp_path: Path) -> None:
    """`--once` is a stateless wake, never a second poller -- `watch_heartbeat.stamp`
    (C1) already declines its WRITE on a fresh foreign holder; this arm-time
    refusal is `main`'s alone and must not block a `--once` wake from running
    and reporting its own decline honestly."""
    now = 1_000_000.0
    _stamp_holder(tmp_path, "foreign-holder", "foreign-writer", now_epoch=now)

    with mock.patch.object(watch, "poll_once", return_value=({}, [], {}, 0)):
        rc = watch.tick_once(
            str(tmp_path),
            caller_session_id="me",
            group_em_session_id="me",
            stream=io.StringIO(),
            now=datetime.fromtimestamp(now + 5.0, tz=timezone.utc),
        )
    # tick_once itself never raises WatchAlreadyHeldError; it runs and its
    # own persistence path (C1) is what silently declines the write.
    assert rc == 0


def test_cli_status_watches_nothing_and_reads_no_roster(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    # STATUS IS A READ. If it polled, asking "is my watch alive?" would cost the
    # box a roster enumeration per ask -- and a poll from a status call would
    # also stamp, making every ask answer ALIVE.
    def _refuse(*_a, **_k):
        raise AssertionError("--status must not enumerate the fleet")

    monkeypatch.setattr(watch, "poll_once", _refuse)
    assert watch._cli(["--repo-root", str(tmp_path), "--status"]) == 2
    capsys.readouterr()


# ---------------------------------------------------------------------------
# C6: inbox depth, struck at the instant it was taken
# ---------------------------------------------------------------------------


def _write_inbox_memo(inbox_dir: pathlib.Path, name: str, status: str) -> None:
    inbox_dir.mkdir(parents=True, exist_ok=True)
    (inbox_dir / name).write_text(
        f"---\ntitle: \"t\"\nfrom: \"a\"\nto: \"b\"\ncreated: 2026-09-01\nstatus: {status}\n---\nbody\n",
        encoding="utf-8",
    )


def test_inbox_counts_reads_status_off_the_frontmatter_head(tmp_path: Path) -> None:
    inbox_dir = tmp_path / "cross-repo" / "inbox"
    _write_inbox_memo(inbox_dir, "a.md", "open")
    _write_inbox_memo(inbox_dir, "b.md", "open")
    _write_inbox_memo(inbox_dir, "c.md", "actioned")

    open_count, total_count, taken_at = watch._inbox_counts(str(tmp_path))

    assert open_count == 2
    assert total_count == 3
    assert isinstance(taken_at, float)


# A genuinely undecodable memo must
# degrade to None per the function's own contract, not raise UnicodeDecodeError
# uncaught through _inbox_counts's per-entry loop. Real invalid UTF-8 bytes, not a
# monkeypatched exception, so this pins the behaviour rather than a mock.
def test_inbox_frontmatter_status_degrades_to_none_on_undecodable_memo(tmp_path: Path) -> None:
    inbox_dir = tmp_path / "cross-repo" / "inbox"
    inbox_dir.mkdir(parents=True, exist_ok=True)
    bad_path = inbox_dir / "bad.md"
    bad_path.write_bytes(b"---\ntitle: \"t\"\nstatus: \xff\xfe open\n---\nbody\n")

    assert watch._inbox_frontmatter_status(str(bad_path)) is None


def test_inbox_counts_answers_zero_for_an_absent_inbox(tmp_path: Path) -> None:
    open_count, total_count, taken_at = watch._inbox_counts(str(tmp_path))

    assert (open_count, total_count) == (0, 0)
    assert isinstance(taken_at, float)


def test_inbox_line_carries_c5s_struck_instant_spelling() -> None:
    line = watch._inbox_line(2, 3, 1_000_000.0)

    assert line.startswith("INBOX ")
    assert "2 (" in line
    assert "of 3 total" in line
    assert "counts_struck_at=" in line
    assert "taken_at=" not in line


def _inbox_poll(repo_root, prev_inbox_open, emitted):
    return watch.poll_once(
        repo_root,
        "caller-1",
        {},
        emit=emitted.append,
        prev_inbox_open=prev_inbox_open,
    )


def test_poll_once_stays_silent_on_the_first_inbox_tick(tmp_path: Path) -> None:
    """No prior to compare against -- the honest first-tick answer is silence,
    same posture as PARKED's own first-sighting behaviour."""
    _write_inbox_memo(tmp_path / "cross-repo" / "inbox", "a.md", "open")
    emitted: list[str] = []

    with mock.patch.object(watch.read_pass, "fetch_live_agents", return_value=[]):
        _parked, _decl, _notes, inbox_open = _inbox_poll(str(tmp_path), None, emitted)

    assert inbox_open == 1
    assert emitted == []


def test_poll_once_emits_inbox_line_only_when_the_open_count_rises(tmp_path: Path) -> None:
    """Two ticks: a rise from 1 to 2 open memos emits one INBOX line; a
    steady tick at the new depth emits nothing (the transition discipline
    C6 pins against PARKED's own re-report firehose)."""
    inbox_dir = tmp_path / "cross-repo" / "inbox"
    _write_inbox_memo(inbox_dir, "a.md", "open")
    emitted: list[str] = []

    with mock.patch.object(watch.read_pass, "fetch_live_agents", return_value=[]):
        _parked, _decl, _notes, inbox_open_1 = _inbox_poll(str(tmp_path), None, emitted)
        assert inbox_open_1 == 1
        assert emitted == []

        _write_inbox_memo(inbox_dir, "b.md", "open")
        _parked, _decl, _notes, inbox_open_2 = _inbox_poll(str(tmp_path), inbox_open_1, emitted)

    assert inbox_open_2 == 2
    assert len(emitted) == 1
    assert emitted[0].startswith("INBOX ")
    assert "of 2 total" in emitted[0]


def test_poll_once_stays_silent_when_the_open_count_holds_or_falls(tmp_path: Path) -> None:
    inbox_dir = tmp_path / "cross-repo" / "inbox"
    _write_inbox_memo(inbox_dir, "a.md", "open")
    _write_inbox_memo(inbox_dir, "b.md", "open")
    emitted: list[str] = []

    with mock.patch.object(watch.read_pass, "fetch_live_agents", return_value=[]):
        # steady: prior == current
        _parked, _decl, _notes, inbox_open = _inbox_poll(str(tmp_path), 2, emitted)
        assert emitted == []

        # falling: prior > current (one memo actioned since)
        (inbox_dir / "b.md").write_text(
            "---\ntitle: \"t\"\nfrom: \"a\"\nto: \"b\"\ncreated: 2026-09-01\nstatus: actioned\n---\nbody\n",
            encoding="utf-8",
        )
        _parked, _decl, _notes, inbox_open = _inbox_poll(str(tmp_path), 2, emitted)
        assert inbox_open == 1

    assert emitted == []


# --- both tick paths prune the spool ----------------------------------------
#
# The defect these pin, found on 2026-09-02 the day the drain landed and
# independently by the sibling plane reading this tree: `watch_spool`'s
# shortening function shipped with NO production caller, so nothing ever
# shortened the spool. At the volume the sibling producer actually writes --
# `PAUSED:turn-ended`, one record per turn end per session -- that is an
# unbounded append. A caller nothing calls is exactly what a test suite that
# only tests the function cannot see, which is why these two drive the ENTRY
# POINTS. `watch_spool.prune` is age-bounded and lazy (module docstring,
# "RETENTION IS AGE-BOUNDED" / "LAZY, WITH HYSTERESIS") -- these two use a
# record old enough to clear `PRUNE_TRIGGER_SECONDS` so a rewrite is actually
# triggered and observable from each entry point, never a blind clear.


def _spool_line(at, session_id: str = "peer-1") -> str:
    return json.dumps(
        {"session_id": session_id, "state": "PAUSED:turn-ended", "at": at,
         "writer": "receiver-state-sensor"}
    )


def _write_spool(repo_root, lines) -> None:
    (repo_root / "state").mkdir(exist_ok=True)
    with open(watch.watch_spool.spool_path(str(repo_root)), "w", encoding="utf-8") as fh:
        for line in lines:
            fh.write(line + "\n")


def _spool_contents(repo_root) -> list[str]:
    with open(watch.watch_spool.spool_path(str(repo_root)), encoding="utf-8") as fh:
        return [l for l in fh.read().splitlines() if l.strip()]


def test_tick_once_prunes_the_spool_it_has_classified_against(tmp_path: Path) -> None:
    """The `--once` wake bounds the spool once it has classified this tick --
    a record old enough to clear `PRUNE_TRIGGER_SECONDS` is gone afterward."""
    now = datetime(2026, 9, 1, 12, 0, 0, tzinfo=timezone.utc)
    stale_at = (now - timedelta(seconds=watch.watch_spool.PRUNE_TRIGGER_SECONDS + 60)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    _write_spool(tmp_path, [_spool_line(stale_at)])
    _parked_once(tmp_path, {}, candidate=True, emitted=[], now=now)
    assert _spool_contents(tmp_path) == []


def test_the_held_poller_prunes_the_spool_too(tmp_path: Path) -> None:
    """The held `Monitor` loop prunes as well, and this is the case the
    sibling plane asked about: a repo watched by a healthy held poller with
    no cron firing at all would otherwise spool into a file nothing ever
    shortened -- unbounded growth presenting as a perfectly healthy watch."""
    _write_spool(tmp_path, [_spool_line("2020-01-01T00:00:00Z")])
    with mock.patch.object(watch, "_measure_snapshot_ms", return_value=(4.6, [])), \
         mock.patch.object(watch, "poll_once", return_value=({}, [], {}, 0)), \
         mock.patch.object(watch, "_refuse_if_already_armed", return_value=None):
        watch.main(
            str(tmp_path),
            caller_session_id="w",
            group_em_session_id="c",
            stream=io.StringIO(),
            sleep_fn=lambda _s: None,
            max_iterations=1,
        )
    assert _spool_contents(tmp_path) == []


def test_box_wide_roster_reads_peers_outside_repo_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.session import harness_registry, peer_roster

    repo = tmp_path / "repo"
    other = tmp_path / "other"
    for d in (repo, other):
        (d / ".git").mkdir(parents=True)

    def _rec(cwd):
        return harness_registry.RegistryRecord(
            pid=1, start_epoch=time.time(), cwd=str(cwd), name="n",
            messaging_socket_path=None, status="idle", waiting_for=None,
            stable_pid_capture=None,
        )

    monkeypatch.setattr(
        harness_registry, "snapshot", lambda: {"in": _rec(repo), "out": _rec(other)}
    )
    monkeypatch.setattr(peer_roster, "_process_alive", lambda pid, start_epoch: True)
    scoped = {r.session_id for r in peer_roster.build_roster(repo_root=str(repo))}
    wide = {r.session_id for r in peer_roster.build_roster(repo_root=str(repo), box_wide=True)}
    assert scoped == {"in"} and wide == {"in", "out"}


def test_poll_once_box_wide_classifies_each_peer_against_its_own_repo(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    other = tmp_path / "other"
    for d in (repo, other):
        (d / ".git").mkdir(parents=True)
    (other / "sub").mkdir()
    agents = [
        {"sessionId": "p1", "cwd": str(other / "sub"), "name": "peer", "status": "idle", "role": "em"},
    ]
    seen = []

    def _classify(root, peer, now=None):
        seen.append(root)
        return {"candidate": False, "reason": "x"}

    kwargs_seen = []

    def _fetch(root, **kw) -> list[dict[str, str]]:
        kwargs_seen.append(kw)
        return agents

    with mock.patch.object(watch.read_pass, "fetch_live_agents", side_effect=_fetch), \
            mock.patch.object(watch.read_pass, "classify_peer", side_effect=_classify):
        parked, _decl, _notes, _inbox = watch.poll_once(
            str(repo), "caller", {}, box_wide=True, emit=lambda line: None
        )
    assert parked == {"p1": False}
    assert kwargs_seen[0]["box_wide"] is True
    assert seen == [str(other)]


def test_cli_defaults_to_box_scope_and_repo_flag_narrows(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    for argv, expected in (([], True), (["--scope", "repo"], False)):
        with mock.patch.object(watch, "tick_once", return_value=0) as tick:
            watch._cli(["--repo-root", str(repo), "--caller-session-id", "sid-cli", "--once", *argv])
        assert tick.call_args.kwargs["box_wide"] is expected


# ---------------------------------------------------------------------------
# waiting_on: a turn ended on a Group-EM/PM gate leads WAITING, never PARKED
# ---------------------------------------------------------------------------


def _transcript_ending_on(tmp_path, text) -> str:
    path = tmp_path / "peer.jsonl"
    record = {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}
    path.write_text(json.dumps(record) + "\n", encoding="utf-8")
    return str(path)


def _line_for(transcript_path) -> str:
    now = datetime(2026, 8, 31, 12, 0, 0, tzinfo=timezone.utc)
    with mock.patch.object(
        watch.read_pass, "_transcript_path_for", return_value=transcript_path
    ), mock.patch.object(
        watch, "_stamped_age_seconds", return_value=None
    ), mock.patch.object(
        watch, "_transcript_idle_seconds", return_value=None
    ), mock.patch.object(
        watch.obligations, "for_peer", return_value=[]
    ):
        return watch._parked_line(
            REPO_ROOT, "peer-1", {"reason": "turn-ended"}, REPO_ROOT, now
        )


def test_a_turn_ended_waiting_on_the_group_em_for_a_slot_leads_waiting(tmp_path: Path) -> None:
    line = _line_for(_transcript_ending_on(
        tmp_path, "Plan is ready. Waiting on coordinator-content-repo-65 for a slot before I fire it."
    ))
    assert line.startswith("WAITING session=peer-1 ")
    assert 'waiting_on="Waiting on coordinator-content-repo-65 for a slot' in line
    assert "obligations=none" in line


def test_a_turn_ended_on_a_completed_close_stays_parked(tmp_path: Path) -> None:
    line = _line_for(_transcript_ending_on(
        tmp_path, "Landed 1bea01094; quick-wrap done, nothing left open."
    ))
    assert line.startswith("PARKED session=peer-1 ")
    assert 'waiting_on="none"' in line


def test_a_missing_transcript_is_parked_with_waiting_on_unknown(tmp_path: Path) -> None:
    line = _line_for(str(tmp_path / "absent.jsonl"))
    assert line.startswith("PARKED session=peer-1 ")
    assert 'waiting_on="unknown"' in line


@pytest.mark.parametrize("said", [
    "Done and committed. Nothing is waiting on you.",
    "Landed it; I'm not blocked on anyone.",
    "Shipped. There's no longer anything awaiting the PM.",
])
def test_a_negated_wait_names_no_wait(tmp_path: Path, said) -> None:
    line = _line_for(_transcript_ending_on(tmp_path, said))
    assert line.startswith("PARKED session=peer-1 ")
    assert 'waiting_on="none"' in line


def test_a_real_wait_after_a_negated_one_still_counts(tmp_path: Path) -> None:
    line = _line_for(_transcript_ending_on(
        tmp_path, "Nothing is waiting on you. Waiting on coordinator-content-repo-65 for a slot."
    ))
    assert line.startswith("WAITING session=peer-1 ")
    assert 'waiting_on="Waiting on coordinator-content-repo-65' in line


def test_a_gated_wait_names_answering_the_gate(tmp_path: Path) -> None:
    line = _line_for(_transcript_ending_on(
        tmp_path, "Plan is ready. Waiting on coordinator-content-repo-65 for a slot before I fire it."
    ))
    assert line.startswith("WAITING session=peer-1 ")
    assert 'next="answer the gate it names"' in line


def test_a_named_non_gate_wait_names_the_unrelated_blocker_remedy(tmp_path: Path) -> None:
    line = _line_for(_transcript_ending_on(
        tmp_path, "Blocked: waiting on the CI build to finish."
    ))
    assert line.startswith("PARKED session=peer-1 ")
    assert (
        'next="tell it to continue work not behind this wait and raise the wait as an ask"'
        in line
    )


def test_an_unnamed_or_unknown_wait_names_asking(tmp_path: Path) -> None:
    done = _line_for(_transcript_ending_on(tmp_path, "Landed; nothing left open."))
    unknown = _line_for(str(tmp_path / "absent.jsonl"))
    for line in (done, unknown):
        assert line.startswith("PARKED session=peer-1 ")
        assert 'next="ask what it is waiting on"' in line


# --- `--until-event` -------------------------------------------------------


def _until_event(repo_root, candidates, max_iterations: int = 5) -> tuple[int, list[str], list[float]]:
    """Run `until_event` over one peer whose parked verdict follows `candidates` tick by tick."""
    sleeps: list[float] = []
    stream = io.StringIO()
    verdicts = iter(candidates)

    def classify(*_a, **_k):
        return {"state": "PAUSED", "reason": "turn-ended", "candidate": next(verdicts)}

    with mock.patch.object(
        watch.read_pass, "fetch_live_agents", return_value=[_agent()]
    ), mock.patch.object(
        watch.read_pass, "enumerate_repo_peers", side_effect=lambda agents, sid: agents
    ), mock.patch.object(
        watch.read_pass, "classify_peer", side_effect=classify
    ), mock.patch.object(
        watch, "_cooldown_active", return_value=False
    ), mock.patch.object(
        watch, "_stamped_age_seconds", return_value=42.0
    ), mock.patch.object(
        watch, "_transcript_idle_seconds", return_value=None
    ), mock.patch.object(
        watch.obligations, "for_peer", return_value=None
    ):
        rc = watch.until_event(
            str(repo_root),
            caller_session_id="waker-1",
            group_em_session_id="group-em-1",
            stream=stream,
            tick_interval_seconds=30.0,
            sleep_fn=sleeps.append,
            max_iterations=max_iterations,
        )
    lines = [line for line in stream.getvalue().splitlines() if line.strip()]
    return rc, lines, sleeps


def test_until_event_keeps_looping_on_silent_ticks_and_exits_0_on_the_first_line(tmp_path: Path) -> None:
    rc, lines, sleeps = _until_event(tmp_path, [False, False, True, True])
    assert rc == 0
    assert len(lines) == 1 and lines[0].startswith("PARKED session=peer-1")
    assert sleeps == [30.0, 30.0]


def test_until_event_carries_state_across_restarts_and_does_not_re_emit(tmp_path: Path) -> None:
    _until_event(tmp_path, [False, True])
    assert watch.load_prev_parked(str(tmp_path)) == {"peer-1": True}
    rc, lines, _sleeps = _until_event(tmp_path, [True, True], max_iterations=2)
    assert rc == 0
    assert lines == []


def test_until_event_stamps_the_cron_word_with_its_own_cadence(tmp_path: Path) -> None:
    _until_event(tmp_path, [False], max_iterations=1)
    with open(watch.watch_heartbeat.watch_path(str(tmp_path)), encoding="utf-8") as fh:
        record = json.load(fh)
    assert record["tick_source"] == "cron"
    last = datetime.strptime(record["last_tick_at"], "%Y-%m-%dT%H:%M:%SZ")
    nxt = datetime.strptime(record["next_expected_by"], "%Y-%m-%dT%H:%M:%SZ")
    assert (nxt - last).total_seconds() < watch._CRON_FLOOR_INTERVAL_SECONDS


def test_until_event_exits_0_on_a_poll_error_line(tmp_path: Path) -> None:
    stream = io.StringIO()
    with mock.patch.object(watch, "poll_once", side_effect=RuntimeError("registry gone")):
        rc = watch.until_event(
            str(tmp_path),
            caller_session_id="w",
            group_em_session_id="c",
            stream=stream,
            sleep_fn=lambda _s: None,
            max_iterations=3,
        )
    assert rc == 0
    assert stream.getvalue().startswith("POLL-ERROR")


def test_cli_until_event_dispatches_to_until_event(tmp_path: Path) -> None:
    with mock.patch.object(watch, "until_event", return_value=0) as ue:
        rc = watch._cli([
            "--repo-root", str(tmp_path), "--caller-session-id", "sid-cli",
            "--until-event", "--tick-interval-seconds", "30",
        ])
    assert rc == 0
    assert ue.call_args.kwargs["tick_interval_seconds"] == 30.0


def _park_cycle(prev_parked, prev_names, waiting):
    emitted = []
    with mock.patch.object(
        watch.read_pass, "fetch_live_agents", return_value=[_agent()]
    ), mock.patch.object(
        watch.read_pass, "enumerate_repo_peers", side_effect=lambda agents, sid: agents
    ), mock.patch.object(
        watch.read_pass,
        "classify_peer",
        return_value={"state": "PAUSED", "reason": "turn-ended", "candidate": True},
    ), mock.patch.object(
        watch, "_cooldown_active", return_value=False
    ), mock.patch.object(
        watch, "_stamped_age_seconds", return_value=1.0
    ), mock.patch.object(
        watch, "_transcript_idle_seconds", return_value=None
    ), mock.patch.object(
        watch, "_waiting_on", return_value=(waiting, False)
    ), mock.patch.object(
        watch.obligations, "for_peer", return_value=None
    ):
        now = datetime(2026, 8, 31, 12, 0, 0, tzinfo=timezone.utc)
        _p, decl, notes, _i = watch.poll_once(
            REPO_ROOT, "caller-1", prev_parked=prev_parked, prev_names=prev_names,
            now=now, emit=emitted.append,
        )
    return emitted, decl, notes


def test_reparked_peer_with_unchanged_waiting_on_and_next_is_not_re_emitted() -> None:
    emitted, _d, notes = _park_cycle({"peer-1": False}, None, "none")
    assert len(emitted) == 1 and notes["peer-1"]["parked_sig"]

    # Unparked, then parked again on the same wait: the sig survives the cycle.
    _e, _d, notes = _park_cycle({"peer-1": True}, notes, "none")
    emitted, decl, notes = _park_cycle({"peer-1": False}, notes, "none")
    assert emitted == []
    assert any(d["session_id"] == "peer-1" and d["gate"] == "unchanged-park" for d in decl)

    # A changed waiting_on is a changed state: the line comes back.
    emitted, _d, notes2 = _park_cycle({"peer-1": False}, notes, "a3's rehearsal")
    assert len(emitted) == 1
    assert notes2["peer-1"]["parked_sig"] != notes["peer-1"]["parked_sig"]


# --- recent contact suppression and batch mode -----------------------------


def test_recent_contact_suppresses_a_park_and_leaves_a_declination() -> None:
    with mock.patch.object(watch, "_recent_contact", return_value=True):
        emitted, decl, notes = _park_cycle({"peer-1": False}, None, "none")
    assert emitted == []
    assert any(d["session_id"] == "peer-1" and d["gate"] == "recent-contact" for d in decl)
    assert "parked_sig" not in notes["peer-1"]


def _transcript(path, stamp, to) -> None:
    rec = {"type": "assistant", "timestamp": stamp,
           "message": {"content": [{"type": "tool_use", "name": "SendMessage", "input": {"to": to}}]}}
    path.write_text(json.dumps(rec) + "\n", encoding="utf-8")


def test_recent_contact_reads_both_transcripts_and_honours_the_window(tmp_path: Path) -> None:
    now = datetime(2026, 10, 20, 12, 0, 0, tzinfo=timezone.utc)
    gem, peer = tmp_path / "gem.jsonl", tmp_path / "peer.jsonl"
    paths = {"gem-1": str(gem), "peer-1": str(peer)}

    def call() -> bool:
        with mock.patch.object(watch.read_pass, "_transcript_path_for", side_effect=lambda sid, cwd: paths[sid]):
            return watch._recent_contact(
                str(tmp_path), "gem-1", "gem-name", "peer-1", "peer-name", str(tmp_path), now.timestamp()
            )

    gem.write_text("", encoding="utf-8")
    peer.write_text("", encoding="utf-8")
    assert call() is False
    _transcript(gem, "2026-10-20T11:50:00Z", "peer-name")
    assert call() is True
    _transcript(gem, "2026-10-20T11:30:00Z", "peer-name")
    assert call() is False
    _transcript(peer, "2026-10-20T11:55:00Z", "gem-name")
    assert call() is True
    _transcript(peer, "2026-10-20T11:55:00Z", "someone-else")
    assert call() is False


def test_recent_contact_unreadable_transcript_is_not_suppression(tmp_path: Path) -> None:
    with mock.patch.object(watch.read_pass, "_transcript_path_for", return_value=str(tmp_path / "nope")):
        assert watch._recent_contact(str(tmp_path), "g", "gn", "p", "pn", str(tmp_path), 0.0) is False


def test_batch_seconds_keeps_polling_then_emits_one_batch(tmp_path: Path) -> None:
    ticks = iter(["PARKED a", "", "GONE b", "", ""])
    stream = io.StringIO()
    sleeps: list[float] = []

    def fake_tick(*_a, stream=None, **_k) -> int:
        line = next(ticks)
        if line:
            stream.write(line + "\n")
        return 0

    with mock.patch.object(watch, "tick_once", side_effect=fake_tick):
        rc = watch.until_event(
            str(tmp_path), "w", "g", stream=stream, tick_interval_seconds=30.0,
            sleep_fn=sleeps.append, batch_seconds=60.0,
        )
    assert rc == 0
    assert stream.getvalue().splitlines() == ["PARKED a", "GONE b"]
    assert sleeps == [30.0, 30.0]


def test_cli_batch_seconds_reaches_until_event(tmp_path: Path) -> None:
    with mock.patch.object(watch, "until_event", return_value=0) as ue:
        watch._cli([
            "--repo-root", str(tmp_path), "--caller-session-id", "sid-cli",
            "--until-event", "--batch-seconds", "45",
        ])
    assert ue.call_args.kwargs["batch_seconds"] == 45.0


def _remote_box(tmp_path, name, *, beat: bool = True, lines=()):
    """Register a loopback remote box under tmp_path/primary; returns the primary registry dir."""
    from coordinator_core.group_em import box_heartbeat, box_registry

    primary = tmp_path / "primary" / "state" / "group-em"
    root = tmp_path / name
    box_registry.register(root, {"cpu": 1}, directory=primary)
    if beat:
        box_heartbeat.stamp(root)
    if lines:
        adm = root / "state" / "group-em" / "box" / "admission.jsonl"
        adm.parent.mkdir(parents=True, exist_ok=True)
        adm.write_text("".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8")
    return primary


def test_remote_box_rows_open_runs_are_start_without_end(tmp_path: Path) -> None:
    primary = _remote_box(
        tmp_path,
        "b2",
        lines=[
            {"phase": "START", "session_id": "s1", "run": "r1"},
            {"phase": "START", "session_id": "s2", "run": "r2"},
            {"phase": "END", "session_id": "s1", "run": "r1"},
        ],
    )
    rows = watch.remote_box_rows(primary)
    assert [(r["session_id"], r["run"], r["live"]) for r in rows] == [("s2", "r2", True)]


def test_remote_box_rows_unreachable_box_renders_unreachable_not_gone(tmp_path: Path) -> None:
    primary = _remote_box(tmp_path, "b3", beat=False)
    rows = watch.remote_box_rows(primary)
    assert len(rows) == 1 and rows[0]["reachable"] is False
    census = {
        "live": 0, "repo_live": 0, "repo_subscribed": 0, "other_repos": {}, "unwatched": 0,
        "remote_boxes": rows,
    }
    assert f"box {rows[0]['box_id']}: unreachable" in watch.box_line(census)


def test_remote_box_rows_bounded_tail_drops_partial_first_line(tmp_path: Path) -> None:
    pad = {"phase": "START", "session_id": "old", "run": "x" * 200}
    lines = [pad] * 400 + [{"phase": "START", "session_id": "new", "run": "r"}]
    primary = _remote_box(tmp_path, "b4", lines=lines)
    rows = watch.remote_box_rows(primary)
    assert any(r["session_id"] == "new" for r in rows)


def test_box_line_unchanged_without_remote_boxes() -> None:
    census = {"live": 1, "repo_live": 1, "repo_subscribed": 1, "other_repos": {}, "unwatched": 0}
    assert "\n" not in watch.box_line(census)


# ---------------------------------------------------------------------------
# cross-box sessions: <box_id>:<session_id> identity and the per-box broken-read guard
# ---------------------------------------------------------------------------

_XBOX_NOW = datetime(2026, 10, 31, 12, 0, 0, tzinfo=timezone.utc)


def _xbox_snapshot(**boxes):
    return {
        box: {
            "reachable": reachable,
            "sessions": [
                {"session_id": sid, "name": f"n-{sid}", "cwd": "/far", "status": "busy", "address": f"pid-{pid}", "role": "em"}
                for sid, pid in sessions
            ],
        }
        for box, (reachable, sessions) in boxes.items()
    }


def _xbox_poll(prev_parked, snapshot, prev_names=None, local=("peer-1",)):
    emitted = []
    agents = [_agent(sid, "busy") for sid in local]
    with mock.patch.object(watch.read_pass, "fetch_live_agents", return_value=agents), mock.patch.object(
        watch.read_pass, "read_remote_snapshot", lambda directory=None: snapshot
    ), mock.patch.object(watch.read_pass, "read_receiver_state", return_value=None), mock.patch.object(
        watch.box_registry, "local_box_id", return_value="boxA"
    ), mock.patch.object(watch.read_pass.box_registry, "local_box_id", return_value="boxA"):
        result = watch.poll_once(
            REPO_ROOT,
            "waker-1",
            prev_parked,
            now=_XBOX_NOW,
            emit=emitted.append,
            group_em_session_id="group-em-1",
            prev_names=prev_names,
        )
    return result, emitted


def test_remote_session_is_keyed_box_colon_session() -> None:
    (parked, decl, notes, _io), emitted = _xbox_poll({}, _xbox_snapshot(boxB=(True, [("s9", 11)])))
    assert parked == {"peer-1": False, "boxB:s9": False}
    assert notes["boxB:s9"]["name"] == "n-s9"
    assert any(d["session_id"] == "boxB:s9" for d in decl)
    assert emitted == []


def test_unreachable_box_emits_no_gone_and_carries_its_sessions_forward() -> None:
    prior_note = {"name": "n-s9", "last_seen": 1.0}
    (parked, _d, notes, _io), emitted = _xbox_poll(
        {"peer-1": False, "boxB:s9": False},
        _xbox_snapshot(boxB=(False, [])),
        prev_names={"boxB:s9": prior_note},
    )
    assert emitted == []
    assert parked["boxB:s9"] is False
    assert notes["boxB:s9"] == prior_note


def test_box_with_no_snapshot_file_emits_no_gone() -> None:
    (parked, _d, _n, _io), emitted = _xbox_poll({"peer-1": False, "boxB:s9": False}, {})
    assert emitted == []
    assert "boxB:s9" in parked


def _ended_snapshot(*ended_sids):
    snap = _xbox_snapshot(boxB=(True, [("s2", 5)]))
    snap["boxB"]["ended"] = [
        {"session_id": sid, "ended_at": 1.0, "signal": "pid_dead"} for sid in ended_sids
    ]
    return snap


def test_session_in_its_boxes_ended_list_is_reported_gone_by_key() -> None:
    (parked, _d, notes, _io), emitted = _xbox_poll(
        {"peer-1": False, "boxB:s9": False},
        _ended_snapshot("s9"),
        prev_names={"boxB:s9": {"name": "n-s9", "last_seen": _XBOX_NOW.timestamp() - 60}},
    )
    assert "boxB:s9" not in parked
    assert len(emitted) == 1 and emitted[0].startswith("GONE session=n-s9 [boxB:s9]")
    assert notes["boxB:s9"]["gone_reported"] is True


def test_ended_list_of_an_unreachable_box_is_not_a_positive_end_signal() -> None:
    snap = _xbox_snapshot(boxB=(False, []))
    snap["boxB"]["ended"] = [{"session_id": "s9", "ended_at": 1.0, "signal": "pid_dead"}]
    prior_note = {"name": "n-s9", "last_seen": 1.0}
    (parked, _d, notes, _io), emitted = _xbox_poll(
        {"peer-1": False, "boxB:s9": False}, snap, prev_names={"boxB:s9": prior_note}
    )
    assert emitted == []
    assert parked["boxB:s9"] is False
    assert not notes["boxB:s9"].get("gone_reported")


def test_remote_headless_marked_note_in_ended_list_emits_no_gone() -> None:
    (parked, _d, notes, _io), emitted = _xbox_poll(
        {"peer-1": False, "boxB:s9": False},
        _ended_snapshot("s9"),
        prev_names={"boxB:s9": {"name": "n-s9", "last_seen": _XBOX_NOW.timestamp() - 60, "headless": True}},
    )
    assert emitted == []
    assert "boxB:s9" not in notes


def test_remote_unmarked_note_departing_with_a_headless_ended_entry_emits_no_gone() -> None:
    snap = _ended_snapshot("s9")
    snap["boxB"]["ended"][0]["headless"] = True
    (_p, _d, notes, _io), emitted = _xbox_poll(
        {"peer-1": False, "boxB:s9": False},
        snap,
        prev_names={"boxB:s9": {"name": "n-s9", "last_seen": _XBOX_NOW.timestamp() - 60}},
    )
    assert emitted == []
    assert not notes.get("boxB:s9", {}).get("gone_reported")


def test_remote_headless_row_is_never_a_peer_and_unmarked_row_is() -> None:
    snap = _xbox_snapshot(boxB=(True, [("s9", 11), ("s8", 12)]))
    snap["boxB"]["sessions"][0]["headless"] = True
    (parked, _d, _n, _io), emitted = _xbox_poll({}, snap)
    assert "boxB:s9" not in parked and "boxB:s8" in parked
    assert emitted == []


def test_remote_departure_of_an_unmarked_peer_still_emits_gone() -> None:
    (_p, _d, _n, _io), emitted = _xbox_poll(
        {"peer-1": False, "boxB:s9": False},
        _ended_snapshot("s9"),
        prev_names={"boxB:s9": {"name": "n-s9", "last_seen": _XBOX_NOW.timestamp() - 60}},
    )
    assert len(emitted) == 1


def test_ended_entry_reread_on_a_later_tick_emits_no_second_gone() -> None:
    (parked, _d, notes, _io), first = _xbox_poll(
        {"peer-1": False, "boxB:s9": False},
        _ended_snapshot("s9"),
        prev_names={"boxB:s9": {"name": "n-s9", "last_seen": _XBOX_NOW.timestamp() - 60}},
    )
    (_p2, _d2, _n2, _io2), second = _xbox_poll(parked, _ended_snapshot("s9"), prev_names=notes)
    assert len(first) == 1 and second == []


def test_ended_entry_for_a_session_never_parked_emits_nothing() -> None:
    (parked, _d, _n, _io), emitted = _xbox_poll({"peer-1": False}, _ended_snapshot("s9"))
    assert emitted == [] and "boxB:s9" not in parked


def test_off_box_session_absent_from_a_reachable_box_over_two_ticks_emits_no_gone() -> None:
    snap = _xbox_snapshot(boxB=(True, [("s2", 5)]))
    prev = {"peer-1": False, "boxB:s9": False}
    (parked, _d, notes, _io), first = _xbox_poll(
        prev, snap, prev_names={"boxB:s9": {"name": "n-s9", "last_seen": _XBOX_NOW.timestamp() - 60}}
    )
    (parked2, _d2, notes2, _io2), second = _xbox_poll(parked, snap, prev_names=notes)
    assert first == [] and second == []
    assert parked2["boxB:s9"] is False
    assert notes2["boxB:s9"]["name"] == "n-s9"
    assert notes2["boxB:s9"]["first_absent_at"] == notes["boxB:s9"]["first_absent_at"]


def test_off_box_session_absent_past_the_ttl_is_dropped_without_a_gone_line() -> None:
    stale = _XBOX_NOW.timestamp() - watch._GONE_TOMBSTONE_TTL_SECONDS - 1
    (parked, _d, notes, _io), emitted = _xbox_poll(
        {"peer-1": False, "boxB:s9": False},
        _xbox_snapshot(boxB=(True, [("s2", 5)])),
        prev_names={"boxB:s9": {"name": "n-s9", "last_seen": stale - 5, "first_absent_at": stale}},
    )
    assert emitted == []
    assert "boxB:s9" not in parked and "boxB:s9" not in notes


def test_local_session_still_needs_two_absent_ticks_beside_an_ended_remote_list() -> None:
    snap = _ended_snapshot("s9")
    (parked, _d, notes, _io), first = _xbox_poll({"gone-local": False}, snap)
    assert first == [] and notes["gone-local"]["absent_ticks"] == 1
    (_p2, _d2, _n2, _io2), second = _xbox_poll(parked, snap, prev_names=notes)
    assert len(second) == 1 and "gone-local" in second[0]


def test_same_key_with_a_changed_pid_emits_no_gone() -> None:
    before = _xbox_snapshot(boxB=(True, [("s9", 111)]))
    after = _xbox_snapshot(boxB=(True, [("s9", 222)]))
    (parked, _d, notes, _io), _e = _xbox_poll({}, before)
    (parked2, _d2, _n2, _io2), emitted = _xbox_poll(parked, after, prev_names=notes)
    assert emitted == []
    assert set(parked2) == set(parked)


@pytest.mark.parametrize("persisted_key", ["peer-1", "boxA:peer-1"])
def test_persisted_prior_state_reads_as_the_local_box(persisted_key) -> None:
    (parked, _d, _n, _io), emitted = _xbox_poll({persisted_key: False}, {})
    assert emitted == []
    assert parked == {"peer-1": False}


def test_gone_spares_only_the_held_boxes_keys() -> None:
    prev = {"a": False, "boxB:s1": False, "boxC:s2": False}
    assert watch.gone(prev, {}, frozenset({"boxB"}), "boxA") == ["a", "boxC:s2"]
    assert watch.gone(prev, {}) == ["a", "boxB:s1", "boxC:s2"]


def test_remote_parked_line_reads_no_local_state() -> None:
    with mock.patch.object(watch, "_waiting_on", side_effect=AssertionError("transcript")), mock.patch.object(
        watch, "_stamped_age_seconds", side_effect=AssertionError("receiver state")
    ), mock.patch.object(watch, "_obligation_summary", side_effect=AssertionError("ledger")):
        line = watch._parked_line(
            REPO_ROOT, "boxB:s9", {"reason": "r"}, "/far", _XBOX_NOW, name="n-s9", remote=True
        )
    assert line.startswith("PARKED session=n-s9 [boxB:s9]")


def test_kick_remote_refresh_runs_refresh_when_due_and_never_inline(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    monkeypatch.setattr(watch.remote_roster, "refresh_due", lambda d: calls.append(("due", d)) or True, raising=False)
    monkeypatch.setattr(watch.remote_roster, "refresh", lambda d: calls.append(("refresh", d)), raising=False)
    monkeypatch.setattr(watch, "_refresh_thread", None)
    thread = watch.kick_remote_refresh("dir")
    thread.join(5)
    assert calls == [("due", "dir"), ("refresh", "dir")]


def test_kick_remote_refresh_skips_refresh_when_not_due_and_survives_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    monkeypatch.setattr(watch, "_refresh_thread", None)
    monkeypatch.setattr(watch.remote_roster, "refresh_due", lambda d: False, raising=False)
    monkeypatch.setattr(watch.remote_roster, "refresh", lambda d: calls.append(d), raising=False)
    watch.kick_remote_refresh("dir").join(5)
    assert calls == []
    monkeypatch.setattr(watch, "_refresh_thread", None)
    monkeypatch.setattr(watch.remote_roster, "refresh_due", mock.Mock(side_effect=RuntimeError("x")), raising=False)
    watch.kick_remote_refresh("dir").join(5)


def test_kick_remote_refresh_is_a_noop_without_refresh_support(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(watch, "_refresh_thread", None)
    monkeypatch.delattr(watch.remote_roster, "refresh", raising=False)
    assert watch.kick_remote_refresh("dir") is None


def test_kick_admission_drain_runs_off_tick_one_at_a_time_and_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    from coordinator_core.group_em import admission_drain

    gate = threading.Event()
    calls = []

    def slow(directory=None, **kw):
        calls.append(directory)
        gate.wait(5)

    monkeypatch.setattr(admission_drain, "drain_managed", slow)
    monkeypatch.setattr(watch, "_admission_drain_thread", None)
    first = watch.kick_admission_drain("dir")
    assert watch.kick_admission_drain("other") is first
    gate.set()
    first.join(5)
    assert calls == ["dir"]
    monkeypatch.setattr(admission_drain, "drain_managed", mock.Mock(side_effect=RuntimeError("x")))
    watch.kick_admission_drain("dir").join(5)


def test_capacity_jobs_skip_drained_records(capacity_home: Path) -> None:
    me = os.getpid()
    _admission(
        capacity_home,
        {"phase": "START", "session_id": "s1", "run": "local", "pids": [me]},
        {"phase": "START", "session_id": "s9", "run": "far", "pids": [me], "drained_from": "mini"},
    )
    with mock.patch.object(_gpu_sample(), "sample", return_value={**_FAKE_GPU, "vram_by_pid": {me: 3000}}):
        jobs = {j["run"] for j in watch._capacity_sample()["jobs"]}
    assert jobs == {"local"}


_SEED_BOARD = pathlib.Path(__file__).parent / "fixtures" / "fleet-goal-board-seed.json"
_BOARD_NOW = datetime(2026, 11, 11, 10, 0, 0, tzinfo=timezone.utc)
_REAL_GOAL_BOARD_FLAGS = watch._goal_board_flags


@pytest.fixture
def board_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A tmp group-EM home with the real board reader live and every owner live."""
    from coordinator_core.group_em import gem_home, goal_board

    home = tmp_path / "group-em"
    home.mkdir()
    monkeypatch.setattr(gem_home, "resolve_home", lambda: home)
    monkeypatch.setattr(goal_board, "_registry_liveness", lambda: lambda sid: True)
    monkeypatch.setattr(watch, "_goal_board_flags", _REAL_GOAL_BOARD_FLAGS)
    return home


def _write_board(home, mutate=None) -> None:
    board = json.loads(_SEED_BOARD.read_text(encoding="utf-8"))
    if mutate:
        mutate(board)
    (home / "fleet-goal-board.json").write_text(json.dumps(board), encoding="utf-8")


def _drift_tick(prev_names, now: datetime = _BOARD_NOW):
    emitted: list[str] = []
    with mock.patch.object(watch, "_current_agents", return_value=[]), mock.patch.object(
        watch, "_classify_all", return_value={}
    ), mock.patch.object(watch, "_inbox_counts", return_value=(0, 0, 0.0)):
        _p, _d, notes, _i = watch.poll_once(
            REPO_ROOT, "caller-1", {}, now=now, emit=emitted.append, prev_names=prev_names
        )
    return [line for line in emitted if line.startswith("DRIFT ")], notes


def test_drift_emits_one_line_per_flag_then_none_when_unchanged(board_home) -> None:
    def mutate(board) -> None:
        board["goals"][0]["last_updated"] = "2026-11-01T00:00:00Z"
        board["task_map"] = [{"em": "e1", "task_id": "t1", "goal": None}]

    _write_board(board_home, mutate)
    lines, notes = _drift_tick(None)
    assert lines == ["DRIFT goal-board stale 1a", "DRIFT goal-board unmapped-task e1/t1"]
    again, notes2 = _drift_tick(notes)
    assert again == []
    assert notes2["goal-board"] == notes["goal-board"]


def test_drift_emits_only_the_new_flag_and_a_cleared_flag_can_return(board_home) -> None:
    _write_board(board_home)
    lines, notes = _drift_tick(None)
    assert lines == []
    _write_board(board_home, lambda b: b["task_map"].append({"em": "e1", "task_id": "t9", "goal": "nope"}))
    lines, notes = _drift_tick(notes)
    assert lines == ["DRIFT goal-board unmapped-task e1/t9"]
    _write_board(board_home)
    lines, notes = _drift_tick(notes)
    assert lines == [] and notes["goal-board"] == {"flags": []}
    _write_board(board_home, lambda b: b["task_map"].append({"em": "e1", "task_id": "t9", "goal": "nope"}))
    lines, _ = _drift_tick(notes)
    assert lines == ["DRIFT goal-board unmapped-task e1/t9"]


def test_drift_never_writes_the_board(board_home) -> None:
    _write_board(board_home, lambda b: b["goals"][0].update(last_updated="2026-11-01T00:00:00Z"))
    path = board_home / "fleet-goal-board.json"
    before = path.read_bytes()
    _drift_tick(None)
    assert path.read_bytes() == before
    assert [p.name for p in board_home.iterdir()] == ["fleet-goal-board.json"]


def test_unreadable_or_invalid_board_is_no_news_and_carries_the_prior_set(board_home) -> None:
    prior = {"goal-board": {"flags": ["stale 1a"]}}
    lines, notes = _drift_tick(prior)  # board absent
    assert lines == [] and notes["goal-board"] == prior["goal-board"]
    (board_home / "fleet-goal-board.json").write_text("{not json", encoding="utf-8")
    lines, notes = _drift_tick(prior)
    assert lines == [] and notes["goal-board"] == prior["goal-board"]
    _write_board(board_home, lambda b: b.update(bogus=1))  # schema-invalid
    lines, notes = _drift_tick(prior)
    assert lines == [] and notes["goal-board"] == prior["goal-board"]


def test_no_board_and_no_prior_adds_no_note(board_home) -> None:
    lines, notes = _drift_tick(None)
    assert lines == [] and "goal-board" not in notes


def test_home_refused_is_no_news(monkeypatch: pytest.MonkeyPatch, board_home) -> None:
    from coordinator_core.group_em import gem_home

    def refuse():
        raise gem_home.HomeRefused("/x/home", "/x")

    monkeypatch.setattr(gem_home, "resolve_home", refuse)
    lines, notes = _drift_tick(None)
    assert lines == [] and "goal-board" not in notes


# --- the capacity stamp on the watch tick ----------------------------------

_FAKE_GPU = {
    "gpus": [{"index": 0, "name": "G", "vram_total_mib": 32768, "vram_used_mib": 6144, "util_pct": 1}],
    "vram_by_pid": {},
}


@pytest.fixture
def capacity_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A tmp settings home with the real capacity tick live (the file's autouse fixtures leave it so)."""
    home = tmp_path / "settings-home"
    home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setattr(_gpu_sample(), "sample", lambda: _FAKE_GPU)
    return home


def _gpu_sample():
    from coordinator_core.group_em import gpu_sample

    return gpu_sample


def _capacity_json(home: Path) -> dict:
    return json.loads((home / "state" / "group-em" / "box" / "capacity.json").read_text(encoding="utf-8"))


def _admission(home: Path, *lines: dict) -> None:
    path = home / "state" / "group-em" / "box" / "admission.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(l) + "\n" for l in lines), encoding="utf-8")


def test_tick_once_stamps_the_local_capacity_record(tmp_path: Path, capacity_home: Path) -> None:
    with mock.patch.object(watch, "poll_once", return_value=({}, [], {}, 0)):
        assert watch.tick_once(str(tmp_path), caller_session_id="w", group_em_session_id="c", stream=io.StringIO()) == 0
    rec = _capacity_json(capacity_home)
    assert rec["gpus"] == _FAKE_GPU["gpus"]
    assert rec["ram_total_mb"] and rec["cores_physical"] and rec["os"]
    assert rec["jobs"] == [] and rec["box_id"]


def test_capacity_jobs_carry_measured_peaks_of_open_runs_only(capacity_home: Path) -> None:
    me = os.getpid()
    _admission(
        capacity_home,
        {"phase": "START", "session_id": "s1", "run": "render", "pids": [me], "cores": 4},
        {"phase": "START", "session_id": "s2", "run": "done", "pids": [me]},
        {"phase": "END", "session_id": "s2", "run": "done"},
        {"phase": "START", "session_id": "s3", "run": "gone", "pids": [2**22 + 123]},
    )
    with mock.patch.object(_gpu_sample(), "sample", return_value={**_FAKE_GPU, "vram_by_pid": {me: 3000}}):
        jobs = {j["run"]: j for j in watch._capacity_sample()["jobs"]}
    assert set(jobs) == {"render", "gone"}
    assert jobs["render"]["peak_vram_mib"] == 3000 and jobs["render"]["cores"] == 4
    assert jobs["render"]["peak_ram_mb"] and jobs["render"]["session_id"] == "s1"
    assert jobs["gone"]["peak_ram_mb"] is None and jobs["gone"]["peak_vram_mib"] is None


def test_capacity_sample_carries_gpu_unavailable_reason(capacity_home: Path) -> None:
    with mock.patch.object(_gpu_sample(), "sample", return_value={"gpu_unavailable": "nvml-absent"}):
        sample = watch._capacity_sample()
        assert watch.capacity_tick() is True
    assert "gpus" not in sample and sample["gpu_unavailable"] == "nvml-absent"
    rec = _capacity_json(capacity_home)
    assert rec["gpu_unavailable"] == "nvml-absent" and "gpus" not in rec


def test_capacity_stamp_failure_never_fails_the_wake(tmp_path: Path, capacity_home: Path) -> None:
    with mock.patch.object(watch, "_capacity_sample", side_effect=RuntimeError("x")), mock.patch.object(
        watch, "poll_once", return_value=({}, [], {}, 0)
    ):
        assert watch.tick_once(str(tmp_path), caller_session_id="w", group_em_session_id="c", stream=io.StringIO()) == 0
        assert watch.capacity_tick() is False


def test_capacity_sample_spawns_no_child(capacity_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    def boom(*a, **k):
        raise AssertionError("capacity sample must not spawn")

    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.setattr(subprocess, "run", boom)
    assert watch._capacity_sample()["gpus"] == _FAKE_GPU["gpus"]


class _Row:
    def __init__(self, pid, name, ppid=999_999_999, ctime=_AGED_CTIME) -> None:
        self.pid, self.name, self.ppid, self.ctime = pid, name, ppid, ctime


class _StdinHost:
    """Primitives double: pid 50 is a hot orphan python, pid 51 a live child under the CPU gate."""

    cpu = {50: 3600.0, 51: 5.0}
    cmd = {50: "python -I -", 51: "python -I -"}

    @classmethod
    def cpu_time_s(cls, pid):
        return cls.cpu.get(pid)

    @classmethod
    def command_line(cls, pid):
        return cls.cmd.get(pid)

    @staticmethod
    def creation_time(pid):
        return None


def _stdin_python_tick_run(tmp_path, monkeypatch, rows, owner=None, sent=None, prefix="ORPHAN"):
    from coordinator_core.bash_guards import _host_probe
    from coordinator_core.box_memory import pressure
    from coordinator_core.group_em import box_send

    monkeypatch.setattr(_host_probe, "ctime_units_per_second", lambda: _UNIT)
    monkeypatch.setattr(pressure, "now_ctime", lambda: _NOW)
    monkeypatch.setattr(watch, "_host_primitives", lambda: _StdinHost)
    monkeypatch.setattr(watch, "_read_memory", lambda: _Reading(9000))
    monkeypatch.setattr(watch, "_memory_floor_mb", lambda: 4096)
    monkeypatch.setattr(watch, "_process_census", lambda: list(rows))
    monkeypatch.setattr(watch, "_session_for_claude", lambda *a: owner)
    monkeypatch.setattr(
        box_send, "send", lambda box, sid, text, **k: sent.append((box, sid, text)) or {"sent": True}
    )
    stream = io.StringIO()
    with mock.patch.object(watch, "poll_once", return_value=({}, [], {}, 0)):
        assert watch.tick_once(str(tmp_path), caller_session_id="w", group_em_session_id="c", stream=stream) == 0
    return [l for l in stream.getvalue().splitlines() if l.startswith(prefix)]


def test_tick_once_stdin_python_hit_is_reported_to_owning_session_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [_Row(50, "python.exe", ppid=7), _Row(7, "claude.exe", ctime=_AGED_CTIME - 1)]
    sent: list = []
    lines = _stdin_python_tick_run(tmp_path, monkeypatch, rows, owner="sess-1", sent=sent)
    assert len(lines) == 1
    assert "pid=50" in lines[0] and "cpu_min=60.0" in lines[0] and "action=flagged" in lines[0]
    assert "owner=sess-1" in lines[0]
    assert len(sent) == 1 and sent[0][1] == "sess-1" and "pid=50" in sent[0][2]
    assert _stdin_python_tick_run(tmp_path, monkeypatch, rows, owner="sess-1", sent=sent) == []
    assert len(sent) == 1


def test_tick_once_stdin_python_unresolved_owner_emits_line_and_sends_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list = []
    lines = _stdin_python_tick_run(tmp_path, monkeypatch, [_Row(50, "python.exe")], owner=None, sent=sent)
    assert len(lines) == 1 and "owner=unresolved" in lines[0]
    assert sent == []


def test_tick_once_stdin_python_live_child_under_cpu_gate_is_untouched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list = []
    assert _stdin_python_tick_run(tmp_path, monkeypatch, [_Row(51, "python.exe")], owner="s", sent=sent) == []
    assert sent == []


def test_tick_once_stdin_python_record_is_pruned_when_process_leaves_census(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list = []
    _stdin_python_tick_run(tmp_path, monkeypatch, [_Row(50, "python.exe")], sent=sent)
    assert list(watch._load_prev_record(str(tmp_path))["orphans"]) == [f"50:{_AGED_CTIME}"]
    _stdin_python_tick_run(tmp_path, monkeypatch, [_Row(52, "node.exe")], sent=sent)
    assert watch._load_prev_record(str(tmp_path))["orphans"] == {}


def test_tick_once_stdin_python_runs_without_memory_pressure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list = []
    called: list = []
    monkeypatch.setattr(watch, "_reap_orphans", lambda: called.append(1) or [])
    assert len(_stdin_python_tick_run(tmp_path, monkeypatch, [_Row(50, "python.exe")], sent=sent)) == 1
    assert called == []


def test_tick_once_stdin_python_failure_never_fails_the_wake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.box_memory import orphan_reap

    monkeypatch.setattr(orphan_reap, "reap_stdin_python", mock.Mock(side_effect=RuntimeError("x")))
    assert _stdin_python_tick_run(tmp_path, monkeypatch, [_Row(50, "python.exe")], sent=[]) == []


@pytest.fixture
def old_shell(monkeypatch):
    monkeypatch.setattr(watch, "_shell_facts", lambda pid: (911, "D:/builds/x", "x" * 200 + " tail-\u2713-of-it"))
    monkeypatch.setitem(globals(), "_NOW", 100_000 * _UNIT)
    return _NOW - 7 * 3600 * _UNIT


@pytest.mark.parametrize(
    "children, found",
    [
        ([], True),
        (["conhost.exe", "sleep.exe"], True),
        (["conhost.exe", "python.exe"], False),
        (["bash.exe"], False),
    ],
    ids=["alone", "conhost-and-sleep", "a-running-watcher", "a-subshell"],
)
def test_a_shell_waiting_for_six_hours_is_reported(tmp_path, monkeypatch, old_shell, children, found) -> None:
    census = [_Row(60, "bash.exe", ctime=old_shell)]
    census += [_Row(70 + i, name, ppid=60, ctime=old_shell + 3600 * _UNIT * 2) for i, name in enumerate(children)]
    sent: list = []
    lines = _stdin_python_tick_run(tmp_path, monkeypatch, census, owner="s", sent=sent, prefix="WAITING-SHELL")
    assert len(lines) == found and sent == []
    if found:
        assert "pid=60 age_h=7 cpu_s=911 parent=gone folder='D:/builds/x'" in lines[0]
        assert "tail-\\u2713-of-it" in lines[0] and "x" * 81 not in lines[0] and lines[0].isascii()
        assert "tail-" not in json.dumps(watch._load_prev_record(str(tmp_path)))


def test_a_failing_shell_lookup_keeps_the_orphan_record(tmp_path, monkeypatch, old_shell) -> None:
    def fail(pid):
        raise RuntimeError("lookup")

    monkeypatch.setattr(watch, "_shell_facts", fail)
    rows = [
        _Row(50, "python.exe", ppid=7), _Row(7, "claude.exe", ctime=_AGED_CTIME - 1),
        _Row(60, "bash.exe", ctime=old_shell),
    ]
    sent: list = []
    assert len(_stdin_python_tick_run(tmp_path, monkeypatch, rows, owner="s", sent=sent)) == 1
    assert _stdin_python_tick_run(tmp_path, monkeypatch, rows, owner="s", sent=sent) == [] and len(sent) == 1


def test_shell_facts_reads_this_process_and_survives_a_dead_pid() -> None:
    cpu, folder, command = watch._shell_facts(os.getpid())
    assert cpu >= 0 and Path(folder) == Path.cwd() and command
    assert watch._shell_facts(2**30 + 7) == ("?", "?", "?")


def test_a_waiting_shell_is_reported_once_a_day(tmp_path, monkeypatch, old_shell) -> None:
    clock = [1_000_000.0]
    monkeypatch.setattr(watch, "time", mock.Mock(wraps=time, time=lambda: clock[0]))
    seen = []
    for later in (0, 3600, 86400):
        clock[0] += later
        census = [_Row(60, "bash.exe", ctime=old_shell)]
        seen.append(len(_stdin_python_tick_run(tmp_path, monkeypatch, census, sent=[], prefix="WAITING-SHELL")))
    assert seen == [1, 0, 1]


def test_waiting_shells_reads_age_and_parent_of_the_row(monkeypatch) -> None:
    from coordinator_core.bash_guards import _host_probe
    from coordinator_core.box_memory import orphan_reap

    monkeypatch.setattr(_host_probe, "ctime_units_per_second", lambda: _UNIT)
    now = 100_000 * _UNIT
    old = now - 7 * 3600 * _UNIT
    rows = [
        _Row(60, "bash", ctime=now - 5 * 3600 * _UNIT),
        _Row(61, "sh", ctime=0),
        _Row(62, "/bin/sh", ctime=old),
        _Row(63, "python3", ppid=62, ctime=old - 1),
        _Row(7, "claude.exe", ctime=1), _Row(8, "WindowsTerminal.exe", ctime=1),
        _Row(64, "bash.exe", ppid=65, ctime=old + 1), _Row(65, "bash.exe", ppid=7, ctime=old),
        _Row(66, "bash.exe", ppid=8, ctime=old),
        _Row(67, "bash.exe", ppid=68, ctime=old), _Row(68, "notepad.exe", ctime=old + 9),
    ]
    found = [(r.pid, parent) for r, parent in orphan_reap.waiting_shells(rows, now)]
    assert found == [(62, "gone"), (64, "claude"), (67, "gone")]


def _held_tick_lines(root: Path) -> list:
    """The `HELD` lines one tick over `root` emits."""
    stream = io.StringIO()
    with mock.patch.object(watch, "poll_once", return_value=({}, [], {}, 0)):
        assert watch.tick_once(str(root), caller_session_id="w", group_em_session_id="c", stream=stream) == 0
    return [l for l in stream.getvalue().splitlines() if l.startswith("HELD")]


def test_tick_once_emits_one_held_line_per_held_run_and_none_for_an_unheld_halted_run(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import run_hold

    warp = tmp_path / "state" / "warp"
    for name in ("ask-held", "ask-halted"):
        (warp / name).mkdir(parents=True)
    (warp / "ask-halted" / "halted.json").write_text("{}", encoding="utf-8")
    run_hold.write_hold(warp / "ask-held", run_hold.HeldRun("S", "PM turn 9", "tool gap closes", "t"))
    assert _held_tick_lines(tmp_path) == ["HELD ask-held by S until tool gap closes"]


def test_tick_once_held_step_never_fails_the_wake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import run_hold

    monkeypatch.setattr(run_hold, "read_hold", mock.Mock(side_effect=RuntimeError("x")))
    (tmp_path / "state" / "warp" / "r").mkdir(parents=True)
    (tmp_path / "state" / "warp" / "r" / "held.json").write_text("{}", encoding="utf-8")
    assert _held_tick_lines(tmp_path) == []


# ---------------------------------------------------------------------------
# blind or re-keyed local read is never "everyone ended"; --once publishes this box's snapshot
# ---------------------------------------------------------------------------

_LOCAL = "boxL"


def _local_poll(prev_parked, agents, prev_names=None, registry=None, alive=(), **kwargs):
    """`_gone_poll` on a fixed local box id; `registry` maps session id to pid, `alive` is the set of live pids."""
    rows = {sid: watch.session_registry.RegistryRow(sid, "n", pid, "/", "idle") for sid, pid in (registry or {}).items()}
    with mock.patch.object(watch.box_registry, "local_box_id", return_value=_LOCAL), mock.patch.object(
        watch.read_pass.box_registry, "local_box_id", return_value=_LOCAL
    ), mock.patch.object(
        watch.session_registry, "read_rows", side_effect=lambda directory=None: list(rows.values())
    ), mock.patch.object(
        watch.session_registry, "pid_alive", side_effect=lambda pid: pid in alive
    ):
        return _gone_poll(prev_parked, agents, prev_names=prev_names, **kwargs)


_YOUNG_T0 = datetime(2026, 9, 1, 12, 5, 0, tzinfo=timezone.utc)


def _young_ticks(
    tmp_path: Path,
    *,
    name: str | None = "w-1a2b",
    name_source: str | None = "derived",
    seen=(5.0,),
    external: bool = False,
    activity: float | None = None,
    blip: bool = False,
    strip_born: bool = False,
):
    """Real ticks for one session beside a live peer, the carried record round-tripped through disk.

    `seen` is its `runningSeconds` on each tick it is present; `activity` is its last transcript
    instant in seconds after birth. Returns `(lines, notes, sweeps)`.
    """
    path = None if external else tmp_path / "young.json"
    row = watch.session_registry.RegistryRow("young", name or "", 77, "/", "idle", path, name_source)
    born = _YOUNG_T0.timestamp() - seen[0]
    epoch = None if activity is None else born + activity
    young = {**_agent("young", name=name), "runningSeconds": seen[0]}
    rosters = [[_agent("peer-1"), {**young, "runningSeconds": age}] for age in seen]
    rosters += [[_agent("peer-1")]] + ([[_agent("peer-1"), young]] if blip else [[_agent("peer-1")]] * 3)
    lines: list[str] = []
    sweeps: list[str] = []
    parked: dict = {}
    notes = None
    with mock.patch.object(watch.box_registry, "local_box_id", return_value=_LOCAL), mock.patch.object(
        watch.read_pass.box_registry, "local_box_id", return_value=_LOCAL
    ), mock.patch.object(watch.session_registry, "read_rows", return_value=[row]), mock.patch.object(
        watch.session_registry, "pid_alive", return_value=True
    ), mock.patch.object(
        watch.read_pass, "transcript_activity_epoch", return_value=(epoch, False)
    ), mock.patch.object(
        watch, "_rehome_dead_session", side_effect=lambda repo, sid, *a, **k: (sweeps.append(sid), (False, None))[1]
    ):
        for tick, roster in enumerate(rosters):
            (parked, _d, notes, _io), emitted = _gone_poll(
                parked, roster, prev_names=notes, now=_YOUNG_T0 + timedelta(seconds=10 * tick)
            )
            lines += emitted
            if strip_born and "young" in notes:
                notes["young"].pop("born", None)
            watch.save_prev_parked(str(tmp_path), parked, peers=notes)
            parked = watch.load_prev_parked(str(tmp_path))
            notes = watch.load_prev_peers(str(tmp_path))
    return [line for line in lines if line.startswith("GONE")], notes, sweeps


@pytest.mark.parametrize(
    "kwargs",
    [{}, {"name": None, "name_source": None}, {"activity": 30.0}],
    ids=["derived-name", "empty-name", "activity-inside-first-minute"],
)
def test_an_unregistered_session_that_lived_seconds_leaves_without_a_gone_line(tmp_path: Path, kwargs) -> None:
    lines, notes, sweeps = _young_ticks(tmp_path, **kwargs)
    assert lines == []
    assert notes["young"]["gone_reported"] is True
    assert "young" in sweeps


@pytest.mark.parametrize(
    "kwargs",
    [
        {"name": "agent-klabauter-gem", "name_source": None},
        {"strip_born": True},
        {"seen": (55.0, 65.0)},
        {"external": True},
        {"activity": 61.0},
    ],
    ids=["registered-name", "no-born", "seen-past-60s", "external-row", "activity-past-60s"],
)
def test_a_young_departure_without_the_full_evidence_still_emits_one_gone(tmp_path: Path, kwargs) -> None:
    lines, notes, _sweeps = _young_ticks(tmp_path, **kwargs)
    assert len(lines) == 1 and "young" in lines[0]
    assert notes["young"]["gone_reported"] is True


def test_a_one_tick_blip_of_a_young_session_is_silent_and_leaves_no_tombstone(tmp_path: Path) -> None:
    lines, notes, _sweeps = _young_ticks(tmp_path, blip=True)
    assert lines == []
    assert "gone_reported" not in notes["young"] and "absent_ticks" not in notes["young"]


def test_a_read_missing_every_prior_local_key_emits_no_gone_and_carries_the_map() -> None:
    keys = [f"vibe-{i}" for i in range(7)]
    (parked, _d, notes, _io), emitted = _local_poll(
        {k: False for k in keys},
        [_agent("fresh-1")],
        prev_names={k: {"name": k, "last_seen": 1.0, "absent_ticks": 1} for k in keys},
    )
    assert emitted == []
    assert all(k in parked for k in keys)
    assert notes["vibe-3"]["name"] == "vibe-3"


def test_a_partial_departure_beside_a_live_peer_still_reports_gone() -> None:
    (_p, _d, _n, _io), emitted = _local_poll(
        {"peer-1": False, "peer-x": False},
        [_agent("peer-1")],
        prev_names={"peer-x": {"name": "x", "last_seen": 1.0, "absent_ticks": 1}},
    )
    assert len(emitted) == 1 and "peer-x" in emitted[0]


def test_a_prior_bare_key_read_back_as_local_box_colon_session_emits_no_gone() -> None:
    reread = {"sessionId": "s1", "status": "idle", "cwd": REPO_ROOT, "name": "n", "role": "em", "box_id": "alias", "peerKey": f"{_LOCAL}:s1"}
    (parked, _d, _n, _io), emitted = _local_poll(
        {"s1": False}, [reread], prev_names={"s1": {"name": "n", "last_seen": 1.0, "absent_ticks": 1}}
    )
    assert emitted == []
    assert parked == {"s1": False}


def test_a_prior_local_box_colon_session_key_read_back_bare_emits_no_gone() -> None:
    (parked, _d, _n, _io), emitted = _local_poll(
        {f"{_LOCAL}:s1": False},
        [_agent("s1")],
        prev_names={f"{_LOCAL}:s1": {"name": "n", "last_seen": 1.0, "absent_ticks": 1}},
    )
    assert emitted == []
    assert parked == {"s1": False}


def test_a_prior_transport_face_key_leaves_the_map_without_a_gone_line() -> None:
    face = "peer-unimatrix-transport-x-on-y-41156"
    (parked, _d, notes, _io), emitted = _local_poll(
        {"peer-1": False, face: False},
        [_agent("peer-1")],
        prev_names={face: {"name": "unimatrix-transport-x-on-y", "last_seen": 1.0, "absent_ticks": 1}},
    )
    assert emitted == []
    assert face not in parked and face not in notes


def test_a_prior_key_whose_note_carries_the_transport_flag_leaves_the_map_without_a_gone_line() -> None:
    (parked, _d, notes, _io), emitted = _local_poll(
        {"peer-1": False, "flagged-id": False},
        [_agent("peer-1")],
        prev_names={"flagged-id": {"name": "plain", "transport": True, "last_seen": 1.0, "absent_ticks": 1}},
    )
    assert emitted == []
    assert "flagged-id" not in parked and "flagged-id" not in notes


def test_a_prior_key_with_an_ordinary_name_and_no_transport_flag_is_still_a_session() -> None:
    (_p, _d, _n, _io), emitted = _local_poll(
        {"peer-1": False, "peer-x": False},
        [_agent("peer-1")],
        prev_names={"peer-x": {"name": "plain", "transport": False, "last_seen": 1.0, "absent_ticks": 1}},
    )
    assert len(emitted) == 1 and "peer-x" in emitted[0]


def test_a_purged_row_blind_carry_holds_until_the_ttl_then_reaches_gone_over_real_ticks() -> None:
    ttl = watch._GONE_TOMBSTONE_TTL_SECONDS
    t0 = datetime(2026, 9, 1, 12, 5, 0, tzinfo=timezone.utc)
    prev = {"peer-a": False, "peer-b": False}
    notes = {k: {"name": k, "last_seen": 1.0} for k in prev}

    def tick(at, parked, notes):
        return _local_poll(parked, [], prev_names=notes, now=at)

    (parked, _d, notes, _io), emitted = tick(t0, prev, notes)
    assert emitted == [] and set(prev) <= set(parked)
    (parked, _d, notes, _io), emitted = tick(t0 + timedelta(seconds=ttl - 60), parked, notes)
    assert emitted == [] and set(prev) <= set(parked)
    (parked, _d, notes, _io), emitted = tick(t0 + timedelta(seconds=ttl + 60), parked, notes)
    assert emitted == [] and all(notes[k]["absent_ticks"] == 1 for k in prev)
    (parked, _d, notes, _io), emitted = tick(t0 + timedelta(seconds=ttl + 120), parked, notes)
    assert len(emitted) == 2 and all(line.startswith("GONE") for line in emitted)
    assert not set(prev) & set(parked)


def test_a_sole_prior_local_key_with_a_dead_pid_emits_gone_at_once() -> None:
    (_p, _d, _n, _io), emitted = _local_poll(
        {"peer-x": False}, [], prev_names={"peer-x": {"name": "x", "last_seen": 1.0}}, registry={"peer-x": 4001}
    )
    assert len(emitted) == 1 and emitted[0].startswith("GONE") and "peer-x" in emitted[0]


def test_a_sole_prior_local_key_with_a_live_pid_stays_silent_on_its_first_absent_tick() -> None:
    (_p, _d, _n, _io), emitted = _local_poll(
        {"peer-x": False}, [], prev_names={"peer-x": {"name": "x", "last_seen": 1.0}}, registry={"peer-x": 4001}, alive={4001}
    )
    assert emitted == []


def test_a_blind_read_carries_a_live_key_and_reports_the_key_whose_pid_is_dead() -> None:
    (parked, _d, _n, _io), emitted = _local_poll(
        {"peer-dead": False, "peer-live": False},
        [_agent("fresh-1")],
        prev_names={k: {"name": k, "last_seen": 1.0} for k in ("peer-dead", "peer-live")},
        registry={"peer-dead": 4001, "peer-live": 4002},
        alive={4002},
    )
    assert len(emitted) == 1 and "peer-dead" in emitted[0]
    assert parked["peer-live"] is False and "peer-dead" not in parked


def test_a_blind_carry_with_no_registry_rows_ages_out_and_reports_gone() -> None:
    old = 1.0
    prev = {"peer-a": False, "peer-b": False}
    names = {k: {"name": k, "last_seen": old, "carry_since": old} for k in prev}
    (parked, _d, notes, _io), emitted = _local_poll(prev, [_agent("fresh-1")], prev_names=names)
    assert emitted == []
    assert all(k in parked and notes[k]["absent_ticks"] == 1 for k in prev)
    (parked2, _d, _n, _io), emitted2 = _local_poll(parked, [_agent("fresh-1")], prev_names=notes)
    assert len(emitted2) == 2 and all(line.startswith("GONE") for line in emitted2)
    assert "peer-a" not in parked2 and "peer-b" not in parked2


def test_a_fresh_blind_carry_stamps_carry_since_and_holds() -> None:
    prev = {"peer-a": False, "peer-b": False}
    (parked, _d, notes, _io), emitted = _local_poll(
        prev, [_agent("fresh-1")], prev_names={k: {"name": k, "last_seen": 1.0} for k in prev}
    )
    assert emitted == [] and set(prev) <= set(parked)
    assert isinstance(notes["peer-a"]["carry_since"], float)


def test_a_prior_key_whose_note_names_a_transport_face_leaves_the_map_without_a_gone_line() -> None:
    (parked, _d, notes, _io), emitted = _local_poll(
        {"peer-1": False, "odd-id": False},
        [_agent("peer-1")],
        prev_names={"odd-id": {"name": "unimatrix-transport-x-on-y", "last_seen": 1.0, "absent_ticks": 1}},
    )
    assert emitted == []
    assert "odd-id" not in parked and "odd-id" not in notes


def test_tick_once_publishes_this_boxs_snapshot_with_an_ended_key(tmp_path: Path) -> None:
    group_em_dir = tmp_path / "group-em"
    with mock.patch.object(watch.box_registry, "_group_em_dir", return_value=group_em_dir), mock.patch.object(
        watch.box_registry, "local_box_id", return_value=_LOCAL
    ), mock.patch.object(watch.remote_roster, "publish_due", _REAL_PUBLISH_DUE), mock.patch.object(
        watch.read_pass, "box_wide_sessions", _REAL_BOX_WIDE_SESSIONS
    ), mock.patch(
        "coordinator_core.session.peer_roster.build_roster", return_value=[]
    ):
        assert _parked_once(tmp_path, {}, candidate=False, emitted=[]) == 0
    written = json.loads((group_em_dir / "remote-roster" / f"{_LOCAL}.json").read_text(encoding="utf-8"))
    assert "ended" in written


@dataclasses.dataclass
class _BoxRow:
    session_id: str
    name: str
    cwd: str
    status: str = "idle"


def test_tick_once_builds_the_box_roster_once_per_tick_for_both_publish_and_poll(tmp_path: Path) -> None:
    group_em_dir = tmp_path / "group-em"
    builds: list = []
    seen: list = []
    rows = [_BoxRow("s-in", "in-repo", str(tmp_path)), _BoxRow("s-out", "elsewhere", "/some/other/repo")]
    real_live_peers = watch.read_pass.live_peers

    def spy(*args, **kwargs):
        seen.append(kwargs.get("sessions"))
        return real_live_peers(*args, **kwargs)

    with mock.patch.object(watch.box_registry, "_group_em_dir", return_value=group_em_dir), mock.patch.object(
        watch.box_registry, "local_box_id", return_value=_LOCAL
    ), mock.patch.object(watch.read_pass.box_registry, "local_box_id", return_value=_LOCAL), mock.patch.object(
        watch.remote_roster, "publish_due", _REAL_PUBLISH_DUE
    ), mock.patch.object(
        watch.read_pass, "box_wide_sessions", _REAL_BOX_WIDE_SESSIONS
    ), mock.patch(
        "coordinator_core.session.peer_roster.build_roster",
        side_effect=lambda *a, **k: builds.append(k) or rows,
    ), mock.patch.object(
        watch.read_pass, "live_peers", spy
    ), mock.patch.object(
        watch.read_pass, "fetch_live_agents", side_effect=AssertionError("poll rebuilt the roster")
    ), mock.patch.object(
        watch, "_classify_all", side_effect=lambda repo, agents, **k: {a["sessionId"]: {"candidate": False} for a in agents}
    ):
        for _ in range(2):
            assert watch.tick_once(str(tmp_path), "caller", stream=io.StringIO()) == 0
    assert len(builds) == 2 and all(b.get("box_wide") is True and not b.get("repo_root") for b in builds)
    assert all(isinstance(s, list) and len(s) == 2 for s in seen) and len(seen) == 2
    published = json.loads((group_em_dir / "remote-roster" / f"{_LOCAL}.json").read_text(encoding="utf-8"))
    assert {s["session_id"] for s in published["sessions"]} == {"s-in", "s-out"}


def test_watch_key_folds_a_peer_key_naming_the_local_box_to_the_bare_session_id() -> None:
    peer = {"sessionId": "s1", "box_id": "alias", "peerKey": f"{_LOCAL}:s1"}
    assert watch._watch_key(peer, _LOCAL) == "s1"
    assert watch._watch_key({**peer, "peerKey": "boxB:s1"}, _LOCAL) == "boxB:s1"


def _write_claude_start(root: Path, session_id: str, entrypoint: str) -> None:
    project = root / "projects" / "-proj"
    project.mkdir(parents=True, exist_ok=True)
    line = {"type": "attachment", "uuid": "u1", "timestamp": "2026-12-03T10:00:00Z", "cwd": "/x", "entrypoint": entrypoint}
    (project / f"{session_id}.jsonl").write_text(json.dumps(line) + "\n", encoding="utf-8")


@pytest.fixture
def _transcript_roots(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    watch.read_pass._HEADLESS_VERDICTS.clear()
    yield tmp_path / "claude"
    watch.read_pass._HEADLESS_VERDICTS.clear()


def test_worker_roster_e2e(_transcript_roots) -> None:
    """A headless worker carried in prior state, bearing a live EM's name, departs: no GONE names it or the EM (in-process `poll_once`, the tick `group-em-watch.py` wraps)."""
    _write_claude_start(_transcript_roots, "worker-w", "sdk-cli")
    _write_claude_start(_transcript_roots, "em-e", "cli")
    (_p, _d, notes, _io), emitted = _gone_poll(
        prev_parked={"worker-w": False, "em-e": False},
        agents=[_agent("em-e", name="example-game-workbench-repo-92")],
        prev_names={
            "worker-w": {"name": "example-game-workbench-repo-92", "last_seen": 1.0, "absent_ticks": 1},
            "em-e": {"name": "example-game-workbench-repo-92", "last_seen": 1.0},
        },
    )
    assert emitted == []
    assert "worker-w" not in notes

    (_p, _d, _n, _io), emitted = _gone_poll(
        prev_parked={"em-e": False},
        agents=[],
        prev_names={"em-e": {"name": "example-game-workbench-repo-92", "last_seen": 1.0, "absent_ticks": 1}},
    )
    assert len(emitted) == 1 and "example-game-workbench-repo-92 [em-e]" in emitted[0]


def test_roster_drops_a_headless_worker_row(_transcript_roots) -> None:
    _write_claude_start(_transcript_roots, "worker-w", "sdk-cli")
    _write_claude_start(_transcript_roots, "em-e", "cli")
    (parked, _d, notes, _io), emitted = _gone_poll(
        prev_parked={}, agents=[_agent("worker-w", name="n"), _agent("em-e", name="n2")]
    )
    assert set(parked) == {"em-e"} and set(notes) == {"em-e"}


def test_unresolvable_local_key_without_a_worker_marker_still_emits_gone(_transcript_roots) -> None:
    (_p, _d, _n, _io), emitted = _gone_poll(
        prev_parked={"no-transcript": False},
        agents=[],
        prev_names={"no-transcript": {"name": "em", "last_seen": 1.0, "absent_ticks": 1}},
    )
    assert len(emitted) == 1


@pytest.mark.parametrize("marker", [{"role": "worker_leg"}, {"parentSessionId": "p-1"}])
def test_unresolvable_local_key_with_a_worker_marker_emits_no_gone(_transcript_roots, marker) -> None:
    (_p, _d, _n, _io), emitted = _gone_poll(
        prev_parked={"no-transcript": False},
        agents=[],
        prev_names={"no-transcript": {"name": "w", "last_seen": 1.0, "absent_ticks": 1, **marker}},
    )
    assert emitted == []


def test_gone_line_omits_a_name_a_live_session_still_bears(_transcript_roots) -> None:
    (_p, _d, _n, _io), emitted = _gone_poll(
        prev_parked={"gone-1": False, "em-e": False},
        agents=[_agent("em-e", name="shared-name")],
        prev_names={"gone-1": {"name": "shared-name", "last_seen": 1.0, "absent_ticks": 1}},
    )
    assert len(emitted) == 1
    assert emitted[0].startswith("GONE session=gone-1 ") and "shared-name" not in emitted[0]


def _watch_one(agents, prev_parked, prev_names=None):
    emitted: list[str] = []
    with mock.patch.object(watch.read_pass, "fetch_live_agents", return_value=agents), mock.patch.object(
        watch.read_pass, "classify_peer", return_value={"candidate": True, "reason": "turn-ended"}
    ), mock.patch.object(watch, "_cooldown_active", return_value=False), mock.patch.object(
        watch, "_stamped_age_seconds", return_value=42.0
    ), mock.patch.object(watch, "_transcript_idle_seconds", return_value=None), mock.patch.object(
        watch.obligations, "for_peer", return_value=None
    ):
        watch.poll_once(
            REPO_ROOT, "caller-1", prev_parked=prev_parked, prev_names=prev_names,
            now=datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc), emit=emitted.append,
        )
    return emitted


@pytest.mark.parametrize("role", [None, "worker", "worker_leg", "subagent", "reviewer", "unknown"])
def test_a_non_em_peer_raises_no_parked_event(role) -> None:
    row = {"sessionId": "judge-1", "status": "idle", "cwd": REPO_ROOT, "name": "judge-cwd-21"}
    if role:
        row["role"] = role
    assert _watch_one([row], {"judge-1": False}) == []


def test_an_em_peer_still_raises_parked() -> None:
    assert any(line.startswith("PARKED") for line in _watch_one([_agent("em-1")], {"em-1": False}))


@pytest.mark.parametrize("role", ["worker", "unknown", "subagent"])
def test_a_non_em_peer_departing_raises_no_gone(role) -> None:
    note = {"name": "judge", "last_seen": 1.0, "absent_ticks": 1}
    if role:
        note["role"] = role
    lines = _watch_one([_agent("peer-1")], {"peer-1": False, "judge-1": False}, {"judge-1": note})
    assert not any("judge-1" in line for line in lines)


def test_an_em_peer_departing_still_raises_gone() -> None:
    note = {"name": "em", "last_seen": 1.0, "absent_ticks": 1, "role": "em"}
    lines = _watch_one([_agent("peer-1")], {"peer-1": False, "em-9": False}, {"em-9": note})
    assert any(line.startswith("GONE") and "em-9" in line for line in lines)


# ---------------------------------------------------------------------------
# PROCESS-LOAD
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class _FakeCommand:
    processes: int | None
    timeout_s: float = 120.0


class _FakeProcessLoad:
    """A settings home, a budget of 2 processes per unit and a scripted `process_load.check`."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from coordinator_core.benchmarks import process_load, process_load_workload

        self.units = list(process_load_workload.CHEAP_UNITS)
        self.calls: list[str] = []
        self.processes = 2
        self.process_s = 0.1
        self.reason: str | None = None
        self.budget = {"windows": {"units": {n: 2 for n in self.units}}}
        self.state = tmp_path / "home" / "group-em" / "process-load.json"
        monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
        monkeypatch.setattr(watch, "_process_load_state_path", lambda: str(self.state))
        monkeypatch.setattr(watch, "_process_load_is_windows", lambda: True)
        monkeypatch.setattr(process_load, "load_budget", lambda: self.budget)
        monkeypatch.setattr(process_load, "check", self.check)
        #: A unit's commands, each the process count it starts; `command_s` is each one's cost.
        self.commands: dict[str, list[int]] = {}
        self.command_s = 0.0
        monkeypatch.setattr(process_load_workload, "units", self.build)

    @contextlib.contextmanager
    def build(self, names, isolated=False):
        from coordinator_core.benchmarks import process_load_workload as workload

        assert isolated

        yield [
            workload.Unit(n, tuple(_FakeCommand(c) for c in self.commands.get(n, [None]))) for n in names
        ]

    def check(self, names=None, units_from=None, **_kw) -> dict:
        (unit,) = names
        self.calls.append(unit)
        processes, process_s = self.processes, self.process_s
        if units_from is not None:
            with units_from((unit,)) as (built,):
                if unit in self.commands:
                    processes = sum(c.processes for c in built.commands)
                    process_s = self.command_s * len(built.commands)
        if self.reason:
            return {"verdict": "unmeasured", "red": [], "units": {}, "reason": self.reason, "process_s": 0.0}
        over = processes > self.budget["windows"]["units"][unit]
        return {
            "verdict": "red" if over else "green",
            "red": [unit] if over else [],
            "units": {unit: {"processes": processes, "cpu_s": 0.0}},
            "process_s": process_s,
        }

    def hours(self, count: int, start: int = 0) -> list[str]:
        lines: list[str] = []
        for hour in range(start, start + count):
            watch._process_load_tick(lines.append, 1000.0 + 3600.0 * hour)
        return lines


def _run_watch_form(form: str, root: Path) -> list[str]:
    stream = io.StringIO()
    with mock.patch.object(watch, "poll_once", return_value=({}, [], {}, 0)):
        if form == "once":
            watch.tick_once(str(root), caller_session_id="c", stream=stream)
        else:
            with mock.patch.object(watch, "_measure_snapshot_ms", return_value=(1.0, [])):
                watch.main(str(root), caller_session_id="c", stream=stream, sleep_fn=lambda _s: None, max_iterations=1)
    return [line for line in stream.getvalue().splitlines() if line.startswith("PROCESS-LOAD")]


@pytest.mark.parametrize("form", ["once", "held"])
def test_both_watch_forms_check_once_an_hour_across_two_repo_roots(
    form: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _FakeProcessLoad(tmp_path, monkeypatch)
    fake.processes = 3
    roots = [tmp_path / "a", tmp_path / "b"]
    for root in roots:
        root.mkdir()
    lines = [line for root in roots for line in _run_watch_form(form, root)]
    assert lines == [f"PROCESS-LOAD RED {fake.units[0]} processes=3 budget=2"]
    assert fake.calls == [fake.units[0]]


def test_process_load_red_fires_once_per_green_to_red_transition_of_each_unit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _FakeProcessLoad(tmp_path, monkeypatch)
    n = len(fake.units)
    assert fake.hours(n) == []
    assert fake.calls == fake.units
    fake.processes = 3
    assert len(fake.hours(n, n)) == n
    assert fake.hours(n, 2 * n) == []
    fake.processes = 2
    assert fake.hours(n, 3 * n) == []
    fake.processes = 3
    assert len(fake.hours(n, 4 * n)) == n


def test_process_load_unmeasured_fires_once_per_transition_into_unmeasured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.benchmarks import process_load_workload

    # The second transition needs a unit not read before it.
    monkeypatch.setattr(process_load_workload, "CHEAP_UNITS", process_load_workload.UNIT_NAMES[:6])
    fake = _FakeProcessLoad(tmp_path, monkeypatch)
    fake.reason = "missing statusLine"
    assert fake.hours(3) == ["PROCESS-LOAD UNMEASURED missing statusLine"]
    fake.reason = None
    assert fake.hours(1, 3) == []
    fake.reason = "missing statusLine"
    assert fake.hours(2, 4) == ["PROCESS-LOAD UNMEASURED missing statusLine"]


def test_process_load_one_unit_that_stays_unmeasured_is_reported_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.benchmarks import process_load

    fake = _FakeProcessLoad(tmp_path, monkeypatch)

    def check(names=None, **_kw) -> dict:
        fake.reason = "missing statusLine" if names == [fake.units[0]] else None
        return fake.check(names=names)

    monkeypatch.setattr(process_load, "check", check)
    assert fake.hours(3 * len(fake.units)) == ["PROCESS-LOAD UNMEASURED missing statusLine"]


def test_process_load_state_that_is_not_an_object_is_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _FakeProcessLoad(tmp_path, monkeypatch)
    fake.state.parent.mkdir(parents=True)
    fake.state.write_text("[]", encoding="utf-8")
    fake.hours(1)
    assert fake.calls == [fake.units[0]]


def test_process_load_keeps_a_slow_single_command_unit_and_reads_it_daily(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _FakeProcessLoad(tmp_path, monkeypatch)
    unit = fake.units[0]
    fake.commands[unit] = [2]
    fake.command_s = 0.9
    n = len(fake.units)
    assert fake.hours(2 * n) == []
    assert fake.calls.count(unit) == 2
    fake.commands[unit] = [3]
    assert fake.hours(30, 2 * n) == [f"PROCESS-LOAD RED {unit} processes=3 budget=2"]
    assert fake.calls.count(unit) == 3


def test_process_load_one_over_bar_reading_alone_changes_no_cadence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _FakeProcessLoad(tmp_path, monkeypatch)
    fake.process_s = 0.9
    n = len(fake.units)
    assert fake.hours(n) == []
    fake.process_s = 0.1
    assert fake.hours(2 * n, n) == []
    assert fake.calls == fake.units * 3


def test_process_load_reads_a_unit_one_command_per_tick_again_after_a_budget_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _FakeProcessLoad(tmp_path, monkeypatch)
    unit = fake.units[0]
    fake.commands[unit] = [1, 1, 0]
    check, sizes = fake.check, []

    def sized(names=None, units_from=None, **kw) -> dict:
        if names == [unit]:
            with units_from((unit,)) as (built,):
                sizes.append(len(built.commands))
        return check(names=names, units_from=units_from, **kw)

    from coordinator_core.benchmarks import process_load

    monkeypatch.setattr(process_load, "check", sized)
    n = len(fake.units)
    assert fake.hours(n + 2) == []
    assert fake.calls == [unit] * 3 + fake.units[1:]
    assert sizes == [1, 1, 1]
    fake.budget = {"windows": {"units": {u: 1 for u in fake.units}}}
    fake.calls.clear()
    fake.hours(3, n + 2)
    assert sizes == [1] * 6 and len(fake.calls) == 3


def test_process_load_a_hang_limit_ends_inside_the_join(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.benchmarks import process_load

    fake = _FakeProcessLoad(tmp_path, monkeypatch)
    limits: list[float] = []

    def check(names=None, units_from=None, **kw) -> dict:
        with units_from(tuple(names)) as (built,):
            limits.extend(c.timeout_s for c in built.commands)
        return fake.check(names=names)

    monkeypatch.setattr(process_load, "check", check)
    fake.hours(1)
    assert limits and all(0 < limit < watch._PROCESS_LOAD_TIMEOUT_S for limit in limits)


@pytest.mark.skipif(os.name != "nt", reason="job objects are Windows only")
def test_process_load_a_hung_command_reports_the_cpu_it_spent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.benchmarks import process_load, process_load_workload as workload

    code = "import time\nwhile time.process_time()<0.3: pass\ntime.sleep(60)"
    command = workload.Command((sys.executable, "-c", code), str(tmp_path), dict(os.environ))

    @contextlib.contextmanager
    def units(_names, isolated=False):
        yield [workload.Unit("shell", (command,), False)]

    monkeypatch.setattr(workload, "units", units)
    monkeypatch.setattr(watch, "_PROCESS_LOAD_TIMEOUT_S", 5.0)
    out = watch._process_load_check(process_load, "shell", {"windows": {"units": {"shell": 9}}}, 0, [])
    assert out["units"]["shell"]["unmeasured"] == "TimeoutError"
    assert out["units"]["shell"]["cpu_s"] > 0.2
    assert 0.2 < out["process_s"] < 5.0


def test_process_load_slow_command_in_a_split_unit_goes_red_within_72_hours(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _FakeProcessLoad(tmp_path, monkeypatch)
    unit = fake.units[0]
    slow = {"cost": 0.9}
    fake.commands[unit] = [0, 1, 1]  # the slow command is first, not last
    check = fake.check

    def costed(names=None, units_from=None, **kw) -> dict:
        out = check(names=names, units_from=units_from, **kw)
        if names == [unit]:
            with units_from((unit,)) as (built,):
                out["process_s"] = slow["cost"] if built.commands[0].processes == 0 else 0.1
        return out

    from coordinator_core.benchmarks import process_load

    monkeypatch.setattr(process_load, "check", costed)
    assert fake.hours(72) == []
    fake.commands[unit] = [0, 2, 1]
    assert fake.hours(72, 72) == [f"PROCESS-LOAD RED {unit} processes=3 budget=2"]


def test_process_load_a_red_rerun_does_not_mark_a_unit_expensive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.benchmarks import process_load

    fake = _FakeProcessLoad(tmp_path, monkeypatch)
    check = fake.check
    monkeypatch.setattr(process_load, "check", lambda names=None, **kw: {**check(names=names), "runs": 2})
    fake.process_s = 0.8
    fake.hours(2 * len(fake.units))
    held = json.loads(fake.state.read_text(encoding="utf-8"))["units"]
    assert [u["hits"] for u in held.values()] == [[0]] * len(fake.units)


def test_process_load_repeats_unmeasured_daily_and_slows_the_failing_units(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _FakeProcessLoad(tmp_path, monkeypatch)
    fake.reason = "missing statusLine"
    n = len(fake.units)
    assert fake.hours(24) == ["PROCESS-LOAD UNMEASURED missing statusLine"]
    assert len(fake.calls) == 2 * n
    later = fake.hours(12, 24)
    assert {line.split()[2] for line in later} == set(fake.units)


def test_process_load_one_unmeasured_unit_is_repeated_among_measured_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.benchmarks import process_load

    fake = _FakeProcessLoad(tmp_path, monkeypatch)
    unit = fake.units[0]

    def check(names=None, **_kw) -> dict:
        fake.reason = "missing statusLine" if names == [unit] else None
        return fake.check(names=names)

    monkeypatch.setattr(process_load, "check", check)
    lines = fake.hours(72)
    assert lines[0] == "PROCESS-LOAD UNMEASURED missing statusLine"
    assert len(lines) >= 3 and all(unit in line for line in lines[1:])


def test_process_load_budget_override_moves_the_state_beside_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.benchmarks import process_load

    state_path = watch._process_load_state_path
    load = process_load.load_budget
    fake = _FakeProcessLoad(tmp_path, monkeypatch)
    budget = tmp_path / "budget.json"
    fake.budget = {"windows": {"units": {u: 1 for u in fake.units}}}  # what the scripted check judges
    budget.write_text(json.dumps(fake.budget), encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_PROCESS_LOAD_BUDGET", str(budget))
    monkeypatch.setattr(watch, "_process_load_state_path", state_path)
    monkeypatch.setattr(process_load, "load_budget", load)
    assert fake.hours(1) == [f"PROCESS-LOAD RED {fake.units[0]} processes=2 budget=1"]
    assert (tmp_path / "budget.json.state.json").is_file() and not fake.state.exists()


@pytest.mark.deliberate_wall_clock(reason="the check hangs; the call must not wait for it")
def test_process_load_claims_the_hour_before_the_check_and_returns_while_it_hangs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from coordinator_core.benchmarks import process_load

    fake = _FakeProcessLoad(tmp_path, monkeypatch)
    release = threading.Event()
    claimed: list[float] = []

    def hang(names=None, **_kw) -> dict:
        claimed.append(json.loads(fake.state.read_text(encoding="utf-8"))["checked_at"])
        release.wait(30)
        return {}

    monkeypatch.setattr(process_load, "check", hang)
    monkeypatch.setattr(watch, "_PROCESS_LOAD_TIMEOUT_S", 0.6)  # over the bar, as 30 s is
    started = time.monotonic()
    try:
        lines = fake.hours(1)
    finally:
        release.set()
    assert time.monotonic() - started < 10
    assert claimed == [1000.0]
    assert lines == [f"PROCESS-LOAD UNMEASURED {fake.units[0]} check timed out"]
    held = json.loads(fake.state.read_text(encoding="utf-8"))["units"]
    assert held[fake.units[0]]["hits"] == [1]  # a timed-out check counts as over the bar


def test_process_load_is_silent_and_writes_nothing_off_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _FakeProcessLoad(tmp_path, monkeypatch)
    monkeypatch.setattr(watch, "_process_load_is_windows", lambda: False)
    fake.processes = 3
    assert fake.hours(2) == []
    assert fake.calls == [] and not fake.state.exists()
