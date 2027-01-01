"""Tests for the heavy_admission seed: derivation, never-overwrite, no spawn."""

from __future__ import annotations

import subprocess

from coordinator_core.bash_guards import _heavy_admission_seed as seed
from coordinator_core.bash_guards._heavy_admission_contract import (
    KEY_FREE_RAM_FLOOR_MB,
    KEY_LEASE_RESERVE_MB,
    KEY_SESSION_BACKGROUND_CAP,
    KEY_SESSION_HEAVY_CAP,
    MACHINE_LOCAL_KEYS,
)
import pytest


def test_small_laptop_total() -> None:
    d = seed.derive_defaults(16 * 1024)
    assert set(d) == set(MACHINE_LOCAL_KEYS)
    assert d[KEY_FREE_RAM_FLOOR_MB] == 1638
    assert d[KEY_SESSION_HEAVY_CAP] == 1
    assert d[KEY_SESSION_BACKGROUND_CAP] == 3
    assert d[KEY_LEASE_RESERVE_MB] == 1024


def test_tiny_total_floors_at_minimum() -> None:
    assert seed.derive_defaults(4 * 1024)[KEY_FREE_RAM_FLOOR_MB] == 1536


def test_96gb_total() -> None:
    d = seed.derive_defaults(96 * 1024)
    assert d[KEY_FREE_RAM_FLOOR_MB] == 8192
    assert d[KEY_SESSION_HEAVY_CAP] == 3
    assert d[KEY_SESSION_BACKGROUND_CAP] == 5
    assert d[KEY_LEASE_RESERVE_MB] == 2048


def test_seeds_all_when_absent() -> None:
    store: dict = {}
    written = seed.seed_if_absent(32 * 1024, get=lambda: dict(store), put=lambda k, v: store.update({k: v}))
    assert set(written) == set(MACHINE_LOCAL_KEYS)
    assert store[KEY_SESSION_HEAVY_CAP] == "2"


def test_never_overwrites_operator_value() -> None:
    store = {KEY_FREE_RAM_FLOOR_MB: "99999"}
    written = seed.seed_if_absent(32 * 1024, get=lambda: dict(store), put=lambda k, v: store.update({k: v}))
    assert KEY_FREE_RAM_FLOOR_MB not in written
    assert store[KEY_FREE_RAM_FLOOR_MB] == "99999"
    assert set(written) == set(MACHINE_LOCAL_KEYS) - {KEY_FREE_RAM_FLOOR_MB}


def test_unreadable_total_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(seed, "_host_total_mb", lambda: None)
    calls: list = []
    assert seed.seed_if_absent(get=dict, put=lambda k, v: calls.append(k)) == {}
    assert calls == []


def test_write_failure_skips_key() -> None:
    def put(k, v):
        raise OSError("ro")

    assert seed.seed_if_absent(16 * 1024, get=dict, put=put) == {}


def test_no_spawn(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a, **k):
        raise AssertionError("spawned")

    monkeypatch.setattr(subprocess, "Popen", boom)
    seed.seed_if_absent(16 * 1024, get=dict, put=lambda k, v: None)
    assert isinstance(seed._host_total_mb(), (int, type(None)))


@pytest.fixture
def registry(tmp_path, monkeypatch):
    folder = tmp_path / "machine-local"
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(folder))
    monkeypatch.setattr(seed, "_host_total_mb", lambda: 32 * 1024)
    folder.mkdir()
    return folder / "registry.local.toml"


def test_real_writer_preserves_overrides_and_reads_back_above_tables(registry, monkeypatch):
    from coordinator_core import machine_resolver as mr

    registry.with_name("registry.toml").write_text("[heavy_admission]\nfree_ram_floor_mb = 65536\n")
    held = '[heavy_admission]\nsession_heavy_cap = ""\nlease_reserve_mb = false\n[other]\nx = 7\n'
    registry.write_text(held)
    expected = seed.derive_defaults(32 * 1024)
    expected.update({KEY_FREE_RAM_FLOOR_MB: 65536, KEY_SESSION_HEAVY_CAP: "", KEY_LEASE_RESERVE_MB: False})
    result = seed.seed_if_absent()
    assert len(result) == 3
    flat = mr.merged_flat_registry()
    assert {k: str(flat[k]) for k in MACHINE_LOCAL_KEYS} == {k: str(v) for k, v in expected.items()}
    assert flat["other.x"] == 7
    assert registry.read_text().endswith(held)
    monkeypatch.setattr(seed, "_host_total_mb", lambda: pytest.fail("complete registry must not need a probe"))
    monkeypatch.setattr(mr, "_replace_registry_or_raise", lambda *a: pytest.fail("unexpected write"))
    assert seed.seed_if_absent() == {}


def test_a_registry_with_windows_line_ends_is_seeded(registry) -> None:
    from coordinator_core import machine_resolver as mr

    registry.write_bytes(b'[existing]\r\nsetting = "present"\r\n')
    assert set(seed.seed_if_absent()) == set(MACHINE_LOCAL_KEYS)
    assert mr.merged_flat_registry()["existing.setting"] == "present"


@pytest.mark.parametrize("source", ["registry.toml", "registry.local.toml"])
@pytest.mark.parametrize("damage", ["toml", "unreadable", "encoding", "broken-link"])
def test_damaged_registry_names_file_and_writes_nothing(registry, monkeypatch, source, damage):
    from coordinator_core import machine_resolver as mr

    bad = registry.with_name(source)
    if damage == "unreadable":
        bad.mkdir()
    elif damage == "broken-link":
        try:
            bad.symlink_to(bad.with_name("absent.toml"))
        except OSError as exc:
            pytest.skip(f"symlinks unavailable: {exc}")
    else:
        bad.write_bytes(b"[bad\n" if damage == "toml" else b"\xff")
    monkeypatch.setattr(mr, "_replace_registry_or_raise", lambda *a: pytest.fail("write on unreadable input"))
    note = seed.setup_report()
    assert str(bad) in note and "unreadable" in note and len(note.splitlines()) == 1
    if source != registry.name:
        assert not registry.exists()
    if damage == "broken-link":
        assert bad.is_symlink()
    if damage in {"toml", "encoding"}:
        assert bad.read_bytes() == (b"[bad\n" if damage == "toml" else b"\xff")


def test_diagnostic_distinguishes_missing_ram_failed_write_and_failed_readback(registry, monkeypatch):
    from coordinator_core import machine_resolver as mr

    def fail(*args, **kwargs):
        raise OSError("locked")

    monkeypatch.setattr(mr, "_replace_registry_or_raise", fail)
    with monkeypatch.context() as trial:
        trial.setattr(seed, "_host_total_mb", lambda: None)
        assert "RAM" in seed.setup_report()
    assert "write" in seed.setup_report()
    monkeypatch.setattr(mr, "_replace_registry_or_raise", lambda root, transform, *args: transform(""))
    assert "readback" in seed.setup_report()
    assert not registry.exists()


def test_writer_rechecks_operator_keys_on_retry(registry, monkeypatch):
    from coordinator_core import machine_resolver as mr

    original = mr._replace_registry_or_raise

    def concurrent(*args, **kwargs):
        registry.write_text('"heavy_admission.free_ram_floor_mb" = "70000"' + "\n")
        return original(*args, **kwargs)

    monkeypatch.setattr(mr, "_replace_registry_or_raise", concurrent)
    assert KEY_FREE_RAM_FLOOR_MB not in seed.seed_if_absent()
    assert mr.merged_flat_registry()[KEY_FREE_RAM_FLOOR_MB] == "70000"
