"""Tests for coordinator/bin/lib/box_memory_host.py (no process spawn, no real governor)."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

_HOST = Path(__file__).resolve().parents[1] / "lib" / "box_memory_host.py"
_spec = importlib.util.spec_from_file_location("box_memory_host_under_test", _HOST)
host = importlib.util.module_from_spec(_spec)
# dataclass resolves its module through sys.modules, so register before exec.
sys.modules[_spec.name] = host
_spec.loader.exec_module(host)

GIB = host.GIB


@pytest.mark.parametrize("field,mb", [("4704K", 4704 / 1024), ("1536M+", 1536), ("24G-", 24 * 1024), ("2048B", 2048 / 1048576)])
def test_fseventsd_mb_parses_top_memory_field(field, mb):
    text = f"Processes: 1 total\n\nPID   MEM   COMMAND\n7501  {field}  fseventsd  \n"
    assert host.fseventsd_mb_darwin(text) == mb


@pytest.mark.parametrize("text", ["", "PID MEM COMMAND\n", "7501 4704K fseventsd-helper\n", "7501 N/A fseventsd\n"])
def test_fseventsd_mb_is_none_without_a_readable_row(text):
    assert host.fseventsd_mb_darwin(text) is None


def test_fseventsd_mb_is_none_when_top_fails(monkeypatch):
    def boom():
        raise subprocess.TimeoutExpired("top", 2.0)

    monkeypatch.setattr(host, "_top_fseventsd", boom)
    assert host.fseventsd_mb_darwin() is None


@pytest.mark.parametrize("matching", [True, False])
def test_standalone_require_psutil_checks_engine_site_stamp(tmp_path, matching):
    if matching and not (Path(__file__).resolve().parents[3] / "pyproject.toml").is_file():
        pytest.skip("external-constraint: a mirror copies coordinator/bin without agent-klabauter's pyproject.toml, so the standalone host finds no psutil")
    site = tmp_path / "engine-site"
    site.mkdir()
    (site / "psutil.py").touch()
    minor = "%d.%d" % sys.version_info[:2] if matching else "0.0"
    (site / ".engine-site-stamp").write_text(minor + "\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-IS", "-c",
         "import runpy, sys; host = runpy.run_path(sys.argv[1]); "
         "sys.exit(host['require_psutil']('probe'))", str(_HOST)],
        cwd=tmp_path, env={**os.environ, "COORDINATOR_SETTINGS_HOME": str(tmp_path)},
        capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == (0 if matching else 1), result.stderr


@pytest.fixture(autouse=True)
def _roomy_cpu_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep memory-axis tests independent of the runner's core count."""
    monkeypatch.setattr(host, "default_cpu_budget", lambda: 64)


def _status(avail=100 * GIB, total=128 * GIB, used=10 * GIB, limit=200 * GIB):
    return host.MemoryStatus(avail, total, used, limit)


def test_constants() -> None:
    assert host.GIB == 1024**3
    assert host.UNSUPPORTED_HOST_EXIT == 6


def test_cannot_detach_exit_is_free_family_code() -> None:
    assert host.CANNOT_DETACH_EXIT == 5
    assert host.CANNOT_DETACH_EXIT not in (0, 1, 2, 3, 4, host.UNSUPPORTED_HOST_EXIT)


def test_admit_cap_binds_for_large_peak() -> None:
    peak = 64 * GIB  # 25% = 16 GiB, capped at 8 GiB
    v = host.admit(peak, _status(avail=peak + 8 * GIB))
    assert v.need_avail == peak + 8 * GIB
    assert v.avail_ok and v.commit_ok and v.admit
    v2 = host.admit(peak, _status(avail=peak + 8 * GIB - 1))
    assert not v2.avail_ok and not v2.admit


def test_admit_pct_binds_for_small_peak() -> None:
    peak = 4 * GIB  # 25% = 1 GiB < cap
    v = host.admit(peak, _status(avail=5 * GIB))
    assert v.need_avail == 5 * GIB
    assert v.admit
    assert not host.admit(peak, _status(avail=5 * GIB - 1)).avail_ok


def test_admit_commit_fails_alone() -> None:
    st = _status(avail=100 * GIB, used=195 * GIB, limit=200 * GIB)
    v = host.admit(10 * GIB, st)
    assert v.avail_ok and not v.commit_ok and not v.admit


def test_admit_avail_fails_alone() -> None:
    st = _status(avail=1 * GIB, used=0, limit=200 * GIB)
    v = host.admit(10 * GIB, st)
    assert not v.avail_ok and v.commit_ok and not v.admit


def test_admit_cushion_cap_parameter() -> None:
    v = host.admit(64 * GIB, _status(), cushion_cap=2 * GIB)
    assert v.need_avail == 66 * GIB


def test_admit_commit_limit_override() -> None:
    st = _status(used=10 * GIB, limit=200 * GIB)
    assert not host.admit(10 * GIB, st, commit_limit=15 * GIB).commit_ok


def test_unsupported_output_shape(capsys: pytest.CaptureFixture[str]) -> None:
    rc = host.unsupported("prog", "linux", "needs Windows")
    out = capsys.readouterr()
    assert rc == 6
    assert out.out == ""
    assert out.err == "prog: unsupported host (linux): needs Windows\n"


def test_require_psutil_missing(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setitem(sys.modules, "psutil", None)
    assert host.require_psutil("prog") == 1
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and err.startswith("prog:")


def test_require_psutil_present(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "psutil", object())
    assert host.require_psutil("prog") is None


def test_load_governor_fake_path(tmp_path: Path) -> None:
    fake = tmp_path / "group-em-memory-governor.py"
    fake.write_text(
        "def descendants(): return 'd'\n"
        "def list_procs(): return 'l'\n"
        "def signal_tree(): return 's'\n"
        "def is_protected(): return 'p'\n"
        "def footprints(): return 'f'\n",
        encoding="utf-8",
    )
    mod = host.load_governor(path=fake)
    assert [getattr(mod, n)() for n in
            ("descendants", "list_procs", "signal_tree", "is_protected", "footprints")] == list("dlspf")


def test_load_governor_default_is_sibling_path(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = {}

    def fake_spec(name, path) -> None:
        seen["path"] = Path(path)
        return None

    monkeypatch.setattr(host.importlib.util, "spec_from_file_location", fake_spec)
    with pytest.raises(ImportError):
        host.load_governor()
    assert seen["path"] == _HOST.parents[1] / "group-em-memory-governor.py"


def test_memory_status_darwin_from_injected_readers() -> None:
    st = host.memory_status_darwin(
        avail_mb_fn=lambda: (8192, 16384),
        vm_fn=lambda: 16 * GIB,
        swap_fn=lambda: (4 * GIB, 1 * GIB),
    )
    assert st.avail_phys == 8 * GIB and st.total_phys == 16 * GIB
    assert st.commit_used == 9 * GIB and st.commit_limit == 20 * GIB


def test_memory_status_darwin_unreadable_available_raises() -> None:
    with pytest.raises(OSError):
        host.memory_status_darwin(
            avail_mb_fn=lambda: (None, None), vm_fn=lambda: GIB, swap_fn=lambda: (0, 0)
        )


def _without_coordinator_core(monkeypatch) -> None:
    # setitem-then-delitem makes undo delete a key absent at the start, so a module imported from a
    # fake tree never outlives the test.
    for name in ("coordinator_core", "coordinator_core.telemetry", "coordinator_core.telemetry.host_sampler"):
        if name not in sys.modules:
            monkeypatch.setitem(sys.modules, name, None)
    for name in [n for n in sys.modules if n == "coordinator_core" or n.startswith("coordinator_core.")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setattr(
        sys, "path", [p for p in sys.path if not (Path(p) / "coordinator_core" / "__init__.py").exists()]
    )
    # An editable install of coordinator_core resolves through a meta_path finder, not sys.path, so
    # scrubbing the path alone leaves the real package importable and every fake tree is ignored.
    monkeypatch.setattr(
        sys,
        "meta_path",
        [f for f in sys.meta_path if "coordinator_core" not in getattr(f, "__module__", "")],
    )
    sys.path_importer_cache.clear()


def test_host_sampler_bootstraps_the_checkout_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    pkg = tmp_path / "coordinator_core" / "telemetry"
    pkg.mkdir(parents=True)
    (tmp_path / "coordinator_core" / "__init__.py").write_text("")
    (pkg / "__init__.py").write_text("")
    (pkg / "host_sampler.py").write_text("def avail_mb():\n    return (1234, 4096)\n")
    _without_coordinator_core(monkeypatch)
    assert host._host_sampler(tmp_path).avail_mb() == (1234, 4096)
    assert str(tmp_path) in sys.path


def test_host_sampler_replaces_an_ambient_coordinator_core_lacking_telemetry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    old = tmp_path / "old" / "coordinator_core"
    old.mkdir(parents=True)
    (old / "__init__.py").write_text("")
    new = tmp_path / "new" / "coordinator_core" / "telemetry"
    new.mkdir(parents=True)
    for init in (new.parent / "__init__.py", new / "__init__.py"):
        init.write_text("")
    (new / "host_sampler.py").write_text("def avail_mb():\n    return (1234, 4096)\n")
    _without_coordinator_core(monkeypatch)
    monkeypatch.syspath_prepend(str(tmp_path / "old"))
    assert host._host_sampler(tmp_path / "new").avail_mb() == (1234, 4096)


def test_host_sampler_keeps_the_ambient_package_when_the_checkout_lacks_telemetry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    old = tmp_path / "old" / "coordinator_core"
    old.mkdir(parents=True)
    (old / "__init__.py").write_text("")
    (tmp_path / "new" / "coordinator_core").mkdir(parents=True)
    (tmp_path / "new" / "coordinator_core" / "__init__.py").write_text("")
    _without_coordinator_core(monkeypatch)
    monkeypatch.syspath_prepend(str(tmp_path / "old"))
    import coordinator_core as ambient

    with pytest.raises(OSError, match="coordinator_core.telemetry"):
        host._host_sampler(tmp_path / "new")
    assert sys.modules["coordinator_core"] is ambient


def test_host_sampler_names_the_missing_module(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _without_coordinator_core(monkeypatch)
    with pytest.raises(OSError, match="coordinator_core.telemetry.host_sampler"):
        host._host_sampler(tmp_path)


def test_memory_status_darwin_default_reader_names_missing_module(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _without_coordinator_core(monkeypatch)
    real = host._host_sampler
    monkeypatch.setattr(host, "_host_sampler", lambda: real(tmp_path))
    with pytest.raises(OSError, match="coordinator_core"):
        host.memory_status_darwin(vm_fn=lambda: GIB, swap_fn=lambda: (0, 0))


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 only")
def test_read_memory_status_win32() -> None:
    st = host.read_memory_status()
    assert st.commit_used <= st.commit_limit
    assert st.avail_phys <= st.total_phys


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 only")
def test_nonpaged_pool_bytes_win32() -> None:
    assert host.nonpaged_pool_bytes() > 0


def _spi_entry(next_off, pid, ppid, create, ws, private, name_ptr: int = 0, name_len: int = 0) -> bytes:
    import struct

    raw = bytearray(256)
    struct.pack_into("<I", raw, 0, next_off)
    struct.pack_into("<q", raw, 32, create)
    struct.pack_into("<HHxxxxQ", raw, 56, name_len, name_len, name_ptr)
    struct.pack_into("<QQ", raw, 80, pid, ppid)
    struct.pack_into("<Q", raw, 144, ws)
    struct.pack_into("<Q", raw, 200, private)
    return bytes(raw)


def test_parse_process_information_two_entries_and_terminator() -> None:
    name = "a.exe".encode("utf-16-le")
    ft = (1_700_000_000 + 11644473600) * 10_000_000
    first = _spi_entry(256, 10, 4, ft, 111, 222, name_ptr=1000 + 512, name_len=len(name))
    second = _spi_entry(0, 20, 10, 0, 333, 444)
    buf = first + second + name
    rows = host.parse_process_information(buf, base=1000)
    assert [r.pid for r in rows] == [10, 20]
    assert rows[0] == host.ProcRow(10, 4, 1_700_000_000.0, 111, 222, "a.exe")
    assert (rows[1].ppid, rows[1].create_time, rows[1].private_bytes, rows[1].image) == (10, 0.0, 444, "")


def test_parse_process_information_no_base_leaves_image_empty() -> None:
    name = "a.exe".encode("utf-16-le")
    buf = _spi_entry(0, 1, 0, 0, 1, 2, name_ptr=1256, name_len=len(name)) + name
    assert host.parse_process_information(buf)[0].image == ""


def test_parse_process_information_truncated_and_empty() -> None:
    assert host.parse_process_information(b"") == []
    full = _spi_entry(256, 1, 0, 0, 1, 2)
    assert [r.pid for r in host.parse_process_information(full)] == [1]
    assert [r.pid for r in host.parse_process_information(full[:207])] == []


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 only")
def test_proc_table_contains_self_with_true_parent() -> None:
    import os

    rows = {r.pid: r for r in host.proc_table()}
    me = rows[os.getpid()]
    assert me.ppid == os.getppid()
    assert me.private_bytes > 0 and me.image.lower().startswith("python")


def test_proc_cmdline_nonexistent_pid_is_empty() -> None:
    pytest.importorskip("psutil")
    assert host.proc_cmdline(2**22 + 1) == ""


def _denied_process(monkeypatch, attr_error) -> None:
    psutil = pytest.importorskip("psutil")

    def _process(pid):
        raise attr_error

    monkeypatch.setattr(psutil, "Process", _process)


@pytest.mark.parametrize("exc", [PermissionError(5, "denied"), OSError(13, "denied")])
def test_proc_cmdline_os_error_is_empty(monkeypatch: pytest.MonkeyPatch, exc) -> None:
    _denied_process(monkeypatch, exc)
    assert host.proc_cmdline(1234) == ""


def test_proc_cmdline_access_denied_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    psutil = pytest.importorskip("psutil")
    _denied_process(monkeypatch, psutil.AccessDenied(1234))
    assert host.proc_cmdline(1234) == ""


def test_pid_create_time_and_image_permission_denied_are_none(monkeypatch: pytest.MonkeyPatch) -> None:
    _denied_process(monkeypatch, PermissionError(5, "denied"))
    assert host.pid_create_time(1234) is None
    assert host.pid_image(1234) is None


@pytest.mark.parametrize("handle, trim_result", [(0, 1), (77, 0)])
def test_empty_working_set_denied_is_a_noop(monkeypatch: pytest.MonkeyPatch, handle, trim_result) -> None:
    import ctypes

    closed = []

    class _Fn:
        def __init__(self, fn) -> None:
            self._fn = fn
            self.argtypes = None
            self.restype = None

        def __call__(self, *a):
            return self._fn(*a)

    class _Kernel32:
        OpenProcess = _Fn(lambda *a: handle)
        CloseHandle = _Fn(lambda h: closed.append(h))
        K32EmptyWorkingSet = _Fn(lambda h: trim_result)

    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **k: _Kernel32(), raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 5, raising=False)
    assert host.empty_working_set(1234) is None
    assert closed == ([77] if handle else [])


def test_reserved_bytes_permission_denied_peer_checks_reserve_nothing(tmp_path: Path) -> None:
    adm = tmp_path / "admission.jsonl"
    host.register_command(adm, "k", 5, 4.0)

    def _deny(pid):
        raise PermissionError(5, "denied")

    assert host.reserved_bytes(
        adm, rss_fn=_deny, alive_fn=lambda p: True, create_time_fn=_deny, image_fn=_deny,
    ) == 0
    assert host.reserved_bytes(
        adm, rss_fn=lambda p: 0.0, alive_fn=_deny, create_time_fn=_deny, image_fn=_deny,
    ) == 0


@pytest.mark.parametrize(
    "peak_gib, need_gib",
    [(2, 2.5), (12.3, 15.375), (32, 40), (40, 48), (100, 108)],
)
def test_admit_need_is_peak_plus_cushion_capped_at_8_gib(peak_gib, need_gib) -> None:
    status = host.MemoryStatus(200 * host.GIB, 256 * host.GIB, 0, 1000 * host.GIB)
    verdict = host.admit(int(peak_gib * host.GIB), status)
    assert verdict.need_avail == pytest.approx(need_gib * host.GIB, rel=1e-9)


def test_admit_has_no_floor_term() -> None:
    status = host.MemoryStatus(3 * host.GIB, 64 * host.GIB, 0, 100 * host.GIB)
    assert host.admit(2 * host.GIB, status).admit
    assert not host.admit(2.5 * host.GIB, status).admit
    assert not hasattr(host, "guard_floor_bytes")


def test_admit_and_register_subtracts_live_reservation(tmp_path: Path) -> None:
    adm = tmp_path / "admission.jsonl"
    host.register_command(adm, "other", 5, 4.0)
    status = host.MemoryStatus(10 * host.GIB, 64 * host.GIB, 0, 100 * host.GIB)
    kw = dict(rss_fn=lambda p: 4 * 1024.0, alive_fn=lambda p: True, image_fn=lambda p: "python.exe")
    # 4 GiB measured RSS is reserved; 4.8 needs 6.0 of the remaining 6 and admits, 4.9 needs 6.125 and holds.
    verdict, reserved = host.admit_and_register(adm, "k", 6, 4.8, status, **kw)
    assert reserved == 4 * host.GIB and verdict.admit
    adm2 = tmp_path / "admission2.jsonl"
    host.register_command(adm2, "other", 5, 4.0)
    verdict, _ = host.admit_and_register(adm2, "k", 6, 4.9, status, **kw)
    assert not verdict.admit


def test_peak_store_keeps_largest(tmp_path: Path) -> None:
    adm = tmp_path / "admission.jsonl"
    assert host.read_recorded_peak(adm, "k") is None
    host.record_peak(adm, "k", 2.0)
    assert host.record_peak(adm, "k", 1.0) == 2.0
    assert host.read_recorded_peak(adm, "k") == 2.0


def test_register_and_release_drive_reserved(tmp_path: Path) -> None:
    adm = tmp_path / "admission.jsonl"
    host.register_command(adm, "k", 5, 4.0)
    kw = dict(rss_fn=lambda p: 1024.0, alive_fn=lambda p: True, image_fn=lambda p: "python.exe")
    assert host.reserved_bytes(adm, **kw) == 1 * host.GIB
    host.release_command(adm, "k", 5)
    assert host.reserved_bytes(adm, **kw) == 0


def _kw(**extra):
    extra.setdefault("image_fn", lambda p: "python.exe")
    extra.setdefault("now_fn", lambda: 1000.0)
    extra.setdefault("rss_fn", lambda p: 4096.0)
    return dict(alive_fn=lambda p: True, **extra)


def _ledger(tmp_path, *rows):
    import json

    adm = tmp_path / "admission.jsonl"
    adm.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return adm


def _start(run, pid: int = 5, **extra):
    return {"phase": "START", "session_id": "s", "run": run, "pids": [pid], "declared_peak_mb": 4096, **extra}


def test_register_stamps_create_time_and_ts(tmp_path: Path) -> None:
    import json

    adm = tmp_path / "admission.jsonl"
    host.register_command(adm, "k", 5, 4.0, create_time_fn=lambda p: 1234.5)
    line = json.loads(adm.read_text(encoding="utf-8"))
    assert line["create_time"] == 1234.5 and isinstance(line["ts"], float)


def test_matching_create_time_reserves_and_recycled_pid_does_not(tmp_path: Path) -> None:
    adm = tmp_path / "admission.jsonl"
    host.register_command(adm, "k", 5, 4.0, create_time_fn=lambda p: 1000.0)
    assert host.reserved_bytes(adm, create_time_fn=lambda p: 1000.0, **_kw()) == 4 * host.GIB
    assert host.reserved_bytes(adm, create_time_fn=lambda p: 1000.9, **_kw()) == 4 * host.GIB
    assert host.reserved_bytes(adm, create_time_fn=lambda p: 1001.5, **_kw()) == 0
    assert host.reserved_bytes(adm, create_time_fn=lambda p: None, **_kw()) == 0


def test_legacy_start_with_ts_keeps_only_while_create_time_not_after_ts(tmp_path: Path) -> None:
    adm = _ledger(tmp_path, _start("a", ts=1000.0))
    assert host.reserved_bytes(adm, create_time_fn=lambda p: 900.0, **_kw()) == 4 * host.GIB
    assert host.reserved_bytes(adm, create_time_fn=lambda p: 1000.0, **_kw()) == 4 * host.GIB
    assert host.reserved_bytes(adm, create_time_fn=lambda p: 1001.0, **_kw()) == 4 * host.GIB
    assert host.reserved_bytes(adm, create_time_fn=lambda p: 1001.1, **_kw()) == 0


def test_legacy_start_without_ts_or_create_time_never_reserves(tmp_path: Path) -> None:
    adm = _ledger(tmp_path, _start("a"))
    assert host.reserved_bytes(adm, create_time_fn=lambda p: 5e9, **_kw()) == 0


def test_unstamped_start_reserves_only_within_bounded_age(tmp_path: Path) -> None:
    adm = _ledger(tmp_path, _start("a", ts=1000.0))
    ok = host.reserved_bytes(adm, create_time_fn=lambda p: 900.0, **_kw(now_fn=lambda: 1000.0 + 3600))
    stale = host.reserved_bytes(adm, create_time_fn=lambda p: 900.0, **_kw(now_fn=lambda: 1000.0 + 7 * 3600))
    assert ok == 4 * host.GIB and stale == 0


def test_image_not_the_declared_command_does_not_hold(tmp_path: Path) -> None:
    adm = _ledger(tmp_path, _start("test-runner-pytest:5", ts=1000.0))
    ct = lambda p: 900.0
    assert host.reserved_bytes(adm, create_time_fn=ct, **_kw(image_fn=lambda p: "conhost.exe")) == 0
    assert host.reserved_bytes(adm, create_time_fn=ct, **_kw(image_fn=lambda p: "head.exe")) == 0
    assert host.reserved_bytes(adm, create_time_fn=ct, **_kw(image_fn=lambda p: None)) == 0
    assert host.reserved_bytes(adm, create_time_fn=ct, **_kw(image_fn=lambda p: "python.exe")) == 4 * host.GIB


def test_forty_recycled_pid_legacy_starts_reserve_zero(tmp_path: Path) -> None:
    rows = [
        {"phase": "START", "session_id": "box-memory-snapshot", "run": f"test-runner-pytest:{1000 + i}",
         "pids": [1000 + i], "declared_peak_mb": 1024}
        for i in range(40)
    ]
    adm = _ledger(tmp_path, *rows)
    images = {1000 + i: ("conhost.exe" if i % 2 else "head.exe") for i in range(40)}
    assert host.reserved_bytes(adm, create_time_fn=lambda p: 5e9, **_kw(image_fn=images.get)) == 0
    assert host.reserved_bytes(adm, create_time_fn=lambda p: 5e9, **_kw(image_fn=lambda p: "python.exe")) == 0


def test_top_holders_names_session_run_pid_image_largest_first(tmp_path: Path) -> None:
    adm = _ledger(
        tmp_path,
        _start("small", pid=1, create_time=10.0, declared_peak_mb=1024),
        _start("big", pid=2, create_time=10.0, declared_peak_mb=8192),
    )
    rss = {1: 256.0, 2: 3 * 1024.0}
    rows = host.top_holders(adm, limit=1, create_time_fn=lambda p: 10.0, **_kw(image_fn=lambda p: "python.exe", rss_fn=rss.__getitem__))
    assert rows == [{"session_id": "s", "run": "big", "pid": 2, "image": "python.exe", "bytes": 3 * host.GIB}]


def test_compaction_drops_dead_and_recycled_and_closed_and_backfills_legacy(tmp_path: Path) -> None:
    import json

    end = {"phase": "END", "session_id": "s", "run": "closed", "pids": []}
    adm = _ledger(
        tmp_path,
        _start("dead", pid=1, create_time=10.0),
        _start("recycled", pid=2, create_time=10.0),
        _start("closed", pid=3, create_time=10.0),
        end,
        _start("stamped", pid=4, create_time=10.0),
        _start("legacy-ts", pid=6, ts=500.0),
        _start("legacy-ts-recycled", pid=7, ts=500.0),
        _start("legacy-bare", pid=8),
        _start("legacy-ts-stale", pid=9, ts=-30000.0),
    )
    with open(adm, "a", encoding="utf-8") as fh:
        fh.write("not json\n")
    times = {2: 99.0, 3: 10.0, 4: 10.0, 6: 400.0, 7: 600.0, 8: 250.0, 9: -40000.0}
    liveness = dict(create_time_fn=lambda p: times.get(p), image_fn=lambda p: "python.exe", now_fn=lambda: 1000.0)
    removed = host.compact_admission(adm, alive_fn=lambda p: p != 1, **liveness)
    kept = [l for l in adm.read_text(encoding="utf-8").splitlines()]
    runs = [json.loads(l)["run"] for l in kept if l.startswith("{")]
    assert runs == ["stamped", "legacy-ts"] and "not json" in kept
    assert removed == 7
    by_run = {json.loads(l)["run"]: json.loads(l) for l in kept if l.startswith("{")}
    assert by_run["legacy-ts"]["create_time"] == 400.0
    assert by_run["stamped"]["create_time"] == 10.0
    assert host.compact_admission(adm, alive_fn=lambda p: True, **liveness) == 0


def test_after_compaction_backfilled_legacy_row_is_recycle_safe(tmp_path: Path) -> None:
    adm = _ledger(tmp_path, _start("legacy", pid=8, ts=300.0))
    host.compact_admission(
        adm, alive_fn=lambda p: True, create_time_fn=lambda p: 250.0,
        image_fn=lambda p: "python.exe", now_fn=lambda: 400.0,
    )
    assert host.reserved_bytes(adm, create_time_fn=lambda p: 250.0, **_kw()) == 4 * host.GIB
    assert host.reserved_bytes(adm, create_time_fn=lambda p: 9999.0, **_kw()) == 0


def test_admit_and_register_compacts_dead_rows(tmp_path: Path) -> None:
    adm = _ledger(tmp_path, _start("dead", pid=1, create_time=10.0))
    status = host.MemoryStatus(avail_phys=100 * host.GIB, total_phys=128 * host.GIB, commit_used=0, commit_limit=200 * host.GIB)
    kw = dict(rss_fn=lambda p: 0.0, alive_fn=lambda p: p != 1, create_time_fn=lambda p: 7.0)
    verdict, reserved = host.admit_and_register(adm, "k", 6, 1.0, status, **kw)
    assert verdict.admit and reserved == 0
    assert '"dead"' not in adm.read_text(encoding="utf-8")


def test_concurrent_admits_serialize_check_and_reserve(tmp_path: Path) -> None:
    import threading

    adm = tmp_path / "admission.jsonl"
    status = host.MemoryStatus(10 * GIB, 64 * GIB, 1 * GIB, 100 * GIB)
    results = []
    barrier = threading.Barrier(8)

    def worker(pid) -> None:
        barrier.wait()
        verdict, _ = host.admit_and_register(
            adm, "k", pid, 4.0, status, cushion_pct=0.0,
            rss_fn=lambda p: 4 * 1024.0, alive_fn=lambda p: True, image_fn=lambda p: "python.exe",
        )
        results.append(verdict.admit)

    threads = [threading.Thread(target=worker, args=(100 + i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == [False] * 6 + [True] * 2


def test_admit_and_register_holds_without_writing_a_reservation(tmp_path: Path) -> None:
    adm = tmp_path / "admission.jsonl"
    status = host.MemoryStatus(3 * GIB, 64 * GIB, 1 * GIB, 100 * GIB)
    verdict, _ = host.admit_and_register(adm, "k", 7, 4.0, status, cushion_pct=0.0)
    assert not verdict.admit
    assert not adm.exists()


def _grant(tmp_path, grantee: str = "g", run: str = "reseal", peak_mb=19 * 1024, issued: float = 500.0, expires: float = 2000.0, **extra):
    import json
    from datetime import datetime, timezone

    def iso(t) -> str:
        return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    gdir = tmp_path / "state" / "group-em" / "slot-grants" / "issuer"
    gdir.mkdir(parents=True, exist_ok=True)
    rec = {"kind": "group-em-slot-grant", "grantee_session_id": grantee, "run": run,
           "declared_peak_mb": peak_mb, "issued_at": iso(issued), "expires_at": iso(expires), **extra}
    (gdir / f"{grantee}.{run}.json").write_text(json.dumps(rec), encoding="utf-8")
    return tmp_path / "state" / "group-em" / "box" / "admission.jsonl"


def test_live_grant_with_no_ledger_reserves_declared_peak(tmp_path: Path) -> None:
    adm = _grant(tmp_path)
    assert host.reserved_bytes(adm, now_fn=lambda: 1000.0) == 19 * GIB
    rows = host.top_holders(adm, now_fn=lambda: 1000.0)
    assert rows[0]["session_id"] == "g" and rows[0]["pid"] is None


def test_expired_or_not_yet_issued_or_malformed_grant_reserves_nothing(tmp_path: Path) -> None:
    adm = _grant(tmp_path)
    assert host.reserved_bytes(adm, now_fn=lambda: 2000.0) == 0
    assert host.reserved_bytes(adm, now_fn=lambda: 499.0) == 0
    assert host.reserved_bytes(_grant(tmp_path, run="neg", peak_mb=-1), now_fn=lambda: 1000.0) == 19 * GIB
    assert host.reserved_bytes(_grant(tmp_path, run="kind", kind="other", peak_mb=99999), now_fn=lambda: 1000.0) == 19 * GIB
    assert host.reserved_bytes(_grant(tmp_path, run="ttl", expires=500.0 + 241 * 60, peak_mb=99999), now_fn=lambda: 1000.0) == 19 * GIB


def test_registered_start_and_its_grant_count_once(tmp_path: Path) -> None:
    import json

    adm = _grant(tmp_path)
    adm.parent.mkdir(parents=True, exist_ok=True)
    adm.write_text(json.dumps({
        "phase": "START", "session_id": "g", "run": "reseal", "pids": [5],
        "declared_peak_mb": 19 * 1024, "create_time": 10.0,
    }) + "\n", encoding="utf-8")
    kw = dict(rss_fn=lambda p: 4 * 1024.0, alive_fn=lambda p: True, create_time_fn=lambda p: 10.0,
              image_fn=lambda p: "python.exe", now_fn=lambda: 1000.0)
    assert host.reserved_bytes(adm, **kw) == 4 * GIB
    with adm.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"phase": "END", "session_id": "g", "run": "reseal", "pids": []}) + "\n")
    assert host.reserved_bytes(adm, **kw) == 0


def test_grant_is_added_to_other_registered_reservation(tmp_path: Path) -> None:
    import json

    adm = _grant(tmp_path)
    adm.parent.mkdir(parents=True, exist_ok=True)
    adm.write_text(json.dumps({
        "phase": "START", "session_id": "other", "run": "x", "pids": [5],
        "declared_peak_mb": 2048, "create_time": 10.0,
    }) + "\n", encoding="utf-8")
    kw = dict(rss_fn=lambda p: 2048.0, alive_fn=lambda p: True, create_time_fn=lambda p: 10.0,
              image_fn=lambda p: "python.exe", now_fn=lambda: 1000.0)
    assert host.reserved_bytes(adm, **kw) == 21 * GIB


def test_admit_and_register_holds_on_unregistered_grant(tmp_path: Path) -> None:
    adm = _grant(tmp_path)
    status = host.MemoryStatus(40 * GIB, 64 * GIB, 50 * GIB, 100 * GIB)
    verdict, reserved = host.admit_and_register(adm, "k", 7, 20.0, status, now_fn=lambda: 1000.0)
    assert reserved == 19 * GIB and not verdict.admit
    assert not adm.exists()


_LIVE = dict(issuer_live_fn=lambda sid: True, grantee_live_fn=lambda sid: (True, "stable-pid"),
             run_terminal_fn=lambda run: False)


def _grant_reserved(adm, **fns) -> int:
    return host.reserved_bytes(adm, now_fn=lambda: 1000.0, **{**_LIVE, **fns})


def test_grant_with_live_issuer_grantee_and_run_counts_full_peak(tmp_path: Path) -> None:
    adm = _grant(tmp_path)
    assert _grant_reserved(adm) == 19 * GIB
    assert host.decision_reserved_bytes(adm, now_fn=lambda: 1000.0, **_LIVE) == 19 * GIB
    assert host.top_holders(adm, now_fn=lambda: 1000.0, **_LIVE)[0]["bytes"] == 19 * GIB


def test_grant_with_dead_issuer_reserves_nothing(tmp_path: Path) -> None:
    adm = _grant(tmp_path)
    assert _grant_reserved(adm, issuer_live_fn=lambda sid: False) == 0
    assert host.decision_reserved_bytes(adm, now_fn=lambda: 1000.0, **{**_LIVE, "issuer_live_fn": lambda s: False}) == 0
    assert host.top_holders(adm, now_fn=lambda: 1000.0, **{**_LIVE, "issuer_live_fn": lambda s: False}) == []


def test_grant_with_positively_dead_grantee_reserves_nothing_but_unknown_basis_counts(tmp_path: Path) -> None:
    adm = _grant(tmp_path)
    assert _grant_reserved(adm, grantee_live_fn=lambda sid: (False, "dead-pid")) == 0
    assert _grant_reserved(adm, grantee_live_fn=lambda sid: (False, "unknown")) == 19 * GIB


def test_grant_with_terminal_run_reserves_nothing(tmp_path: Path) -> None:
    adm = _grant(tmp_path)
    seen = []
    assert _grant_reserved(adm, run_terminal_fn=lambda run: seen.append(run) or True) == 0
    assert seen == ["reseal"]


@pytest.mark.parametrize("seam", ["issuer_live_fn", "grantee_live_fn", "run_terminal_fn"])
def test_grant_lookup_that_raises_stays_counted(tmp_path: Path, seam: str) -> None:
    def boom(_arg):
        raise RuntimeError("lookup failed")

    assert _grant_reserved(_grant(tmp_path), **{seam: boom}) == 19 * GIB


def test_default_issuer_check_reads_box_holder_once_and_drops_only_a_verified_non_holder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import types

    adm = _grant(tmp_path)
    _grant(tmp_path, run="second")
    calls = []
    holder = {"session_id": "someone-else", "live": True}
    nomination = types.SimpleNamespace(box_holder=lambda directory, now: calls.append(directory) or holder)
    real = host._engine_module
    monkeypatch.setattr(host, "_engine_module", lambda name, *a: nomination if name.endswith("nomination") else real(name, *a))
    fns = {k: v for k, v in _LIVE.items() if k != "issuer_live_fn"}
    assert host.reserved_bytes(adm, now_fn=lambda: 1000.0, **fns) == 0
    assert len(calls) == 1 and calls[0] == adm.parent.parent
    holder.update(session_id="issuer", live=False)
    assert host.reserved_bytes(adm, now_fn=lambda: 1000.0, **fns) == 0
    holder.update(live=True)
    assert host.reserved_bytes(adm, now_fn=lambda: 1000.0, **fns) == 38 * GIB
    holder = None  # no verified record: undecidable, counted
    assert host.reserved_bytes(adm, now_fn=lambda: 1000.0, **fns) == 38 * GIB


def test_live_pid_reserves_measured_rss(tmp_path: Path) -> None:
    import json

    adm = tmp_path / "admission.jsonl"
    adm.write_text(json.dumps({
        "phase": "START", "session_id": "s", "run": "r", "pids": [5],
        "declared_peak_mb": 19 * 1024, "create_time": 10.0,
    }) + "\n", encoding="utf-8")
    kw = dict(alive_fn=lambda p: True, create_time_fn=lambda p: 10.0, image_fn=lambda p: "python.exe", now_fn=lambda: 1000.0)
    assert host.reserved_bytes(adm, rss_fn=lambda p: 4 * 1024.0, **kw) == 4 * GIB
    assert host.reserved_bytes(adm, rss_fn=lambda p: 30 * 1024.0, **kw) == 30 * GIB


def _start_with(tmp_path: Path, **extra) -> Path:
    import json

    adm = tmp_path / "admission.jsonl"
    adm.write_text(json.dumps({
        "phase": "START", "session_id": "s", "run": "r", "declared_peak_mb": 40 * 1024,
        "create_time": 10.0, **extra,
    }) + "\n", encoding="utf-8")
    return adm


_PIDS_KW = dict(alive_fn=lambda p: True, create_time_fn=lambda p: 10.0, image_fn=lambda p: "python.exe",
                now_fn=lambda: 1000.0)


def test_start_with_wrapper_and_rebound_main_pid_is_netted_once(tmp_path: Path) -> None:
    adm = _start_with(tmp_path, pids=[922945, 922963])
    rss = {922945: 1 * 1024.0, 922963: 30 * 1024.0}
    assert host.reserved_bytes(adm, rss_fn=rss.__getitem__, **_PIDS_KW) == 31 * GIB
    assert host.decision_reserved_bytes(adm, rss_fn=rss.__getitem__, **_PIDS_KW) == 31 * GIB
    rows = host.top_holders(adm, rss_fn=rss.__getitem__, **_PIDS_KW)
    assert sorted(r["bytes"] for r in rows) == [0, 31 * GIB]


def test_delegated_cgroup_memory_covers_the_wrapper_reservation_once(tmp_path: Path) -> None:
    adm = _start_with(tmp_path, pids=[922945], cgroup="user.slice/user-1000.slice/run-extract.service")
    asked = []

    def cgroup_rss(cgroup: str) -> float:
        asked.append(cgroup)
        return 36 * 1024.0

    kw = dict(rss_fn=lambda p: 1 * 1024.0, cgroup_rss_fn=cgroup_rss, **_PIDS_KW)
    assert host.reserved_bytes(adm, **kw) == 37 * GIB
    assert host.decision_reserved_bytes(adm, **kw) == 37 * GIB
    assert asked and set(asked) == {"user.slice/user-1000.slice/run-extract.service"}
    big = dict(kw, cgroup_rss_fn=lambda c: 90 * 1024.0)
    assert host.reserved_bytes(adm, **big) == 91 * GIB
    bare = tmp_path / "bare"
    bare.mkdir()
    assert host.reserved_bytes(_start_with(bare, pids=[922945]), rss_fn=lambda p: 1 * 1024.0, **_PIDS_KW) == 1 * GIB


def test_unreadable_cgroup_keeps_the_reservation_and_a_dead_holder_drops_it(tmp_path: Path) -> None:
    adm = _start_with(tmp_path, pids=[7], cgroup="user.slice/x.service")

    def boom(_cgroup: str) -> float:
        raise OSError("no cgroup")

    assert host.reserved_bytes(adm, rss_fn=lambda p: 1 * 1024.0, cgroup_rss_fn=boom, **_PIDS_KW) == 1 * GIB
    dead = dict(_PIDS_KW, alive_fn=lambda p: False)
    assert host.reserved_bytes(adm, rss_fn=lambda p: 1 * 1024.0, cgroup_rss_fn=lambda c: 5.0, **dead) == 0


def test_cgroup_rss_mb_refuses_traversal_and_reads_nothing_off_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host.sys, "platform", "win32")
    assert host.cgroup_rss_mb("user.slice/x.service") == 0.0
    monkeypatch.setattr(host.sys, "platform", "linux")
    assert host.cgroup_rss_mb("../../etc") == 0.0
    assert host.cgroup_rss_mb("") == 0.0


_JOB = "casper-preview-oneshot"
_MIB = 1024 * 1024


def _job_kw(pids, rss_mb, **extra):
    """Seams for a pid-less grant whose job tree resolves to ``pids``; every pid reads ``rss_mb`` MB."""
    return dict(job_pids_fn=lambda keys: {k: list(pids) for k in keys}, rss_fn=lambda p: rss_mb,
                now_fn=lambda: 1000.0, **{**_LIVE, **extra})


def test_pidless_grant_is_credited_the_rss_of_its_own_job_tree(tmp_path: Path) -> None:
    adm = _grant(tmp_path, run=_JOB, peak_mb=40 * 1024)
    kw = _job_kw([101], 5734.0)  # ~5.6 GiB
    expected = (40 * 1024 - 5734) * _MIB
    assert host.reserved_bytes(adm, **kw) == expected
    assert host.decision_reserved_bytes(adm, **kw) == expected
    rows = host.top_holders(adm, **kw)
    assert rows[0]["bytes"] == expected and rows[0]["pid"] is None
    # a job bigger than the grant never goes negative
    assert host.reserved_bytes(adm, **_job_kw([101], 90 * 1024.0)) == 0
    # (a) available 64 GiB, 40 GiB grant, 5.6 GB live: a 27.5 GiB need_avail (22 GiB peak) is admitted
    status = _status(avail=64 * GIB)
    verdict = host.admit_net_of_reserved(22 * GIB, status, host.decision_reserved_bytes(adm, **kw))
    assert verdict.need_avail == 27.5 * GIB and verdict.admit
    uncredited = host.decision_reserved_bytes(adm, **_job_kw([], 0.0))
    assert uncredited == 40 * GIB
    assert not host.admit_net_of_reserved(22 * GIB, status, uncredited).admit


def test_unresolvable_or_failing_job_lookup_keeps_the_full_reservation(tmp_path: Path) -> None:
    adm = _grant(tmp_path, run=_JOB, peak_mb=40 * 1024)

    def boom(keys):
        raise OSError("no process table")

    assert host.reserved_bytes(adm, **_job_kw([], 5.0)) == 40 * GIB
    assert host.reserved_bytes(adm, **dict(_job_kw([101], 5.0), job_pids_fn=boom)) == 40 * GIB

    def dead(pid):
        raise OSError("gone")

    assert host.reserved_bytes(adm, **dict(_job_kw([101], 5.0), rss_fn=dead)) == 40 * GIB


def test_a_pid_is_credited_to_one_row_only(tmp_path: Path) -> None:
    adm = _grant(tmp_path, run=_JOB, peak_mb=40 * 1024)
    _grant(tmp_path, grantee="h", run="second-job-label", peak_mb=10 * 1024)
    kw = _job_kw([101], 4 * 1024.0)
    total = host.reserved_bytes(adm, **kw)
    assert total == 40 * GIB + 10 * GIB - 4 * GIB  # the shared pid nets one grant, not both
    # a pid a START row already holds is never credited to a grant
    import json
    adm.parent.mkdir(parents=True, exist_ok=True)
    adm.write_text(json.dumps({"phase": "START", "session_id": "s", "run": "r", "pids": [101],
                               "declared_peak_mb": 8 * 1024, "create_time": 10.0}) + "\n", encoding="utf-8")
    both = host.reserved_bytes(adm, **dict(kw, **_PIDS_KW))
    assert both == 4 * GIB + 40 * GIB + 10 * GIB


def test_delegated_cgroup_credit_is_once_and_lets_a_disjoint_batch_admit(tmp_path: Path) -> None:
    cg = "user.slice/user-1000.slice/run-extract.service"
    adm = _start_with(tmp_path, pids=[922945], cgroup=cg)
    rss = {922945: 1 * 1024.0, 922963: 30 * 1024.0}
    asked = []

    def cgroup_pids(cgroup: str) -> list[int]:
        asked.append(cgroup)
        return [922963, 922963]

    kw = dict(rss_fn=rss.__getitem__, cgroup_pids_fn=cgroup_pids, **_PIDS_KW)
    reserved = host.decision_reserved_bytes(adm, **kw)
    assert reserved == 31 * GIB  # the cgroup MainPID (not a descendant) counted once, not twice
    rows = host.top_holders(adm, **kw)
    assert [r["pid"] for r in rows] == [922945] and sum(r["bytes"] for r in rows) == 31 * GIB
    verdict = host.admit_net_of_reserved(22 * GIB, _status(avail=64 * GIB), reserved)
    assert verdict.admit and verdict.reserved_bytes == 31 * GIB
    # a second START that holds the cgroup's MainPID adds no second copy of that RSS
    import json
    with adm.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"phase": "START", "session_id": "s2", "run": "r2", "pids": [922963],
                             "declared_peak_mb": 10 * 1024, "create_time": 10.0}) + "\n")
    assert host.decision_reserved_bytes(adm, **kw) == 31 * GIB
    alone = tmp_path / "alone"
    alone.mkdir()
    assert host.decision_reserved_bytes(_start_with(alone, pids=[922963]), **kw) == 30 * GIB


def test_verdict_keeps_measured_available_reserved_and_commit_distinct(tmp_path: Path) -> None:
    status = _status(avail=68 * GIB, used=10 * GIB, limit=200 * GIB)
    ok = host.admit_net_of_reserved(24 * GIB, status, 0)
    assert ok.admit and ok.measured_avail_bytes == 68 * GIB and ok.reserved_bytes == 0
    assert ok.commit_headroom_bytes == 190 * GIB
    held = host.admit_net_of_reserved(24 * GIB, status, 50 * GIB)
    assert not held.admit and held.measured_avail_bytes == 68 * GIB and held.reserved_bytes == 50 * GIB
    assert "memory" in held.hold_reason and "commit" not in held.hold_reason
    # a commit-guard refusal names commit and never the reservation
    tight = host.admit_net_of_reserved(24 * GIB, _status(avail=68 * GIB, used=190 * GIB, limit=200 * GIB), 0)
    assert not tight.admit and tight.commit_ok is False and tight.avail_ok
    assert "commit" in tight.hold_reason and "reserved" not in tight.hold_reason and "memory" not in tight.hold_reason


def test_fitted_24_gib_launch_is_admitted_through_admit_selected_reservation(tmp_path: Path) -> None:
    adm = _grant(tmp_path, grantee="g", run=_JOB, peak_mb=24 * 1024)
    grant = {"grantee_session_id": "g", "run": _JOB, "issuer_session_id": "issuer", "declared_peak_mb": 24 * 1024}
    selector = lambda: {"kind": "own-grant", "session_id": "g", "run": _JOB, "grant": grant}
    adm.parent.mkdir(parents=True, exist_ok=True)
    verdict, reserved, info = host.admit_selected_reservation(
        adm, 24, _status(avail=68 * GIB), selector, **_job_kw([], 0.0))
    assert verdict.admit and reserved == 0 and info["credited_bytes"] == 24 * GIB
    assert verdict.measured_avail_bytes == 68 * GIB
    # default (non-selected) path: no reservation beyond credited use admits the same peak
    plain = tmp_path / "plain"
    plain.mkdir()
    default = host.decision_reserved_bytes(plain / "admission.jsonl", **_job_kw([], 0.0))
    assert default == 0 and host.admit_net_of_reserved(24 * GIB, _status(avail=68 * GIB), default).admit


def test_resolve_job_pids_matches_the_job_and_not_the_host_or_short_labels(monkeypatch: pytest.MonkeyPatch) -> None:
    import os
    import subprocess

    monkeypatch.setattr(host, "_RESOLVE_BUDGET_S", 120.0)
    label = "c6-job-label-unique-0123"
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)", label],
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        found = host.resolve_job_pids([("s", label), ("s", "short")])
        assert found.get(("s", label)) == [proc.pid]
        assert ("s", "short") not in found
        assert os.getpid() not in [p for pids in found.values() for p in pids]
        assert host.resolve_job_pids([("s", "c6-no-such-label-0123")]) == {}
    finally:
        proc.kill()
        proc.wait()


def test_resolve_job_pids_credits_nothing_once_the_scan_budget_is_spent(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    label = "c6-budget-label-unique-0456"
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)", label],
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        monkeypatch.setattr(host, "_RESOLVE_BUDGET_S", 120.0)
        assert host.resolve_job_pids([("s", label)]).get(("s", label)) == [proc.pid]
        monkeypatch.setattr(host, "_RESOLVE_BUDGET_S", -1.0)
        assert host.resolve_job_pids([("s", label)]) == {}
    finally:
        proc.kill()
        proc.wait()


def _lineage_ledger(adm: Path, rows: list[dict]) -> None:
    import json

    adm.parent.mkdir(parents=True, exist_ok=True)
    adm.write_text("".join(json.dumps({"phase": "START", "create_time": 10.0, "ts": 1000.0, **r}) + "\n" for r in rows),
                   encoding="utf-8")


def test_started_grantee_pid_reserves_its_measured_rss(tmp_path: Path) -> None:
    adm = _grant(tmp_path, run="f3s-lineage-job", peak_mb=56 * 1024)
    _lineage_ledger(adm, [{"session_id": "g", "run": "f3s-lineage-job", "pids": [301], "declared_peak_mb": 56 * 1024}])
    kw = dict(rss_fn=lambda p: 55.0 * 1024, **_PIDS_KW)
    measured = host.decision_reserved_bytes(adm, **dict(kw, **_LIVE))
    assert measured == 55 * GIB
    held = host.admit_net_of_reserved(int(1.2 * GIB), _status(avail=55 * GIB), measured)
    assert not held.admit
    gone = dict(kw, rss_fn=lambda p: 0.0)
    assert host.decision_reserved_bytes(adm, **dict(gone, **_LIVE)) == 0
    verdict = host.admit_net_of_reserved(int(1.2 * GIB), _status(avail=55 * GIB), 0)
    assert verdict.admit


def test_start_naming_the_grant_slot_nets_the_grant_by_its_resident_rss(tmp_path: Path) -> None:
    adm = _grant(tmp_path, run="grant-run-label", peak_mb=1024, slot_id="slot-a")
    _lineage_ledger(adm, [{"session_id": "g", "run": "other-run-label", "pids": [701], "declared_peak_mb": 1024,
                           "slot_id": "slot-a"}])
    kw = dict(rss_fn=lambda p: 312.0, job_pids_fn=lambda keys: {}, **_PIDS_KW, **_LIVE)
    assert host.decision_reserved_bytes(adm, **kw) == (1024 - 312) * _MIB  # the START row adds nothing
    assert host.reserved_bytes(adm, **kw) == (1024 - 312) * _MIB
    grant = [r for r in host.top_holders(adm, **kw) if r["pid"] is None][0]
    assert grant["job_pids"] == [701]
    big = dict(kw, rss_fn=lambda p: 5000.0)
    assert host.decision_reserved_bytes(adm, **big) == 0  # floored at 0


def test_start_slot_binding_never_double_credits_and_requires_same_grantee_and_slot(tmp_path: Path) -> None:
    adm = _grant(tmp_path, run="grant-run-label", peak_mb=1024, slot_id="slot-a")
    kw = dict(rss_fn=lambda p: 312.0, job_pids_fn=lambda keys: {}, **_PIDS_KW, **_LIVE)
    # another session's START naming the slot, and a START naming another slot, bind nothing
    _lineage_ledger(adm, [
        {"session_id": "stranger", "run": "r1-label", "pids": [711], "declared_peak_mb": 2048, "slot_id": "slot-a"},
        {"session_id": "g", "run": "r2-label", "pids": [712], "declared_peak_mb": 2048, "slot_id": "slot-b"},
    ])
    assert host.decision_reserved_bytes(adm, **kw) == 1024 * _MIB + 2 * 312 * _MIB
    # two STARTs sharing one pid: it is credited once, to the grant
    _lineage_ledger(adm, [
        {"session_id": "g", "run": "r1-label", "pids": [721], "declared_peak_mb": 2048, "slot_id": "slot-a"},
        {"session_id": "g", "run": "r2-label", "pids": [721], "declared_peak_mb": 2048},
    ])
    assert host.decision_reserved_bytes(adm, **kw) == (1024 - 312) * _MIB + (2048 - 1024) * _MIB


def test_bound_start_peak_beyond_the_grant_peak_charges_only_the_excess(tmp_path: Path) -> None:
    adm = _grant(tmp_path, run="grant-run-label", peak_mb=1024, slot_id="slot-a")
    kw = dict(rss_fn=lambda p: 312.0, job_pids_fn=lambda keys: {}, **_PIDS_KW, **_LIVE)
    _lineage_ledger(adm, [{"session_id": "g", "run": "r1-label", "pids": [731], "declared_peak_mb": 3072, "slot_id": "slot-a"}])
    assert host.decision_reserved_bytes(adm, **kw) == (1024 - 312) * _MIB + 2048 * _MIB
    _lineage_ledger(adm, [{"session_id": "g", "run": "r1-label", "pids": [731], "declared_peak_mb": 512, "slot_id": "slot-a"}])
    assert host.decision_reserved_bytes(adm, **kw) == (1024 - 312) * _MIB


def test_grant_with_no_bound_start_still_falls_back_to_job_pids(tmp_path: Path) -> None:
    adm = _grant(tmp_path, run="grant-run-label", peak_mb=1024, slot_id="slot-a")
    kw = dict(rss_fn=lambda p: 100.0, job_pids_fn=lambda keys: {k: [801] for k in keys}, **_PIDS_KW, **_LIVE)
    assert host.decision_reserved_bytes(adm, **kw) == (1024 - 100) * _MIB
    assert host.decision_reserved_bytes(_grant(tmp_path, run="x-label-1", slot_id="s"), **dict(kw, job_pids_fn=lambda k: {})) == 1024 * _MIB + 19 * GIB


def test_later_phase_of_a_run_is_credited_its_own_live_hold(tmp_path: Path) -> None:
    run = "player-preview-lineage"
    adm = tmp_path / "state" / "group-em" / "box" / "admission.jsonl"
    _lineage_ledger(adm, [
        {"session_id": "g", "run": run, "pids": [401], "declared_peak_mb": int(1.2 * 1024)},
        {"session_id": "other", "run": "big", "pids": [402], "declared_peak_mb": 40 * 1024},
    ])
    rss = {401: 1.2 * 1024, 402: 40 * 1024.0}
    kw = dict(rss_fn=lambda p: rss[p], **_PIDS_KW, **_LIVE)
    status = _status(avail=int(41.7 * GIB))
    mine = host.grant_fit(adm, 1.2 * 1024, status, session_id="g", run=run, **kw)
    assert mine.admit  # the earlier phase's own hold is not charged against its next phase
    stranger = host.grant_fit(adm, 1.2 * 1024, status, session_id="g2", run="unrelated-run", **kw)
    assert not stranger.admit  # a run with no hold of its own still sees every other hold


def test_lineage_start_credit_is_capped_at_the_ask(tmp_path: Path) -> None:
    run = "player-preview-cap"
    adm = tmp_path / "state" / "group-em" / "box" / "admission.jsonl"
    _lineage_ledger(adm, [{"session_id": "g", "run": run, "pids": [601], "declared_peak_mb": 40 * 1024}])
    kw = dict(rss_fn=lambda p: 40 * 1024.0, **_PIDS_KW, **_LIVE)
    report: dict = {}
    host.grant_fit(adm, 1.2 * 1024, _status(avail=50 * GIB), session_id="g", run=run, report=report, **kw)
    assert report["credited_bytes"] == int(1.2 * GIB)  # clamped to the ask, not the 40 GiB START hold
    assert report["reserved"] == 40 * GIB - int(1.2 * GIB)


def test_placement_under_a_larger_grant_reserves_only_the_actual_worker_envelope(tmp_path: Path) -> None:
    run = "player-preview-envelope"
    adm = _grant(tmp_path, run=run, peak_mb=6 * 1024)
    grant = {"grantee_session_id": "g", "run": run, "declared_peak_mb": 6 * 1024, "issuer_session_id": None}
    kw = dict(rss_fn=lambda p: 1.2 * 1024, **_PIDS_KW, **_LIVE)
    verdict, _, info = host.admit_selected_reservation(
        adm, 1.2, _status(avail=50 * GIB), lambda: {"kind": "own-grant", "session_id": "g", "run": run, "grant": grant},
        key=run, pid=501, cushion_pct=0.0, **kw)
    assert verdict.admit
    assert host.decision_reserved_bytes(adm, **kw) == int(1.2 * GIB)  # the worker's envelope, not the 6 GiB grant
    assert host.grant_fit(adm, 1.2 * 1024, _status(avail=int(1.5 * GIB)), session_id="g", run=run,
                          cushion_pct=0.0, **kw).admit  # the next phase of that run is not refused by its own envelope


def test_trim_file_cache_is_windows_only_and_reuses_the_governor_fire(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host.sys, "platform", "darwin")
    assert host.trim_file_cache() is None
    monkeypatch.setattr(host.sys, "platform", "win32")
    import file_cache_trim  # host.trim_file_cache puts bin/lib on sys.path; the test does too

    seen = []
    monkeypatch.setattr(file_cache_trim, "fire_box_cache_trim",
                        lambda live_fn: seen.append(live_fn) or "trimmed")
    assert host.trim_file_cache() == "trimmed" and seen == [host._group_em_live]


_CPU_KW = dict(rss_fn=lambda p: 0.0, alive_fn=lambda p: True, image_fn=lambda p: "python.exe")
_ROOMY = host.MemoryStatus(100 * GIB, 128 * GIB, 0, 200 * GIB)
_LEGACY_KW = dict(alive_fn=lambda p: True, create_time_fn=lambda p: 500.0, image_fn=lambda p: "python.exe",
                  now_fn=lambda: 1000.0)


def _cpu_ledger(tmp_path, *cores):
    adm = tmp_path / "admission.jsonl"
    for i, n in enumerate(cores):
        host.register_command(adm, f"leg{i}", 10 + i, 1.0, **({} if n is None else {"cores": n}))
    return adm


def test_register_records_declared_cores_and_absent_counts_one(tmp_path: Path) -> None:
    import json

    adm = _cpu_ledger(tmp_path, 3, None)
    declared = [json.loads(t)["declared_cores"] for t in adm.read_text(encoding="utf-8").splitlines()]
    assert declared == [3, 1]
    assert host.reserved_cores(adm, **{k: v for k, v in _CPU_KW.items() if k != "rss_fn"}) == 4


def test_row_without_declared_cores_counts_one(tmp_path: Path) -> None:
    adm = _ledger(tmp_path, *(_start(r, p, ts=999.0, **extra) for r, p, extra in (
        ("a", 5, {}), ("b", 6, {"declared_cores": 0}), ("c", 7, {"declared_cores": True}))))
    assert host.reserved_cores(adm, **_LEGACY_KW) == 3


def test_reserved_cores_skips_ended_dead_and_unreserving_rows(tmp_path: Path) -> None:
    adm = _ledger(
        tmp_path,
        _start("a", 5, declared_cores=4, ts=999.0),
        {"phase": "END", "session_id": "s", "run": "a", "pids": []},
        _start("b", 6, declared_cores=4, ts=999.0),
        {"phase": "START", "session_id": "s", "run": "nopeak", "pids": [7], "declared_cores": 9, "ts": 999.0},
        _start("live", 8, declared_cores=2, ts=999.0),
    )
    kw = dict(_LEGACY_KW, alive_fn=lambda p: p != 6)
    assert host.reserved_cores(adm, **kw) == 2


def _agent_rows(hexid: str, pid: int, cores: int = 1):
    run = f"codex-workflow-{hexid}"
    sup = dict(_start(f"{run}:{pid}", pid, declared_cores=cores, ts=999.0), session_id="box-memory-snapshot")
    child = dict(_start(run, pid + 1, ts=999.0), session_id="parent-sess")
    return sup, child


def test_workflow_agent_supervisor_and_child_rows_do_not_reserve_cores(tmp_path: Path) -> None:
    adm = _ledger(tmp_path, *_agent_rows("a" * 16, 5, cores=2))
    assert host.reserved_cores(adm, **_LEGACY_KW) == 0


def test_distinct_workflow_agents_and_plain_rows_count_separately(tmp_path: Path) -> None:
    adm = _ledger(tmp_path, *_agent_rows("a" * 16, 5), *_agent_rows("b" * 16, 7),
                  _start("leg:9", 9, declared_cores=3, ts=999.0), _start("leg", 10, declared_cores=2, ts=999.0))
    assert host.reserved_cores(adm, **_LEGACY_KW) == 3 + 2


def test_dead_workflow_agent_pids_contribute_zero_cores(tmp_path: Path) -> None:
    adm = _ledger(tmp_path, *_agent_rows("a" * 16, 5), *_agent_rows("b" * 16, 7))
    kw = dict(_LEGACY_KW, alive_fn=lambda p: p not in (5, 6))
    assert host.reserved_cores(adm, **kw) == 0
    assert host.reserved_cores(adm, **dict(_LEGACY_KW, alive_fn=lambda p: False)) == 0


def test_cpu_axis_advises_and_admits_when_declared_plus_reserved_exceeds_budget(tmp_path: Path) -> None:
    adm = _cpu_ledger(tmp_path, 3)  # budget 4, reserved 3
    verdict, _ = host.admit_and_register(adm, "k", 99, 1.0, _ROOMY, cores=2, cpu_budget=4, **_CPU_KW)
    assert verdict.admit and verdict.hold_reason == "" and not verdict.cpu_ok
    assert verdict.cpu_advisory_text == "cpu advisory: declared 2 + reserved 3 cores > budget 4"
    assert (verdict.declared_cores, verdict.reserved_cores, verdict.cpu_budget) == (2, 3, 4)
    assert len(adm.read_text(encoding="utf-8").splitlines()) == 2  # an advised admit still reserves


def test_cpu_axis_admits_exactly_at_budget_and_default_leg_is_one_core(tmp_path: Path) -> None:
    adm = _cpu_ledger(tmp_path, 3)
    verdict, _ = host.admit_and_register(adm, "k", 99, 1.0, _ROOMY, cpu_budget=4, **_CPU_KW)
    assert verdict.admit and verdict.hold_reason == "" and verdict.declared_cores == 1
    assert verdict.cpu_advisory_text == ""
    over, _ = host.admit_and_register(adm, "k2", 98, 1.0, _ROOMY, cpu_budget=4, **_CPU_KW)
    assert over.admit and over.cpu_advisory_text


def test_admitted_leg_records_its_cores_for_the_next_admit(tmp_path: Path) -> None:
    adm = tmp_path / "admission.jsonl"
    first, _ = host.admit_and_register(adm, "a", 1, 1.0, _ROOMY, cores=3, cpu_budget=4, **_CPU_KW)
    second, _ = host.admit_and_register(adm, "b", 2, 1.0, _ROOMY, cores=2, cpu_budget=4, **_CPU_KW)
    assert first.cpu_ok and second.admit and not second.cpu_ok and second.reserved_cores == 3


def test_lone_leg_wider_than_budget_still_admits(tmp_path: Path) -> None:
    verdict, _ = host.admit_and_register(tmp_path / "admission.jsonl", "k", 1, 1.0, _ROOMY, cores=30, cpu_budget=4, **_CPU_KW)
    assert verdict.admit and verdict.cpu_ok


def test_workflow_leg_shadow_row_and_child_row_reserve_one_core(tmp_path: Path) -> None:
    """The driver's `box-memory-snapshot` row and the leg's own row are one reservation."""
    adm = tmp_path / "admission.jsonl"
    host.register_command(adm, "codex-workflow-x", 50, 1.0)
    assert host.reserved_cores(adm, **{k: v for k, v in _CPU_KW.items() if k != "rss_fn"}) == 1
    host.register_command(adm, "codex-workflow-x", 60, 1.0,
                          reservation_session_id="sess", reservation_run="codex-workflow-x")
    assert host.reserved_cores(adm, **{k: v for k, v in _CPU_KW.items() if k != "rss_fn"}) == 1


def test_stage_of_an_admitted_driver_admits_under_the_drivers_reservation_when_budget_is_full(tmp_path: Path) -> None:
    adm = _cpu_ledger(tmp_path, 1, 1, 1)  # three peer legs on pids 10-12
    host.register_command(adm, "headless-workflow-worker", 50, 1.0)  # the driver, admitted, budget now full
    stage, _ = host.admit_and_register(adm, "codex-workflow-stage", 50, 1.0, _ROOMY, cpu_budget=4, **_CPU_KW)
    assert stage.admit and stage.cpu_ok
    stranger, _ = host.admit_and_register(adm, "other", 77, 1.0, _ROOMY, cpu_budget=3, **_CPU_KW)
    assert stranger.admit and stranger.cpu_advisory_text


def test_parallel_stages_of_one_driver_pid_count_one_core(tmp_path: Path) -> None:
    adm = tmp_path / "admission.jsonl"
    host.register_command(adm, "stage-a", 50, 1.0)
    host.register_command(adm, "stage-b", 50, 1.0)
    assert host.reserved_cores(adm, **{k: v for k, v in _CPU_KW.items() if k != "rss_fn"}) == 1


def test_memory_hold_stands_and_cpu_stays_advisory(tmp_path: Path) -> None:
    adm = _cpu_ledger(tmp_path, 3)
    tight = host.MemoryStatus(1 * GIB, 128 * GIB, 0, 200 * GIB)
    verdict, _ = host.admit_and_register(adm, "k", 99, 4.0, tight, cores=2, cpu_budget=4, **_CPU_KW)
    assert not verdict.admit and "memory:" in verdict.hold_reason and "cpu" not in verdict.hold_reason
    assert verdict.cpu_advisory_text


def test_selected_reservation_advises_on_cpu_axis_and_excludes_own_row(tmp_path: Path) -> None:
    adm = _cpu_ledger(tmp_path, 3)
    sel = lambda: {"kind": "own-grant", "session_id": "g", "run": "r",  # noqa: E731
                   "grant": {"grantee_session_id": "g", "run": "r", "issuer_session_id": "i", "declared_peak_mb": 1024}}
    verdict, _, _ = host.admit_selected_reservation(adm, 1.0, _ROOMY, sel, cores=2, cpu_budget=4, **_CPU_KW)
    assert verdict.admit and verdict.cpu_advisory_text
    ok, _, _ = host.admit_selected_reservation(adm, 1.0, _ROOMY, sel, cores=1, cpu_budget=4, **_CPU_KW)
    assert ok.admit and ok.cpu_advisory_text == ""


def test_default_cpu_budget_is_physical_minus_reserve_floor_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.undo()  # drop the autouse roomy budget
    monkeypatch.delenv(host._CORE_RESERVE_ENV, raising=False)
    monkeypatch.setattr(host, "physical_cores", lambda: 24)
    assert host.CONTROL_PLANE_CORE_RESERVE == 1
    assert host.default_cpu_budget() == 23
    monkeypatch.setenv(host._CORE_RESERVE_ENV, "6")
    assert host.default_cpu_budget() == 18
    monkeypatch.setattr(host, "physical_cores", lambda: 1)
    assert host.default_cpu_budget() == 1


def test_physical_cores_is_positive() -> None:
    assert host.physical_cores() >= 1


def _peaks(home: Path) -> dict:
    import json

    return json.loads((home / "state" / "group-em" / "box" / "job-peaks.json").read_text(encoding="utf-8"))


def test_release_folds_the_watch_stamped_run_peaks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    capacity_record = host._engine_module("coordinator_core.group_em.capacity_record")
    adm, home = tmp_path / "admission.jsonl", tmp_path / "home"
    job = {"run": "k:77", "job_type": "T", "peak_ram_mb": 900.0, "peak_vram_mib": 12000}
    assert capacity_record.stamp({"jobs": [job, {"run": "other", "peak_ram_mb": 1, "peak_vram_mib": 99999}]}, home)
    monkeypatch.setattr(host, "tree_peak_mb", lambda pid, platform=None: 300.0)
    host.release_command(adm, "k", 77, job_type="T", peaks_home=home)
    entry = _peaks(home)["T"]
    assert (entry["ram_mb"], entry["vram_mib"]) == (900.0, 12000)
    monkeypatch.setattr(host, "tree_peak_mb", lambda pid, platform=None: 1500.0)
    host.release_command(adm, "k", 77, job_type="T", peaks_home=home)
    assert _peaks(home)["T"]["ram_mb"] == 1500.0


def test_release_with_nothing_measured_records_no_peak(tmp_path: Path) -> None:
    adm, home = tmp_path / "admission.jsonl", tmp_path / "home"
    host.release_command(adm, "k", 2**22 + 12345, job_type="T", peaks_home=home)
    assert not (home / "state" / "group-em" / "box" / "job-peaks.json").exists()


def _owner(chain, births, images, alive=None, ppid=100):
    return host.invoking_owner(
        ppid_fn=lambda: ppid, parent_fn=lambda p: chain.get(p),
        image_fn=lambda p: images.get(p), create_time_fn=lambda p: births.get(p),
        alive_fn=lambda p: p in births if alive is None else alive(p),
    )


def test_door_images_are_pinned_literals() -> None:
    assert host.DOOR_IMAGES == frozenset({
        "coordinator-invoke.exe", "coordinator-invoke", "box-memory-snapshot.exe", "box-memory-snapshot",
    })


def test_invoking_owner_climbs_door_to_launcher_born_earlier() -> None:
    owner = _owner({100: 50}, {100: 1000.0, 50: 900.0}, {100: "box-memory-snapshot.exe", 50: "pwsh.exe"})
    assert owner == (50, 900.0, None)


def test_invoking_owner_refuses_launcher_born_after_door() -> None:
    pid, born, why = _owner({100: 50}, {100: 1000.0, 50: 1010.0}, {100: "box-memory-snapshot.exe"})
    assert (pid, born) == (100, 1000.0)
    assert "reused" in why


def test_invoking_owner_does_not_climb_non_door_parent() -> None:
    assert _owner({100: 50}, {100: 1000.0, 50: 900.0}, {100: "bash"}) == (100, 1000.0, None)


def test_invoking_owner_unreadable_door_birth_is_a_reason_not_a_typeerror() -> None:
    pid, born, why = _owner({100: 50}, {50: 900.0}, {100: "coordinator-invoke.exe"})
    assert (pid, born) == (100, None)
    assert "birth unreadable" in why


def test_invoking_owner_dead_or_unreadable_parent_falls_back() -> None:
    images = {100: "coordinator-invoke.exe"}
    assert _owner({}, {100: 1000.0}, images)[2] is not None
    pid, _, why = _owner({100: 50}, {100: 1000.0}, images)
    assert pid == 100 and "gone" in why


def test_invoking_owner_climbs_at_most_two_hops_comparing_against_previous_hop() -> None:
    images = {100: "coordinator-invoke", 60: "box-memory-snapshot", 50: "coordinator-invoke"}
    births = {100: 1000.0, 60: 900.0, 50: 800.0, 40: 700.0}
    assert _owner({100: 60, 60: 50, 50: 40}, births, images) == (50, 800.0, None)
    births[60] = 1000.0
    births[50] = 1000.5
    assert _owner({100: 60, 60: 50}, births, images)[0] == 50


def test_register_command_create_time_override_is_stamped(tmp_path) -> None:
    import json

    adm = tmp_path / "adm.jsonl"
    host.register_command(adm, "k", 7, 2.0, create_time_fn=lambda p: 1.0, create_time=555.0)
    assert json.loads(adm.read_text().splitlines()[0])["create_time"] == 555.0


def _aged_kw(age_s: float, base: float = 1000.0):
    return dict(rss_fn=lambda p: 60 * 1024.0, alive_fn=lambda p: True, image_fn=lambda p: "python.exe",
                create_time_fn=lambda p: base - 10.0, now_fn=lambda: base + age_s)


def _ledger_row(adm: Path, ts, pid: int = 5, peak_mb: int = 60 * 1024, **extra) -> None:
    import json

    row = {"phase": "START", "session_id": "s", "run": f"k:{pid}", "pids": [pid],
           "declared_peak_mb": peak_mb, "create_time": 990.0, "command": "python.exe", **extra}
    if ts is not None:
        row["ts"] = ts
    adm.write_text(json.dumps(row) + "\n", encoding="utf-8")


def test_aged_live_reservation_does_not_zero_admission(tmp_path: Path) -> None:
    adm = tmp_path / "admission.jsonl"
    _ledger_row(adm, 1000.0)
    status = host.MemoryStatus(60 * GIB, 128 * GIB, 0, 400 * GIB)
    kw = _aged_kw(3600.0)
    assert host.reserved_bytes(adm, **kw) == 60 * GIB
    assert host.decision_reserved_bytes(adm, **kw) == 0
    verdict, reserved = host.admit_and_register(adm, "new", 9, 1.0, status, **kw)
    assert reserved == 0 and verdict.admit


def test_young_live_reservation_still_subtracts(tmp_path: Path) -> None:
    adm = tmp_path / "admission.jsonl"
    _ledger_row(adm, 1000.0)
    assert host.decision_reserved_bytes(adm, **_aged_kw(600.0)) == 60 * GIB
    assert host.decision_reserved_bytes(adm, **_aged_kw(601.0)) == 0
    status = host.MemoryStatus(60 * GIB, 128 * GIB, 0, 400 * GIB)
    verdict, reserved = host.admit_and_register(adm, "new", 9, 1.0, status, **_aged_kw(60.0))
    assert reserved == 60 * GIB and not verdict.admit


@pytest.mark.parametrize("ts", [None, "soon", True])
def test_missing_or_non_numeric_ts_counts_toward_admission(tmp_path: Path, ts) -> None:
    adm = tmp_path / "admission.jsonl"
    _ledger_row(adm, ts)
    assert host.decision_reserved_bytes(adm, **_aged_kw(60.0)) == 60 * GIB


def test_no_start_grant_counts_inside_grace_and_not_after(tmp_path: Path) -> None:
    adm = _grant(tmp_path, expires=500.0 + 200 * 60)
    grace = host._SLOT_GRANT_NO_START_GRACE_S
    assert host.decision_reserved_bytes(adm, now_fn=lambda: 500.0 + grace, **_LIVE) == 19 * GIB
    assert host.decision_reserved_bytes(adm, now_fn=lambda: 500.0 + grace + 1, **_LIVE) == 0
    assert host.decision_reserved_bytes(adm, now_fn=lambda: 500.0 + 3 * 3600, **_LIVE) == 0
    # the all-rows report still shows the booking
    assert host.reserved_bytes(adm, now_fn=lambda: 500.0 + grace + 1, **_LIVE) == 19 * GIB


def test_start_row_counts_after_grace_and_grant_does_not(tmp_path: Path) -> None:
    import json

    adm = _grant(tmp_path, expires=500.0 + 200 * 60)
    adm.parent.mkdir(parents=True, exist_ok=True)
    adm.write_text(json.dumps({
        "phase": "START", "session_id": "g", "run": "reseal", "pids": [5], "ts": 500.0 + 3600,
        "declared_peak_mb": 19 * 1024, "create_time": 10.0, "command": "python.exe",
    }) + "\n", encoding="utf-8")
    now = 500.0 + 3600 + 60
    kw = dict(rss_fn=lambda p: 4 * 1024.0, alive_fn=lambda p: True, create_time_fn=lambda p: 10.0,
              image_fn=lambda p: "python.exe", now_fn=lambda: now, **_LIVE)
    assert host.decision_reserved_bytes(adm, **kw) == 4 * GIB


def test_credit_own_path_ignores_aged_foreign_reservation(tmp_path: Path) -> None:
    adm = tmp_path / "admission.jsonl"
    _ledger_row(adm, 1000.0)
    status = host.MemoryStatus(60 * GIB, 128 * GIB, 0, 400 * GIB)
    verdict, reserved = host.admit_and_register(adm, "new", 9, 1.0, status, credit_own=True, **_aged_kw(3600.0))
    assert reserved == 0 and verdict.admit


def test_parent_pool_credit_is_zero_when_parent_row_aged_out(tmp_path: Path) -> None:
    import json

    adm = tmp_path / "admission.jsonl"
    base = {"phase": "START", "create_time": 990.0, "command": "python.exe"}
    parent = {**base, "session_id": "p", "run": "pp", "pids": [500], "declared_peak_mb": 8192, "ts": 1000.0}
    other = {**base, "session_id": "o", "run": "oo", "pids": [7], "declared_peak_mb": 10240, "ts": 4500.0}
    adm.write_text("".join(json.dumps(r) + "\n" for r in (parent, other)), encoding="utf-8")
    status = host.MemoryStatus(60 * GIB, 128 * GIB, 0, 400 * GIB)
    sel = lambda: {"kind": "parent-pool", "session_id": "c", "run": "cc", "pool_session_id": "p",  # noqa: E731
                   "pool_run": "pp", "validate_parent_peak": lambda capacity: None}
    rss = lambda p: 1024.0 if p == 500 else 10 * 1024.0
    _, reserved, info = host.admit_selected_reservation(adm, 4.0, status, sel, **dict(_aged_kw(3600.0), rss_fn=rss))
    assert info["credited_bytes"] == 0 and reserved == 10 * GIB
    _, young_reserved, young = host.admit_selected_reservation(adm, 4.0, status, sel, **dict(_aged_kw(60.0), rss_fn=rss))
    assert young["credited_bytes"] == 4 * GIB and young_reserved == 7 * GIB


def test_selected_reservation_aged_live_row_does_not_zero_admission(tmp_path: Path) -> None:
    adm = tmp_path / "admission.jsonl"
    _ledger_row(adm, 1000.0)
    status = host.MemoryStatus(60 * GIB, 128 * GIB, 0, 400 * GIB)
    sel = lambda: {"kind": "own-grant", "session_id": "g", "run": "r",  # noqa: E731
                   "grant": {"grantee_session_id": "g", "run": "r", "issuer_session_id": "i", "declared_peak_mb": 1024}}
    verdict, reserved, _ = host.admit_selected_reservation(adm, 1.0, status, sel, **_aged_kw(3600.0))
    assert verdict.admit and reserved == 0
    adm.write_text("", encoding="utf-8")
    _ledger_row(adm, 1000.0)
    young, young_reserved, _ = host.admit_selected_reservation(adm, 1.0, status, sel, **_aged_kw(60.0))
    assert young_reserved == 60 * GIB and not young.admit


def test_start_reserves_measured_rss_never_the_kill_line(tmp_path: Path) -> None:
    adm = _ledger(
        tmp_path,
        _start("a", create_time=10.0, declared_peak_mb=16 * 1024, kill_gib=40, kill_mb=40 * 1024, declared_peak_gib=16),
    )
    ct = lambda p: 10.0
    rss = _kw(rss_fn=lambda p: 2 * 1024.0)
    assert host.reserved_bytes(adm, create_time_fn=ct, **rss) == 2 * host.GIB
    held = host.top_holders(adm, create_time_fn=ct, **rss)
    assert [r["bytes"] for r in held] == [2 * host.GIB]


@pytest.mark.parametrize("kill", [{"kill_gib": 40}, {"kill_mb": 40 * 1024}, {"kill_gib": 40, "kill_mb": 40 * 1024}])
def test_start_without_declared_peak_reserves_nothing_despite_a_kill_line(tmp_path: Path, kill: dict) -> None:
    row = {"phase": "START", "session_id": "s", "run": "a", "pids": [5], "create_time": 10.0, **kill}
    adm = _ledger(tmp_path, row)
    ct = lambda p: 10.0
    assert host.reserved_bytes(adm, create_time_fn=ct, **_kw()) == 0
    assert host.top_holders(adm, create_time_fn=ct, **_kw()) == []


def _receipt(tmp_path: Path, grantee: str = "g", slot_id: str = "slot1") -> None:
    folder = tmp_path / "state" / "group-em" / "slot-receipts" / grantee
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{slot_id}.json").write_text("{}", encoding="utf-8")


def test_receipted_grant_of_a_live_grantee_counts_past_expiry_and_ceiling(tmp_path: Path) -> None:
    adm = _grant(tmp_path, run="live", slot_id="slot1", issued=500.0, expires=800.0)
    _receipt(tmp_path)
    late = 500.0 + 3 * 240 * 60
    assert host.reserved_bytes(adm, now_fn=lambda: late, **_LIVE) == 19 * GIB
    dead = {**_LIVE, "grantee_live_fn": lambda sid: (False, "dead-pid")}
    assert host.reserved_bytes(adm, now_fn=lambda: late, **dead) == 0
    unknown = {**_LIVE, "grantee_live_fn": lambda sid: (False, "unknown")}
    assert host.reserved_bytes(adm, now_fn=lambda: late, **unknown) == 0


def test_unreceipted_or_slotless_grant_keeps_the_nominal_window_for_a_live_grantee(tmp_path: Path) -> None:
    unreceipted = _grant(tmp_path, run="live", slot_id="slot1", issued=500.0, expires=800.0)
    assert host.reserved_bytes(unreceipted, now_fn=lambda: 5000.0, **_LIVE) == 0
    slotless = _grant(tmp_path, run="old", issued=500.0, expires=800.0)
    assert host.reserved_bytes(slotless, now_fn=lambda: 5000.0, **_LIVE) == 0


def test_a_grant_not_yet_issued_never_counts_even_for_a_live_grantee(tmp_path: Path) -> None:
    adm = _grant(tmp_path, run="live", slot_id="slot1")
    _receipt(tmp_path)
    assert host.reserved_bytes(adm, now_fn=lambda: 100.0, **_LIVE) == 0


def test_run_prefix_and_run_set_grants_are_covered_by_a_matching_start(tmp_path: Path) -> None:
    import json

    adm = _grant(tmp_path, run="stable", run_prefix="stable-")
    _grant(tmp_path, run="setrun", run_set=["leg-a"])
    adm.parent.mkdir(parents=True, exist_ok=True)
    assert _grant_reserved(adm) == 38 * GIB
    with adm.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"phase": "START", "session_id": "g", "run": "stable-0123abcd", "pids": [],
                             "declared_peak_mb": 1024}) + "\n")
    assert _grant_reserved(adm) == 19 * GIB
    with adm.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"phase": "START", "session_id": "other", "run": "leg-a", "pids": [],
                             "declared_peak_mb": 1024}) + "\n")
    assert _grant_reserved(adm) == 19 * GIB  # another grantee's START never covers it
    with adm.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"phase": "END", "session_id": "g", "run": "leg-a", "pids": []}) + "\n")
    assert _grant_reserved(adm) == 0


def _ancestor_ledger(tmp_path: Path) -> tuple[Path, dict]:
    ledger = tmp_path / "admission.jsonl"
    host.register_command(ledger, "k", 67952, 22.0, create_time=990.0)
    host.register_command(
        ledger, "cmd", 67953, 1.0, create_time=990.0, reservation_session_id="s", reservation_run="named")
    seams = dict(rss_fn=lambda p: 2048.0, alive_fn=lambda p: True, image_fn=lambda p: None,
                 create_time_fn=lambda p: 990.0)
    return ledger, seams


def test_ancestor_credit_charges_a_matching_ancestor_once_and_is_capped(tmp_path: Path) -> None:
    ledger, seams = _ancestor_ledger(tmp_path)
    chain = {100: 67952, 67952: 67953}.get
    credit, info = host.ancestor_credit(ledger, "k", 100, 23 * GIB, parent_fn=chain, **seams)
    assert (credit, info["credited_pids"], info["ancestors"]) == (2 * GIB, [67952], [67952, 67953])
    assert host.ancestor_credit(ledger, "k", 100, GIB, parent_fn=chain, **seams)[0] == GIB
    assert host.ancestor_credit(ledger, "cmd", 100, 23 * GIB, parent_fn=chain, **seams)[1]["credited_pids"] == [67953]


@pytest.mark.parametrize("key,chain", [("other", {100: 67952}), ("k", {100: 4242}), ("k", {})])
def test_ancestor_credit_leaves_foreign_and_non_ancestor_rows_charged(tmp_path: Path, key, chain) -> None:
    ledger, seams = _ancestor_ledger(tmp_path)
    credit, info = host.ancestor_credit(ledger, key, 100, 23 * GIB, parent_fn=chain.get, **seams)
    assert (credit, info["credited_pids"]) == (0, [])


def test_ancestor_pids_stops_at_a_reused_parent_pid() -> None:
    born = {100: 500.0, 7: 400.0, 8: 900.0}
    assert host.ancestor_pids(100, {100: 7, 7: 8}.get, born.get) == [7]


def test_reserved_cores_exclude_pids_drops_only_those_holders(tmp_path: Path) -> None:
    ledger, seams = _ancestor_ledger(tmp_path)
    seams.pop("rss_fn")
    assert host.reserved_cores(ledger, **seams) == 2
    assert host.reserved_cores(ledger, exclude_pids=[67952], **seams) == 1


def _holding_row(run, pid, gib, ts=1000.0, **extra) -> dict:
    return {"session_id": "s", "run": run, "pid": pid, "bytes": gib * GIB, "ts": ts, **extra}


def test_build_readback_credits_ancestor_rows_matched_by_pid_suffixed_run_or_command_key() -> None:
    rows = [_holding_row("k:7", 7, 3), _holding_row("other", 7, 2, command_key="k")]
    out = host.build_readback(
        rows, 1000.0, pid=100, run="k", command_key="k", ancestors=[7], credited_pids=[7],
        own_rows=[], need_bytes=30 * GIB, status=_status(20 * GIB), credited_bytes=9 * GIB)
    assert [c["class"] for c in out["contributors"]] == ["credited-ancestor", "credited-ancestor"]
    assert out["charged_gib"] == 0.0


def test_build_readback_classes_own_credited_ancestor_and_foreign_rows() -> None:
    row = _holding_row
    grant = row("k", None, 4, issued_at=1000.0)
    rows = [grant, row("k", 7, 3), row("other", 7, 2), row("k", 8, 1), row("stale", 9, 16, ts=1.0)]
    out = host.build_readback(
        rows, 1000.0, pid=100, run="k", command_key="k", ancestors=[7], credited_pids=[7],
        own_rows=[grant], need_bytes=30 * GIB, status=_status(20 * GIB), credited_bytes=7 * GIB)
    assert out["caller"] == {"pid": 100, "run": "k", "command_key": "k", "ancestry": [7]}
    assert [(c["class"], c["gib"]) for c in out["contributors"]] == [
        ("own", 4.0), ("credited-ancestor", 3.0), ("foreign", 2.0), ("foreign", 1.0)]
    assert out["charged_gib"] == 3.0 and out["need_gib"] == 30.0 and out["free_gib"] == 20.0


def test_admit_verdict_readback_text_is_empty_without_a_readback() -> None:
    assert host.admit(GIB, _status(20 * GIB)).readback_text == ""
