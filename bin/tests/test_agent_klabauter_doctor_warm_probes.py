"""
bin.tests.test_agent_klabauter_doctor_warm_probes — Unit tests for agent-klabauter.warm.residency (C5a).

Covers `_run_probe_warm_residency` — resident warm server enumeration via
psutil.process_iter cmdline matching, plus its REACHABLE/ORPHAN classification
using the two connect-and-close reachability primitives —
`_warm_check_pipe_reachable` (Windows named pipe) and
`_warm_check_socket_reachable` (POSIX AF_UNIX, delegating to
`election.probe_endpoint`).

Loads bin/agent-klabauter-doctor-probe.py as a module via importlib, matching the
existing `_make_fake_psutil` pattern in test_agent_klabauter_doctor_new_probes.py. No
test spawns a real warm server; the aggregation tests monkeypatch BOTH
primitives (`_stub_reachability`) so classification is deterministic and
platform-independent whichever host runs them.

`TestWarmSocketReachabilityPrimitive` is the exception and the reason the
POSIX leg is cheaper to trust than the Windows one: an AF_UNIX endpoint is a
file a test can bind and abandon, so live / stale / absent are all reachable
against REAL sockets with no stub at all.

Covered:
  AC7  — a resident server whose pipe is unaddressable is reported ORPHAN, not
         silently PASS.
  AC9  — breadcrumb absence yields per-server "cannot_tell", never a claim of
         "no server running".
  AC10 — the orphan-path remediation names no action ("warm-engine-stop" does
         not appear).
  Re-run of test_selector_default_returns_every_manifest_probe (AC6) lives in
  coordinator_core/tests/test_agent_klabauter_doctor_probe_selectors.py, not here — the
  manifest addition self-registers via that test's own `_IMPLEMENTED_IDS`
  derivation.

Spec backlink: docs/plans/2026-08-19-warm-engine-gets-an-honest-instrument.md § C5a.
"""

from __future__ import annotations

import importlib.util
import socket
import sys
from pathlib import Path
from types import ModuleType
from typing import Optional

import pytest

_REPO_ROOT = Path(__file__).parent.parent.parent.resolve()
_BIN_PROBE = _REPO_ROOT / "bin" / "agent-klabauter-doctor-probe.py"


def _load_probe_module() -> Optional[ModuleType]:
    if not _BIN_PROBE.exists():
        return None
    _KEY = "agent_klabauter_doctor_probe_warm_probes_unit"
    spec = importlib.util.spec_from_file_location(_KEY, _BIN_PROBE)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[_KEY] = mod
    try:
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
    except Exception:
        sys.modules.pop(_KEY, None)
        return None
    return mod


def _require_module() -> ModuleType:
    mod = _load_probe_module()
    if mod is None:
        pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk or not importable")
    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))
    try:
        import coordinator_core  # noqa: F401
        import coordinator_core.warm.breadcrumb  # noqa: F401
        import coordinator_core.warm.election  # noqa: F401
        import coordinator_core.warm.skew  # noqa: F401
        import coordinator_core.session.core  # noqa: F401
    except ImportError:
        pytest.skip("coordinator_core.warm not importable in this environment")
    return mod  # type: ignore[return-value]


def _is_parseable_probe_result(r: object) -> bool:
    return (
        hasattr(r, "probe")
        and hasattr(r, "status")
        and hasattr(r, "detail")
        and hasattr(r, "remediation")
        and isinstance(r.probe, str) and len(r.probe) > 0  # type: ignore[union-attr]
        and isinstance(r.status, str) and len(r.status) > 0  # type: ignore[union-attr]
    )


class _FakeProc:

    def __init__(self, info: dict) -> None:
        self.info = info


def _make_fake_psutil(procs):
    import types

    fake = types.ModuleType("psutil")
    fake.process_iter = lambda attrs=None: iter(_FakeProc(p) for p in procs)
    return fake


def _server_cmdline(engine_root: Path) -> list[str]:
    script = engine_root / "coordinator_core" / "warm" / "server.py"
    return ["python.exe", str(script)]


def _stub_pipe_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.warm import election, skew

    monkeypatch.setattr(skew, "compute_client_token", lambda engine_root: "stub-token")
    monkeypatch.setattr(
        election, "pipe_name", lambda token, engine_clone=None: r"\\.\pipe\stub-" + str(token)
    )
    monkeypatch.setattr(
        election, "socket_path", lambda token, engine_clone=None: Path("/stub") / f"{token}.sock"
    )


def _stub_reachability(monkeypatch: pytest.MonkeyPatch, mod: ModuleType, classification: str) -> None:
    reachable_tuple = {
        "reachable": (True, False),
        "orphan": (False, False),
        "cannot_tell": (None, True),
    }[classification if classification != "orphan_no_endpoint" else "orphan"]
    monkeypatch.setattr(mod, "_warm_check_pipe_reachable", lambda pipe: reachable_tuple)
    monkeypatch.setattr(
        mod, "_warm_check_socket_reachable", lambda sock, election_module: classification
    )


class TestWarmResidencyProbe:

    def test_no_resident_servers_is_pass(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = _require_module()

        fake_psutil = _make_fake_psutil([])
        monkeypatch.setitem(sys.modules, "psutil", fake_psutil)

        result = mod._run_probe_warm_residency(tmp_path)

        assert _is_parseable_probe_result(result)
        assert result.probe == "agent-klabauter.warm.residency"
        assert result.status == mod._PASS
        assert result.data["servers"] == []

    def test_reachable_server_is_pass(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = _require_module()

        engine_root = tmp_path / "engine"
        procs = [{"pid": 111, "create_time": 0.0, "cmdline": _server_cmdline(engine_root)}]
        fake_psutil = _make_fake_psutil(procs)
        monkeypatch.setitem(sys.modules, "psutil", fake_psutil)
        _stub_pipe_resolution(monkeypatch)
        _stub_reachability(monkeypatch, mod, "reachable")

        result = mod._run_probe_warm_residency(tmp_path)

        assert _is_parseable_probe_result(result)
        assert result.status == mod._PASS
        assert result.required is True
        assert len(result.data["servers"]) == 1
        assert result.data["servers"][0]["classification"] == "reachable"
        assert result.data["servers"][0]["pid"] == 111

    def test_resident_unaddressable_server_is_orphan_not_pass(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC7 — the load-bearing case: a resident-but-unreachable server must
        be reported ORPHAN via DEGRADED, never silently PASS."""
        mod = _require_module()

        engine_root = tmp_path / "engine"
        procs = [{"pid": 222, "create_time": 0.0, "cmdline": _server_cmdline(engine_root)}]
        fake_psutil = _make_fake_psutil(procs)
        monkeypatch.setitem(sys.modules, "psutil", fake_psutil)
        _stub_pipe_resolution(monkeypatch)
        _stub_reachability(monkeypatch, mod, "orphan")

        result = mod._run_probe_warm_residency(tmp_path)

        assert _is_parseable_probe_result(result)
        assert result.status == mod._DEGRADED, (
            f"Expected DEGRADED for a resident-but-unreachable server, got {result.status!r}"
        )
        assert result.required is True
        assert result.data["orphan_pids"] == [222]
        assert result.data["servers"][0]["classification"] == "orphan"

    def test_orphan_remediation_names_no_action(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = _require_module()

        engine_root = tmp_path / "engine"
        procs = [{"pid": 333, "create_time": 0.0, "cmdline": _server_cmdline(engine_root)}]
        fake_psutil = _make_fake_psutil(procs)
        monkeypatch.setitem(sys.modules, "psutil", fake_psutil)
        _stub_pipe_resolution(monkeypatch)
        _stub_reachability(monkeypatch, mod, "orphan")

        result = mod._run_probe_warm_residency(tmp_path)

        assert "warm-engine-stop" not in result.remediation, (
            f"Orphan remediation must not name the stop mechanism directly: {result.remediation!r}"
        )
        assert result.remediation != "—"

    def test_breadcrumb_absent_yields_cannot_tell_not_no_server_running(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = _require_module()

        engine_root = tmp_path / "engine"
        procs = [{"pid": 444, "create_time": 0.0, "cmdline": _server_cmdline(engine_root)}]
        fake_psutil = _make_fake_psutil(procs)
        monkeypatch.setitem(sys.modules, "psutil", fake_psutil)
        _stub_pipe_resolution(monkeypatch)
        _stub_reachability(monkeypatch, mod, "reachable")

        result = mod._run_probe_warm_residency(tmp_path)

        assert _is_parseable_probe_result(result)
        server_row = result.data["servers"][0]
        assert server_row["breadcrumb_state"] == "cannot_tell"
        assert "no server running" not in result.detail.lower()
        assert "no server running" not in result.remediation.lower()

    def test_reachability_indeterminate_reports_cannot_tell_required_true(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = _require_module()

        engine_root = tmp_path / "engine"
        procs = [{"pid": 555, "create_time": 0.0, "cmdline": _server_cmdline(engine_root)}]
        fake_psutil = _make_fake_psutil(procs)
        monkeypatch.setitem(sys.modules, "psutil", fake_psutil)
        _stub_pipe_resolution(monkeypatch)
        _stub_reachability(monkeypatch, mod, "cannot_tell")

        result = mod._run_probe_warm_residency(tmp_path)

        assert _is_parseable_probe_result(result)
        assert result.skipped is True
        assert result.required is True
        assert result.data["servers"][0]["classification"] == "cannot_tell"

    def test_psutil_missing_is_info_skipped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = _require_module()

        real_import = __import__

        def _fail_psutil_import(name, *args, **kwargs):
            if name == "psutil":
                raise ImportError("no psutil")
            return real_import(name, *args, **kwargs)

        monkeypatch.setitem(sys.modules, "psutil", None)
        monkeypatch.setattr("builtins.__import__", _fail_psutil_import)

        result = mod._run_probe_warm_residency(tmp_path)

        assert _is_parseable_probe_result(result)
        assert result.status == mod._INFO
        assert result.skipped is True

    def test_agent_klabauter_root_none_is_info_skipped(self) -> None:
        mod = _require_module()

        result = mod._run_probe_warm_residency(None)

        assert _is_parseable_probe_result(result)
        assert result.status == mod._INFO
        assert result.skipped is True


@pytest.fixture
def short_sock_dir():
    import shutil
    import tempfile

    base = tempfile.mkdtemp(prefix="wsr", dir="/tmp")
    try:
        yield Path(base)
    finally:
        shutil.rmtree(base, ignore_errors=True)


@pytest.mark.skipif(
    not hasattr(socket, "AF_UNIX"),
    reason="AF_UNIX is not exposed by CPython's socket module on Windows",
)
class TestWarmSocketReachabilityPrimitive:
    """`_warm_check_socket_reachable` — the POSIX leg, against REAL AF_UNIX sockets.

    These are the tests that cannot be written on the Windows leg: an
    AF_UNIX endpoint is a file the test can create, bind, and abandon, so
    every state is reachable without a monkeypatch. The classification tests
    above stub the primitive; these exercise it.

    Linux is UNEXERCISED — no Linux box is reachable from this fleet
    (PM, 2026-08-26). `election.probe_endpoint` is POSIX-general and these
    tests will run there unchanged, but running-there is not the same as
    having-run-there and this file does not claim it.
    """

    def test_live_listener_reads_reachable(self, short_sock_dir: Path) -> None:
        mod = _require_module()
        import socket

        from coordinator_core.warm import election

        sock_path = short_sock_dir / "live.sock"
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            srv.bind(str(sock_path))
            srv.listen(1)
            assert mod._warm_check_socket_reachable(sock_path, election) == mod._REACH_REACHABLE
        finally:
            srv.close()

    def test_stale_socket_file_with_no_listener_is_the_orphan_signal(
        self, short_sock_dir: Path
    ) -> None:
        """AC: a socket file whose listener has exited classifies as orphan.

        Bind, listen, then close WITHOUT unlinking — exactly the corpse a
        killed server leaves behind. `connect` then gets ECONNREFUSED, the
        only proof of staleness POSIX offers.
        """
        mod = _require_module()
        import socket

        from coordinator_core.warm import election

        sock_path = short_sock_dir / "stale.sock"
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(sock_path))
        srv.listen(1)
        srv.close()

        assert sock_path.exists(), "the corpse must survive close() for this to be the stale case"
        assert mod._warm_check_socket_reachable(sock_path, election) == mod._REACH_ORPHAN

    def test_absent_endpoint_is_distinct_from_a_refused_one(self, short_sock_dir: Path) -> None:
        """AC: PROBE_ABSENT does not silently render as the refused-orphan signal.

        Both are unreachable, but "no endpoint was ever found" and "an
        endpoint refused the connection" are different evidence, and the
        probe's detail string names them separately.
        """
        mod = _require_module()

        from coordinator_core.warm import election

        result = mod._warm_check_socket_reachable(short_sock_dir / "nothing-here.sock", election)
        assert result == mod._REACH_ORPHAN_NO_ENDPOINT
        assert result != mod._REACH_ORPHAN

    def test_absent_endpoint_survives_into_the_probe_detail_string(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = _require_module()

        engine_root = tmp_path / "engine"
        procs = [{"pid": 777, "create_time": 0.0, "cmdline": _server_cmdline(engine_root)}]
        monkeypatch.setitem(sys.modules, "psutil", _make_fake_psutil(procs))
        _stub_pipe_resolution(monkeypatch)
        _stub_reachability(monkeypatch, mod, "orphan_no_endpoint")
        monkeypatch.setattr(mod.sys, "platform", "linux")

        result = mod._run_probe_warm_residency(tmp_path)

        assert _is_parseable_probe_result(result)
        assert result.status == mod._DEGRADED
        assert result.data["servers"][0]["classification"] == mod._REACH_ORPHAN_NO_ENDPOINT
        assert "no endpoint" in result.detail.lower()
        assert "warm-engine-stop" not in result.remediation.lower()

    def test_probe_cap_bounds_per_resident_connect_cost(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = _require_module()

        engine_root = tmp_path / "engine"
        over = mod._WARM_REACHABILITY_PROBE_CAP + 3
        procs = [
            {"pid": 1000 + i, "create_time": 0.0, "cmdline": _server_cmdline(engine_root)}
            for i in range(over)
        ]
        monkeypatch.setitem(sys.modules, "psutil", _make_fake_psutil(procs))
        _stub_pipe_resolution(monkeypatch)
        _stub_reachability(monkeypatch, mod, "reachable")

        result = mod._run_probe_warm_residency(tmp_path)

        rows = result.data["servers"]
        assert len(rows) == over
        assert all(r["classification"] == mod._REACH_REACHABLE
                   for r in rows[: mod._WARM_REACHABILITY_PROBE_CAP])
        assert all(r["classification"] == mod._REACH_CANNOT_TELL
                   for r in rows[mod._WARM_REACHABILITY_PROBE_CAP:])
        assert result.skipped is True
