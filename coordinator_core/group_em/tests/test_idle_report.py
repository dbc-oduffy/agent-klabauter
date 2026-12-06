"""Tests for `coordinator_core.group_em.idle_report` -- the fleet-watch oracle.

EVERY JUDGEMENT PINNED HERE WAS LEARNED IN THE FIELD, and each is cheap to undo
by accident. These are not shape tests: the max-timestamp clock, the skipped
unstamped records, the mtime divergence that never moves a verdict, the floor
and threshold boundaries, the refusal to guess a name, and the conjunction
`EXITED` requires are each a specific failure this instrument has already
produced once. A test here going red means the watcher is about to nudge a
corpse, skip a stalled peer, or report a suspended fleet as active.

The output shape is the CONSUMER'S contract (coordinator-content-repo
`coordinator/docs/wiki/fleet-watch-idle-report-contract.md`, read by
`coordinator/agents/fleet-watch.md`), so the field names and the verdict
vocabulary asserted here are transcribed from their side deliberately: if these
have to change, a cross-repo memo goes with the change.
"""

from __future__ import annotations

import json
import time

import pytest

from coordinator_core.group_em import idle_report
from pathlib import Path


pytestmark = pytest.mark.complete


def _record(minutes_ago, now, **extra):
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now - minutes_ago * 60)) + ".000Z"
    record = {"type": "assistant", "timestamp": stamp,
              "message": {"content": [{"type": "text", "text": "working"}]}}
    record.update(extra)
    return record


def _said(text, minutes_ago, now):
    return _record(minutes_ago, now, message={"content": [{"type": "text", "text": text}]})


def _write(projects_dir, session_id, records, mtime_minutes_ago=None, now=None):
    path = projects_dir / ("%s.jsonl" % session_id)
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    if mtime_minutes_ago is not None:
        stamp = now - mtime_minutes_ago * 60
        import os
        os.utime(path, (stamp, stamp))
    return path


@pytest.fixture
def now():
    return 1_800_000_000.0


@pytest.fixture
def projects_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "projects"
    directory.mkdir()
    return directory


_UNSET = object()


def _report(tmp_path, projects_dir, now, names=_UNSET, **kwargs):
    return idle_report.build_report(
        str(tmp_path / "repo"),
        now=now,
        projects_dir=str(projects_dir),
        names={} if names is _UNSET else names,
        **kwargs,
    )


def _live(names):
    rows = [{"sessionId": sid, "name": name, "cwd": None} for sid, name in names.items()]
    return lambda *a, **k: list(rows)


def _row(report, prefix):
    return next(row for row in report["peers"] if row["session"].startswith(prefix))


def test_content_clock_is_the_max_timestamp_not_the_last_line(tmp_path: Path, projects_dir, now) -> None:
    _write(projects_dir, "aaaa1111-x", [
        _record(120, now),
        _record(1, now),
        _record(90, now),
    ], mtime_minutes_ago=1, now=now)
    row = _row(_report(tmp_path, projects_dir, now, names={"aaaa1111-x": "p"}), "aaaa1111")
    assert row["content-age"] == pytest.approx(1.0, abs=0.1)
    assert row["verdict"] == idle_report.VERDICT_BETWEEN_TURNS


def test_records_without_a_timestamp_are_skipped_not_unreadable(tmp_path: Path, projects_dir, now) -> None:
    _write(projects_dir, "bbbb2222-x", [
        {"type": "last-prompt", "prompt": "go"},
        {"type": "ai-title", "title": "t"},
        {"type": "mode"},
        {"type": "permission-mode"},
        _record(2, now),
    ], mtime_minutes_ago=2, now=now)
    row = _row(_report(tmp_path, projects_dir, now, names={"bbbb2222-x": "p"}), "bbbb2222")
    assert row["verdict"] == idle_report.VERDICT_BETWEEN_TURNS
    assert row["reason"] is None
    assert row["content-age"] == pytest.approx(2.0, abs=0.1)


def test_a_file_with_no_parseable_clock_is_unknown_with_a_closed_reason_key(
    tmp_path: Path, projects_dir, now
) -> None:
    _write(projects_dir, "cccc3333-x", [{"type": "mode"}], mtime_minutes_ago=2, now=now)
    row = _row(_report(tmp_path, projects_dir, now, names={"cccc3333-x": "p"}), "cccc3333")
    assert row["verdict"] == idle_report.VERDICT_UNKNOWN
    assert row["reason"] == idle_report.REASON_CLOCK_UNPARSEABLE
    assert row["reason"] in idle_report.UNKNOWN_REASONS


def test_an_empty_transcript_is_unknown_no_records(tmp_path: Path, projects_dir, now) -> None:
    path = projects_dir / "dddd4444-x.jsonl"
    path.write_text("", encoding="utf-8")
    import os
    os.utime(path, (now - 120, now - 120))
    row = _row(_report(tmp_path, projects_dir, now, names={"dddd4444-x": "p"}), "dddd4444")
    assert (row["verdict"], row["reason"]) == (
        idle_report.VERDICT_UNKNOWN, idle_report.REASON_NO_RECORDS)


def test_mtime_divergence_is_flagged_without_changing_the_verdict(
    tmp_path: Path, projects_dir, now
) -> None:
    _write(projects_dir, "eeee5555-x", [_record(10, now)], mtime_minutes_ago=1, now=now)
    row = _row(_report(tmp_path, projects_dir, now, names={"eeee5555-x": "p"}), "eeee5555")
    assert row["verdict"] == idle_report.VERDICT_WATCH
    assert row["content-age"] == pytest.approx(10.0, abs=0.2)
    assert row["divergence"] == idle_report.DIVERGENCE_UNKNOWN
    assert row["divergence-minutes"] == pytest.approx(9.0, abs=0.3)


def test_a_single_invocation_never_labels_divergence_fixed_or_growing(
    tmp_path: Path, projects_dir, now
) -> None:
    _write(projects_dir, "ffff6666-x", [_record(40, now)], mtime_minutes_ago=1, now=now)
    row = _row(_report(tmp_path, projects_dir, now, names={"ffff6666-x": "p"}), "ffff6666")
    assert row["divergence"] not in (idle_report.DIVERGENCE_FIXED, idle_report.DIVERGENCE_GROWING)


def test_a_small_gap_is_no_divergence(tmp_path: Path, projects_dir, now) -> None:
    _write(projects_dir, "1111aaaa-x", [_record(10, now)], mtime_minutes_ago=9, now=now)
    row = _row(_report(tmp_path, projects_dir, now, names={"1111aaaa-x": "p"}), "1111aaaa")
    assert row["divergence"] == idle_report.DIVERGENCE_NONE


@pytest.mark.parametrize("age,expected", [
    (4.9, idle_report.VERDICT_BETWEEN_TURNS),
    (5.1, idle_report.VERDICT_WATCH),
    (29.9, idle_report.VERDICT_WATCH),
    (30.1, idle_report.VERDICT_ESCALATE),
])
def test_the_floor_and_threshold_are_applied_by_the_script(
    tmp_path: Path, projects_dir, now, age, expected
) -> None:
    _write(projects_dir, "2222bbbb-x", [_record(age, now)], mtime_minutes_ago=age, now=now)
    row = _row(_report(tmp_path, projects_dir, now, names={"2222bbbb-x": "p"}), "2222bbbb")
    assert row["verdict"] == expected


def test_a_transcript_off_the_live_roster_is_not_listed_at_all(tmp_path: Path, projects_dir, now) -> None:
    _write(projects_dir, "3333cccc-x", [_record(45, now)], mtime_minutes_ago=45, now=now)
    report = _report(tmp_path, projects_dir, now, names={"other": "p"})
    assert [row["session"] for row in report["peers"]] == ["other"]
    assert report["counts"]["exited"] == 0


def test_a_rostered_peer_with_no_transcript_is_unknown_never_exited(
    tmp_path: Path, projects_dir, now
) -> None:
    report = _report(tmp_path, projects_dir, now, names={"4444dddd-x": "p"})
    row = _row(report, "4444dddd")
    assert row["verdict"] == idle_report.VERDICT_UNKNOWN
    assert row["reason"] == idle_report.REASON_TRANSCRIPT_UNREADABLE
    assert row["mtime-age"] is None
    assert report["counts"]["exited"] == 0
    assert "n/a" in idle_report.render(report)


def test_an_unreadable_live_roster_fails_the_report_rather_than_reading_quiet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(*a, **k):
        raise RuntimeError("registry unreadable")

    monkeypatch.setattr(idle_report.read_pass, "live_peers", boom)
    assert idle_report._cli(["--repo-root", str(tmp_path)]) == 2
    assert "idle_report failed" in capsys.readouterr().err


def test_default_cli_lists_live_roster_peers_and_marks_unresolvable_ones_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, now
) -> None:
    """A live peer whose transcript sits outside `projects_dir_for` is listed; a stale
    jsonl with no registry row is not; a rostered peer with no transcript is unknown."""
    import os

    stale_dir = tmp_path / "home" / ".claude" / "projects" / "-repo"
    stale_dir.mkdir(parents=True)
    _write(stale_dir, "dead0000-x", [_record(45, now)], mtime_minutes_ago=45, now=now)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _write(elsewhere, "live1111-x", [_record(45, now)], mtime_minutes_ago=45, now=now)
    roster = [
        {"sessionId": "live1111-x", "name": "p1", "cwd": str(tmp_path / "wt")},
        {"sessionId": "gone2222-x", "name": "p2", "cwd": str(tmp_path / "wt")},
    ]
    monkeypatch.setattr(idle_report, "projects_dir_for", lambda *a, **k: str(stale_dir))
    monkeypatch.setattr(idle_report.read_pass, "live_peers", lambda *a, **k: roster)
    monkeypatch.setattr(
        idle_report.read_pass, "_transcript_path_for",
        lambda sid, cwd: os.path.join(str(elsewhere), "%s.jsonl" % sid))
    monkeypatch.setattr(idle_report, "time", type("T", (), {"time": staticmethod(lambda: now)}))
    captured = []
    monkeypatch.setattr("builtins.print", lambda *a, **k: captured.append(a[0]))
    assert idle_report._cli(["--repo-root", str(tmp_path), "--json"]) == 0
    rows = {r["session"]: r for r in json.loads(captured[0])["peers"]}
    assert set(rows) == {"live1111-x", "gone2222-x"}
    assert rows["live1111-x"]["verdict"] == idle_report.VERDICT_ESCALATE
    assert rows["gone2222-x"]["verdict"] == idle_report.VERDICT_UNKNOWN
    assert rows["gone2222-x"]["reason"] == idle_report.REASON_TRANSCRIPT_UNREADABLE


def test_a_rostered_peer_below_the_threshold_is_not_an_exit(tmp_path: Path, projects_dir, now) -> None:
    _write(projects_dir, "5555eeee-x", [_record(6, now)], mtime_minutes_ago=6, now=now)
    row = _row(_report(tmp_path, projects_dir, now, names={"5555eeee-x": "p"}), "5555eeee")
    assert row["verdict"] == idle_report.VERDICT_WATCH


def test_an_exited_row_dates_itself_and_carries_no_nudge_content(
    tmp_path: Path, projects_dir, now
) -> None:
    _write(projects_dir, "6666ffff-x", [
        _said("I'll now run the suite.", 45, now)
    ], mtime_minutes_ago=45, now=now)
    row = _row(_report(tmp_path, projects_dir, now, names={"6666ffff-x": "p"},
                       observed_exits=frozenset({"6666ffff-x"})), "6666ffff")
    assert row["verdict"] == idle_report.VERDICT_EXITED
    assert row["exited-since"].endswith("Z")
    assert row["last-said"] is None and row["named-next-move"] is None


def _nomination(monkeypatch, holder) -> None:
    from coordinator_core.group_em import nomination
    monkeypatch.setattr(nomination, "read_authoritative",
                        lambda *a, **k: None if holder is None else {"session_id": holder})


def test_a_group_em_that_no_longer_holds_the_nomination_is_moved(
    tmp_path: Path, projects_dir, now, monkeypatch: pytest.MonkeyPatch
) -> None:
    _nomination(monkeypatch, "somebody-else")
    report = _report(tmp_path, projects_dir, now, group_em_session_id="7777aaaa-x")
    assert report["group-em-moved"] is True
    assert report["verdict"] == idle_report.VERDICT_GROUP_EM_MOVED
    assert idle_report.VERDICT_GROUP_EM_MOVED in idle_report.render(report)
    assert report["peers"] == []


def test_a_group_em_still_holding_the_nomination_is_not_moved(
    tmp_path: Path, projects_dir, now, monkeypatch: pytest.MonkeyPatch
) -> None:
    _nomination(monkeypatch, "7777aaaa-x")
    report = _report(tmp_path, projects_dir, now, group_em_session_id="7777aaaa-x")
    assert report["group-em-moved"] is False and report["verdict"] is None


def test_a_missing_nomination_record_is_not_evidence_the_group_em_moved(
    tmp_path: Path, projects_dir, now, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stopping every tick on a missing file is the same false-tidy failure as
    reporting a live peer dead. GROUP-EM-MOVED needs positive evidence."""
    _nomination(monkeypatch, None)
    report = _report(tmp_path, projects_dir, now, group_em_session_id="7777aaaa-x")
    assert report["group-em-moved"] is False


def _liveness(monkeypatch, live, reason) -> None:
    from coordinator_core.group_em import nomination
    monkeypatch.setattr(
        nomination, "is_live",
        lambda record: nomination.LivenessResult(live, reason),
    )


def test_a_nominated_but_dead_holder_is_reported_dead(
    tmp_path: Path, projects_dir, now, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC6: the baseline probe, inverted. A holder still nominated (so
    `group_em_moved` says nothing) whose PROCESS IS CONFIRMED GONE reads dead.

    `pid_not_running` is the only reason that earns `live: False`. This test
    previously used `no_registry_record` and asserted dead -- it encoded the
    AC7 violation rather than catching it, and the falsifier went green on top
    of it. Registry absence gets its own test below, asserting the opposite.
    """
    _nomination(monkeypatch, "7777aaaa-x")
    _liveness(monkeypatch, False, "pid_not_running")
    report = _report(tmp_path, projects_dir, now, group_em_session_id="7777aaaa-x")
    assert report["group-em-moved"] is False
    assert report["holder-liveness"] == {"live": False, "reason": "pid_not_running"}


def test_registry_absence_is_unresolved_never_dead(
    tmp_path: Path, projects_dir, now, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC7: a holder absent from THIS box's registry is not dead.

    Registry absence is box-scoped -- a Group EM alive on another machine, or
    one whose messaging gate is off, is absent here and looks exactly like a
    corpse. `nomination`'s own docstring calls this "absence of registry
    evidence, not evidence of absence, on a fleet that is multi-machine", and
    `claim` refuses to supersede on it. `live` is therefore TRI-STATE and this
    case answers `None`, never `False`.
    """
    _nomination(monkeypatch, "7777aaaa-x")
    _liveness(monkeypatch, False, "no_registry_record")
    report = _report(tmp_path, projects_dir, now, group_em_session_id="7777aaaa-x")
    assert report["holder-liveness"] == {"live": None, "reason": "no_registry_record"}
    assert report["holder-liveness"]["live"] is not False


def test_confirmed_dead_holder_raises_the_suppression_basis_flag_and_renders(
    tmp_path: Path, projects_dir, now, monkeypatch: pytest.MonkeyPatch
) -> None:
    _nomination(monkeypatch, "7777aaaa-x")
    _liveness(monkeypatch, False, "pid_not_running")
    report = _report(tmp_path, projects_dir, now, group_em_session_id="7777aaaa-x")
    assert report["suppression-basis-unreliable"] is True
    rendered = idle_report.render(report)
    assert "HOLDER-NOT-LIVE" in rendered
    assert "decaying, not holding" in rendered


def test_unresolved_holder_never_raises_the_basis_flag(
    tmp_path: Path, projects_dir, now, monkeypatch: pytest.MonkeyPatch
) -> None:
    _nomination(monkeypatch, "7777aaaa-x")
    _liveness(monkeypatch, False, "no_registry_record")
    report = _report(tmp_path, projects_dir, now, group_em_session_id="7777aaaa-x")
    assert report["holder-liveness"]["live"] is None
    assert report["suppression-basis-unreliable"] is False
    assert "HOLDER-NOT-LIVE" not in idle_report.render(report)


def test_live_holder_never_raises_the_basis_flag(
    tmp_path: Path, projects_dir, now, monkeypatch: pytest.MonkeyPatch
) -> None:
    _nomination(monkeypatch, "7777aaaa-x")
    _liveness(monkeypatch, True, "live")
    report = _report(tmp_path, projects_dir, now, group_em_session_id="7777aaaa-x")
    assert report["suppression-basis-unreliable"] is False
    assert "HOLDER-NOT-LIVE" not in idle_report.render(report)


def test_a_nominated_live_holder_reports_live(tmp_path: Path, projects_dir, now, monkeypatch: pytest.MonkeyPatch) -> None:
    _nomination(monkeypatch, "7777aaaa-x")
    _liveness(monkeypatch, True, "live")
    report = _report(tmp_path, projects_dir, now, group_em_session_id="7777aaaa-x")
    assert report["holder-liveness"] == {"live": True, "reason": "live"}


def test_no_group_em_session_id_never_derives_holder_liveness(
    tmp_path: Path, projects_dir, now, monkeypatch: pytest.MonkeyPatch
) -> None:
    _nomination(monkeypatch, "7777aaaa-x")
    _liveness(monkeypatch, False, "no_registry_record")
    report = _report(tmp_path, projects_dir, now)
    assert report["holder-liveness"] is None


def test_an_unreadable_nomination_record_does_not_derive_holder_liveness(
    tmp_path: Path, projects_dir, now, monkeypatch: pytest.MonkeyPatch
) -> None:
    _nomination(monkeypatch, None)
    report = _report(tmp_path, projects_dir, now, group_em_session_id="7777aaaa-x")
    assert report["holder-liveness"] is None


def test_a_record_naming_a_different_holder_does_not_derive_holder_liveness(
    tmp_path: Path, projects_dir, now, monkeypatch: pytest.MonkeyPatch
) -> None:
    _nomination(monkeypatch, "somebody-else")
    report = _report(tmp_path, projects_dir, now, group_em_session_id="7777aaaa-x")
    assert report["group-em-moved"] is True
    assert report["holder-liveness"] is None


def test_is_live_is_called_with_the_record_never_a_bare_session_id(
    tmp_path: Path, projects_dir, now, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.group_em import nomination

    captured = {}

    def _fake_is_live(record):
        captured["record"] = record
        return nomination.LivenessResult(False, "pid_not_running")

    monkeypatch.setattr(nomination, "is_live", _fake_is_live)
    _nomination(monkeypatch, "7777aaaa-x")
    report = _report(tmp_path, projects_dir, now, group_em_session_id="7777aaaa-x")
    assert captured["record"] == {"session_id": "7777aaaa-x"}
    assert report["holder-liveness"] == {"live": False, "reason": "pid_not_running"}


def test_the_verdict_vocabulary_is_closed(tmp_path: Path, projects_dir, now) -> None:
    assert {
        idle_report.VERDICT_BETWEEN_TURNS, idle_report.VERDICT_WATCH,
        idle_report.VERDICT_ESCALATE, idle_report.VERDICT_OUT_OF_WORK,
        idle_report.VERDICT_EXITED, idle_report.VERDICT_GROUP_EM_MOVED,
        idle_report.VERDICT_UNKNOWN,
    } == {
        "between-turns", "watch", "ESCALATE", "OUT-OF-WORK", "EXITED",
        "GROUP-EM-MOVED", "UNKNOWN",
    }


def test_the_registry_resolves_the_address_when_it_has_the_session(
    tmp_path: Path, projects_dir, now
) -> None:
    _write(projects_dir, "8888aaaa-x", [_record(40, now)], mtime_minutes_ago=40, now=now)
    row = _row(_report(tmp_path, projects_dir, now,
                       names={"8888aaaa-x": "agent-klabauter-a9"}), "8888aaaa")
    assert row["address"] == "agent-klabauter-a9 [8888aaaa]"
    assert row["report-to-group-em"] is False


def test_a_self_id_in_the_transcript_resolves_when_the_registry_cannot(
    tmp_path: Path, projects_dir, now
) -> None:
    _write(projects_dir, "9999aaaa-x", [
        _said("agent-klabauter-a9 [9999aaaa] is next up.", 40, now)
    ], mtime_minutes_ago=40, now=now)
    row = _row(_report(tmp_path, projects_dir, now, names={"9999aaaa-x": None}), "9999aaaa")
    assert row["address"] == "agent-klabauter-a9 [9999aaaa]"


def test_unaddressable_when_nothing_states_the_name(tmp_path: Path, projects_dir, now) -> None:
    _write(projects_dir, "aaaa9999-x", [_record(40, now)], mtime_minutes_ago=40, now=now)
    row = _row(_report(tmp_path, projects_dir, now, names={"aaaa9999-x": None}), "aaaa9999")
    assert row["address"] == idle_report.UNADDRESSABLE
    assert row["verdict"] == idle_report.VERDICT_ESCALATE
    assert row["nudge-shape"] == idle_report.SHAPE_HOLD
    assert row["report-to-group-em"] is True


def test_a_name_is_never_inferred_from_the_session_id_prefix(tmp_path: Path, projects_dir, now) -> None:
    _write(projects_dir, "bbbb9999-x", [
        _said("agent-klabauter-c7 [06b64587] is handling that.", 40, now)
    ], mtime_minutes_ago=40, now=now)
    row = _row(_report(tmp_path, projects_dir, now, names={"bbbb9999-x": None}), "bbbb9999")
    assert row["address"] == idle_report.UNADDRESSABLE


def test_push_needs_a_named_move_and_no_named_reason(tmp_path: Path, projects_dir, now) -> None:
    _write(projects_dir, "cccc9999-x", [
        _said("I'll now run the coverage sweep.", 40, now)
    ], mtime_minutes_ago=40, now=now)
    row = _row(_report(tmp_path, projects_dir, now,
                       names={"cccc9999-x": "agent-klabauter-a9"}), "cccc9999")
    assert row["nudge-shape"] == idle_report.SHAPE_PUSH
    assert row["named-next-move"]


def test_a_named_move_behind_a_named_reason_holds_rather_than_pushes(
    tmp_path: Path, projects_dir, now
) -> None:
    _write(projects_dir, "dddd9999-x", [
        _said("Next I'll merge, but I'm blocked on the PM's ruling.", 40, now)
    ], mtime_minutes_ago=40, now=now)
    row = _row(_report(tmp_path, projects_dir, now,
                       names={"dddd9999-x": "agent-klabauter-a9"}), "dddd9999")
    assert row["nudge-shape"] == idle_report.SHAPE_HOLD


def test_no_named_move_asks_which_it_is(tmp_path: Path, projects_dir, now) -> None:
    _write(projects_dir, "eeee9999-x", [
        _said("Done with the refactor.", 40, now)
    ], mtime_minutes_ago=40, now=now)
    row = _row(_report(tmp_path, projects_dir, now,
                       names={"eeee9999-x": "agent-klabauter-a9"}), "eeee9999")
    assert row["nudge-shape"] == idle_report.SHAPE_ASK


def test_a_non_matching_phrase_is_unresolved_not_none(tmp_path: Path, projects_dir, now) -> None:
    """coordinator-content-repo bc5b1ba18: a whitelist predicate can almost never emit
    `none` -- matching a phrase establishes presence, failing to match
    establishes nothing (the space of ways to name a next move is open). So
    every non-match renders `NEXT_MOVE_UNRESOLVED`, never `NEXT_MOVE_NONE`,
    and `nudge-shape` is unaffected (`push` already requires an affirmatively
    named move, so both `none` and `unresolved` yield `ask-which-it-is`)."""
    _write(projects_dir, "ffff9999-x", [
        _said("Done with the refactor.", 40, now)
    ], mtime_minutes_ago=40, now=now)
    row = _row(_report(tmp_path, projects_dir, now,
                       names={"ffff9999-x": "agent-klabauter-a9"}), "ffff9999")
    assert row["named-next-move"] == idle_report.NEXT_MOVE_UNRESOLVED
    assert row["named-next-move"] != idle_report.NEXT_MOVE_NONE
    assert row["nudge-shape"] == idle_report.SHAPE_ASK


def test_peer_blocked_wait_holds_not_asks(tmp_path: Path, projects_dir, now) -> None:
    """C3(a): `_NAMED_REASON`'s vocabulary was entirely PM-centric, so a session
    blocked on a PEER scored `named_reason=False` and `_nudge_shape` degraded it
    to `ask` instead of `hold`. This is the real 2026-09-01 sentence that missed
    every PM-shaped arm. A false negative here pushes a session that had
    correctly stopped -- the harm that does not undo."""
    _write(projects_dir, "9999aaaa-x", [
        _said(
            "Nothing pending on my side. The first end-to-end call is still "
            "the one thing neither of us can test until their half lands, "
            "and they'll ping when it has.",
            40, now,
        )
    ], mtime_minutes_ago=40, now=now)
    row = _row(_report(tmp_path, projects_dir, now,
                       names={"9999aaaa-x": "agent-klabauter-a9"}), "9999aaaa")
    assert row["nudge-shape"] == idle_report.SHAPE_HOLD


def test_present_participle_next_move_is_found(tmp_path: Path, projects_dir, now) -> None:
    """C3(b): `_NEXT_MOVE`'s six-alternative whitelist missed the two most
    ordinary phrasings. Verified 2026-09-01: "Checking the rule next" (the
    present-participle statement) matched nothing before this arm."""
    _write(projects_dir, "8888aaaa-x", [
        _said("Checking the rule next.", 40, now)
    ], mtime_minutes_ago=40, now=now)
    row = _row(_report(tmp_path, projects_dir, now,
                       names={"8888aaaa-x": "agent-klabauter-a9"}), "8888aaaa")
    assert row["named-next-move"]
    assert row["nudge-shape"] == idle_report.SHAPE_PUSH


def test_plain_modal_contraction_next_move_is_found(tmp_path: Path, projects_dir, now) -> None:
    _write(projects_dir, "7777aaaa-x", [
        _said("I'll check the rule.", 40, now)
    ], mtime_minutes_ago=40, now=now)
    row = _row(_report(tmp_path, projects_dir, now,
                       names={"7777aaaa-x": "agent-klabauter-a9"}), "7777aaaa")
    assert row["named-next-move"]
    assert row["nudge-shape"] == idle_report.SHAPE_PUSH


def test_a_relayed_peer_quote_is_not_the_relayers_next_move(tmp_path: Path, projects_dir, now) -> None:
    """Provenance: a blockquote or quoted span carrying a peer's next move is
    not the speaker's own."""
    _write(projects_dir, "5555aaaa-x", [
        _said('Peer reports: "I\'ll dispatch the wave now." Nothing else here.', 40, now)
    ], mtime_minutes_ago=40, now=now)
    row = _row(_report(tmp_path, projects_dir, now,
                       names={"5555aaaa-x": "agent-klabauter-a9"}), "5555aaaa")
    assert row["named-next-move"] == idle_report.NEXT_MOVE_UNRESOLVED


def test_own_voice_drops_blockquote_and_fence_keeps_own_sentence() -> None:
    text = "> I'll dispatch now\n```\nnext is X\n```\nI'll run the check."
    assert idle_report._own_voice(text) == "I'll run the check."


def test_last_said_is_capped_at_the_emitting_end(tmp_path: Path, projects_dir, now) -> None:
    _write(projects_dir, "ffff9999-x", [
        _said("x" * 5000, 40, now)
    ], mtime_minutes_ago=40, now=now)
    row = _row(_report(tmp_path, projects_dir, now,
                       names={"ffff9999-x": "agent-klabauter-a9"}), "ffff9999")
    assert len(row["last-said"]) == idle_report.LAST_SAID_CHARS


def test_a_completion_ceremony_is_out_of_work_and_assigned_not_nudged(
    tmp_path: Path, projects_dir, now
) -> None:
    """A session that has run out needs work from the Group-EM; no nudge fixes it.
    Collapsing this into ESCALATE loses the only distinction that changes who
    acts."""
    _write(projects_dir, "1212aaaa-x", [
        _record(40, now, message={"content": [{"type": "text", "text": "wrapping"}]},
                attributionSkill="coordinator:quick-wrap"),
    ], mtime_minutes_ago=40, now=now)
    row = _row(_report(tmp_path, projects_dir, now,
                       names={"1212aaaa-x": "agent-klabauter-a9"}), "1212aaaa")
    assert row["verdict"] == idle_report.VERDICT_OUT_OF_WORK
    assert row["nudge-shape"] == idle_report.SHAPE_ASSIGN


def test_merely_talking_about_the_ceremony_is_not_out_of_work(tmp_path: Path, projects_dir, now) -> None:
    _write(projects_dir, "1313aaaa-x", [
        _said("I should probably run workstream-complete soon.", 40, now)
    ], mtime_minutes_ago=40, now=now)
    row = _row(_report(tmp_path, projects_dir, now,
                       names={"1313aaaa-x": "agent-klabauter-a9"}), "1313aaaa")
    assert row["verdict"] == idle_report.VERDICT_ESCALATE


def test_the_group_em_is_excluded_from_its_own_roster(tmp_path: Path, projects_dir, now) -> None:
    group_em = "1414aaaa-bbbb-cccc"
    _write(projects_dir, group_em, [_record(40, now)], mtime_minutes_ago=40, now=now)
    _write(projects_dir, "1515aaaa-x", [_record(40, now)], mtime_minutes_ago=40, now=now)
    report = _report(tmp_path, projects_dir, now,
                     names={group_em: "group-em", "1515aaaa-x": "peer"},
                     group_em_session_id=group_em)
    assert [row["session"] for row in report["peers"]] == ["1515aaaa-x"]


def test_the_polling_caller_is_excluded_too(tmp_path: Path, projects_dir, now) -> None:
    _write(projects_dir, "1616aaaa-x", [_record(40, now)], mtime_minutes_ago=40, now=now)
    report = _report(tmp_path, projects_dir, now,
                     names={"1616aaaa-x": "p", "group-em-1": "Group-EM"},
                     group_em_session_id="group-em-1", caller_session_id="1616aaaa-x")
    assert report["peers"] == []


def test_peer_filters_to_one_session(tmp_path: Path, projects_dir, now) -> None:
    _write(projects_dir, "1717aaaa-x", [_record(40, now)], mtime_minutes_ago=40, now=now)
    _write(projects_dir, "1818aaaa-x", [_record(40, now)], mtime_minutes_ago=40, now=now)
    report = _report(tmp_path, projects_dir, now,
                     names={"1717aaaa-x": "p", "1818aaaa-x": "q"}, peer="1717")
    assert [row["session"] for row in report["peers"]] == ["1717aaaa-x"]


def test_the_summary_line_carries_every_parameter_the_report_used(
    tmp_path: Path, projects_dir, now
) -> None:
    line = idle_report.summary_line(
        _report(tmp_path, projects_dir, now, group_em_session_id="group-em-1"))
    for token in ("peers=", "escalate=", "out-of-work=", "exited=", "unknown=",
                  "floor=5m", "threshold=30m", "group-em=group-em-1", "as_of="):
        assert token in line


def test_the_summary_line_matches_the_amended_fixed_form_exactly(
    tmp_path: Path, projects_dir, now
) -> None:
    report = _report(tmp_path, projects_dir, now, group_em_session_id="group-em-1")
    line = idle_report.summary_line(report)
    assert line == (
        "peers=0 escalate=0 out-of-work=0 exited=0 unknown=0 "
        "floor=5m threshold=30m group-em=group-em-1 as_of=%s" % report["as_of"]
    )
    assert line.endswith("as_of=%s" % report["as_of"])
    assert "counts_struck_at" not in line
    assert "(" not in line


def test_the_report_dict_carries_the_instant_its_counts_were_struck(
    tmp_path: Path, projects_dir, now
) -> None:
    """C5 falsifier leg 1, `report_has_when`. The heartbeat's `last_tick_at`
    answers when the watcher ran, not when THIS report's `counts` block was
    taken -- `as_of` is `now`, spelled the way the falsifier's `_WHEN_TOKEN`
    actually matches (never `taken_at`). Coordinator-content-repo bc5b1ba18 amended the
    contract's `summary_line` format to append `as_of=<iso>` -- the same
    instant, re-derived from `report["as_of"]`, never a second clock.
    """
    report = _report(tmp_path, projects_dir, now, group_em_session_id="group-em-1")
    assert report["as_of"] == "2027-01-15T08:00:00Z"
    assert "as_of=%s" % report["as_of"] in idle_report.summary_line(report)


def test_an_empty_roster_is_a_legible_statement_not_an_absence(
    tmp_path: Path, projects_dir, now
) -> None:
    rendered = idle_report.render(_report(tmp_path, projects_dir, now))
    assert rendered.splitlines()[-1].startswith("peers=0 ")


def test_the_json_arm_carries_the_same_fields(tmp_path: Path, projects_dir, now, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(projects_dir, "1919aaaa-x", [_record(40, now)], mtime_minutes_ago=40, now=now)
    monkeypatch.setattr(idle_report, "projects_dir_for", lambda *a, **k: str(projects_dir))
    monkeypatch.setattr(idle_report.read_pass, "live_peers", _live({"1919aaaa-x": "peer-1"}))
    captured = []
    monkeypatch.setattr("builtins.print", lambda *a, **k: captured.append(a[0]))
    assert idle_report._cli(
        ["--repo-root", str(tmp_path), "--group-em-session-id", "group-em-1", "--json"]) == 0
    payload = json.loads(captured[0])
    row = payload["peers"][0]
    for field in ("session", "verdict", "content-age", "mtime-age", "divergence",
                  "answered-by-group-em", "nudge-shape", "address", "last-said",
                  "named-next-move", "report-to-group-em", "exited-since"):
        assert field in row


def test_between_turns_peers_are_counted_but_not_printed(tmp_path: Path, projects_dir, now) -> None:
    _write(projects_dir, "2020aaaa-x", [_record(1, now)], mtime_minutes_ago=1, now=now)
    report = _report(tmp_path, projects_dir, now, names={"2020aaaa-x": "p"})
    rendered = idle_report.render(report)
    assert "2020aaaa" not in rendered
    assert rendered.startswith("peers=1 ")


def test_a_watch_band_transcript_off_the_roster_is_not_a_peer(tmp_path: Path, projects_dir, now) -> None:
    _write(projects_dir, "9a44b41a-x", [_record(16.7, now)], mtime_minutes_ago=16.7, now=now)
    report = _report(tmp_path, projects_dir, now, names={})
    assert report["peers"] == []
    assert report["counts"]["peers"] == 0


def test_watch_verdict_renders_with_a_disambiguating_label_not_a_bare_role_word(
    tmp_path: Path, projects_dir, now
) -> None:
    """P103-C5: a peer EM read a bare rendered `watch` row as a role ("this peer
    is running the watch") and filed a false bug report. The WIRE value stays
    `VERDICT_WATCH` == "watch" (contract, unchanged) but the human-facing render
    must say it is an idle-age band, not a role."""
    _write(projects_dir, "6060aaaa-x", [_record(10, now)], mtime_minutes_ago=10, now=now)
    report = _report(tmp_path, projects_dir, now, names={"6060aaaa-x": "p"})
    row = _row(report, "6060aaaa")
    assert row["verdict"] == idle_report.VERDICT_WATCH
    rendered = idle_report.render(report)
    assert "watch (idle-age band, not a role)" in rendered


def test_watch_peer_with_an_unreadable_registry_stays_counted_and_unmarked(
    tmp_path: Path, projects_dir, now
) -> None:
    """`in_registry is None` (unreadable) is not `in_registry is False` (read
    and absent). An unreadable registry answers nothing, so this peer must not
    be excluded or marked -- only a SUCCESSFUL read that says "absent" counts."""
    _write(projects_dir, "9a44b41b-x", [_record(16.7, now)], mtime_minutes_ago=16.7, now=now)
    report = _report(tmp_path, projects_dir, now, names={"9a44b41b-x": "p"})
    row = _row(report, "9a44b41b")
    assert row["verdict"] == idle_report.VERDICT_WATCH
    assert row["registry"] is None
    assert report["counts"]["peers"] == 1


def test_between_turns_peer_absent_from_registry_is_still_counted(
    tmp_path: Path, projects_dir, now
) -> None:
    _write(projects_dir, "9a44b41c-x", [_record(0.5, now)], mtime_minutes_ago=0.5, now=now)
    report = _report(tmp_path, projects_dir, now, names={"9a44b41c-x": "p"})
    row = _row(report, "9a44b41c")
    assert row["verdict"] == idle_report.VERDICT_BETWEEN_TURNS
    assert row["registry"] is None
    assert report["counts"]["peers"] == 1


def test_no_row_rendered_as_a_live_verdict_is_absent_from_a_read_registry(
    tmp_path: Path, projects_dir, now
) -> None:
    """Property, not a fixture: build a small roster against a registry
    snapshot and assert the invariant this whole chunk exists to restore --
    any row NOT marked `registry: absent` and not `EXITED`, over a
    SUCCESSFULLY-read registry, is actually present in that registry. This is
    what would have caught the 2026-09-01 case on any tick."""
    live_ids = ["3030aaaa-x", "3131bbbb-x"]
    absent_ids = ["3232cccc-x"]
    names = {sid: "peer-%d" % i for i, sid in enumerate(live_ids)}
    for sid in live_ids + absent_ids:
        _write(projects_dir, sid, [_record(16.7, now)], mtime_minutes_ago=16.7, now=now)
    report = _report(tmp_path, projects_dir, now, names=names)
    for row in report["peers"]:
        live_verdict = row["verdict"] not in (
            idle_report.VERDICT_EXITED, idle_report.VERDICT_UNKNOWN,
        )
        if live_verdict and row["registry"] != "absent":
            assert row["session"] in names, (
                "row %r rendered a live verdict but is absent from the "
                "registry snapshot" % row["session"]
            )


def test_live_count_excludes_exited_rows_the_same_way_peers_excludes_registry_absent(
    tmp_path: Path, projects_dir, now
) -> None:
    """The 2026-09-01 measurement: `counts["peers"]` still conflated live
    sessions with EXITED ones even after C11 stopped it conflating them with
    registry-absent WATCH rows, because `registry_absent` is only ever struck
    for `VERDICT_WATCH`. `counts["live"]` is struck off the same rows and must
    exclude both halves -- EXITED regardless of registry state, and the
    registry-absent WATCH band `peers` already excludes."""
    _write(projects_dir, "4040aaaa-x", [_record(2, now)], mtime_minutes_ago=2, now=now)
    _write(projects_dir, "4141bbbb-x", [_record(45, now)], mtime_minutes_ago=45, now=now)
    _write(projects_dir, "4242cccc-x", [_record(16.7, now)], mtime_minutes_ago=16.7, now=now)
    report = _report(
        tmp_path, projects_dir, now,
        names={"4040aaaa-x": "live-peer", "4141bbbb-x": "p"},
        observed_exits=frozenset({"4141bbbb-x"}))
    live_row = _row(report, "4040aaaa")
    exited_row = _row(report, "4141bbbb")
    assert live_row["verdict"] not in (idle_report.VERDICT_EXITED,)
    assert exited_row["verdict"] == idle_report.VERDICT_EXITED
    assert all(r["session"] != "4242cccc-x" for r in report["peers"])
    assert report["counts"]["peers"] == 1
    assert report["counts"]["live"] == 1


def test_peers_count_excludes_exited_rows(tmp_path: Path, projects_dir, now) -> None:
    names = {"6060aaaa-x": "live-peer", "6161bbbb-x": "p"}
    _write(projects_dir, "6060aaaa-x", [_record(2, now)], mtime_minutes_ago=2, now=now)
    _write(projects_dir, "6161bbbb-x", [_record(45, now)], mtime_minutes_ago=45, now=now)
    report = _report(tmp_path, projects_dir, now, names=names,
                     observed_exits=frozenset({"6161bbbb-x"}))

    exited_row = _row(report, "6161bbbb")
    assert exited_row["verdict"] == idle_report.VERDICT_EXITED
    assert report["counts"]["exited"] == 1
    assert report["counts"]["peers"] == 1


def test_peers_splits_into_quiet_actionable_and_exited_with_no_remainder(
    tmp_path: Path, projects_dir, now
) -> None:
    """`counts["peers"]` merges three populations a crown cannot tell apart
    from one number: quiet (BETWEEN-TURNS/WATCH), actionable (ESCALATE/
    OUT-OF-WORK/UNKNOWN), and exited (EXITED). Each must land in exactly one
    of the three new/existing named counts, and the three must sum back to
    `peers` with no remainder -- the merge this row exists to undo."""
    names = {"5050aaaa-x": "quiet-peer", "5252cccc-x": "actionable-peer", "5151bbbb-x": "p"}
    # quiet: BETWEEN-TURNS (fresh content clock)
    _write(projects_dir, "5050aaaa-x", [_record(1, now)], mtime_minutes_ago=1, now=now)
    _write(projects_dir, "5151bbbb-x", [_record(45, now)], mtime_minutes_ago=45, now=now)
    # actionable: ESCALATE (stalled, registry-present, no completion ceremony)
    _write(projects_dir, "5252cccc-x", [_record(40, now)], mtime_minutes_ago=40, now=now)
    report = _report(tmp_path, projects_dir, now, names=names,
                     observed_exits=frozenset({"5151bbbb-x"}))

    quiet_row = _row(report, "5050aaaa")
    exited_row = _row(report, "5151bbbb")
    actionable_row = _row(report, "5252cccc")
    assert quiet_row["verdict"] == idle_report.VERDICT_BETWEEN_TURNS
    assert exited_row["verdict"] == idle_report.VERDICT_EXITED
    assert actionable_row["verdict"] == idle_report.VERDICT_ESCALATE

    counts = report["counts"]
    assert counts["quiet"] == 1
    assert counts["actionable"] == 1
    assert counts["exited"] == 1
    assert counts["quiet"] + counts["actionable"] == counts["peers"]


def test_the_projects_directory_is_derived_from_the_repo_root(tmp_path: Path) -> None:
    resolved = idle_report.projects_dir_for("C:/some-repo", home=str(tmp_path))
    assert resolved.endswith("X--some-repo")
    assert idle_report.projects_dir_for("C:\\some-repo", home=str(tmp_path)) == resolved


def test_an_observed_exit_outranks_every_inference(tmp_path: Path, projects_dir, now) -> None:
    _write(projects_dir, "2121aaaa-x", [_record(1, now)], mtime_minutes_ago=1, now=now)
    row = _row(_report(tmp_path, projects_dir, now, names={"2121aaaa-x": "peer-1"},
                       observed_exits=frozenset({"2121aaaa-x"})), "2121aaaa")
    assert row["verdict"] == idle_report.VERDICT_EXITED


def test_the_clocks_contribute_nothing_to_the_exit_derivation(tmp_path: Path, projects_dir, now) -> None:
    """A stalled content clock establishes idleness, never death. Registry-present
    and 45 minutes silent is ESCALATE, not EXITED."""
    _write(projects_dir, "2222cccc-x", [_record(45, now)], mtime_minutes_ago=45, now=now)
    row = _row(_report(tmp_path, projects_dir, now,
                       names={"2222cccc-x": "agent-klabauter-a9"}), "2222cccc")
    assert row["verdict"] == idle_report.VERDICT_ESCALATE


def test_divergence_never_moves_a_verdict_in_either_direction(tmp_path: Path, projects_dir, now) -> None:
    _write(projects_dir, "2323aaaa-x", [_record(40, now)], mtime_minutes_ago=40, now=now)
    _write(projects_dir, "2424aaaa-x", [_record(40, now)], mtime_minutes_ago=1, now=now)
    report = _report(tmp_path, projects_dir, now,
                     names={"2323aaaa-x": "p", "2424aaaa-x": "q"})
    quiet, diverging = _row(report, "2323aaaa"), _row(report, "2424aaaa")
    assert diverging["divergence"] == idle_report.DIVERGENCE_UNKNOWN
    assert quiet["divergence"] == idle_report.DIVERGENCE_NONE
    assert quiet["verdict"] == diverging["verdict"] == idle_report.VERDICT_ESCALATE


def test_the_unknown_reason_set_admits_no_confidence_claim(tmp_path: Path, projects_dir, now) -> None:
    assert idle_report.UNKNOWN_REASONS == frozenset({
        "liveness-unresolved", "transcript-unreadable", "no-records", "clock-unparseable",
        "out-of-work-undetected", "suppression-unavailable",
        "rate-limited",
    })


def test_a_missing_offer_log_downgrades_to_reporting_not_to_sending(
    tmp_path: Path, projects_dir, now, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(projects_dir, "2525aaaa-x", [_record(40, now)], mtime_minutes_ago=40, now=now)
    monkeypatch.setattr(idle_report, "_read_group_em_log", lambda *a, **k: ([], False))
    row = _row(_report(tmp_path, projects_dir, now,
                       names={"2525aaaa-x": "agent-klabauter-a9"},
                       group_em_session_id="group-em-1"), "2525aaaa")
    assert row["verdict"] == idle_report.VERDICT_UNKNOWN
    assert row["reason"] == idle_report.REASON_SUPPRESSION_UNAVAILABLE
    assert row["nudge-shape"] == idle_report.SHAPE_HOLD


def test_an_empty_offer_log_is_an_answer_not_a_failure(tmp_path: Path, projects_dir, now) -> None:
    _write(projects_dir, "2626aaaa-x", [_said("I'll now merge.", 40, now)],
           mtime_minutes_ago=40, now=now)
    row = _row(_report(tmp_path, projects_dir, now,
                       names={"2626aaaa-x": "agent-klabauter-a9"},
                       group_em_session_id="group-em-1"), "2626aaaa")
    assert row["verdict"] == idle_report.VERDICT_ESCALATE
    assert row["nudge-shape"] == idle_report.SHAPE_PUSH


def test_group_em_moved_emits_no_peer_rows_at_all(tmp_path: Path, projects_dir, now, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(projects_dir, "2727aaaa-x", [_record(40, now)], mtime_minutes_ago=40, now=now)
    _nomination(monkeypatch, "somebody-else")
    report = _report(tmp_path, projects_dir, now, group_em_session_id="2828aaaa-x")
    assert report["peers"] == []
    assert report["verdict"] == idle_report.VERDICT_GROUP_EM_MOVED


def test_the_nudge_shape_set_is_closed(tmp_path: Path, projects_dir, now) -> None:
    assert idle_report.NUDGE_SHAPES == {"push", "ask-which-it-is", "assign", "hold"}


def test_every_emitted_shape_and_verdict_is_in_its_closed_set(tmp_path: Path, projects_dir, now) -> None:
    for age in (1, 6, 40):
        _write(projects_dir, "29%02daaaa-x" % age, [_said("I'll now merge.", age, now)],
               mtime_minutes_ago=age, now=now)
    report = _report(tmp_path, projects_dir, now, names={})
    verdicts = {
        idle_report.VERDICT_BETWEEN_TURNS, idle_report.VERDICT_WATCH,
        idle_report.VERDICT_ESCALATE, idle_report.VERDICT_OUT_OF_WORK,
        idle_report.VERDICT_EXITED, idle_report.VERDICT_GROUP_EM_MOVED,
        idle_report.VERDICT_UNKNOWN,
    }
    for row in report["peers"]:
        assert row["verdict"] in verdicts
        assert row["nudge-shape"] in idle_report.NUDGE_SHAPES
        assert row["reason"] is None or row["reason"] in idle_report.UNKNOWN_REASONS


# --- the refusal, as distinct from the stall ------------------------------
#
# Six ESCALATE verdicts landed in one tick on 2026-09-01 and all six were
# false: a shared limit window had stopped every peer's clock at once. The
# fix is a CHECK, not a threshold -- the tick's one real stall (`c7`, 88
# minutes, closed quick-wrap, a named next move) sat inside the same band, so
# any threshold that suppressed the five suppressed it too. These tests pin
# the discriminator, not the suppression.


def _refusal(minutes_ago, now, resets_in_minutes: int = 180):
    record = _said("You've hit your session limit \u00b7 resets 7:30pm (Europe/London)",
                   minutes_ago, now)
    record["quotaLimits"] = {
        "status": "rejected",
        "resetsAt": int(now + resets_in_minutes * 60),
        "rateLimitType": "five_hour",
    }
    record["error"] = "rate_limit"
    record["apiErrorStatus"] = 429
    return record


def test_a_refused_peer_is_unknown_and_never_escalate(tmp_path: Path, projects_dir, now) -> None:
    _write(projects_dir, "3030aaaa-x", [_record(90, now), _refusal(45, now)],
           mtime_minutes_ago=45, now=now)
    row = _row(_report(tmp_path, projects_dir, now, names={"3030aaaa-x": "p"}), "3030aaaa")
    assert row["verdict"] == idle_report.VERDICT_UNKNOWN
    assert row["reason"] == idle_report.REASON_RATE_LIMITED
    assert row["reason"] in idle_report.UNKNOWN_REASONS
    # Toward REPORTING, never toward SENDING.
    assert row["nudge-shape"] == idle_report.SHAPE_HOLD


def test_a_real_stall_in_the_same_band_still_escalates(tmp_path: Path, projects_dir, now) -> None:
    """THE DISCRIMINATOR. `c7`'s shape from the 2026-09-01 tick: 88 minutes, a
    closed quick-wrap, a named next move, and no refusal anywhere. Five
    suppressed, this one surviving -- a fix that quiets this has made the
    oracle quieter and less useful, which is the failure a raised threshold
    would have produced."""
    _write(projects_dir, "3131aaaa-x", [_record(120, now), _refusal(50, now)],
           mtime_minutes_ago=50, now=now)
    _write(projects_dir, "3232aaaa-x", [
        _said("Both reviews in and integrated. Quick-wrap closed.", 90, now),
        _said("I'll now fold the scoped review's verdict in when it lands.", 88, now),
    ], mtime_minutes_ago=88, now=now)
    report = _report(tmp_path, projects_dir, now,
                     names={"3131aaaa-x": "p", "3232aaaa-x": "q"})
    assert _row(report, "3131aaaa")["verdict"] == idle_report.VERDICT_UNKNOWN
    stall = _row(report, "3232aaaa")
    assert stall["verdict"] == idle_report.VERDICT_ESCALATE
    assert stall["nudge-shape"] == idle_report.SHAPE_PUSH


def test_a_lifted_window_escalates_again_without_anything_lifting_it(
    tmp_path: Path, projects_dir, now
) -> None:
    _write(projects_dir, "3333aaaa-x", [_refusal(45, now, resets_in_minutes=-10)],
           mtime_minutes_ago=45, now=now)
    row = _row(_report(tmp_path, projects_dir, now, names={"3333aaaa-x": "p"}), "3333aaaa")
    assert row["verdict"] == idle_report.VERDICT_ESCALATE


def test_a_refusal_the_session_has_moved_past_does_not_suppress(
    tmp_path: Path, projects_dir, now
) -> None:
    _write(projects_dir, "3434aaaa-x", [
        _refusal(100, now, resets_in_minutes=180),
        _said("Back in. I'll now run the scoped tests.", 40, now),
    ], mtime_minutes_ago=40, now=now)
    row = _row(_report(tmp_path, projects_dir, now, names={"3434aaaa-x": "p"}), "3434aaaa")
    assert row["verdict"] == idle_report.VERDICT_ESCALATE


def test_talking_about_a_rate_limit_is_not_being_rate_limited(
    tmp_path: Path, projects_dir, now
) -> None:
    _write(projects_dir, "3535aaaa-x", [
        _said("Three peers had a last-said reading \"You've hit your session limit "
              "\u00b7 resets 7:30pm (Europe/London)\" and quotaLimits status rejected.",
              50, now),
    ], mtime_minutes_ago=50, now=now)
    row = _row(_report(tmp_path, projects_dir, now, names={"3535aaaa-x": "p"}), "3535aaaa")
    assert row["verdict"] == idle_report.VERDICT_ESCALATE


def test_a_refused_peer_with_an_observed_exit_is_still_exited(
    tmp_path: Path, projects_dir, now
) -> None:
    _write(projects_dir, "3636aaaa-x", [_refusal(45, now)], mtime_minutes_ago=45, now=now)
    row = _row(_report(tmp_path, projects_dir, now, names={"3636aaaa-x": "p"},
                       observed_exits=frozenset({"3636aaaa-x"})), "3636aaaa")
    assert row["verdict"] == idle_report.VERDICT_EXITED


def test_a_refused_peer_below_the_threshold_is_untouched(tmp_path: Path, projects_dir, now) -> None:
    """The check sits over `ESCALATE` alone. A peer refused two minutes ago is
    between turns, exactly as it was before -- the refusal changes no verdict
    the watcher was never going to act on."""
    _write(projects_dir, "3737aaaa-x", [_refusal(2, now)], mtime_minutes_ago=2, now=now)
    row = _row(_report(tmp_path, projects_dir, now, names={"3737aaaa-x": "p"}), "3737aaaa")
    assert row["verdict"] == idle_report.VERDICT_BETWEEN_TURNS
    assert row["reason"] is None


def test_group_em_answer_ac8_delegated_row_suppresses_but_does_not_attribute(now) -> None:
    from coordinator_core.group_em import send_pass

    key = send_pass.offer_key("group-em-1", "peer-1")
    log = [
        {"outcome": "offer", "offer_key": key, "offered_at": now - 60, "offered_by": "nudger-1"},
    ]
    answered, within = idle_report._group_em_answer(log, "group-em-1", "peer-1", now)
    assert within is True
    assert answered is None


def test_delegated_only_suppression_renders_its_reason_beside_hold(
    tmp_path: Path, projects_dir, now, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.group_em import send_pass

    _write(projects_dir, "4040aaaa-x", [_record(40, now)], mtime_minutes_ago=40, now=now)
    key = send_pass.offer_key("group-em-1", "4040aaaa-x")
    log = [{"outcome": "offer", "offer_key": key, "offered_at": now - 60, "offered_by": "nudger-1"}]
    monkeypatch.setattr(idle_report, "_read_group_em_log", lambda *a, **k: (log, True))
    report = _report(tmp_path, projects_dir, now, names={"4040aaaa-x": "p"},
                     group_em_session_id="group-em-1")
    row = _row(report, "4040aaaa")
    assert row["nudge-shape"] == idle_report.SHAPE_HOLD
    assert row["answered-by-group-em"] == idle_report.ANSWERED_NO_DELEGATED
    assert "answered-by-group-em: no (delegated offer within cooldown)" in idle_report.render(report)


def test_unsuppressed_peer_still_renders_plain_no(tmp_path: Path, projects_dir, now, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(projects_dir, "4141aaaa-x", [_record(40, now)], mtime_minutes_ago=40, now=now)
    monkeypatch.setattr(idle_report, "_read_group_em_log", lambda *a, **k: ([], True))
    row = _row(_report(tmp_path, projects_dir, now, names={"4141aaaa-x": "p"},
                       group_em_session_id="group-em-1"), "4141aaaa")
    assert row["answered-by-group-em"] == "no"


def test_group_em_answer_ac9_unattributed_row_is_byte_identical(now) -> None:
    from coordinator_core.group_em import send_pass

    key = send_pass.offer_key("group-em-2", "peer-2")
    log = [
        {"outcome": "offer", "offer_key": key, "offered_at": now - 60},
    ]
    answered, within = idle_report._group_em_answer(log, "group-em-2", "peer-2", now)
    assert within is True
    assert answered is not None


def test_record_offer_requires_both_ids(tmp_path: Path, projects_dir, capsys: pytest.CaptureFixture[str]) -> None:
    assert idle_report._cli(
        ["--repo-root", str(tmp_path), "--record-offer", "3838aaaa-x"]) == 2
    assert "--record-offer requires" in capsys.readouterr().err


def test_record_offer_requires_caller_session_id_too(tmp_path: Path, projects_dir, capsys: pytest.CaptureFixture[str]) -> None:
    assert idle_report._cli([
        "--repo-root", str(tmp_path), "--group-em-session-id", "group-em-1",
        "--record-offer", "3838aaaa-x",
    ]) == 2
    assert "--record-offer requires" in capsys.readouterr().err


def test_record_offer_suppresses_the_same_tick_it_recorded_in(
    tmp_path: Path, projects_dir, now, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(projects_dir, "3838aaaa-x", [_record(40, now)], mtime_minutes_ago=40, now=now)
    monkeypatch.setattr(idle_report, "projects_dir_for", lambda *a, **k: str(projects_dir))
    monkeypatch.setattr(idle_report.read_pass, "live_peers", _live({"3838aaaa-x": "peer-1"}))
    monkeypatch.setattr(idle_report, "time", type("T", (), {"time": staticmethod(lambda: now)}))
    captured = []
    monkeypatch.setattr("builtins.print", lambda *a, **k: captured.append(a[0]))
    assert idle_report._cli([
        "--repo-root", str(tmp_path), "--group-em-session-id", "group-em-1",
        "--caller-session-id", "caller-1",
        "--record-offer", "3838aaaa-x", "--json",
    ]) == 0
    payload = json.loads(captured[0])
    row = next(r for r in payload["peers"] if r["session"] == "3838aaaa-x")
    assert row["answered-by-group-em"] == "no"


def test_record_offer_is_one_call_for_n_peers(tmp_path: Path, projects_dir, now, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.group_em import send_pass

    calls = []
    monkeypatch.setattr(
        send_pass, "record_offers",
        lambda repo_root, holder, peers, offered_by, **k: calls.append(list(peers)) or [],
    )
    monkeypatch.setattr(idle_report, "projects_dir_for", lambda *a, **k: str(projects_dir))
    monkeypatch.setattr(idle_report.read_pass, "live_peers", _live({}))
    captured = []
    monkeypatch.setattr("builtins.print", lambda *a, **k: captured.append(a[0]))
    assert idle_report._cli([
        "--repo-root", str(tmp_path), "--group-em-session-id", "group-em-1",
        "--caller-session-id", "caller-1",
        "--record-offer", "3939aaaa-x", "--record-offer", "3940aaaa-x",
    ]) == 0
    assert calls == [["3939aaaa-x", "3940aaaa-x"]]
