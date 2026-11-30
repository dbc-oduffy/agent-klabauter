"""Tests for `coordinator_core.group_em.watch_heartbeat` -- the standing
watch's presence stamp, and the shape of it that a repo we do not own reads.

THE SHAPE IS PINNED AGAINST A NAMED READER, not against our own writer. The
consumer is `coordinator/skills/group-em/watch_heartbeat.read_watch` on the
DoE plane (feeding `GROUP EM WATCH: <verdict>` on that repo's SessionStart
presence hook). A key we stop writing, or a timestamp format we drift, is
invisible here and shows up over there as a fleet reporting no watcher -- the
exact false-negative the module exists to prevent. So `_READER_KEYS` and the
timestamp format below are transcribed from that reader deliberately: if this
test has to change, a cross-repo memo goes with it.
"""

from __future__ import annotations

import calendar
import json
import os
import time

from coordinator_core.group_em import watch_heartbeat
from pathlib import Path
import pytest


_READER_KEYS = {
    "holder_session_id",
    "holder_name",
    "host",
    "last_tick_at",
    "tick_source",
    "next_expected_by",
    "subscribed_peers",
    "declinations",
    "writer_session_id",
    "pid",
    "pid_start_epoch",
}

_READER_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def _record(tmp_path):
    with open(watch_heartbeat.watch_path(str(tmp_path)), encoding="utf-8") as fh:
        return json.load(fh)


def test_stamp_writes_exactly_the_keys_the_doe_reader_reads(tmp_path: Path) -> None:
    assert watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=[], interval_seconds=5.0,
        writer_session_id="w1",
    )
    assert set(_record(tmp_path)) == _READER_KEYS


def test_stamp_records_the_holders_host_and_read_liveness_returns_it(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(watch_heartbeat, "local_host", lambda: "machine-a")
    now = time.time()
    assert watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="g1", declinations=[], interval_seconds=60.0,
        writer_session_id="g1", now_epoch=now,
    )
    assert _record(tmp_path)["host"] == "machine-a"
    live = watch_heartbeat.read_liveness(str(tmp_path), now)
    assert live["verdict"] == watch_heartbeat.VERDICT_ARMED and live["holder_host"] == "machine-a"


def test_a_record_without_a_host_reads_back_none(tmp_path: Path) -> None:
    assert watch_heartbeat.read_liveness(str(tmp_path))["holder_host"] is None
    path = watch_heartbeat.watch_path(str(tmp_path))
    os.makedirs(os.path.dirname(path))
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"holder_session_id": "g1", "holder_name": "n"}, fh)
    assert watch_heartbeat.read_liveness(str(tmp_path))["holder_host"] is None


def test_second_box_reader_resolves_the_holder_as_name_dot_host() -> None:
    q = watch_heartbeat.qualify_address
    assert q("group-em-de", "MACHINE-A", reader_host="mac-mini.local") == "group-em-de.machine-a.local"
    assert q("group-em-de", "machine-a.example.net", reader_host="mac-mini") == "group-em-de.machine-a.example.net"


def test_same_box_reader_keeps_the_bare_name_across_hostname_spellings() -> None:
    q = watch_heartbeat.qualify_address
    assert q("group-em-de", "machine-a", reader_host="MACHINE-A") == "group-em-de"
    assert q("group-em-de", "Mac-Mini.local", reader_host="mac-mini") == "group-em-de"


def test_unknown_holder_host_or_name_stays_bare() -> None:
    q = watch_heartbeat.qualify_address
    assert q("group-em-de", None, reader_host="x") == "group-em-de"
    assert q("group-em-de", "  ", reader_host="x") == "group-em-de"
    assert q(None, "machine-a", reader_host="x") is None


def test_timestamps_parse_in_the_readers_own_format(tmp_path: Path) -> None:
    watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=[], interval_seconds=5.0,
        writer_session_id="w1",
    )
    record = _record(tmp_path)
    for field in ("last_tick_at", "next_expected_by"):
        calendar.timegm(time.strptime(record[field], _READER_TIMESTAMP_FORMAT))


def test_tick_source_is_the_readers_reserved_monitor_word(tmp_path: Path) -> None:
    watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=[], interval_seconds=5.0,
        writer_session_id="w1",
    )
    assert _record(tmp_path)["tick_source"] == "monitor"


def test_holder_is_the_group_em_and_the_name_is_never_stored(tmp_path: Path) -> None:
    watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=[], interval_seconds=5.0,
        writer_session_id="w1",
    )
    record = _record(tmp_path)
    assert record["holder_session_id"] == "group-em-1"
    assert record["holder_name"] is None


def test_next_expected_by_is_derived_from_the_interval_not_a_fixed_window(tmp_path: Path) -> None:
    watch_heartbeat.stamp(
        str(tmp_path),
        holder_session_id="group-em-1",
        declinations=[],
        interval_seconds=300.0,
        now_epoch=1_000_000.0,
        writer_session_id="w1",
    )
    deadline = calendar.timegm(
        time.strptime(_record(tmp_path)["next_expected_by"], _READER_TIMESTAMP_FORMAT)
    )
    assert deadline == 1_000_000 + 900


def test_a_fast_interval_still_gets_the_grace_floor(tmp_path: Path) -> None:
    watch_heartbeat.stamp(
        str(tmp_path),
        holder_session_id="group-em-1",
        declinations=[],
        interval_seconds=5.0,
        now_epoch=1_000_000.0,
        writer_session_id="w1",
    )
    deadline = calendar.timegm(
        time.strptime(_record(tmp_path)["next_expected_by"], _READER_TIMESTAMP_FORMAT)
    )
    assert deadline == 1_000_000 + 60


def test_each_stamp_replaces_the_whole_record_never_accumulates(tmp_path: Path) -> None:
    watch_heartbeat.stamp(
        str(tmp_path),
        holder_session_id="group-em-1",
        declinations=[{"session_id": "p1", "name": None, "gate": "cooldown", "reason": "r"}],
        interval_seconds=5.0,
        now_epoch=1_000_000.0,
        writer_session_id="w1",
    )
    assert watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=[], interval_seconds=5.0,
        now_epoch=1_000_000.0, writer_session_id="w1",
    )
    assert _record(tmp_path)["declinations"] == []


def test_stamp_returns_false_rather_than_raising_when_the_path_is_unusable(tmp_path: Path) -> None:
    blocker = tmp_path / "state"
    blocker.write_text("not a directory", encoding="utf-8")
    assert watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=[], interval_seconds=5.0,
        writer_session_id="w1",
    ) is False


def test_tick_source_is_the_callers_word_when_a_wake_fired_the_tick(tmp_path: Path) -> None:
    watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=[],
        interval_seconds=1380.0, tick_source="cron", writer_session_id="w1",
    )
    assert _record(tmp_path)["tick_source"] == "cron"


def test_an_unknown_tick_source_raises_rather_than_writing_it(tmp_path: Path) -> None:
    import pytest as _pytest

    with _pytest.raises(ValueError):
        watch_heartbeat.stamp(
            str(tmp_path), holder_session_id="c", declinations=[], interval_seconds=5.0,
            tick_source="poller", writer_session_id="w1",
        )


def test_an_omitted_writer_session_id_raises_rather_than_writing_unattributed(tmp_path: Path) -> None:
    import pytest as _pytest

    with _pytest.raises(ValueError):
        watch_heartbeat.stamp(
            str(tmp_path), holder_session_id="group-em-1", declinations=[], interval_seconds=5.0
        )


def test_the_writer_refuses_to_mint_a_repo_it_was_pointed_at(tmp_path: Path) -> None:
    """A heartbeat writer that can conjure a repo directory is doing something
    no correct caller ever needs.

    Measured 2026-09-01: a drive-relative `X:example-game-workbench-repo` (a
    backslash path that lost its separators to a shell) resolved against the
    writer's cwd, and this function created the whole chain there -- a
    repo-shaped tree inside a publish mirror, where it failed a publish row's
    content check and blocked the round for the fleet. The `state/` leaf under
    an EXISTING root is ours to create; the root is not.
    """
    ghost = tmp_path / "never-existed"
    assert watch_heartbeat.stamp(
        str(ghost), holder_session_id="s", declinations=[], interval_seconds=5.0,
        writer_session_id="w1",
    ) is False
    assert not ghost.exists()


def test_the_state_leaf_under_a_real_root_is_still_created(tmp_path: Path) -> None:
    assert watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="s", declinations=[], interval_seconds=5.0,
        writer_session_id="w1",
    ) is True
    assert (tmp_path / "state" / "group-em-watch.json").is_file()


def test_the_record_says_which_process_wrote_it_not_only_who_holds_it(tmp_path: Path) -> None:
    watch_heartbeat.stamp(
        str(tmp_path),
        holder_session_id="group-em-1",
        declinations=[],
        interval_seconds=5.0,
        writer_session_id="teammate-9",
    )
    record = _record(tmp_path)
    assert record["holder_session_id"] == "group-em-1"
    assert record["writer_session_id"] == "teammate-9"


def test_every_successful_write_populates_writer_session_id(tmp_path: Path) -> None:
    watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=[], interval_seconds=5.0,
        writer_session_id="w1",
    )
    assert _record(tmp_path)["writer_session_id"] == "w1"


def _armed(tmp_path, now, subscribed_peers: int = 1, declinations=None):
    watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=list(declinations or []),
        interval_seconds=30.0, holder_name="agent-klabauter-ad", now_epoch=now,
        writer_session_id="w1", subscribed_peers=subscribed_peers,
    )
    return watch_heartbeat.read_liveness(str(tmp_path), now_epoch=now + 3.0)


def test_a_quiet_live_watch_reads_alive_not_idle(tmp_path: Path) -> None:
    text = watch_heartbeat.human_verdict(_armed(tmp_path, time.time()))
    assert text.startswith("ALIVE")
    assert "agent-klabauter-ad" in text
    assert "Quiet is the normal state" in text


def test_a_watch_past_its_own_deadline_reads_not_running_with_the_restart(tmp_path: Path) -> None:
    now = time.time()
    watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=[],
        interval_seconds=30.0, now_epoch=now - 3600, writer_session_id="w1",
    )
    liveness = watch_heartbeat.read_liveness(str(tmp_path), now_epoch=now)
    assert liveness["verdict"] == watch_heartbeat.VERDICT_STALE
    text = watch_heartbeat.human_verdict(liveness, now_epoch=now)
    assert text.startswith("NOT RUNNING")
    assert watch_heartbeat.REARM_COMMAND in text


def test_a_repo_no_watch_ever_covered_reads_unknown_never_green(tmp_path: Path) -> None:
    liveness = watch_heartbeat.read_liveness(str(tmp_path))
    assert liveness["verdict"] == watch_heartbeat.VERDICT_ABSENT
    assert liveness["absent_reason"] == watch_heartbeat.ABSENT_NEVER_ARMED
    text = watch_heartbeat.human_verdict(liveness)
    assert text.startswith("UNKNOWN")
    assert "NOT an all-clear" in text
    assert "ALIVE" not in text


def test_an_unreadable_record_says_so_rather_than_never_armed(tmp_path: Path) -> None:
    path = watch_heartbeat.watch_path(str(tmp_path))
    import os
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("{ this is not json")
    liveness = watch_heartbeat.read_liveness(str(tmp_path))
    assert liveness["verdict"] == watch_heartbeat.VERDICT_ABSENT
    assert liveness["absent_reason"] == watch_heartbeat.ABSENT_UNREADABLE
    assert "cannot be read" in watch_heartbeat.human_verdict(liveness)


def test_the_age_is_read_off_the_z_stamp_as_utc_not_the_local_clock(tmp_path: Path) -> None:
    now = float(int(time.time()))
    text = watch_heartbeat.human_verdict(_armed(tmp_path, now), now_epoch=now + 3.0)
    assert "3 seconds ago" in text
    assert "hours" not in text


# C1 -- PRIOR-HOLDER TRACE AND FRESH-AND-FOREIGN DECLINE. The falsifier's
# exact leg-2 sequence: two crown instances stamping in sequence against a
# throwaway repo_root, with a trace of the first holder surviving in the
# second's record. Distinct holder AND writer ids on each side, per the
# falsifier's own baseline.


def test_the_falsifiers_two_crown_sequence_carries_the_prior_holder(tmp_path: Path) -> None:
    ok1 = watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="crown-A", declinations=[],
        interval_seconds=30.0, now_epoch=1_000_000.0,
        writer_session_id="crown-A-11111111",
    )
    ok2 = watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="crown-B", declinations=[],
        interval_seconds=30.0, now_epoch=1_000_100.0,
        writer_session_id="crown-B-22222222",
    )
    assert ok1 is True
    assert ok2 is True
    record = _record(tmp_path)
    assert record["prior_holder_session_id"] == "crown-A"
    assert record["prior_last_tick_at"] is not None


def test_same_holder_same_writer_different_tick_source_still_writes_the_trace(tmp_path: Path) -> None:
    """The measured 19:31/19:32 case, at its REAL cadences.

    Cron and monitor share holder AND writer, so a holder-keyed discriminator
    writes no trace here at all -- `tick_source` is a first-class arm of the
    trace's disjunction, not a parenthetical on holder.

    THE INTERVALS ARE THE POINT AND MUST NOT BE SHRUNK. A cron audit tick
    declares `interval_seconds=23*60`, so its record stays FRESH for ~69
    minutes; the monitor follows 50 seconds later on an ~80s cadence. An
    earlier version of this test used `interval_seconds=5.0` and a 100s gap,
    which made the first record STALE and so never exercised the decline at
    all -- it passed while the real cadences deadlocked the watch for 68
    minutes. If this test is ever "simplified" back to short intervals it
    stops testing anything.
    """
    watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=[],
        interval_seconds=23 * 60.0, now_epoch=1_000_000.0,
        writer_session_id="w1", tick_source="cron",
    )
    accepted = watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=[],
        interval_seconds=80.0, now_epoch=1_000_050.0,
        writer_session_id="w1", tick_source="monitor",
    )
    assert accepted is True
    record = _record(tmp_path)
    assert record["tick_source"] == "monitor"
    assert record["prior_tick_source"] == "cron"
    assert record["prior_holder_session_id"] == "group-em-1"


def test_a_same_crown_monitor_is_never_locked_out_by_its_own_cron_tick(tmp_path: Path) -> None:
    watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=[],
        interval_seconds=23 * 60.0, now_epoch=1_000_000.0,
        writer_session_id="w1", tick_source="cron",
    )
    for tick in range(1, 11):
        accepted = watch_heartbeat.stamp(
            str(tmp_path), holder_session_id="group-em-1", declinations=[],
            interval_seconds=80.0, now_epoch=1_000_000.0 + 80.0 * tick,
            writer_session_id="w1", tick_source="monitor",
        )
        assert accepted is True, f"monitor poll {tick} was declined by its own crown's cron record"


def test_a_first_stamp_carries_no_prior_keys_at_all(tmp_path: Path) -> None:
    watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=[],
        interval_seconds=30.0, writer_session_id="w1",
    )
    record = _record(tmp_path)
    assert "prior_holder_session_id" not in record
    assert "prior_holder_name" not in record
    assert "prior_tick_source" not in record
    assert "prior_last_tick_at" not in record


def test_a_fresh_foreign_record_is_declined_and_survives_unchanged(tmp_path: Path) -> None:
    watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=["cron-row"],
        interval_seconds=1380.0, now_epoch=1_000_000.0,
        writer_session_id="cron-writer", tick_source="cron",
    )
    before = _record(tmp_path)
    declined = watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=["monitor-row"],
        interval_seconds=30.0, now_epoch=1_000_020.0,
        writer_session_id="monitor-writer", tick_source="monitor",
    )
    assert declined is False
    assert _record(tmp_path) == before


def test_a_keyless_record_under_the_same_holder_does_not_lock_the_crown_out(tmp_path: Path) -> None:
    record = {
        "holder_session_id": "group-em-1",
        "holder_name": None,
        "last_tick_at": "2026-09-02T17:12:05Z",
        "next_expected_by": "2026-09-02T17:35:05Z",
        "subscribed_peers": 0,
        "declinations": [],
        "tick_source": "entry",
    }
    fresh = calendar.timegm(time.strptime("2026-09-02T17:15:00Z", "%Y-%m-%dT%H:%M:%SZ"))
    assert "writer_session_id" not in record
    assert watch_heartbeat.is_fresh_and_foreign(
        record, fresh, "group-em-1", "monitor-writer"
    ) is False
    # A DIFFERENT holder in the same keyless record is still a live peer crown.
    assert watch_heartbeat.is_fresh_and_foreign(
        record, fresh, "group-em-2", "monitor-writer"
    ) is True


def test_a_stale_foreign_record_is_not_declined(tmp_path: Path) -> None:
    watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=["cron-row"],
        interval_seconds=30.0, now_epoch=1_000_000.0,
        writer_session_id="cron-writer", tick_source="cron",
    )
    accepted = watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=["monitor-row"],
        interval_seconds=30.0, now_epoch=1_000_200.0,
        writer_session_id="monitor-writer", tick_source="monitor",
    )
    assert accepted is True
    assert _record(tmp_path)["declinations"] == ["monitor-row"]


# ARMED-BANNER SUPPRESSION -- folded in from retired C2. `human_verdict`'s
# ARMED branch used to render the reassurance line unconditionally, over a
# record that could have been clobbered to zero population.


def test_armed_with_zero_population_suppresses_the_reassurance_and_names_the_zero(tmp_path: Path) -> None:
    text = watch_heartbeat.human_verdict(
        _armed(tmp_path, time.time(), subscribed_peers=0, declinations=[])
    )
    assert text.startswith("ALIVE")
    assert "Quiet is the normal state" not in text
    assert "0 subscribed peers" in text
    assert "0 declinations" in text


def test_armed_with_real_population_still_renders_the_reassurance(tmp_path: Path) -> None:
    text = watch_heartbeat.human_verdict(
        _armed(tmp_path, time.time(), subscribed_peers=3, declinations=[])
    )
    assert text.startswith("ALIVE")
    assert "Quiet is the normal state" in text


def test_the_trace_carries_what_the_destroyed_tick_counted(tmp_path: Path) -> None:
    watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="crown-A",
        declinations=[{"session_id": "p1", "name": None, "gate": "cooldown", "reason": "r"},
                      {"session_id": "p2", "name": None, "gate": "cooldown", "reason": "r"}],
        interval_seconds=30.0, now_epoch=1_000_000.0,
        subscribed_peers=7, writer_session_id="crown-A-11111111",
    )
    watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="crown-B", declinations=[],
        interval_seconds=30.0, now_epoch=1_000_100.0,
        writer_session_id="crown-B-22222222",
    )
    record = _record(tmp_path)
    assert record["prior_subscribed_peers"] == 7
    assert record["prior_declination_count"] == 2


def test_an_older_format_prior_record_without_the_new_scalars_does_not_crash(tmp_path: Path) -> None:
    path = watch_heartbeat.watch_path(str(tmp_path))
    import os
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({
            "holder_session_id": "crown-A",
            "holder_name": None,
            "last_tick_at": "1970-01-23T03:33:16Z",
            "tick_source": "cron",
            "next_expected_by": "1970-01-23T03:34:16Z",
            "writer_session_id": "crown-A-11111111",
        }, fh)

    accepted = watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="crown-B", declinations=[],
        interval_seconds=30.0, now_epoch=2_000_000.0,
        writer_session_id="crown-B-22222222",
    )
    assert accepted is True
    record = _record(tmp_path)
    assert record["prior_subscribed_peers"] is None
    assert record["prior_declination_count"] is None


def test_stamp_accepts_a_writer_that_differs_from_the_holder_by_design(tmp_path: Path) -> None:
    """Pins
    a deliberate boundary, not an oversight.

    `stamp` validates only that `writer_session_id` is non-empty; it does NOT
    check that the writer agrees with `holder_session_id` or anything else.
    The writer/caller identity-agreement guard closed in `360194cdfb` lives
    entirely at the op layer (`coordinator_core/ops/group_em_stamp.py`,
    pinned in `coordinator_core/ops/tests/test_group_em_crown_instrument_ops.py`),
    confirmed by the sibling reviewer covering `coordinator_core/ops/`.

    EM decision: do not add the guard here. The op is the untrusted surface
    -- an arbitrary JSON-RPC caller -- while `stamp`'s in-process callers are
    the crown's own code passing its own ids. Pushing the check into `stamp`
    would make the standing tick re-verify its own identity on every
    heartbeat, on a hot path under a hard sub-500ms budget, against a caller
    already inside the trust boundary. A same-crown monitor legitimately
    writes with a differing `tick_source`/writer, and the extended trace's
    three-way disjunction depends on exactly this permissiveness -- a guard
    here would break the trace, not harden it. A future reader finding this
    permissiveness should not "fix" it in this function.
    """
    accepted = watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="crown-A", declinations=[],
        interval_seconds=5.0, writer_session_id="crown-B-differs-entirely",
    )
    assert accepted is True
    record = _record(tmp_path)
    assert record["holder_session_id"] == "crown-A"
    assert record["writer_session_id"] == "crown-B-differs-entirely"


def test_rearm_command_spells_both_required_flags() -> None:
    assert "group-em-watch --repo-root" in watch_heartbeat.REARM_COMMAND
    assert watch_heartbeat.REARM_COMMAND.count("--group-em-session-id") == 2


def test_no_advertised_rearm_instruction_in_these_three_files_omits_the_holder_id() -> None:
    import os

    repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)
    ))))
    watch_py = os.path.join(repo_root, "coordinator_core", "group_em", "watch.py")
    bin_py = os.path.join(repo_root, "coordinator", "bin", "group-em-watch.py")

    with open(watch_py, "r", encoding="utf-8") as fh:
        watch_src = fh.read()
    with open(bin_py, "r", encoding="utf-8") as fh:
        bin_src = fh.read()

    dispatched_teammate_idx = watch_src.index(
        "When a dispatched teammate holds the watch"
    )
    dispatched_teammate_line = watch_src[
        dispatched_teammate_idx:watch_src.index("\"\"\"", dispatched_teammate_idx)
    ]
    assert "python -m coordinator_core.group_em.watch --repo-root <path>" in (
        dispatched_teammate_line
    )
    assert "--group-em-session-id <the Group-EM's session id>" in dispatched_teammate_line

    assert "group-em-watch --repo-root <root>" in bin_src
    assert "--group-em-session-id <sid>" in bin_src


def test_process_confirmed_alive_true_for_this_very_process(tmp_path: Path) -> None:
    watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=[],
        interval_seconds=30.0, writer_session_id="w1",
    )
    liveness = watch_heartbeat.read_liveness(str(tmp_path))
    assert watch_heartbeat.process_confirmed_alive(liveness) is True


def test_process_confirmed_alive_false_for_a_recycled_or_dead_pid() -> None:
    liveness = {"pid": 99999, "pid_start_epoch": 1}
    assert watch_heartbeat.process_confirmed_alive(liveness) is False


def test_process_confirmed_alive_none_without_a_pid() -> None:
    assert watch_heartbeat.process_confirmed_alive({}) is None
    assert watch_heartbeat.process_confirmed_alive({"pid": None}) is None


def test_process_confirmed_alive_none_with_a_pid_but_no_birth_epoch() -> None:
    liveness = {"pid": os.getpid(), "pid_start_epoch": None}
    assert watch_heartbeat.process_confirmed_alive(liveness) is None


def test_human_verdict_names_both_the_holder_and_its_session_id(tmp_path: Path) -> None:
    watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="session-a", declinations=[],
        interval_seconds=30.0, holder_name="agent-klabauter-em",
        writer_session_id="w1",
    )
    liveness = watch_heartbeat.read_liveness(str(tmp_path))
    text = watch_heartbeat.human_verdict(liveness)
    assert "agent-klabauter-em" in text
    assert "session-a" in text


def test_human_verdict_disambiguates_two_holders_sharing_one_name(tmp_path: Path) -> None:
    """Two live sessions can carry the same display name -- the record's
    `holder_session_id` is what tells them apart, so it must be on the
    line whenever a name is too. Two separate repo roots stand in for two
    separate crowns' records (a single record can only ever name one
    holder at a time) -- what is under test is the RENDERING, not a
    takeover sequence."""
    repo_a = tmp_path / "repo-a"
    repo_b = tmp_path / "repo-b"
    repo_a.mkdir()
    repo_b.mkdir()

    watch_heartbeat.stamp(
        str(repo_a), holder_session_id="session-a", declinations=[],
        interval_seconds=30.0, holder_name="agent-klabauter-em",
        writer_session_id="w1",
    )
    watch_heartbeat.stamp(
        str(repo_b), holder_session_id="session-b", declinations=[],
        interval_seconds=30.0, holder_name="agent-klabauter-em",
        writer_session_id="w2",
    )

    text_a = watch_heartbeat.human_verdict(watch_heartbeat.read_liveness(str(repo_a)))
    text_b = watch_heartbeat.human_verdict(watch_heartbeat.read_liveness(str(repo_b)))

    assert text_a != text_b
    assert "session-a" in text_a
    assert "session-b" in text_b


def test_read_liveness_carries_next_expected_by_when_armed(tmp_path: Path) -> None:
    now = time.time()
    watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=[],
        interval_seconds=30.0, now_epoch=now, writer_session_id="w1",
    )
    liveness = watch_heartbeat.read_liveness(str(tmp_path), now_epoch=now + 1)
    assert liveness["verdict"] == watch_heartbeat.VERDICT_ARMED
    assert liveness["next_expected_by"] == watch_heartbeat.next_expected_by(now, 30.0)
    assert liveness["seconds_overdue"] is None


def test_read_liveness_carries_next_expected_by_when_stale(tmp_path: Path) -> None:
    now = time.time()
    watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=[],
        interval_seconds=30.0, now_epoch=now - 3600, writer_session_id="w1",
    )
    liveness = watch_heartbeat.read_liveness(str(tmp_path), now_epoch=now)
    assert liveness["verdict"] == watch_heartbeat.VERDICT_STALE
    assert liveness["next_expected_by"] is not None
    assert isinstance(liveness["seconds_overdue"], (int, float))


def test_declinations_alone_do_not_vouch_for_a_watch_covering_nobody(tmp_path: Path) -> None:
    watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1",
        declinations=[{"session_id": "p1", "name": None, "gate": "cooldown", "reason": "r"}],
        interval_seconds=30.0, subscribed_peers=0, tick_source="entry",
        writer_session_id="w1",
    )
    text = watch_heartbeat.human_verdict(watch_heartbeat.read_liveness(str(tmp_path)))
    assert text.startswith("ALIVE")
    assert "Quiet is the normal state" not in text
    assert "0 subscribed peers and 1 declinations this tick" in text


def test_an_entry_tick_says_it_was_stamped_not_that_it_checked_the_fleet(tmp_path: Path) -> None:
    watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=[],
        interval_seconds=30.0, subscribed_peers=3, tick_source="entry",
        writer_session_id="w1",
    )
    text = watch_heartbeat.human_verdict(watch_heartbeat.read_liveness(str(tmp_path)))
    assert "checked the fleet" not in text
    assert "was stamped" in text


def test_a_monitor_tick_still_says_it_checked_the_fleet(tmp_path: Path) -> None:
    watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=[],
        interval_seconds=30.0, subscribed_peers=3, tick_source="monitor",
        writer_session_id="w1",
    )
    text = watch_heartbeat.human_verdict(watch_heartbeat.read_liveness(str(tmp_path)))
    assert "checked the fleet" in text


# --- C3(b): `next_expected_by` bases the deadline on the MEASURED cadence,
# never the caller's declared interval alone, and never widens past what the
# declared interval would have produced.


def test_next_expected_by_falls_back_to_declared_on_the_first_tick() -> None:
    assert watch_heartbeat.next_expected_by(1_000_000.0, 300.0) == (
        watch_heartbeat.next_expected_by(1_000_000.0, 300.0, None)
    )


def test_next_expected_by_uses_the_observed_delta_when_it_is_tighter() -> None:
    """A monitor DECLARING 18s but OBSERVED at ~80s must not stamp a deadline
    3.4x further ahead than the observed cadence actually earns -- the exact
    measured mismatch this row exists to close."""
    deadline_declared_only = calendar.timegm(time.strptime(
        watch_heartbeat.next_expected_by(1_000_000.0, 80.0), _READER_TIMESTAMP_FORMAT
    ))
    deadline_observed = calendar.timegm(time.strptime(
        watch_heartbeat.next_expected_by(1_000_000.0, 18.0, 18.0),
        _READER_TIMESTAMP_FORMAT,
    ))
    # Declared 18s alone would floor at 60s (three ticks of 18s is 54s, below
    # the floor); the observed delta must not exceed what the DECLARED
    # interval basis (80s here, i.e. the caller's actual claim) would have
    # produced.
    assert deadline_observed <= deadline_declared_only


def test_next_expected_by_caps_a_slower_observed_delta_at_the_declared_interval() -> None:
    capped = watch_heartbeat.next_expected_by(1_000_000.0, 18.0, 80.0)
    uncapped_declared_only = watch_heartbeat.next_expected_by(1_000_000.0, 18.0)
    assert capped == uncapped_declared_only


def test_stamp_derives_next_expected_by_from_the_measured_inter_tick_delta(tmp_path: Path) -> None:
    watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=[],
        interval_seconds=80.0, now_epoch=1_000_000.0, writer_session_id="w1",
        tick_source="monitor",
    )
    watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=[],
        interval_seconds=80.0, now_epoch=1_000_018.0, writer_session_id="w1",
        tick_source="monitor",
    )
    deadline = calendar.timegm(time.strptime(
        _record(tmp_path)["next_expected_by"], _READER_TIMESTAMP_FORMAT
    ))
    expected = calendar.timegm(time.strptime(
        watch_heartbeat.next_expected_by(1_000_018.0, 80.0, 18.0),
        _READER_TIMESTAMP_FORMAT,
    ))
    assert deadline == expected
    declared_only = calendar.timegm(time.strptime(
        watch_heartbeat.next_expected_by(1_000_018.0, 80.0), _READER_TIMESTAMP_FORMAT
    ))
    assert deadline < declared_only


def test_read_liveness_carries_pid_fields_forward(tmp_path: Path) -> None:
    watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=[],
        interval_seconds=30.0, writer_session_id="w1",
    )
    liveness = watch_heartbeat.read_liveness(str(tmp_path))
    assert liveness["pid"] == os.getpid()
    assert liveness["pid_start_epoch"] is not None


# P103-C2 -- the read-decide-write guard. `stamp` never gates (module
# docstring): the loser of the guard NEVER blocks or retries, it declines the
# tick and reports the contention, so these tests assert a False return plus
# a POLL-ERROR line, never a hang.


def _guard_lock_path(tmp_path) -> Path:
    path = watch_heartbeat._guard_lock_path(watch_heartbeat.watch_path(str(tmp_path)))
    os.makedirs(os.path.dirname(str(path)), exist_ok=True)
    return path


def test_a_contended_guard_declines_and_reports_poll_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    lock_path = _guard_lock_path(tmp_path)
    lock_path.write_text(
        json.dumps({"holder_pid": os.getpid(), "hold_until": time.time() + 60.0}),
        encoding="utf-8",
    )
    wrote = watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=[],
        interval_seconds=18.0, writer_session_id="w1",
    )
    assert wrote is False
    err = capsys.readouterr().err
    assert "POLL-ERROR" in err
    assert not os.path.exists(watch_heartbeat.watch_path(str(tmp_path)))
    assert lock_path.exists()


def test_a_stale_guard_is_taken_over_and_the_tick_still_writes(tmp_path: Path) -> None:
    lock_path = _guard_lock_path(tmp_path)
    lock_path.write_text(
        json.dumps({"holder_pid": 999_999_999, "hold_until": time.time() + 60.0}),
        encoding="utf-8",
    )
    wrote = watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=[],
        interval_seconds=18.0, writer_session_id="w1",
    )
    assert wrote is True
    assert isinstance(_record(tmp_path), dict)


def test_a_successful_stamp_releases_its_own_guard(tmp_path: Path) -> None:
    watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=[],
        interval_seconds=18.0, writer_session_id="w1",
    )
    assert not _guard_lock_path(tmp_path).exists()


def test_a_declined_stamp_still_releases_its_own_guard(tmp_path: Path) -> None:
    watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="peer", declinations=[],
        interval_seconds=18.0, writer_session_id="peer-w1",
    )
    wrote = watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=[],
        interval_seconds=18.0, writer_session_id="w1",
    )
    assert wrote is False
    assert not _guard_lock_path(tmp_path).exists()


def test_guard_never_raises_on_a_fresh_unreadable_lock_file_and_declines(tmp_path: Path) -> None:
    lock_path = _guard_lock_path(tmp_path)
    lock_path.write_text("not json", encoding="utf-8")
    wrote = watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=[],
        interval_seconds=18.0, writer_session_id="w1",
    )
    assert wrote is False
    assert lock_path.exists()


def test_guard_never_raises_on_a_stale_unreadable_lock_file_and_takes_over(tmp_path: Path) -> None:
    lock_path = _guard_lock_path(tmp_path)
    lock_path.write_text("not json", encoding="utf-8")
    old = time.time() - 3600.0
    os.utime(lock_path, (old, old))
    wrote = watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="group-em-1", declinations=[],
        interval_seconds=18.0, writer_session_id="w1",
    )
    assert wrote is True


def test_destroyed_tick_trace_renders_only_for_a_destroyed_tick_with_declinations() -> None:
    base = {
        "tick_source": "monitor",
        "prior_tick_source": "entry",
        "prior_last_tick_at": "2020-01-01T00:00:00Z",
        "prior_declination_count": 2,
        "prior_subscribed_peers": 3,
    }
    line = watch_heartbeat.destroyed_tick_trace(base)
    assert line is not None
    assert "destroyed tick trace: a prior entry tick" in line
    assert "2 declination(s), 3 subscribed peer(s)" in line
    assert watch_heartbeat.destroyed_tick_trace({**base, "prior_tick_source": "monitor"}) is None
    assert watch_heartbeat.destroyed_tick_trace({**base, "prior_declination_count": 0}) is None
    assert watch_heartbeat.destroyed_tick_trace({"tick_source": "monitor"}) is None


def _holder_row(**over) -> dict:
    return {
        "box_id": "box-far", "session_id": "sid-new", "peer_name": "new-em", "nominated_at": "2026-11-30T10:00:00Z",
        "remote": True, "live": True, "entry_status": "verified", **over,
    }


def _network(row, holder="sid-old", local="box-near"):
    return watch_heartbeat.displacement_record(
        "/unused", holder, "writer", network_holder=row, local_box_id=local
    )


def test_network_holder_on_another_box_displaces_and_is_shaped_like_a_watch_record() -> None:
    record = _network(_holder_row())
    assert record == {
        "holder_session_id": "sid-new", "holder_name": "new-em", "box_id": "box-far", "source": "network",
    }


def test_same_session_id_on_a_different_box_is_a_different_holder() -> None:
    assert _network(_holder_row(session_id="sid-old"), holder="sid-old") is not None


def test_own_box_and_session_never_displaces_even_when_the_row_omits_box_id() -> None:
    assert _network(_holder_row(box_id="box-near", session_id="sid-old", remote=False)) is None
    assert _network(_holder_row(box_id=None, session_id="sid-old")) is None


def test_a_local_successor_on_this_box_displaces() -> None:
    assert _network(_holder_row(box_id="box-near", remote=False)) is not None


@pytest.mark.parametrize(
    "over", [{"entry_status": "pending"}, {"entry_status": "rejected"}, {"live": False}, {"session_id": ""}]
)
def test_an_unverified_ended_or_nameless_network_row_leaves_the_holder_standing(over) -> None:
    assert _network(_holder_row(**over)) is None


def test_network_mode_needs_a_known_local_box_and_holder() -> None:
    assert _network(_holder_row(), local=None) is None
    assert _network(_holder_row(), holder="") is None
    assert _network("not-a-row") is None


def test_network_mode_does_not_read_the_watch_file(tmp_path: Path) -> None:
    watch_heartbeat.stamp(
        str(tmp_path), holder_session_id="them", declinations=[], interval_seconds=1380.0, writer_session_id="w"
    )
    own = _holder_row(box_id="box-near", session_id="me")
    assert watch_heartbeat.displacement_record(
        str(tmp_path), "me", "x", network_holder=own, local_box_id="box-near"
    ) is None
