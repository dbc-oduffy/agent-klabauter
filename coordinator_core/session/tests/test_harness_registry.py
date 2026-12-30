
from __future__ import annotations

import calendar
import json
import os
import time
import sqlite3
from contextlib import closing
from datetime import datetime, timezone

import pytest
from pathlib import Path

pytestmark = pytest.mark.complete

from coordinator_core.session import harness_registry as hr

_HAS_TZSET = hasattr(time, "tzset")


def test_ready_codex_targets_rechecks_exact_root_holder_and_host(tmp_path, monkeypatch):
    from uuid import UUID

    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    targets = [str(UUID(int=i)) for i in range(1, 6)]
    names = {target: f"doe-codex-local-{i}" for i, target in enumerate(targets, 1)}
    rows = [{"schema_version": 1, "address_version": 1, "name": names[target],
             "target": target, "provider": "codex", "session_id": target, "vendor": "codex",
             "box": "remote" if target == targets[2] else "LOCAL"} for target in targets]
    config = tmp_path / "peers.json"
    config.write_text(json.dumps(rows), encoding="utf-8")
    db = tmp_path / "state_1.sqlite"
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE threads(id TEXT PRIMARY KEY, cwd TEXT, source TEXT, thread_source TEXT)")
        conn.executemany("INSERT INTO threads VALUES (?, 'cwd', 'cli', ?)",
                         [(target, "subagent" if target == targets[3] else "user") for target in targets])
        conn.commit()
    names[targets[4]] = names[targets[0]]
    router = hr._unimatrix_router_module()
    probed = []
    def holder(row):
        probed.append(row["target"])
        return row["target"] == targets[0]

    monkeypatch.setattr(router._liveness(), "codex_holder_live", holder)
    assert hr._ready_codex_targets(names, config, "local") == {targets[0]}
    assert probed == targets[:2]
    monkeypatch.setattr(router._liveness(), "codex_holder_live", lambda row: False)
    assert hr._ready_codex_targets(names, config, "local") == set()
    db.unlink()
    assert hr._ready_codex_targets(names, config, "local") == set()
    config.unlink()
    assert hr._ready_codex_targets(names, config, "local") == set()


@pytest.fixture
def one_hour_east_local_mktime(monkeypatch: pytest.MonkeyPatch) -> None:
    # Stand-in for a local zone one hour east of UTC: the buggy local-time
    # reading then differs from the correct UTC epoch whatever the box's TZ,
    # including Windows where tzset cannot pin a zone.
    monkeypatch.setattr(time, "mktime", lambda struct: calendar.timegm(struct) - 3600)


@pytest.fixture(autouse=True)
def _pin_non_utc_timezone():
    if not _HAS_TZSET:
        yield
        return
    original = os.environ.get("TZ")
    os.environ["TZ"] = "Europe/London"
    time.tzset()
    try:
        yield
    finally:
        if original is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = original
        time.tzset()


def _write_record(sessions_dir, filename, session_id, pid, proc_start_ticks) -> None:
    sessions_dir.mkdir(parents=True, exist_ok=True)
    payload = {"sessionId": session_id, "pid": pid, "procStart": proc_start_ticks}
    (sessions_dir / filename).write_text(json.dumps(payload), encoding="utf-8")


def _epoch_to_filetime_ticks(epoch: float) -> int:
    return int((epoch + hr._FILETIME_EPOCH_OFFSET_SEC) * hr._FILETIME_TICKS_PER_SEC)


class TestFiletimeConversion:
    def test_known_good_pair(self) -> None:
        # Clock-relative so the epoch stays inside the sanity band; ticks are
        # (epoch + 11644473600) * 1e7.
        epoch = float(int(time.time()) - 3600)
        ticks = _epoch_to_filetime_ticks(epoch)
        assert hr._proc_start_to_epoch(ticks) == pytest.approx(epoch, abs=1e-3)

    def test_out_of_band_past_rejected(self) -> None:
        epoch = time.time() - hr._SANITY_BAND_PAST_SEC - 3600
        ticks = _epoch_to_filetime_ticks(epoch)
        assert hr._proc_start_to_epoch(ticks) is None

    def test_out_of_band_future_rejected(self) -> None:
        epoch = time.time() + hr._SANITY_BAND_FUTURE_SEC + 3600
        ticks = _epoch_to_filetime_ticks(epoch)
        assert hr._proc_start_to_epoch(ticks) is None

    def test_digit_string_filetime_that_iso_reads_as_compact_date(self) -> None:
        epoch = float(int(time.time()) - 3600)
        raw = str(_epoch_to_filetime_ticks(epoch))
        assert len(raw) == 18
        assert hr._proc_start_to_epoch(raw) == pytest.approx(epoch, abs=1e-3)

    @pytest.mark.parametrize("as_text", [True, False])
    def test_filetime_keeps_the_microsecond_a_live_process_is_matched_by(self, as_text) -> None:
        """`precise_pid_alive` allows 1 us against the process's own start time."""
        from coordinator_core.session.native_actor import BIRTH_TOLERANCE

        whole = int(time.time()) - 60
        for tick in range(0, 10_000_000, 99_991):
            ticks = whole * 10_000_000 + tick + 116444736000000000
            got = hr._proc_start_to_epoch(str(ticks) if as_text else ticks)
            assert abs(got - (whole + tick / 1e7)) <= BIRTH_TOLERANCE / 2

    def test_digit_string_filetime_out_of_band_still_rejected(self) -> None:
        epoch = time.time() - hr._SANITY_BAND_PAST_SEC - 3600
        assert hr._proc_start_to_epoch(str(_epoch_to_filetime_ticks(epoch))) is None

    def test_non_numeric_rejected(self) -> None:
        assert hr._proc_start_to_epoch("not-a-number") is None
        assert hr._proc_start_to_epoch(None) is None

    def test_ctime_string_in_band_parses(self, one_hour_east_local_mktime) -> None:
        epoch = int(time.time()) - 60
        ctime_str = time.strftime("%a %b %d %H:%M:%S %Y", time.gmtime(epoch))
        result = hr._proc_start_to_epoch(ctime_str)
        assert result is not None
        assert result == pytest.approx(epoch, abs=1e-6)
        buggy = time.mktime(time.strptime(ctime_str, "%a %b %d %H:%M:%S %Y"))
        assert result != pytest.approx(buggy, abs=1.0)

    def test_iso8601_naive_string_parses(self, one_hour_east_local_mktime) -> None:
        # A naive ISO-8601 procStart is treated as UTC, not local time.
        epoch = int(time.time()) - 60
        iso_str = datetime.fromtimestamp(epoch, tz=timezone.utc).replace(tzinfo=None).isoformat()
        result = hr._proc_start_to_epoch(iso_str)
        assert result is not None
        assert result == pytest.approx(epoch, abs=1e-6)
        naive = datetime.fromisoformat(iso_str)
        buggy = time.mktime(naive.timetuple())
        assert result != pytest.approx(buggy, abs=1.0)

    def test_iso8601_aware_string_parses(self) -> None:
        epoch = time.time() - 60
        iso_str = datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()
        result = hr._proc_start_to_epoch(iso_str)
        assert result is not None
        assert result == pytest.approx(epoch, abs=1.0)

    def test_ctime_string_out_of_band_rejected(self) -> None:
        epoch = time.time() - hr._SANITY_BAND_PAST_SEC - 3600
        ctime_str = time.strftime("%a %b %d %H:%M:%S %Y", time.gmtime(epoch))
        assert hr._proc_start_to_epoch(ctime_str) is None

    def test_garbage_string_rejected(self) -> None:
        assert hr._proc_start_to_epoch("not-a-date-or-number") is None
        assert hr._proc_start_to_epoch("") is None

    def test_float_procstart_falls_through_not_truncated_into_filetime(self) -> None:
        # A JSON float must never silently truncate via int() into the
        # FILETIME leg (Defect 1) -- it is neither a genuine int nor a
        # ctime/ISO-8601 string, so it must yield None, not a coincidentally
        # "valid" epoch from truncated ticks.
        epoch = time.time() - 60
        ticks_float = float(_epoch_to_filetime_ticks(epoch))
        assert hr._proc_start_to_epoch(ticks_float) is None

    def test_numeric_string_tries_ctime_and_iso_before_filetime(self) -> None:
        # A numeric-looking string (e.g. "133...") must not be swallowed
        # into the FILETIME leg via a bare int(raw) ahead of the ctime/
        # ISO-8601 string branches -- but as of the digits-string FILETIME
        # leg it IS a legitimate last-resort shape once those two both
        # fail, matching the 54/54 live Windows records measured
        # 2026-08-14 (procStart rendered as a digits string, not a bare
        # int).
        epoch = time.time() - 60
        in_band_ticks = _epoch_to_filetime_ticks(epoch)
        result = hr._proc_start_to_epoch(str(in_band_ticks))
        assert result == pytest.approx(epoch, abs=1e-3)

    def test_digits_string_out_of_band_rejected(self) -> None:
        out_of_band_ticks = _epoch_to_filetime_ticks(
            time.time() - hr._SANITY_BAND_PAST_SEC - 3600
        )
        assert hr._proc_start_to_epoch(str(out_of_band_ticks)) is None

    def test_signed_digits_string_not_admitted_as_filetime(self) -> None:
        # No sign handling on the digits-string leg -- str.isdigit() rejects
        # a leading '-', so a negative numeric string must still fall
        # through to None rather than being admitted as a FILETIME.
        in_band_ticks = _epoch_to_filetime_ticks(time.time() - 60)
        assert hr._proc_start_to_epoch("-" + str(in_band_ticks)) is None

    def test_bool_procstart_rejected(self) -> None:
        # bool is an int subclass in Python -- must not be admitted to the
        # FILETIME leg (mirrors _parse_one's own pid bool-rejection).
        assert hr._proc_start_to_epoch(True) is None
        assert hr._proc_start_to_epoch(False) is None

    def test_unicode_digit_string_rejected_not_raised(self) -> None:
        assert hr._proc_start_to_epoch("²²²") is None


class TestSnapshotAndLookup:
    def test_matching_record_resolves(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sessions_dir = tmp_path / "sessions"
        epoch = time.time() - 60
        ticks = _epoch_to_filetime_ticks(epoch)
        _write_record(sessions_dir, "12345.json", "sess-abc", 12345, ticks)
        monkeypatch.setattr(hr, "registry_dir", lambda: sessions_dir)

        record = hr.lookup("sess-abc")
        assert record is not None
        assert record.pid == 12345
        assert record.start_epoch == pytest.approx(epoch, abs=1e-3)

    def test_procstart_mismatch_or_out_of_band_reads_none(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sessions_dir = tmp_path / "sessions"
        bad_epoch = time.time() - hr._SANITY_BAND_PAST_SEC - 3600
        bad_ticks = _epoch_to_filetime_ticks(bad_epoch)
        _write_record(sessions_dir, "1.json", "sess-bad", 1, bad_ticks)
        monkeypatch.setattr(hr, "registry_dir", lambda: sessions_dir)

        assert hr.lookup("sess-bad") is None
        assert hr.snapshot() == {}

    def test_unmatched_session_id_reads_none(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sessions_dir = tmp_path / "sessions"
        ticks = _epoch_to_filetime_ticks(time.time() - 60)
        _write_record(sessions_dir, "1.json", "sess-real", 1, ticks)
        monkeypatch.setattr(hr, "registry_dir", lambda: sessions_dir)

        assert hr.lookup("sess-other") is None

    def test_absent_directory_yields_empty_snapshot_and_none_lookup(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        missing = tmp_path / "does-not-exist"
        monkeypatch.setattr(hr, "registry_dir", lambda: missing)

        assert hr.snapshot() == {}
        assert hr.lookup("anything") is None

    def test_registry_dir_none_degrades_cleanly(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(hr, "registry_dir", lambda: None)

        assert hr.snapshot() == {}
        assert hr.lookup("anything") is None

    def test_absent_file_within_present_dir_yields_none(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sessions_dir = tmp_path / "sessions"
        sessions_dir.mkdir()
        monkeypatch.setattr(hr, "registry_dir", lambda: sessions_dir)

        assert hr.snapshot() == {}
        assert hr.lookup("nope") is None

    def test_malformed_json_yields_none(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sessions_dir = tmp_path / "sessions"
        sessions_dir.mkdir()
        (sessions_dir / "broken.json").write_text("{not valid json", encoding="utf-8")
        monkeypatch.setattr(hr, "registry_dir", lambda: sessions_dir)

        assert hr.snapshot() == {}
        assert hr.lookup("anything") is None

    def test_missing_procstart_yields_none(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sessions_dir = tmp_path / "sessions"
        sessions_dir.mkdir()
        payload = {"sessionId": "sess-x", "pid": 1}
        (sessions_dir / "x.json").write_text(json.dumps(payload), encoding="utf-8")
        monkeypatch.setattr(hr, "registry_dir", lambda: sessions_dir)

        assert hr.snapshot() == {}
        assert hr.lookup("sess-x") is None

    def test_non_numeric_procstart_yields_none(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sessions_dir = tmp_path / "sessions"
        sessions_dir.mkdir()
        payload = {"sessionId": "sess-y", "pid": 1, "procStart": "banana"}
        (sessions_dir / "y.json").write_text(json.dumps(payload), encoding="utf-8")
        monkeypatch.setattr(hr, "registry_dir", lambda: sessions_dir)

        assert hr.snapshot() == {}
        assert hr.lookup("sess-y") is None

    def test_non_numeric_pid_yields_none(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sessions_dir = tmp_path / "sessions"
        sessions_dir.mkdir()
        ticks = _epoch_to_filetime_ticks(time.time() - 60)
        payload = {"sessionId": "sess-z", "pid": "not-a-pid", "procStart": ticks}
        (sessions_dir / "z.json").write_text(json.dumps(payload), encoding="utf-8")
        monkeypatch.setattr(hr, "registry_dir", lambda: sessions_dir)

        assert hr.snapshot() == {}
        assert hr.lookup("sess-z") is None

    def test_float_pid_yields_none(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sessions_dir = tmp_path / "sessions"
        sessions_dir.mkdir()
        ticks = _epoch_to_filetime_ticks(time.time() - 60)
        payload = {"sessionId": "sess-float", "pid": 12345.7, "procStart": ticks}
        (sessions_dir / "float.json").write_text(json.dumps(payload), encoding="utf-8")
        monkeypatch.setattr(hr, "registry_dir", lambda: sessions_dir)

        assert hr.snapshot() == {}
        assert hr.lookup("sess-float") is None

    def test_non_positive_pid_yields_none(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sessions_dir = tmp_path / "sessions"
        sessions_dir.mkdir()
        ticks = _epoch_to_filetime_ticks(time.time() - 60)
        _write_record(sessions_dir, "zero.json", "sess-zero", 0, ticks)
        _write_record(sessions_dir, "neg.json", "sess-neg", -5, ticks)
        monkeypatch.setattr(hr, "registry_dir", lambda: sessions_dir)

        assert hr.snapshot() == {}
        assert hr.lookup("sess-zero") is None
        assert hr.lookup("sess-neg") is None


class TestCtimeShapedRegistry:
    def test_snapshot_parses_all_ctime_shaped_records(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sessions_dir = tmp_path / "sessions"
        sessions_dir.mkdir(parents=True, exist_ok=True)
        epoch_a = int(time.time()) - 60
        epoch_b = int(time.time()) - 120
        ctime_a = time.strftime("%a %b %d %H:%M:%S %Y", time.gmtime(epoch_a))
        ctime_b = time.strftime("%a %b %d %H:%M:%S %Y", time.gmtime(epoch_b))
        payload_a = {"sessionId": "sess-a", "pid": 1, "procStart": ctime_a}
        payload_b = {"sessionId": "sess-b", "pid": 2, "procStart": ctime_b}
        (sessions_dir / "1.json").write_text(json.dumps(payload_a), encoding="utf-8")
        (sessions_dir / "2.json").write_text(json.dumps(payload_b), encoding="utf-8")
        monkeypatch.setattr(hr, "registry_dir", lambda: sessions_dir)

        result = hr.snapshot()
        assert set(result) == {"sess-a", "sess-b"}
        assert result["sess-a"].pid == 1
        assert result["sess-a"].start_epoch == pytest.approx(epoch_a, abs=1.0)
        assert result["sess-b"].pid == 2
        assert result["sess-b"].start_epoch == pytest.approx(epoch_b, abs=1.0)

    def test_unicode_digit_procstart_skips_record_not_whole_scan(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sessions_dir = tmp_path / "sessions"
        sessions_dir.mkdir(parents=True, exist_ok=True)
        good_ticks = _epoch_to_filetime_ticks(time.time() - 60)
        payload_bad = {"sessionId": "sess-bad", "pid": 1, "procStart": "²²²"}
        payload_good = {"sessionId": "sess-good", "pid": 2, "procStart": str(good_ticks)}
        (sessions_dir / "1.json").write_text(json.dumps(payload_bad), encoding="utf-8")
        (sessions_dir / "2.json").write_text(json.dumps(payload_good), encoding="utf-8")
        monkeypatch.setattr(hr, "registry_dir", lambda: sessions_dir)

        result = hr.snapshot()
        assert set(result) == {"sess-good"}
        assert result["sess-good"].pid == 2


class TestExceptionBoundary:
    def test_snapshot_swallows_arbitrary_internal_exception(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sessions_dir = tmp_path / "sessions"
        sessions_dir.mkdir()
        (sessions_dir / "a.json").write_text("{}", encoding="utf-8")
        monkeypatch.setattr(hr, "registry_dir", lambda: sessions_dir)

        class Boom(RuntimeError):
            pass

        def _raise(self):
            raise Boom("unexpected raiser not in the enumerated list")

        monkeypatch.setattr(hr, "_parse_one", _raise)

        assert hr.snapshot() == {}

    def test_lookup_swallows_arbitrary_internal_exception(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class Boom(RuntimeError):
            pass

        def _raise():
            raise Boom("unexpected raiser not in the enumerated list")

        monkeypatch.setattr(hr, "snapshot", _raise)

        assert hr.lookup("anything") is None


class TestSelfRecord:

    def test_self_record_hit(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sessions_dir = tmp_path / "sessions"
        epoch = time.time() - 60
        ticks = _epoch_to_filetime_ticks(epoch)
        sessions_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "sessionId": "sess-self",
            "pid": 4242,
            "procStart": ticks,
            "cwd": str(tmp_path),
        }
        (sessions_dir / "4242.json").write_text(json.dumps(payload), encoding="utf-8")
        monkeypatch.setattr(hr, "registry_dir", lambda: sessions_dir)
        monkeypatch.setattr(
            "coordinator_core.session.core._resolve_claude_pid_from_env",
            lambda: ((4242, 0.0), "env-hit"),
        )

        result = hr.self_record()
        assert result is not None
        session_id, record = result
        assert session_id == "sess-self"
        assert record.pid == 4242
        assert record.cwd == str(tmp_path)
        assert record.stable_pid_capture == "env-hit"

    def test_self_record_threads_reason_onto_record(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sessions_dir = tmp_path / "sessions"
        epoch = time.time() - 60
        ticks = _epoch_to_filetime_ticks(epoch)
        sessions_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "sessionId": "sess-self-2",
            "pid": 4343,
            "procStart": ticks,
        }
        (sessions_dir / "4343.json").write_text(json.dumps(payload), encoding="utf-8")
        monkeypatch.setattr(hr, "registry_dir", lambda: sessions_dir)
        monkeypatch.setattr(
            "coordinator_core.session.core._resolve_claude_pid_from_env",
            lambda: ((4343, 0.0), "env-miss:name-mismatch"),
        )

        result = hr.self_record()
        assert result is not None
        _session_id, record = result
        assert record.stable_pid_capture == "env-miss:name-mismatch"

    def test_self_record_miss_no_claude_pid(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sessions_dir = tmp_path / "sessions"
        monkeypatch.setattr(hr, "registry_dir", lambda: sessions_dir)
        monkeypatch.setattr(
            "coordinator_core.session.core._resolve_claude_pid_from_env",
            lambda: (None, "env-miss:absent"),
        )

        assert hr.self_record() is None

    def test_self_record_miss_file_absent(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sessions_dir = tmp_path / "sessions"
        sessions_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(hr, "registry_dir", lambda: sessions_dir)
        monkeypatch.setattr(
            "coordinator_core.session.core._resolve_claude_pid_from_env",
            lambda: ((9999, 0.0), "env-hit"),
        )

        assert hr.self_record() is None

    def test_self_record_malformed_yields_none(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sessions_dir = tmp_path / "sessions"
        sessions_dir.mkdir(parents=True, exist_ok=True)
        (sessions_dir / "555.json").write_text("{not valid json", encoding="utf-8")
        monkeypatch.setattr(hr, "registry_dir", lambda: sessions_dir)
        monkeypatch.setattr(
            "coordinator_core.session.core._resolve_claude_pid_from_env",
            lambda: ((555, 0.0), "env-hit"),
        )

        assert hr.self_record() is None


class TestCwdField:
    def test_cwd_parsed(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sessions_dir = tmp_path / "sessions"
        ticks = _epoch_to_filetime_ticks(time.time() - 60)
        sessions_dir.mkdir(parents=True, exist_ok=True)
        payload = {"sessionId": "sess-cwd", "pid": 1, "procStart": ticks, "cwd": "/some/dir"}
        (sessions_dir / "1.json").write_text(json.dumps(payload), encoding="utf-8")
        monkeypatch.setattr(hr, "registry_dir", lambda: sessions_dir)

        record = hr.lookup("sess-cwd")
        assert record is not None
        assert record.cwd == "/some/dir"

    def test_cwd_absent_defaults_none(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sessions_dir = tmp_path / "sessions"
        ticks = _epoch_to_filetime_ticks(time.time() - 60)
        _write_record(sessions_dir, "1.json", "sess-nocwd", 1, ticks)
        monkeypatch.setattr(hr, "registry_dir", lambda: sessions_dir)

        record = hr.lookup("sess-nocwd")
        assert record is not None
        assert record.cwd is None


class TestNameAndSocketFields:

    def test_name_and_socket_parsed(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sessions_dir = tmp_path / "sessions"
        ticks = _epoch_to_filetime_ticks(time.time() - 60)
        sessions_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "sessionId": "sess-named",
            "pid": 1,
            "procStart": ticks,
            "name": "agent-klabauter-57",
            "messagingSocketPath": "/tmp/cc-socks/57557.sock",
        }
        (sessions_dir / "1.json").write_text(json.dumps(payload), encoding="utf-8")
        monkeypatch.setattr(hr, "registry_dir", lambda: sessions_dir)

        record = hr.lookup("sess-named")
        assert record is not None
        assert record.name == "agent-klabauter-57"
        assert record.messaging_socket_path == "/tmp/cc-socks/57557.sock"

    def test_name_and_socket_absent_default_none(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sessions_dir = tmp_path / "sessions"
        ticks = _epoch_to_filetime_ticks(time.time() - 60)
        _write_record(sessions_dir, "1.json", "sess-bare", 1, ticks)
        monkeypatch.setattr(hr, "registry_dir", lambda: sessions_dir)

        record = hr.lookup("sess-bare")
        assert record is not None
        assert record.name is None
        assert record.messaging_socket_path is None

    def test_non_string_name_and_socket_yield_none(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sessions_dir = tmp_path / "sessions"
        sessions_dir.mkdir()
        ticks = _epoch_to_filetime_ticks(time.time() - 60)
        payload = {
            "sessionId": "sess-weird",
            "pid": 1,
            "procStart": ticks,
            "name": 12345,
            "messagingSocketPath": [],
        }
        (sessions_dir / "1.json").write_text(json.dumps(payload), encoding="utf-8")
        monkeypatch.setattr(hr, "registry_dir", lambda: sessions_dir)

        record = hr.lookup("sess-weird")
        assert record is not None
        assert record.name is None
        assert record.messaging_socket_path is None


class TestStatusField:

    def test_status_parsed(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sessions_dir = tmp_path / "sessions"
        ticks = _epoch_to_filetime_ticks(time.time() - 60)
        sessions_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "sessionId": "sess-status",
            "pid": 1,
            "procStart": ticks,
            "status": "busy",
        }
        (sessions_dir / "1.json").write_text(json.dumps(payload), encoding="utf-8")
        monkeypatch.setattr(hr, "registry_dir", lambda: sessions_dir)

        record = hr.lookup("sess-status")
        assert record is not None
        assert record.status == "busy"

    def test_status_absent_defaults_none(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sessions_dir = tmp_path / "sessions"
        ticks = _epoch_to_filetime_ticks(time.time() - 60)
        _write_record(sessions_dir, "1.json", "sess-nostatus", 1, ticks)
        monkeypatch.setattr(hr, "registry_dir", lambda: sessions_dir)

        record = hr.lookup("sess-nostatus")
        assert record is not None
        assert record.status is None

    def test_non_string_status_yields_none(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sessions_dir = tmp_path / "sessions"
        sessions_dir.mkdir()
        ticks = _epoch_to_filetime_ticks(time.time() - 60)
        payload = {
            "sessionId": "sess-weird-status",
            "pid": 1,
            "procStart": ticks,
            "status": 12345,
        }
        (sessions_dir / "1.json").write_text(json.dumps(payload), encoding="utf-8")
        monkeypatch.setattr(hr, "registry_dir", lambda: sessions_dir)

        record = hr.lookup("sess-weird-status")
        assert record is not None
        assert record.status is None

    def test_status_never_attaches_a_verdict(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sessions_dir = tmp_path / "sessions"
        sessions_dir.mkdir()
        out_of_band_ticks = _epoch_to_filetime_ticks(time.time() - hr._SANITY_BAND_PAST_SEC - 3600)
        payload = {
            "sessionId": "sess-dead-but-labeled-busy",
            "pid": 1,
            "procStart": out_of_band_ticks,
            "status": "busy",
        }
        (sessions_dir / "1.json").write_text(json.dumps(payload), encoding="utf-8")
        monkeypatch.setattr(hr, "registry_dir", lambda: sessions_dir)

        assert hr.lookup("sess-dead-but-labeled-busy") is None


class TestSingleScanInvariant:
    def test_snapshot_performs_exactly_one_directory_scan(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sessions_dir = tmp_path / "sessions"
        sessions_dir.mkdir()
        ticks = _epoch_to_filetime_ticks(time.time() - 60)
        _write_record(sessions_dir, "1.json", "sess-a", 1, ticks)
        _write_record(sessions_dir, "2.json", "sess-b", 2, ticks)
        monkeypatch.setattr(hr, "registry_dir", lambda: sessions_dir)

        from pathlib import Path

        real_glob = Path.glob
        call_count = {"n": 0}

        def counting_glob(self, pattern):
            if self == sessions_dir:
                call_count["n"] += 1
            return real_glob(self, pattern)

        monkeypatch.setattr(Path, "glob", counting_glob)

        result = hr.snapshot()

        assert call_count["n"] == 1
        assert set(result) == {"sess-a", "sess-b"}


class TestRegistryRecordFieldContract:

    def test_field_set_matches_documented_contract(self) -> None:
        import dataclasses

        field_names = tuple(f.name for f in dataclasses.fields(hr.RegistryRecord))
        assert field_names == (
            "pid",
            "start_epoch",
            "cwd",
            "name",
            "messaging_socket_path",
            "status",
            "waiting_for",
            "stable_pid_capture",
        )

    def test_all_fields_except_pid_and_start_epoch_default_to_none(self) -> None:
        import dataclasses

        for f in dataclasses.fields(hr.RegistryRecord):
            if f.name in ("pid", "start_epoch"):
                continue
            assert f.default is None, f"{f.name} must default to None"


class TestRecordForPid:
    def test_reads_the_pid_keyed_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sessions_dir = tmp_path / "sessions"
        epoch = time.time() - 600
        _write_record(sessions_dir, "4242.json", "sid-a", 4242, _epoch_to_filetime_ticks(epoch))
        monkeypatch.setattr(hr, "registry_dir", lambda: sessions_dir)
        sid, record = hr.record_for_pid(4242)
        assert sid == "sid-a"
        assert record.pid == 4242
        assert record.start_epoch == pytest.approx(epoch, abs=1e-3)

    def test_absent_unreadable_or_bad_pid_yield_none(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sessions_dir = tmp_path / "sessions"
        sessions_dir.mkdir()
        (sessions_dir / "7.json").write_text("{nope", encoding="utf-8")
        monkeypatch.setattr(hr, "registry_dir", lambda: sessions_dir)
        assert hr.record_for_pid(7) is None
        assert hr.record_for_pid(8) is None
        assert hr.record_for_pid(0) is None
        assert hr.record_for_pid(-3) is None
        assert hr.record_for_pid("7") is None

    def test_registry_dir_none_yields_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(hr, "registry_dir", lambda: None)
        assert hr.record_for_pid(1) is None

    def test_self_record_delegates_to_record_for_pid(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sessions_dir = tmp_path / "sessions"
        _write_record(
            sessions_dir, "99.json", "sid-self", 99,
            _epoch_to_filetime_ticks(time.time() - 60),
        )
        monkeypatch.setattr(hr, "registry_dir", lambda: sessions_dir)
        from coordinator_core.session import core

        monkeypatch.setattr(
            core, "_resolve_claude_pid_from_env", lambda: ((99, 1.0), "env")
        )
        sid, record = hr.self_record()
        assert (sid, record.pid, record.stable_pid_capture) == ("sid-self", 99, "env")


@pytest.mark.skipif(
    not __import__("sys").platform.startswith("linux"), reason="Linux /proc/stat shape"
)
class TestLinuxBootTicksProcStart:
    """Cloud/managed-remote Linux records carry procStart as clock ticks since
    boot (e.g. "798"); the registry must resolve them or a live session reads
    as having no registry record."""

    def _ticks_for(self, epoch) -> int:
        btime = next(
            int(line.split()[1])
            for line in open("/proc/stat", encoding="utf-8")
            if line.startswith("btime ")
        )
        return int(round((epoch - btime) * os.sysconf("SC_CLK_TCK")))

    def test_ticks_since_boot_string_resolves_to_epoch(self) -> None:
        epoch = time.time() - 60
        got = hr._proc_start_to_epoch(str(self._ticks_for(epoch)))
        assert got == pytest.approx(epoch, abs=1.0)

    def test_ticks_record_round_trips_through_lookup(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(hr, "registry_dir", lambda: tmp_path)
        epoch = time.time() - 60
        _write_record(tmp_path, "9.json", "sid-ticks", 9, str(self._ticks_for(epoch)))
        rec = hr.lookup("sid-ticks")
        assert rec is not None and rec.start_epoch == pytest.approx(epoch, abs=1.0)


def test_parse_one_accepts_leading_object_before_stray_brace(tmp_path: Path) -> None:
    path = tmp_path / "1561.json"
    start = datetime.fromtimestamp(time.time() - 60, tz=timezone.utc).isoformat()
    payload = {"sessionId": "sid-tail", "pid": 1561, "procStart": start}
    path.write_text(json.dumps(payload) + "\n}", encoding="utf-8")
    parsed = hr._parse_one(path)
    assert parsed is not None
    assert parsed[0] == "sid-tail" and parsed[1].pid == 1561


def test_parse_one_malformed_text_still_none(tmp_path: Path) -> None:
    path = tmp_path / "bad.json"
    path.write_text("{not json}\n}", encoding="utf-8")
    assert hr._parse_one(path) is None


class TestVendorFaceRecord:
    @staticmethod
    def _parse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **extra):
        monkeypatch.setattr(hr.socket, "gethostname", lambda: "Mac-mini.local")
        start = datetime.fromtimestamp(time.time() - 60, tz=timezone.utc).isoformat()
        path = tmp_path / "70.json"
        path.write_text(json.dumps({"sessionId": "sid", "pid": 70, "procStart": start, **extra}), encoding="utf-8")
        parsed = hr._parse_one(path)
        assert parsed is not None
        return parsed[1]

    def test_plain_session_stays_a_registry_record(self, tmp_path, monkeypatch) -> None:
        for extra in ({}, {"vendor": "claude"}, {"vendor": "claude", "box": "MAC-MINI.lan"}, {"box": "mac-mini-lan"}):
            record = self._parse(tmp_path, monkeypatch, name="n", **extra)
            assert type(record) is hr.RegistryRecord

    def test_local_vendor_face_carries_router_columns(self, tmp_path, monkeypatch) -> None:
        record = self._parse(
            tmp_path, monkeypatch, name="muse-3", vendor="muse", box="mac-mini", target="t-1",
            aliases=["a", 3, "b"], leg_mode="pending", messagingSocketPath="/s",
        )
        assert isinstance(record, hr.VendorFaceRecord)
        assert (record.vendor, record.box, record.target, record.aliases) == ("muse", "mac-mini", "t-1", ("a", "b"))
        assert (record.far, record.transport, record.leg_mode) == (False, False, "pending")
        assert record.messaging_socket_path == "/s"

    def test_vendor_alone_is_never_far(self, tmp_path, monkeypatch) -> None:
        assert self._parse(tmp_path, monkeypatch, vendor="agy", box="mac-mini").far is False

    @pytest.mark.parametrize("key", ["unimatrixRemote", "macSocketPath", "unimatrixMirror", "farPid"])
    def test_each_mirror_field_makes_a_far_record(self, tmp_path, monkeypatch, key) -> None:
        record = self._parse(tmp_path, monkeypatch, **{key: 1 if key == "farPid" else "x"})
        assert isinstance(record, hr.VendorFaceRecord) and record.far is True

    def test_other_box_is_far_and_this_box_compares_first_label_casefold(self, tmp_path, monkeypatch) -> None:
        assert self._parse(tmp_path, monkeypatch, vendor="muse", box="machine-a").far is True
        assert self._parse(tmp_path, monkeypatch, vendor="muse", box="Machine-a.local").far is True
        assert self._parse(tmp_path, monkeypatch, vendor="muse", box="MAC-MINI.local").far is False
        assert self._parse(tmp_path, monkeypatch, vendor="muse", box="mac-mini-lan").far is False

    def test_a_mirror_takes_its_box_from_unimatrix_box(self, tmp_path, monkeypatch) -> None:
        assert self._parse(tmp_path, monkeypatch, unimatrixMirror="x", unimatrixBox="machine-a").box == "machine-a"
        both = self._parse(tmp_path, monkeypatch, unimatrixRemote="x", box="Machine-a", unimatrixBox="machine-a")
        assert both.box == "machine-a"
        assert self._parse(tmp_path, monkeypatch, unimatrixMirror="x", box="gipsy").box == "gipsy"
        assert type(self._parse(tmp_path, monkeypatch, name="n", unimatrixBox="machine-a")) is hr.RegistryRecord

    def test_transport_from_flag_or_vendor(self, tmp_path, monkeypatch) -> None:
        assert self._parse(tmp_path, monkeypatch, vendor="agy", unimatrixTransport=True).transport is True
        assert self._parse(tmp_path, monkeypatch, vendor="transport").transport is True
        assert self._parse(tmp_path, monkeypatch, vendor="agy").transport is False

    def test_registry_record_fields_are_unchanged_and_face_has_no_provider(self) -> None:
        import dataclasses

        assert not hasattr(hr.VendorFaceRecord(pid=1, start_epoch=1.0), "provider")
        names = [f.name for f in dataclasses.fields(hr.VendorFaceRecord)]
        assert names[:8] == [f.name for f in dataclasses.fields(hr.RegistryRecord)]
        assert names[8:] == ["vendor", "box", "target", "aliases", "far", "transport", "leg_mode"]

    def test_snapshot_returns_a_face_beside_a_plain_record(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setattr(hr.socket, "gethostname", lambda: "Mac-mini.local")
        monkeypatch.setattr(hr, "registry_dir", lambda: tmp_path)
        start = datetime.fromtimestamp(time.time() - 60, tz=timezone.utc).isoformat()
        for pid, extra in ((71, {}), (72, {"vendor": "muse", "box": "mac-mini", "target": "t"})):
            (tmp_path / f"{pid}.json").write_text(
                json.dumps({"sessionId": f"s{pid}", "pid": pid, "procStart": start, **extra}), encoding="utf-8")
        snap = hr.snapshot()
        assert type(snap["s71"]) is hr.RegistryRecord
        assert isinstance(snap["s72"], hr.VendorFaceRecord) and snap["s72"].target == "t"
