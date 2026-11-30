
from __future__ import annotations

from coordinator_core.session import harness_registry as hr
from coordinator_core.session import peer_roster
from pathlib import Path
import pytest


def _record(
    name,
    socket,
    cwd: str | None = "/repo",
    pid: int = 1,
    start_epoch: float = 1000.0,
    status=None,
):
    return hr.RegistryRecord(
        pid=pid,
        start_epoch=start_epoch,
        cwd=cwd,
        name=name,
        messaging_socket_path=socket,
        status=status,
    )


_REAL_PROCESS_ALIVE = peer_roster._process_alive


@pytest.fixture(autouse=True)
def _all_pids_alive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(peer_roster, "_process_alive", lambda pid, start_epoch: True)


class TestLiveProcessFilter:
    def test_dead_pid_row_is_absent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        snap = {
            "sid-live": _record("live-1", "/sock/a.sock", cwd="/repo", pid=111),
            "sid-dead": _record("dead-1", "/sock/b.sock", cwd="/repo", pid=222),
        }
        monkeypatch.setattr(hr, "snapshot", lambda: snap)
        monkeypatch.setattr(hr, "self_record", lambda: None)
        monkeypatch.setattr(peer_roster, "_process_alive", lambda pid, start_epoch: pid == 111)

        assert {r.session_id for r in peer_roster.build_roster("/repo")} == {"sid-live"}
        assert {r.session_id for r in peer_roster.build_roster(box_wide=True)} == {"sid-live"}

    def test_external_record_for_live_pid_survives_real_helper(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import os
        import psutil

        born = psutil.Process(os.getpid()).create_time()
        snap = {
            "codex:live": hr.ExternalRegistryRecord(
                pid=os.getpid(), start_epoch=float(int(born)), cwd="/repo", name="cx"
            ),
            "codex:dead": hr.ExternalRegistryRecord(
                pid=2**22 + 12345, start_epoch=float(int(born)), cwd="/repo", name="ghost"
            ),
        }
        monkeypatch.setattr(peer_roster, "_process_alive", _REAL_PROCESS_ALIVE)
        monkeypatch.setattr(hr, "snapshot", lambda: snap)
        monkeypatch.setattr(hr, "self_record", lambda: None)

        assert {r.session_id for r in peer_roster.build_roster("/repo")} == {"codex:live"}

    def test_real_process_helper_separates_live_from_dead(self) -> None:
        import os
        import psutil

        born = psutil.Process(os.getpid()).create_time()
        assert _REAL_PROCESS_ALIVE(os.getpid(), born) is True
        assert _REAL_PROCESS_ALIVE(os.getpid(), born - 3600) is False
        assert _REAL_PROCESS_ALIVE(2**22 + 12345, born) is False


class TestCwdFiltering:
    def test_default_filters_to_current_repo_via_getcwd(self, monkeypatch: pytest.MonkeyPatch) -> None:
        snap = {
            "sid-a": _record("agent-klabauter-57", "/sock/a.sock", cwd="/repo/agent-klabauter"),
            "sid-b": _record("other-12", "/sock/b.sock", cwd="/repo/other"),
        }
        monkeypatch.setattr(hr, "snapshot", lambda: snap)
        monkeypatch.setattr(hr, "self_record", lambda: None)
        monkeypatch.setattr(peer_roster.os, "getcwd", lambda: "/repo/agent-klabauter")

        rows = peer_roster.build_roster()
        assert {r.session_id for r in rows} == {"sid-a"}

    def test_named_sibling_repo_filters_correctly(self, monkeypatch: pytest.MonkeyPatch) -> None:
        snap = {
            "sid-a": _record("agent-klabauter-57", "/sock/a.sock", cwd="/repo/agent-klabauter"),
            "sid-b": _record("other-12", "/sock/b.sock", cwd="/repo/coordinator-content-repo"),
        }
        monkeypatch.setattr(hr, "snapshot", lambda: snap)
        monkeypatch.setattr(hr, "self_record", lambda: None)

        rows = peer_roster.build_roster("/repo/coordinator-content-repo")
        assert {r.session_id for r in rows} == {"sid-b"}

    def test_subdirectory_cwd_is_contained(self, monkeypatch: pytest.MonkeyPatch) -> None:
        snap = {
            "sid-a": _record("agent-klabauter-57", "/sock/a.sock", cwd="/repo/agent-klabauter/sub/dir"),
        }
        monkeypatch.setattr(hr, "snapshot", lambda: snap)
        monkeypatch.setattr(hr, "self_record", lambda: None)

        rows = peer_roster.build_roster("/repo/agent-klabauter")
        assert {r.session_id for r in rows} == {"sid-a"}

    def test_sibling_prefix_that_is_not_a_real_subdirectory_is_excluded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        snap = {
            "sid-a": _record("other", "/sock/a.sock", cwd="/repo/agent-klabauter-other"),
        }
        monkeypatch.setattr(hr, "snapshot", lambda: snap)
        monkeypatch.setattr(hr, "self_record", lambda: None)

        rows = peer_roster.build_roster("/repo/agent-klabauter")
        assert rows == []

    def test_symlinked_cwd_resolves_to_the_same_repo_as_a_real_root(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        real_root = tmp_path / "real_repo"
        real_root.mkdir()
        link_root = tmp_path / "link_repo"
        link_root.symlink_to(real_root)

        snap = {
            "sid-a": _record("agent-klabauter-57", "/sock/a.sock", cwd=str(link_root)),
        }
        monkeypatch.setattr(hr, "snapshot", lambda: snap)
        monkeypatch.setattr(hr, "self_record", lambda: None)

        rows = peer_roster.build_roster(str(real_root))
        assert {r.session_id for r in rows} == {"sid-a"}

    def test_missing_cwd_is_excluded_never_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        snap = {
            "sid-a": _record(None, None, cwd=None),
        }
        monkeypatch.setattr(hr, "snapshot", lambda: snap)
        monkeypatch.setattr(hr, "self_record", lambda: None)

        rows = peer_roster.build_roster("/repo/agent-klabauter")
        assert rows == []


class TestRefAddressStabilityUnderFiltering:
    def test_filtered_out_session_still_widens_the_kept_sessions_ref(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # AC "Critical": ref/name-collision must be computed over the WHOLE
        # snapshot, never a filtered subset. Two sessions named identically
        # ("agent-klabauter-89") live in DIFFERENT repos -- filtering must not change
        # the surviving row's ref/address relative to what an unfiltered
        # caller would see for that same session id.
        snap = {
            "sid-in": _record("agent-klabauter-89", "/sock/in.sock", cwd="/repo/agent-klabauter"),
            "sid-out": _record("agent-klabauter-89", "/sock/out.sock", cwd="/repo/other"),
        }
        monkeypatch.setattr(hr, "snapshot", lambda: snap)
        monkeypatch.setattr(hr, "self_record", lambda: None)

        from coordinator_core.session import reachability

        unfiltered_candidates = {
            c.session_id: c for c in reachability.resolve_candidates(snap)
        }

        rows = peer_roster.build_roster("/repo/agent-klabauter")
        assert {r.session_id for r in rows} == {"sid-in"}
        row = rows[0]

        assert row.address == unfiltered_candidates["sid-in"].address
        assert row.address.startswith("agent-klabauter-89 [")

    def test_ref_widening_survives_the_filtered_out_peer_being_absent_from_output(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        snap = {
            "sid-in": _record("agent-klabauter-89", "/sock/in.sock", cwd="/repo/agent-klabauter"),
            "sid-out": _record("agent-klabauter-89", "/sock/out.sock", cwd="/repo/other"),
        }
        monkeypatch.setattr(hr, "snapshot", lambda: snap)
        monkeypatch.setattr(hr, "self_record", lambda: None)

        rows = peer_roster.build_roster("/repo/agent-klabauter")
        assert len(rows) == 1
        assert rows[0].session_id == "sid-in"
        assert "[" in rows[0].address


class TestSelfRow:
    def test_self_row_marked_explicitly(self, monkeypatch: pytest.MonkeyPatch) -> None:
        snap = {
            "self-sid": _record("agent-klabauter-84", "/sock/self.sock", cwd="/repo/agent-klabauter"),
            "peer-sid": _record("agent-klabauter-99", "/sock/peer.sock", cwd="/repo/agent-klabauter"),
        }
        monkeypatch.setattr(hr, "snapshot", lambda: snap)
        monkeypatch.setattr(hr, "self_record", lambda: ("self-sid", snap["self-sid"]))

        rows = peer_roster.build_roster("/repo/agent-klabauter")
        by_id = {r.session_id: r for r in rows}
        assert by_id["self-sid"].is_self is True
        assert by_id["peer-sid"].is_self is False

    def test_no_self_record_marks_nothing_self(self, monkeypatch: pytest.MonkeyPatch) -> None:
        snap = {
            "sid-a": _record("agent-klabauter-57", "/sock/a.sock", cwd="/repo/agent-klabauter"),
        }
        monkeypatch.setattr(hr, "snapshot", lambda: snap)
        monkeypatch.setattr(hr, "self_record", lambda: None)
        monkeypatch.delenv("CLAUDE_CODE_MESSAGING_SOCKET", raising=False)

        rows = peer_roster.build_roster("/repo/agent-klabauter")
        assert rows[0].is_self is False
        assert rows[0].self_determination == "unresolved"

    def test_self_record_success_marks_resolved(self, monkeypatch: pytest.MonkeyPatch) -> None:
        snap = {
            "self-sid": _record("agent-klabauter-84", "/sock/self.sock", cwd="/repo/agent-klabauter"),
            "peer-sid": _record("agent-klabauter-99", "/sock/peer.sock", cwd="/repo/agent-klabauter"),
        }
        monkeypatch.setattr(hr, "snapshot", lambda: snap)
        monkeypatch.setattr(hr, "self_record", lambda: ("self-sid", snap["self-sid"]))

        rows = peer_roster.build_roster("/repo/agent-klabauter")
        by_id = {r.session_id: r for r in rows}
        assert by_id["self-sid"].is_self is True
        assert all(r.self_determination == "resolved" for r in rows)

    def test_self_record_none_falls_back_to_messaging_socket_env_match(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The reproduced live defect: `self_record()` declines (e.g. the
        # pid resolver's `env-miss:name-mismatch` leg) even though
        # `CLAUDE_PID` was correct -- the roster must still find `self` via
        # the second, independent signal `reachability._socket_env_self_match`
        # uses, exactly mirroring `reachability.resolve_address`'s own
        # fallback.
        snap = {
            "self-sid": _record("agent-klabauter-84", "/sock/self.sock", cwd="/repo/agent-klabauter"),
            "peer-sid": _record("agent-klabauter-99", "/sock/peer.sock", cwd="/repo/agent-klabauter"),
        }
        monkeypatch.setattr(hr, "snapshot", lambda: snap)
        monkeypatch.setattr(hr, "self_record", lambda: None)
        monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", "/sock/self.sock")

        rows = peer_roster.build_roster("/repo/agent-klabauter")
        by_id = {r.session_id: r for r in rows}
        assert by_id["self-sid"].is_self is True
        assert by_id["peer-sid"].is_self is False
        assert all(r.self_determination == "resolved" for r in rows)

    def test_both_self_signals_absent_marks_unresolved_not_silently_no_self(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        snap = {
            "sid-a": _record("agent-klabauter-57", "/sock/a.sock", cwd="/repo/agent-klabauter"),
        }
        monkeypatch.setattr(hr, "snapshot", lambda: snap)
        monkeypatch.setattr(hr, "self_record", lambda: None)
        monkeypatch.delenv("CLAUDE_CODE_MESSAGING_SOCKET", raising=False)

        rows = peer_roster.build_roster("/repo/agent-klabauter")
        assert rows[0].is_self is False
        assert rows[0].self_determination == "unresolved"

    def test_self_socket_env_empty_string_never_matches_none_socket(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        snap = {
            "sid-a": _record(None, None, cwd="/repo/agent-klabauter"),
        }
        monkeypatch.setattr(hr, "snapshot", lambda: snap)
        monkeypatch.setattr(hr, "self_record", lambda: None)
        monkeypatch.delenv("CLAUDE_CODE_MESSAGING_SOCKET", raising=False)

        rows = peer_roster.build_roster("/repo/agent-klabauter")
        assert rows[0].is_self is False
        assert rows[0].self_determination == "unresolved"


class TestWarmServedSelfRow:

    def test_carried_identity_wins_over_spawner_pid_match(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from coordinator_core.session import core as session_core

        caller_sid = "11111111-1111-1111-1111-111111111111"
        spawner_sid = "spawner-sid"
        snap = {
            caller_sid: _record("caller-11", "/sock/caller.sock", cwd="/repo/agent-klabauter"),
            spawner_sid: _record("spawner-22", "/sock/spawner.sock", cwd="/repo/agent-klabauter"),
        }
        monkeypatch.setattr(hr, "snapshot", lambda: snap)
        # The spawner's own ambient CLAUDE_PID still resolves via
        # self_record() -- exactly the live defect: it is a real, correctly
        # pid-keyed match, just for the wrong session.
        monkeypatch.setattr(hr, "self_record", lambda: (spawner_sid, snap[spawner_sid]))

        with session_core.warm_served_request(True):
            with session_core.session_identity_override(caller_sid):
                rows = peer_roster.build_roster("/repo/agent-klabauter")

        by_id = {r.session_id: r for r in rows}
        assert by_id[caller_sid].is_self is True
        assert by_id[spawner_sid].is_self is False
        assert all(r.self_determination == "resolved" for r in rows)


class TestDegradedAddress:
    def test_missing_name_or_socket_degrades_to_none_address_never_bare_uuid(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        snap = {
            "sid-a": _record(None, None, cwd="/repo/agent-klabauter"),
        }
        monkeypatch.setattr(hr, "snapshot", lambda: snap)
        monkeypatch.setattr(hr, "self_record", lambda: None)

        rows = peer_roster.build_roster("/repo/agent-klabauter")
        assert len(rows) == 1
        assert rows[0].address is None
        assert rows[0].address != "sid-a"


class TestEmptyOrAbsentRegistry:
    def test_empty_snapshot_yields_empty_roster_no_raise(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(hr, "snapshot", lambda: {})
        monkeypatch.setattr(hr, "self_record", lambda: None)

        assert peer_roster.build_roster("/repo/agent-klabauter") == []

    def test_snapshot_exception_degrades_to_empty_roster(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _raise():
            raise RuntimeError("boom")

        monkeypatch.setattr(hr, "snapshot", _raise)
        monkeypatch.setattr(hr, "self_record", lambda: None)

        assert peer_roster.build_roster("/repo/agent-klabauter") == []

    def test_self_record_exception_still_returns_rows(self, monkeypatch: pytest.MonkeyPatch) -> None:
        snap = {
            "sid-a": _record("agent-klabauter-57", "/sock/a.sock", cwd="/repo/agent-klabauter"),
        }

        def _raise():
            raise RuntimeError("boom")

        monkeypatch.setattr(hr, "snapshot", lambda: snap)
        monkeypatch.setattr(hr, "self_record", _raise)
        monkeypatch.delenv("CLAUDE_CODE_MESSAGING_SOCKET", raising=False)

        rows = peer_roster.build_roster("/repo/agent-klabauter")
        assert len(rows) == 1
        assert rows[0].is_self is False
        assert rows[0].self_determination == "unresolved"

    def test_snapshot_exception_reraised_when_raise_on_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _raise():
            raise RuntimeError("registry unreadable")

        monkeypatch.setattr(hr, "snapshot", _raise)
        monkeypatch.setattr(hr, "self_record", lambda: None)

        import pytest

        with pytest.raises(RuntimeError, match="registry unreadable"):
            peer_roster.build_roster("/repo/agent-klabauter", raise_on_failure=True)

    def test_self_record_exception_reraised_when_raise_on_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        snap = {
            "sid-a": _record("agent-klabauter-57", "/sock/a.sock", cwd="/repo/agent-klabauter"),
        }

        def _raise():
            raise RuntimeError("self record unreadable")

        monkeypatch.setattr(hr, "snapshot", lambda: snap)
        monkeypatch.setattr(hr, "self_record", _raise)

        import pytest

        with pytest.raises(RuntimeError, match="self record unreadable"):
            peer_roster.build_roster("/repo/agent-klabauter", raise_on_failure=True)

    def test_empty_snapshot_still_returns_empty_list_even_with_raise_on_failure(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(hr, "snapshot", lambda: {})
        monkeypatch.setattr(hr, "self_record", lambda: None)

        assert peer_roster.build_roster("/repo/agent-klabauter", raise_on_failure=True) == []

    def test_empty_snapshot_raises_when_raise_on_empty_snapshot(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(hr, "snapshot", lambda: {})
        monkeypatch.setattr(hr, "self_record", lambda: None)

        import pytest

        with pytest.raises(peer_roster.EmptySnapshotError):
            peer_roster.build_roster("/repo/agent-klabauter", raise_on_empty_snapshot=True)

    def test_empty_snapshot_still_returns_empty_list_by_default_when_raise_on_empty_snapshot_absent(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(hr, "snapshot", lambda: {})
        monkeypatch.setattr(hr, "self_record", lambda: None)

        assert peer_roster.build_roster("/repo/agent-klabauter") == []
        assert (
            peer_roster.build_roster("/repo/agent-klabauter", raise_on_empty_snapshot=False)
            == []
        )


class TestStatusAndRunningSeconds:
    def test_status_parsed_display_only(self, monkeypatch: pytest.MonkeyPatch) -> None:
        snap = {
            "sid-a": _record("agent-klabauter-57", "/sock/a.sock", cwd="/repo/agent-klabauter", status="busy"),
        }
        monkeypatch.setattr(hr, "snapshot", lambda: snap)
        monkeypatch.setattr(hr, "self_record", lambda: None)

        rows = peer_roster.build_roster("/repo/agent-klabauter")
        assert rows[0].status == "busy"

    def test_missing_status_is_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        snap = {
            "sid-a": _record("agent-klabauter-57", "/sock/a.sock", cwd="/repo/agent-klabauter"),
        }
        monkeypatch.setattr(hr, "snapshot", lambda: snap)
        monkeypatch.setattr(hr, "self_record", lambda: None)

        rows = peer_roster.build_roster("/repo/agent-klabauter")
        assert rows[0].status is None

    def test_running_seconds_is_a_plain_number(self, monkeypatch: pytest.MonkeyPatch) -> None:
        now = 2000.0
        snap = {
            "sid-a": _record(
                "agent-klabauter-57", "/sock/a.sock", cwd="/repo/agent-klabauter", start_epoch=now - 120
            ),
        }
        monkeypatch.setattr(hr, "snapshot", lambda: snap)
        monkeypatch.setattr(hr, "self_record", lambda: None)
        monkeypatch.setattr(peer_roster.time, "time", lambda: now)

        rows = peer_roster.build_roster("/repo/agent-klabauter")
        assert rows[0].running_seconds == 120.0


class TestRole:
    def test_em_worker_leg_and_subagent_are_distinguished(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from coordinator_core.session import external_registry as er

        snap = {
            "sid-claude": _record("claude-1", "/sock/a.sock"),
            "agy-em": hr.ExternalRegistryRecord(pid=2, start_epoch=1.0, cwd="/repo", name="a", provider="agy"),
            "agy-leg": hr.ExternalRegistryRecord(pid=3, start_epoch=1.0, cwd="/repo", name="b", provider="agy"),
            "agy-sub": hr.ExternalRegistryRecord(pid=4, start_epoch=1.0, cwd="/repo", name="c", provider="agy"),
        }
        ext = {
            "agy-em": {"role": "em"},
            "agy-leg": {"role": "unknown"},
            "agy-sub": {"role": "worker", "agent_id": "x"},
        }
        monkeypatch.setattr(hr, "snapshot", lambda: snap)
        monkeypatch.setattr(hr, "self_record", lambda: None)
        monkeypatch.setattr(er, "snapshot", lambda *a, **k: ext)

        roles = {r.session_id: r.role for r in peer_roster.build_roster("/repo")}
        assert roles == {
            "sid-claude": "em",
            "agy-em": "em",
            "agy-leg": "worker_leg",
            "agy-sub": "subagent",
        }

    def test_codex_engine_run_row_is_a_worker_leg(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from coordinator_core.codex_runner import roster

        monkeypatch.setattr(hr, "snapshot", lambda: {"sid": _record("c-1", "/sock/a.sock")})
        monkeypatch.setattr(hr, "self_record", lambda: None)
        monkeypatch.setattr(
            roster,
            "live_records",
            lambda: [{"run_id": "r1", "mode": "exec", "cwd": "/repo", "pid": 9, "provider": "agy"}],
        )
        rows = {r.session_id: r.role for r in peer_roster.build_roster("/repo")}
        assert rows == {"sid": "em", "agy:r1": "worker_leg"}
