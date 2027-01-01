"""box_memory.admit/register/release: engine-side admission over a fake host, dispatched through the IPC chokepoint."""
import asyncio
import dataclasses
from types import SimpleNamespace

import pytest

from coordinator_core import ipc
from coordinator_core.bash_guards import _heavy_command_class as hcc
from coordinator_core.ops import box_memory_admit  # noqa: F401  (registers the ops)

OPS = ("box_memory.admit", "box_memory.register", "box_memory.release")
GIB = 1024 ** 3


@dataclasses.dataclass
class _Status:
    avail_phys: int
    commit_used: int = 0


class _Host:
    GIB = GIB

    def __init__(self, avail_gib, reserved_gib: float = 0.0) -> None:
        self.status = _Status(int(avail_gib * GIB))
        self.reserved = int(reserved_gib * GIB)
        self.rows = {}
        self.locked = 0

    def admission_file(self) -> str:
        return "fake-admission"

    def read_recorded_peak(self, path, key) -> None:
        return None

    def read_memory_status(self) -> _Status:
        return self.status

    def admission_lock(self, path):
        host = self

        class _Lock:
            def __enter__(self) -> None:
                host.locked += 1

            def __exit__(self, *a) -> bool:
                return False

        return _Lock()

    def reserved_bytes(self, path) -> int:
        return self.reserved

    def admit(self, peak_bytes, status) -> SimpleNamespace:
        return SimpleNamespace(admit=status.avail_phys >= peak_bytes, need_avail=peak_bytes)

    def top_holders(self, path, n):
        return []

    def register_command(self, path, key, pid, peak_gib) -> None:
        self.rows[(key, pid)] = peak_gib

    def release_command(self, path, key, pid) -> None:
        self.rows.pop((key, pid), None)


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> _Host:
    h = _Host(avail_gib=8)
    monkeypatch.setattr(hcc, "_load_box_memory_host", lambda: h)
    return h


@pytest.mark.parametrize("cores", [0, 1, 2])
def test_admit_refuses_a_cores_property_as_unknown(host, cores) -> None:
    d = _call("box_memory.admit", {"key": "k", "default_peak_gib": 1.0, "register_pid": 9, "cores": cores})
    assert "error" in d and "result" not in d and host.rows == {}
    assert "cores" not in box_memory_admit._ADMIT_SCHEMA["properties"]


def _call(method, params):
    msg = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    return asyncio.run(ipc.dispatch_message(msg))


def test_every_op_is_registered_in_every_registry() -> None:
    from coordinator_core.authz.classification import OP_CLASSIFICATION, OpClass
    from coordinator_core.op_scopes import _OP_KEY_SCOPE
    from coordinator_core.ops import _EAGER_OP_MODULES
    from coordinator_core.ops._registry_map import OP_MODULE_MAP

    eager = {m for m, _ in _EAGER_OP_MODULES}
    for op in OPS:
        assert op in ipc._REGISTRY
        assert OP_MODULE_MAP[op] == "coordinator_core.ops.box_memory_admit"
        assert OP_MODULE_MAP[op] in eager
        assert _OP_KEY_SCOPE[op] == "none"
        assert OP_CLASSIFICATION[op] is OpClass.MUTATING


def test_admit_returns_the_measured_verdict_and_writes_the_reservation(host) -> None:
    d = _call("box_memory.admit", {"key": "k", "default_peak_gib": 1.0, "register_pid": 9})
    assert "error" not in d
    r = d["result"]
    assert r["admitted"] is True and r["measured"] is True
    assert r["key"] == "k" and r["peak_gib"] == 1.0 and r["reason"].startswith("ADMIT k")
    assert host.rows == {("k", 9): 1.0}
    assert host.locked == 1


def test_admit_op_route_admits_over_reserved_cores_and_still_refuses_real_ram_contention(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The public `box_memory.admit` op over the real host: cores far over budget never hold; a RAM shortfall does."""
    import os

    real = hcc._load_box_memory_host()
    ledger = tmp_path / "admission.jsonl"
    monkeypatch.setattr(hcc, "_load_box_memory_host", lambda: real)
    monkeypatch.setattr(real, "admission_file", lambda: ledger)
    monkeypatch.setattr(real, "default_cpu_budget", lambda: 1)
    monkeypatch.setattr(real, "read_memory_status", lambda: real.MemoryStatus(
        100 * GIB, 128 * GIB, 0, 200 * GIB))
    real.register_command(ledger, "peer", os.getppid(), 0.01, cores=64)
    r = _call("box_memory.admit", {"key": "k", "default_peak_gib": 1.0})["result"]
    assert r["admitted"] is True and not r["reason"].startswith("HOLD"), r
    monkeypatch.setattr(real, "read_memory_status", lambda: real.MemoryStatus(
        2 * GIB, 128 * GIB, 0, 200 * GIB))
    r = _call("box_memory.admit", {"key": "k", "default_peak_gib": 40.0})["result"]
    assert r["admitted"] is False and r["reason"].startswith("HOLD k: need") and "cpu" not in r["reason"]


def _op_with_parent_reservation(tmp_path, monkeypatch: pytest.MonkeyPatch, row_key: str, avail_gib: int, cores: int = 1):
    """Real host: this process's parent holds 22.74 GiB under `row_key`; the op asks 23.06 GiB for key `k`."""
    import os

    real = hcc._load_box_memory_host()
    ledger = tmp_path / "admission.jsonl"
    monkeypatch.setattr(hcc, "_load_box_memory_host", lambda: real)
    monkeypatch.setattr(real, "admission_file", lambda: ledger)
    monkeypatch.setattr(real, "default_cpu_budget", lambda: 1)
    monkeypatch.setattr(real, "read_memory_status", lambda: real.MemoryStatus(
        avail_gib * GIB, 256 * GIB, 0, 400 * GIB))
    # A live holding counts as measured RSS, so the parent must measure at its declared peak.
    parent = os.getppid()
    rss = lambda pid: 22.74 * 1024 if pid == parent else 0.0
    decide = real.decision_reserved_bytes
    monkeypatch.setattr(real, "tree_rss_mb", rss)
    monkeypatch.setattr(real, "decision_reserved_bytes", lambda path, **kw: decide(path, **{"rss_fn": rss, **kw}))
    real.register_command(ledger, row_key, parent, 22.74, cores=cores)
    return _call("box_memory.admit", {"key": "k", "default_peak_gib": 23.06})["result"]


def test_admit_op_charges_a_parent_reservation_once_but_a_foreign_one_in_full(tmp_path, monkeypatch) -> None:
    own = _op_with_parent_reservation(tmp_path / "a", monkeypatch, "k", 40)
    assert own["admitted"] is True, own
    foreign = _op_with_parent_reservation(tmp_path / "b", monkeypatch, "other", 40)
    assert foreign["admitted"] is False and foreign["reason"].startswith("HOLD k: need")


def test_admit_op_with_an_ancestor_over_the_core_budget_admits(tmp_path, monkeypatch) -> None:
    r = _op_with_parent_reservation(tmp_path, monkeypatch, "k", 40, cores=64)
    assert r["admitted"] is True and "HOLD" not in r["reason"], r


def _own_grant_op_host(host, own_session: str) -> None:
    """57.9 GiB free; 37.1 GiB reserved of which a 22 GiB grant-held (pid None) row belongs to `own_session`."""
    host.status = _Status(int(57.9 * GIB))
    host.reserved = int(37.1 * GIB)
    host.decision_reserved_bytes = lambda path: int(37.1 * GIB)
    host.tree_rss_mb = host.pid_alive = host.pid_create_time = host.pid_image = None
    host._holdings = lambda *a: [
        {"session_id": own_session, "run": "k", "pid": None, "bytes": 22 * GIB, "grant_issuer_session_id": "gem-169"},
        {"session_id": "peer", "run": "peer-run", "pid": 5, "bytes": int(15.1 * GIB)},
    ]
    host.admit = lambda peak_bytes, status: SimpleNamespace(
        admit=status.avail_phys >= peak_bytes, need_avail=int(27.5 * GIB) if peak_bytes else 0)


def _authenticate_caller(monkeypatch: pytest.MonkeyPatch, caller: str) -> None:
    from coordinator_core.group_em import box_registry, slot_grant

    monkeypatch.setattr(box_registry, "admission_session_id", lambda requested=None: caller)
    monkeypatch.setattr(
        slot_grant, "own_admission_selector",
        lambda sid, run, peak_mb: {"grant": {"issuer_session_id": "gem-169", "declared_peak_mb": 22 * 1024}})


def test_admit_op_credits_the_callers_own_grant_and_still_counts_a_foreign_one(
    host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same request, same ledger: admits for the grant's owner, holds when the 22 GiB row is foreign."""
    _authenticate_caller(monkeypatch, "goalnet-em")
    _own_grant_op_host(host, "goalnet-em")
    own = _call("box_memory.admit", {"key": "k", "default_peak_gib": 22.0})["result"]
    assert own["admitted"] is True, own
    _own_grant_op_host(host, "someone-else")
    foreign = _call("box_memory.admit", {"key": "k", "default_peak_gib": 22.0})["result"]
    assert foreign["admitted"] is False and foreign["reason"].startswith("HOLD k: need")


def test_admit_without_register_pid_writes_nothing(host) -> None:
    r = _call("box_memory.admit", {"key": "k", "default_peak_gib": 1.0})["result"]
    assert r["admitted"] is True and host.rows == {}


def test_admit_refuses_with_a_hold_when_headroom_is_short_and_writes_nothing(host) -> None:
    host.reserved = int(7.5 * GIB)
    r = _call("box_memory.admit", {"key": "k", "default_peak_gib": 4.0, "register_pid": 9})["result"]
    assert r["admitted"] is False and r["measured"] is True and r["reason"].startswith("HOLD k")
    assert host.rows == {}


def test_admit_never_waits_for_a_slot(host, monkeypatch: pytest.MonkeyPatch) -> None:
    host.status = _Status(0)
    monkeypatch.setattr(hcc, "_wait_for_slot", lambda *a, **k: pytest.fail("slot wait inside the engine"))
    r = _call("box_memory.admit", {"key": "k", "default_peak_gib": 64.0, "register_pid": 9, "session_id": "s"})["result"]
    assert r["admitted"] is False


def test_a_host_permission_error_is_an_error_envelope_not_an_admit(host, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom():
        raise PermissionError("denied")

    monkeypatch.setattr(host, "read_memory_status", boom)
    d = _call("box_memory.admit", {"key": "k", "default_peak_gib": 1.0, "register_pid": 9})
    assert "error" in d and "result" not in d
    assert host.rows == {}


@pytest.mark.parametrize("params", [
    {"default_peak_gib": 1.0},
    {"key": "k"},
    {"key": "k", "default_peak_gib": 1.0, "extra": 1},
    {"key": "k", "default_peak_gib": "1"},
    {"key": "k", "default_peak_gib": 1.0, "register_pid": True},
    {"key": "k", "default_peak_gib": 0},
])
def test_admit_rejects_malformed_params(host, params) -> None:
    d = _call("box_memory.admit", params)
    assert "error" in d and host.rows == {}


def test_register_then_release_round_trip(host) -> None:
    assert _call("box_memory.register", {"key": "k", "peak_gib": 2.0, "pid": 5})["result"] == {"ok": True}
    assert host.rows == {("k", 5): 2.0}
    assert _call("box_memory.release", {"key": "k", "pid": 5})["result"] == {"ok": True}
    assert host.rows == {}


def test_register_reports_a_write_failure_as_not_ok(host, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*a):
        raise OSError("disk")

    monkeypatch.setattr(host, "register_command", fail)
    assert _call("box_memory.register", {"key": "k", "peak_gib": 2.0, "pid": 5})["result"] == {"ok": False}


def test_release_of_an_unwritable_file_still_reports_ok(host, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*a):
        raise OSError("disk")

    monkeypatch.setattr(host, "release_command", fail)
    assert _call("box_memory.release", {"key": "k", "pid": 5})["result"] == {"ok": True}


@pytest.fixture
def dials(monkeypatch: pytest.MonkeyPatch):
    calls, rows = [], []
    monkeypatch.setattr(hcc, "_engine_call", lambda method, params: calls.append(method))
    from coordinator_core.warm import telemetry

    monkeypatch.setattr(telemetry, "record_sandbox_advisory_admit", lambda **kw: rows.append(kw))
    return calls, rows


def _deny(*a):
    raise PermissionError("sandbox denied")


def test_in_engine_admit_with_a_denied_reservation_write_never_dials_the_engine(host, monkeypatch: pytest.MonkeyPatch, dials) -> None:
    calls, rows = dials
    monkeypatch.setattr(host, "register_command", _deny)
    r = _call("box_memory.admit", {"key": "k", "default_peak_gib": 1.0, "register_pid": 9})["result"]
    assert r["admitted"] is False
    assert calls == []
    assert rows == [{"key": "k", "pid": 9}]


def test_in_engine_register_and_release_permission_errors_never_dial_the_engine(host, monkeypatch: pytest.MonkeyPatch, dials) -> None:
    calls, rows = dials
    monkeypatch.setattr(host, "register_command", _deny)
    monkeypatch.setattr(host, "release_command", _deny)
    with hcc.in_engine():
        assert hcc.register_spawn("k", 1.0, 5, host) is False
        hcc.release_spawn("k", 5, host)
    assert calls == []
    assert len(rows) == 2


def test_in_engine_admit_before_spawn_takes_the_advisory_arm(host, monkeypatch: pytest.MonkeyPatch, dials) -> None:
    calls, rows = dials
    monkeypatch.setattr(host, "read_memory_status", _deny)
    with hcc.in_engine():
        v = hcc.admit_before_spawn("k", 1.0, host, 9)
    assert v.admitted and "advisory" in v.reason
    assert calls == []
    assert rows == [{"key": "k", "pid": 9}]


def test_outside_the_engine_the_permission_error_arms_still_dial(host, monkeypatch: pytest.MonkeyPatch, dials) -> None:
    calls, rows = dials
    monkeypatch.setattr(host, "register_command", _deny)
    monkeypatch.setattr(host, "release_command", _deny)
    monkeypatch.setattr(host, "read_memory_status", _deny)
    hcc.register_spawn("k", 1.0, 5, host)
    hcc.release_spawn("k", 5, host)
    hcc.admit_before_spawn("k", 1.0, host, 9)
    assert calls == ["box_memory.register", "box_memory.release", "box_memory.admit"]


def test_admit_op_readback_classes_ancestor_and_foreign_contributors(tmp_path, monkeypatch) -> None:
    held = _op_with_parent_reservation(tmp_path / "a", monkeypatch, "k", 28)
    assert held["admitted"] is False
    rb = held["readback"]
    assert rb["caller"]["command_key"] == "k" and rb["caller"]["ancestry"]
    assert [c["class"] for c in rb["contributors"]] == ["credited-ancestor"] and rb["charged_gib"] == 0.0
    foreign = _op_with_parent_reservation(tmp_path / "b", monkeypatch, "other", 40)
    assert foreign["admitted"] is False
    assert [c["class"] for c in foreign["readback"]["contributors"]] == ["foreign"]
    assert "readback:" in foreign["reason"] and "foreign" in foreign["reason"]
    ok = _op_with_parent_reservation(tmp_path / "c", monkeypatch, "k", 40)
    assert ok["admitted"] is True and "readback" not in ok
