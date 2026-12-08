"""Native NTFS variant of door_install's live-home refusals: the account-profile lookup ignores a
redirected profile env, and a private apply or undo that would write a hardlink of either live bin, or a
manifest naming a destination outside the bound roots, exits 1 with both stand-in live bins unchanged."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from coordinator_core.install import door_install
from coordinator_core.install import door_install_manifest as manifest_mod

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="real NTFS hardlinks and account-profile API")

CANONICAL, LEGACY = door_install._SETTINGS_DIR_NAMES


def _norm(path) -> str:
    return os.path.normcase(os.path.realpath(path))


@pytest.fixture
def stand_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Stand-in live homes under tmp, named through the profile seam so the operator's own homes are
    never reached; the forbid override and the profile env point elsewhere."""
    profile = tmp_path / "account"
    live = {name: profile / name / "bin" for name in (CANONICAL, LEGACY)}
    for name, bin_dir in live.items():
        bin_dir.mkdir(parents=True)
        (bin_dir / f"{name}-tool").write_bytes(f"live-{name}".encode())
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    monkeypatch.setattr(door_install, "_account_profile_dir", lambda: profile)
    monkeypatch.setenv(door_install._FORBID_REAL_SETTINGS_HOME_ENV, str(tmp_path / "forbid-home"))
    monkeypatch.setenv("USERPROFILE", str(decoy))
    monkeypatch.setenv("HOME", str(decoy))
    return type("StandIn", (), {"live": live})


@pytest.fixture
def engine_root(tmp_path: Path) -> Path:
    root = tmp_path / "engine"
    (root / "coordinator_core").mkdir(parents=True)
    (root / "coordinator_core" / "_engine_stamp").write_text("sha:deadbeef\n", encoding="utf-8")
    return root


@pytest.fixture
def stub_install(monkeypatch: pytest.MonkeyPatch):
    """Replaces the door build with an in-place image write so main() runs its guards and snapshot."""

    def _install(bin_dst, engine_root, **_kw):
        dest = Path(bin_dst) / door_install.DOOR_INSTALLED_NAME
        dest.write_bytes(b"new-door")
        return dest

    monkeypatch.setattr(door_install, "install_door", _install)


def _state(*dirs: Path) -> dict:
    """name -> (bytes, hardlink partition) over the regular files of `dirs`."""
    by_id: dict = {}
    for d in dirs:
        for p in sorted(d.rglob("*")):
            if p.is_file() and not p.is_symlink():
                st = os.lstat(p)
                by_id.setdefault((st.st_dev, st.st_ino), []).append(str(p))
    return {m: (Path(m).read_bytes(), tuple(sorted(g))) for g in by_id.values() for m in g}


def _private_bin(tmp_path: Path, name: str = "private") -> Path:
    bin_dir = tmp_path / name / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / door_install.DOOR_INSTALLED_NAME).write_bytes(b"old-door")
    return bin_dir


def _apply_args(engine_root: Path, bin_dst: Path) -> list:
    return ["--apply", "--bin-dst", str(bin_dst), "--engine-root", str(engine_root)]


def _applied_manifest(tmp_path: Path, engine_root: Path) -> tuple:
    private = _private_bin(tmp_path)
    assert door_install.main(_apply_args(engine_root, private)) == 0
    manifests = sorted(private.glob(manifest_mod.BACKUP_PREFIX + "*/" + manifest_mod.MANIFEST_NAME))
    return private, manifests[-1]


def test_account_profile_dir_ignores_a_redirected_profile_env(tmp_path, monkeypatch):
    before = door_install._account_profile_dir()
    assert before is not None
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    for var in ("USERPROFILE", "HOME", "HOMEDRIVE", "HOMEPATH"):
        monkeypatch.setenv(var, str(decoy))
    after = door_install._account_profile_dir()
    assert after is not None and _norm(after) == _norm(before)
    assert _norm(after) != _norm(decoy)


def test_both_live_homes_are_found_under_the_forbid_override_and_a_redirected_env(tmp_path, monkeypatch):
    profile = door_install._account_profile_dir()
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    monkeypatch.setenv(door_install._FORBID_REAL_SETTINGS_HOME_ENV, str(tmp_path / "forbid-home"))
    monkeypatch.setenv("USERPROFILE", str(decoy))
    monkeypatch.setenv("HOME", str(decoy))
    homes = door_install._real_settings_homes()
    assert _norm(tmp_path / "forbid-home") in homes
    assert _norm(profile / CANONICAL) in homes
    assert _norm(profile / LEGACY) in homes


@pytest.mark.parametrize("home_name", [CANONICAL, LEGACY])
def test_private_apply_with_a_hardlink_of_a_live_bin_file_exits_1_with_both_live_bins_unchanged(
    stand_in, tmp_path, engine_root, stub_install, home_name
):
    private = _private_bin(tmp_path)
    os.link(stand_in.live[home_name] / f"{home_name}-tool", private / "aliased-name")
    before = _state(stand_in.live[CANONICAL], stand_in.live[LEGACY], private)

    assert door_install.main(_apply_args(engine_root, private)) == 1

    assert _state(stand_in.live[CANONICAL], stand_in.live[LEGACY], private) == before
    assert not list(private.glob(manifest_mod.BACKUP_PREFIX + "*"))


@pytest.mark.parametrize("home_name", [CANONICAL, LEGACY])
def test_private_undo_whose_entry_is_a_hardlink_of_a_live_bin_file_exits_1_with_both_live_bins_unchanged(
    stand_in, tmp_path, engine_root, stub_install, home_name
):
    private, manifest = _applied_manifest(tmp_path, engine_root)
    os.link(stand_in.live[home_name] / f"{home_name}-tool", private / "aliased-name")
    record = json.loads(manifest.read_text(encoding="utf-8"))
    record["entries"]["aliased-name"] = {"kind": "absent"}
    manifest.write_text(json.dumps(record), encoding="utf-8")
    before = _state(stand_in.live[CANONICAL], stand_in.live[LEGACY], private)

    assert door_install.main(["--undo", str(manifest)]) == 1

    assert _state(stand_in.live[CANONICAL], stand_in.live[LEGACY], private) == before


def test_private_undo_with_a_member_outside_the_bound_roots_exits_1_with_both_live_bins_unchanged(
    stand_in, tmp_path, engine_root, stub_install
):
    private, manifest = _applied_manifest(tmp_path, engine_root)
    rogue = tmp_path / "rogue" / "bin"
    rogue.mkdir(parents=True)
    (rogue / "victim").write_bytes(b"rogue-bytes")
    record = json.loads(manifest.read_text(encoding="utf-8"))
    record["cross_bin"] = [{"members": [str(rogue / "victim")]}]
    manifest.write_text(json.dumps(record), encoding="utf-8")
    before = _state(stand_in.live[CANONICAL], stand_in.live[LEGACY], private, rogue)

    assert door_install.main(["--undo", str(manifest)]) == 1

    assert _state(stand_in.live[CANONICAL], stand_in.live[LEGACY], private, rogue) == before


def test_private_undo_with_a_recorded_bin_outside_the_bound_roots_exits_1_with_both_live_bins_unchanged(
    stand_in, tmp_path, engine_root, stub_install
):
    private, manifest = _applied_manifest(tmp_path, engine_root)
    other = _private_bin(tmp_path, "other")
    before = _state(stand_in.live[CANONICAL], stand_in.live[LEGACY], private, other)

    assert door_install.main(["--undo", str(manifest), "--bin-dst", str(other)]) == 1

    assert _state(stand_in.live[CANONICAL], stand_in.live[LEGACY], private, other) == before
