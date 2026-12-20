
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


_REAL_CMDLINE_OF = peer_roster._cmdline_of


@pytest.fixture(autouse=True)
def _no_real_cmdline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(peer_roster, "_cmdline_of", lambda pid: None)


class TestPrintProcessRole:
    def _roles(self, monkeypatch: pytest.MonkeyPatch, cmdline) -> dict:
        from coordinator_core.session import host_session_registry as er

        monkeypatch.setattr(hr, "snapshot", lambda: {"sid": _record("c-1", "/sock/a.sock", pid=77)})
        monkeypatch.setattr(hr, "self_record", lambda: None)
        monkeypatch.setattr(er, "snapshot", lambda *a, **k: {})
        monkeypatch.setattr(peer_roster, "_cmdline_of", cmdline)
        return {r.session_id: r.role for r in peer_roster.build_roster("/repo")}

    def test_dash_p_cmdline_is_worker_leg(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self._roles(monkeypatch, lambda pid: ["claude", "-p", "do it"]) == {"sid": "worker_leg"}

    def test_print_cmdline_is_worker_leg(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self._roles(monkeypatch, lambda pid: ["claude", "--print", "x"]) == {"sid": "worker_leg"}

    def test_plain_cmdline_is_em(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self._roles(monkeypatch, lambda pid: ["claude", "--model", "opus"]) == {"sid": "em"}

    def test_cmdline_read_error_is_em(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self._roles(monkeypatch, lambda pid: None) == {"sid": "em"}

    def test_real_cmdline_reader_denies_to_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import psutil

        def boom(pid):
            raise psutil.AccessDenied(pid)

        monkeypatch.setattr(psutil, "Process", boom)
        assert _REAL_CMDLINE_OF(77) is None

    def test_external_row_role_stays_authoritative(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(peer_roster, "_cmdline_of", lambda pid: ["claude", "-p", "x"])
        assert peer_roster._role_of("s", _record("c", "/s", pid=5), {"s": {"role": "em"}}) == "em"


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
            "codex:live": hr.HostSessionRegistryRecord(
                pid=os.getpid(), start_epoch=float(int(born)), cwd="/repo", name="cx"
            ),
            "codex:dead": hr.HostSessionRegistryRecord(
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
        try:
            link_root.symlink_to(real_root)
        except OSError as ex:
            pytest.skip(f"symlink creation needs a privilege this host lacks: {ex}")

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
        from coordinator_core.session import host_session_registry as er

        snap = {
            "sid-claude": _record("claude-1", "/sock/a.sock"),
            "agy-em": hr.HostSessionRegistryRecord(pid=2, start_epoch=1.0, cwd="/repo", name="a", provider="agy"),
            "agy-leg": hr.HostSessionRegistryRecord(pid=3, start_epoch=1.0, cwd="/repo", name="b", provider="agy"),
            "agy-sub": hr.HostSessionRegistryRecord(pid=4, start_epoch=1.0, cwd="/repo", name="c", provider="agy"),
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


MUSE_SID = "01a22ec5-b07c-7e63-881d-401b33de3e2a"
CODEX_SID = "01a1ce91-7714-7dd1-9f19-41e0cecd6ed8"


def _binding(provider, name, sid_cwd="/repo/muse", pid=11):
    return hr.HostSessionRegistryRecord(pid=pid, start_epoch=1000.0, cwd=sid_cwd, name=name, provider=provider)


def _face(name, vendor, *, target=None, pid=900, cwd="/", socket="/tmp/f.sock", leg_mode=None,
          far=False, transport=False, box="mac-mini", status="idle"):
    return hr.VendorFaceRecord(
        pid=pid, start_epoch=1000.0, cwd=cwd, name=name, messaging_socket_path=socket, status=status,
        vendor=vendor, box=box, target=target, far=far, transport=transport, leg_mode=leg_mode,
    )


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    (tmp_path / "unimatrix").mkdir()
    monkeypatch.setattr(peer_roster, "settings_home", lambda: tmp_path)
    monkeypatch.setattr(hr, "self_record", lambda: None)
    monkeypatch.setattr(peer_roster, "_external_rows", lambda: {})
    return tmp_path


def _discover(monkeypatch, snap, **kw):
    monkeypatch.setattr(hr, "snapshot", lambda: snap)
    return {r.session_id: r for r in peer_roster.build_roster(discovery=True, **kw)}


class TestDiscoveryJoin:
    def test_muse_joined_by_face_target(self, monkeypatch, home) -> None:
        snap = {
            MUSE_SID: _binding("muse", "muse-display"),
            "peer-muse-83057": _face("example-retrieval-repo-muse-mac-mini-loc-3", "muse", target=MUSE_SID),
        }
        rows = _discover(monkeypatch, snap)
        assert set(rows) == {MUSE_SID}
        row = rows[MUSE_SID]
        assert (row.address, row.name, row.ref, row.kind) == (
            "example-retrieval-repo-muse-mac-mini-loc-3", "example-retrieval-repo-muse-mac-mini-loc-3", None, "muse")
        assert (row.send_via, row.messaging_available) == ("unimatrix-send", True)

    def test_muse_joined_by_name_when_face_has_no_target(self, monkeypatch, home) -> None:
        snap = {
            MUSE_SID: _binding("muse", "example-retrieval-repo-muse-mac-mini-loc-3"),
            "peer-a": _face("example-retrieval-repo-muse-mac-mini-loc-3", "muse"),
        }
        row = _discover(monkeypatch, snap)[MUSE_SID]
        assert row.address == "example-retrieval-repo-muse-mac-mini-loc-3"

    def test_name_match_needs_the_same_vendor(self, monkeypatch, home) -> None:
        snap = {
            MUSE_SID: _binding("muse", "shared"),
            "peer-a": _face("shared", "agy"),
        }
        rows = _discover(monkeypatch, snap)
        assert rows[MUSE_SID].address is None
        assert rows[MUSE_SID].messaging_available is False
        assert rows["peer-a"].kind == "agy"

    @pytest.mark.parametrize(
        "provider,vendor,face_name",
        [
            ("mistral", "mistral", f"vibe-{MUSE_SID}"),
            ("mistral", "mistral", f"mistral-{MUSE_SID}"),
            ("grok", "grok", f"grok-{MUSE_SID}"),
            ("agy", "agy", f"agy-{MUSE_SID}"),
        ],
    )
    def test_vendor_named_by_sid_is_joined(self, monkeypatch, home, provider, vendor, face_name) -> None:
        snap = {
            MUSE_SID: _binding(provider, "some-display"),
            "peer-a": _face(face_name, vendor),
        }
        row = _discover(monkeypatch, snap)[MUSE_SID]
        assert (row.address, row.send_via) == (face_name, "unimatrix-send")

    def test_agy_joined_through_peers_json(self, monkeypatch, home) -> None:
        import json

        (home / "unimatrix" / "peers.json").write_text(json.dumps([
            {"name": "agy-session-cce500f1a1-on-mac-mini", "vendor": "agy", "target": MUSE_SID},
        ]))
        snap = {
            MUSE_SID: _binding("agy", "agy-em-1"),
            "peer-a": _face("agy-session-cce500f1a1-on-mac-mini", "agy"),
        }
        rows = _discover(monkeypatch, snap)
        assert set(rows) == {MUSE_SID}
        assert rows[MUSE_SID].address == "agy-session-cce500f1a1-on-mac-mini"

    def test_peers_json_for_another_target_does_not_join(self, monkeypatch, home) -> None:
        import json

        (home / "unimatrix" / "peers.json").write_text(json.dumps([
            {"name": "agy-x", "vendor": "agy", "target": "other-sid"},
        ]))
        snap = {MUSE_SID: _binding("agy", "agy-em-1"), "peer-a": _face("agy-x", "agy")}
        rows = _discover(monkeypatch, snap)
        assert rows[MUSE_SID].address is None
        assert rows["peer-a"].address == "agy-x"

    def test_two_faces_for_one_sid_leave_no_address(self, monkeypatch, home) -> None:
        snap = {
            MUSE_SID: _binding("muse", "dup"),
            "peer-a": _face("dup", "muse", pid=901),
            "peer-b": _face("dup", "muse", pid=902),
        }
        rows = _discover(monkeypatch, snap)
        assert set(rows) == {MUSE_SID}
        assert rows[MUSE_SID].address is None
        assert rows[MUSE_SID].messaging_available is False

    def test_dead_face_is_not_joined_or_listed(self, monkeypatch, home) -> None:
        snap = {
            MUSE_SID: _binding("muse", "gone"),
            "peer-a": _face("gone", "muse", pid=901),
        }
        monkeypatch.setattr(hr, "snapshot", lambda: snap)
        monkeypatch.setattr(peer_roster, "_process_alive", lambda pid, start_epoch: pid != 901)
        rows = {r.session_id: r for r in peer_roster.build_roster(discovery=True)}
        assert set(rows) == {MUSE_SID}
        assert rows[MUSE_SID].address is None

    def test_face_without_socket_is_not_joined(self, monkeypatch, home) -> None:
        snap = {
            MUSE_SID: _binding("muse", "n"),
            "peer-a": _face("n", "muse", socket=None),
        }
        assert _discover(monkeypatch, snap)[MUSE_SID].address is None

    def test_disabled_router_joins_and_lists_nothing(self, monkeypatch, home) -> None:
        (home / "unimatrix" / "DISABLED").write_text("")
        snap = {
            MUSE_SID: _binding("muse", "n"),
            "peer-a": _face("n", "muse"),
            "peer-b": _face("lone", "agy"),
        }
        rows = _discover(monkeypatch, snap)
        assert set(rows) == {MUSE_SID}
        assert rows[MUSE_SID].address is None


class TestDiscoveryJoinFailure:
    def _boom(self, monkeypatch, home):
        def boom():
            raise RuntimeError("join broke")

        monkeypatch.setattr(peer_roster, "settings_home", boom)
        monkeypatch.setattr(hr, "snapshot", lambda: {MUSE_SID: _binding("muse", "n")})

    def test_join_failure_raises_when_the_caller_asked_for_failures(self, monkeypatch, home) -> None:
        self._boom(monkeypatch, home)
        with pytest.raises(RuntimeError, match="join broke"):
            peer_roster.build_roster(discovery=True, raise_on_failure=True)

    def test_join_failure_degrades_to_unaddressed_rows_by_default(self, monkeypatch, home) -> None:
        self._boom(monkeypatch, home)
        rows = peer_roster.build_roster(discovery=True)
        assert [r.address for r in rows] == [None]


class TestDiscoveryFaceRows:
    def test_unjoined_face_is_its_own_row(self, monkeypatch, home) -> None:
        snap = {"peer-a": _face("lone-muse", "muse", target=MUSE_SID)}
        row = _discover(monkeypatch, snap)[MUSE_SID]
        assert (row.address, row.name, row.kind, row.pid, row.status) == (
            "lone-muse", "lone-muse", "muse", None, "idle")
        assert (row.send_via, row.messaging_available, row.ref, row.is_self) == ("unimatrix-send", True, None, False)

    def test_unjoined_face_without_target_uses_its_own_id(self, monkeypatch, home) -> None:
        rows = _discover(monkeypatch, {"peer-a": _face("lone", "agy")})
        assert set(rows) == {"peer-a"}

    def test_pending_agy_face_is_pending(self, monkeypatch, home) -> None:
        rows = _discover(monkeypatch, {"peer-a": _face("agy-leg", "agy", leg_mode="pending")})
        assert rows["peer-a"].status == "pending"
        assert rows["peer-a"].address == "agy-leg"

    def test_unbound_codex_face_has_no_address(self, monkeypatch, home) -> None:
        rows = _discover(monkeypatch, {"peer-a": _face("codex-x", "codex", target=CODEX_SID)})
        row = rows[CODEX_SID]
        assert (row.kind, row.address, row.send_via, row.messaging_available) == ("codex", None, None, False)

    def test_bound_codex_face_is_dropped_and_keeps_its_own_address(self, monkeypatch, home) -> None:
        binding = hr.HostSessionRegistryRecord(
            pid=11, start_epoch=1000.0, cwd="/repo", name="codex-x", provider="codex",
            unimatrix_address="codex-x", unimatrix_ready=True,
        )
        snap = {CODEX_SID: binding, "peer-a": _face("codex-other", "codex", target=CODEX_SID)}
        rows = _discover(monkeypatch, snap)
        assert set(rows) == {CODEX_SID}
        assert (rows[CODEX_SID].address, rows[CODEX_SID].send_via) == ("codex-x", "unimatrix-send")

    def test_far_and_transport_faces_are_dropped(self, monkeypatch, home) -> None:
        snap = {
            "mirror": _face("claude-win", None, cwd="\\\\machine-a\\share\\repo", far=True, box="machine-a"),
            "far-muse": _face("far-muse", "muse", far=True, box="machine-a"),
            "transport": _face("unimatrix-transport-1", "transport", transport=True),
            "local": _face("keep", "muse"),
        }
        assert set(_discover(monkeypatch, snap)) == {"local"}

    def test_far_windows_cwd_mirror_is_dropped_under_the_default_roster_filter(self, monkeypatch, home) -> None:
        snap = {"mirror": _face("claude-win", "claude", cwd="\\\\machine-a\\share\\repo", far=True, box="machine-a")}
        monkeypatch.setattr(hr, "snapshot", lambda: snap)
        assert peer_roster.build_roster(discovery=True) == []

    def test_repo_root_filters_binding_and_face_rows_by_cwd(self, monkeypatch, home) -> None:
        snap = {
            MUSE_SID: _binding("muse", "in-repo", sid_cwd="/repo/a"),
            "f1": _face("in-repo", "muse", cwd="/repo/a"),
            "f2": _face("elsewhere", "agy", cwd="/repo/b"),
            "f3": _face("here", "agy", cwd="/repo/a/sub"),
        }
        rows = _discover(monkeypatch, snap, repo_root="/repo/a")
        assert set(rows) == {MUSE_SID, "f3"}

    def test_joined_row_outside_repo_root_hides_its_face_too(self, monkeypatch, home) -> None:
        snap = {
            MUSE_SID: _binding("muse", "n", sid_cwd="/repo/b"),
            "f1": _face("n", "muse", cwd="/repo/a"),
        }
        assert _discover(monkeypatch, snap, repo_root="/repo/a") == {}


class TestJoinedDiscoveryFields:
    def test_local_row_box_is_the_unimatrix_local_box(self, monkeypatch, home) -> None:
        paths = peer_roster._unimatrix_module("paths")
        row = _discover(monkeypatch, {"sid-a": _record("agent-klabauter-57", "/sock/a.sock")})["sid-a"]
        assert row.box == paths.local_box() and row.provider == "claude"

    def test_same_name_claude_pair_is_never_conflated(self, monkeypatch, home) -> None:
        snap = {"sid-a": _record("dup-1", "/sock/a.sock"), "sid-b": _record("dup-1", "/sock/b.sock")}
        rows = _discover(monkeypatch, snap)
        assert set(rows) == {"sid-a", "sid-b"}
        assert (rows["sid-a"].unimatrix_address, rows["sid-b"].unimatrix_address) == (None, None)
        assert (rows["sid-a"].ready, rows["sid-b"].ready) == (False, False)

    def test_same_name_bindings_join_distinct_faces_by_session_id(self, monkeypatch, home) -> None:
        other = "01b00000-0000-7000-8000-000000000002"
        snap = {
            MUSE_SID: _binding("muse", "twin"),
            other: _binding("muse", "twin"),
            "f1": _face("twin-one", "muse", target=MUSE_SID, socket="/s/1"),
            "f2": _face("twin-two", "muse", target=other, socket="/s/2"),
        }
        rows = _discover(monkeypatch, snap)
        assert rows[MUSE_SID].unimatrix_address == "twin-one"
        assert rows[other].unimatrix_address == "twin-two"
        assert rows[MUSE_SID].provider == "muse"

    def test_foreign_box_twin_keeps_its_box_and_never_takes_the_local_address(self, monkeypatch, home) -> None:
        local = peer_roster._local_box()
        snap = {
            "sid-a": _record("shared-1", "/sock/a.sock"),
            "peer-far": _face("shared-1", "claude", box="Elsewhere.local", far=True, cwd="/repo"),
        }
        monkeypatch.setattr(hr, "snapshot", lambda: snap)
        rows = {r.session_id: r for r in peer_roster.build_roster("/repo")}
        assert rows["sid-a"].box == local and rows["sid-a"].unimatrix_address == "shared-1"
        assert rows["peer-far"].box == "elsewhere"
        assert rows["peer-far"].unimatrix_address == "shared-1.elsewhere"

    def test_ready_follows_endpoint_existence(self, monkeypatch, home, tmp_path) -> None:
        live = tmp_path / "live.sock"
        live.write_text("")
        snap = {"sid-a": _record("up-1", str(live)), "sid-b": _record("down-1", str(tmp_path / "gone.sock"))}
        rows = _discover(monkeypatch, snap)
        assert (rows["sid-a"].ready, rows["sid-b"].ready) == (True, False)

    def test_repo_is_the_git_root_of_the_registry_cwd_only(self, monkeypatch, home, tmp_path) -> None:
        (tmp_path / "proj" / ".git").mkdir(parents=True)
        (tmp_path / "proj" / "sub" / "deep").mkdir(parents=True)
        snap = {"sid-a": _record("r-1", "/sock/a.sock", cwd=str(tmp_path / "proj" / "sub" / "deep")),
                "f": _face("lone", "agy", cwd=str(tmp_path / "proj"))}
        rows = _discover(monkeypatch, snap)
        assert rows["sid-a"].repo == str(tmp_path / "proj")
        assert rows["f"].repo is None

    def test_codex_binding_carries_its_projected_address_and_readiness(self, monkeypatch, home) -> None:
        binding = hr.HostSessionRegistryRecord(pid=11, start_epoch=1000.0, cwd="/repo/c", name="codex-n",
                                            provider="codex", unimatrix_address="codex-n", unimatrix_ready=True)
        row = _discover(monkeypatch, {CODEX_SID: binding})[CODEX_SID]
        assert (row.provider, row.unimatrix_address, row.ready) == ("codex", "codex-n", True)


class TestDiscoveryRowFields:
    def test_claude_row_sends_via_sendmessage_and_lists_other_repos(self, monkeypatch, home) -> None:
        snap = {
            "sid-a": _record("agent-klabauter-57", "/sock/a.sock", cwd="/repo/agent-klabauter"),
            "sid-b": _record("other-12", "/sock/b.sock", cwd="/repo/other"),
        }
        monkeypatch.setattr(peer_roster.os, "getcwd", lambda: "/repo/agent-klabauter")
        rows = _discover(monkeypatch, snap)
        assert set(rows) == {"sid-a", "sid-b"}
        assert all(r.send_via == "SendMessage" and r.messaging_available for r in rows.values())

    def test_messaging_available_is_per_row_and_never_true_without_an_address(self, monkeypatch, home) -> None:
        snap = {
            "sid-a": _record("agent-klabauter-57", "/sock/a.sock"),
            MUSE_SID: _binding("muse", "unjoined"),
            "f": _face("lone", "agy"),
            "c": _face("codex-x", "codex", target=CODEX_SID),
        }
        rows = _discover(monkeypatch, snap)
        assert rows[MUSE_SID].messaging_available is False
        assert rows["sid-a"].messaging_available is True
        for row in rows.values():
            assert row.messaging_available == (row.address is not None)
            assert (row.send_via is None) == (row.address is None)

    def test_worker_rows_have_no_messaging(self, monkeypatch, home) -> None:
        from coordinator_core.codex_runner import roster

        monkeypatch.setattr(
            roster, "live_records",
            lambda: [{"run_id": "r1", "mode": "exec", "cwd": "/repo", "pid": 9, "provider": "agy"}],
        )
        rows = _discover(monkeypatch, {"sid": _record("c-1", "/sock/a.sock")})
        assert rows["agy:r1"].messaging_available is False

    def test_default_mode_ignores_faces_the_way_it_always_did(self, monkeypatch, home) -> None:
        snap = {
            "sid-a": _record("agent-klabauter-57", "/sock/a.sock", cwd="/repo/agent-klabauter"),
            "peer-a": _face("lone", "muse", cwd="/repo/agent-klabauter"),
        }
        monkeypatch.setattr(hr, "snapshot", lambda: snap)
        rows = {r.session_id: r for r in peer_roster.build_roster("/repo/agent-klabauter")}
        assert set(rows) == {"sid-a", "peer-a"}
        assert rows["peer-a"].address.startswith("lone [")
        assert all(r.send_via is None and r.messaging_available for r in rows.values())


def test_roster_liveness_reads_named_pids_never_enumerates_the_box(monkeypatch):
    from coordinator_core.session import core, peer_roster as pr

    def no_scan(*_a, **_k):
        raise AssertionError("whole-box process_iter scan")

    monkeypatch.setattr(core.psutil, "process_iter", no_scan)
    calls = []
    monkeypatch.setattr(core, "stable_pid_alive", lambda pid, lstart, epoch, **k: calls.append(pid) or True)
    real = _REAL_PROCESS_ALIVE
    with pr._liveness_snapshot():
        assert real(5, 100.0) and real(5, 100.0) and real(6, 100.0)
    assert calls == [5, 6]


class TestCutReads:
    def _snap(self, monkeypatch):
        snap = {
            "sid-a": _record("c-1", "/sock/a.sock", cwd="/repo/agent-klabauter", pid=11),
            "sid-b": _record("c-2", "/sock/b.sock", cwd="/repo/agent-klabauter/sub", pid=12),
        }
        monkeypatch.setattr(hr, "snapshot", lambda: snap)
        monkeypatch.setattr(hr, "self_record", lambda: None)

    def test_one_registry_scan_and_no_argv_read_without_roles(self, monkeypatch) -> None:
        from coordinator_core.session import host_session_registry as er

        self._snap(monkeypatch)
        scans, argv = [], []
        monkeypatch.setattr(er, "snapshot", lambda *a, **k: scans.append(1) or {})
        monkeypatch.setattr(peer_roster, "_cmdline_of", lambda pid: argv.append(pid))
        rows = peer_roster.build_roster("/repo/agent-klabauter", roles=False)
        assert len(rows) == 2 and argv == [] and scans == []
        assert {r.role for r in rows} == {peer_roster.ROLE_EM}

    def test_default_roles_scan_the_registry_once_inside_one_snapshot(self, monkeypatch) -> None:
        from coordinator_core.session import host_session_registry as er

        self._snap(monkeypatch)
        scans = []
        monkeypatch.setattr(er, "snapshot", lambda *a, **k: scans.append(1) or {})
        peer_roster.build_roster("/repo/agent-klabauter")
        assert scans == [1]

    def test_roles_false_rows_equal_default_rows_except_role(self, monkeypatch) -> None:
        from dataclasses import asdict

        self._snap(monkeypatch)
        with_roles = [asdict(r) for r in peer_roster.build_roster("/repo/agent-klabauter")]
        without = [asdict(r) for r in peer_roster.build_roster("/repo/agent-klabauter", roles=False)]
        for row in with_roles + without:
            row.pop("role"), row.pop("running_seconds")
        assert with_roles == without

    def test_memos_do_not_outlive_one_call(self, monkeypatch) -> None:
        self._snap(monkeypatch)
        peer_roster.build_roster("/repo/agent-klabauter")
        assert peer_roster._CALL_MEMO.get() is None

    def test_repo_of_and_normalize_run_once_per_distinct_input(self, monkeypatch) -> None:
        calls = []
        real = peer_roster.os.path.realpath
        monkeypatch.setattr(peer_roster.os.path, "realpath", lambda p: calls.append(p) or real(p))
        self._snap(monkeypatch)
        peer_roster.build_roster("/repo/agent-klabauter", roles=False)
        assert calls.count("/repo/agent-klabauter") == 1


def test_a_foreign_address_carries_its_box_suffix_once(monkeypatch):
    monkeypatch.setattr(peer_roster, "_local_box", lambda: "mac-mini")
    monkeypatch.setattr(peer_roster, "_endpoint_exists", lambda endpoint: True)
    assert peer_roster._sendable("em-1", "machine-a", "/s") == ("em-1.machine-a", True)
    assert peer_roster._sendable("em-1.Machine-a", "machine-a", "/s") == ("em-1.Machine-a", True)
    assert peer_roster._sendable("em-1", "mac-mini", "/s") == ("em-1", True)
