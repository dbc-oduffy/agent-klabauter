"""door_install's nt branch through the profile-folder seam: both live homes are found from the account
profile under the forbid override and a redirected profile env, explicit private --also-bin roots are
kept, and a private apply or undo that would write a live alias or leave the bound roots refuses
before any write."""

from __future__ import annotations

import json
import os
import shlex
from pathlib import Path

import pytest

from coordinator_core.install import door_install, door_install_crossbin
from coordinator_core.install import door_install_manifest as manifest_mod

CANONICAL, LEGACY = door_install._SETTINGS_DIR_NAMES


def _norm(path) -> str:
    return os.path.normcase(os.path.realpath(path))


@pytest.fixture
def nt_world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The nt branch of door_install over a tmp account profile: both live homes with a bin each, the
    forbid override set to a third home, and USERPROFILE/HOME pointed at a decoy."""
    profile = tmp_path / "account"
    live = {name: profile / name / "bin" for name in (CANONICAL, LEGACY)}
    for name, bin_dir in live.items():
        bin_dir.mkdir(parents=True)
        (bin_dir / f"{name}-tool").write_bytes(f"live-{name}".encode())
    forbid = tmp_path / "forbid-home"
    (forbid / "bin").mkdir(parents=True)
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    monkeypatch.setattr(door_install, "_is_windows", lambda: True)
    monkeypatch.setattr(door_install, "_account_profile_dir", lambda: profile)
    monkeypatch.setenv(door_install._FORBID_REAL_SETTINGS_HOME_ENV, str(forbid))
    monkeypatch.setenv("USERPROFILE", str(decoy))
    monkeypatch.setenv("HOME", str(decoy))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(decoy))
    return type("World", (), {"profile": profile, "live": live, "forbid": forbid, "decoy": decoy})


@pytest.fixture
def engine_root(tmp_path: Path) -> Path:
    root = tmp_path / "engine"
    (root / "coordinator_core").mkdir(parents=True)
    (root / "coordinator_core" / "_engine_stamp").write_text("sha:deadbeef\n", encoding="utf-8")
    return root


@pytest.fixture
def stub_install(monkeypatch: pytest.MonkeyPatch):
    """Replaces the door build with an in-place write of the installed image, so main() runs its
    guards, snapshot and undo without building a door."""

    def _install(bin_dst, engine_root, **_kw):
        dest = Path(bin_dst) / door_install.DOOR_INSTALLED_NAME
        dest.write_bytes(b"new-door")
        return dest

    monkeypatch.setattr(door_install, "install_door", _install)


def _state(*dirs: Path) -> dict:
    """name -> (bytes, hardlink partition) over the regular files of `dirs`; equal states mean equal
    names, bytes and grouping."""
    by_ino: dict = {}
    for d in dirs:
        for p in sorted(d.rglob("*")):
            if p.is_file() and not p.is_symlink():
                st = os.lstat(p)
                by_ino.setdefault((st.st_dev, st.st_ino), []).append(str(p))
    return {m: (Path(m).read_bytes(), tuple(sorted(g))) for g in by_ino.values() for m in g}


def _private_bin(tmp_path: Path, name: str = "private") -> Path:
    bin_dir = tmp_path / name / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / door_install.DOOR_INSTALLED_NAME).write_bytes(b"old-door")
    return bin_dir


def _apply_args(engine_root: Path, bin_dst: Path, *extra: str) -> list:
    return ["--apply", "--bin-dst", str(bin_dst), "--engine-root", str(engine_root), *extra]


def test_forbid_override_and_redirected_profile_env_still_find_both_live_homes(nt_world):
    homes = door_install._real_settings_homes()
    assert _norm(nt_world.forbid) in homes
    assert _norm(nt_world.profile / CANONICAL) in homes
    assert _norm(nt_world.profile / LEGACY) in homes
    assert not any(h.startswith(_norm(nt_world.decoy)) for h in homes)


def test_both_live_homes_found_without_the_forbid_override(nt_world, monkeypatch):
    monkeypatch.delenv(door_install._FORBID_REAL_SETTINGS_HOME_ENV)
    assert door_install._real_settings_homes() == [
        _norm(nt_world.profile / CANONICAL),
        _norm(nt_world.profile / LEGACY),
    ]


def test_unavailable_profile_still_returns_the_forbid_path_and_says_so(nt_world, monkeypatch, capsys):
    monkeypatch.setattr(door_install, "_account_profile_dir", lambda: None)
    assert door_install._real_settings_homes() == [_norm(nt_world.forbid)]
    assert "unavailable" in capsys.readouterr().err


@pytest.fixture
def no_profile(nt_world, monkeypatch):
    """Both account-profile lookups fail: the seam returns None on the nt branch."""
    monkeypatch.setattr(door_install, "_account_profile_dir", lambda: None)


def test_private_apply_refuses_when_no_live_home_is_discoverable(
    nt_world, no_profile, tmp_path, engine_root, stub_install, capsys
):
    private = _private_bin(tmp_path)
    before = _state(nt_world.live[CANONICAL], nt_world.live[LEGACY], private, nt_world.forbid)

    assert door_install.main(_apply_args(engine_root, private)) == 1

    err = capsys.readouterr().err
    assert "SHGetKnownFolderPath" in err and "GetUserProfileDirectoryW" in err
    assert _state(nt_world.live[CANONICAL], nt_world.live[LEGACY], private, nt_world.forbid) == before
    assert not list(private.glob(manifest_mod.BACKUP_PREFIX + "*"))


def test_private_undo_refuses_when_no_live_home_is_discoverable(
    nt_world, tmp_path, engine_root, stub_install, monkeypatch, capsys
):
    private, manifest = _applied_manifest(tmp_path, engine_root)
    monkeypatch.setattr(door_install, "_account_profile_dir", lambda: None)
    before = _state(nt_world.live[CANONICAL], nt_world.live[LEGACY], private, nt_world.forbid)
    capsys.readouterr()

    assert door_install.main(["--undo", str(manifest)]) == 1

    err = capsys.readouterr().err
    assert "SHGetKnownFolderPath" in err and "GetUserProfileDirectoryW" in err
    assert _state(nt_world.live[CANONICAL], nt_world.live[LEGACY], private, nt_world.forbid) == before


def test_check_only_reports_live_homes_unknown_and_writes_nothing(
    nt_world, no_profile, tmp_path, engine_root, monkeypatch, capsys
):
    private = _private_bin(tmp_path)
    monkeypatch.setattr(door_install, "install_door", lambda bin_dst, *_a, **_kw: Path(bin_dst) / door_install.DOOR_INSTALLED_NAME)
    before = _state(nt_world.live[CANONICAL], nt_world.live[LEGACY], private, nt_world.forbid)

    rc = door_install.main(["--check-only", "--bin-dst", str(private), "--engine-root", str(engine_root)])

    assert rc == 0
    assert "unknown" in capsys.readouterr().out
    assert _state(nt_world.live[CANONICAL], nt_world.live[LEGACY], private, nt_world.forbid) == before
    assert not list(private.glob(manifest_mod.BACKUP_PREFIX + "*"))


def test_check_only_with_unknown_live_homes_exits_before_any_temp_mirror(
    nt_world, no_profile, tmp_path, engine_root, monkeypatch, capsys
):
    from coordinator_core import temp_layout

    private = _private_bin(tmp_path)

    def _forbidden(*_a, **_kw):
        raise AssertionError("managed_temp_dir called: a temp mirror was attempted")

    monkeypatch.setattr(temp_layout, "managed_temp_dir", _forbidden)
    temp_root = Path(temp_layout.managed_tempdir())
    temp_root.mkdir(parents=True, exist_ok=True)
    before = sorted(p.name for p in temp_root.iterdir())

    rc = door_install.main(["--check-only", "--bin-dst", str(private), "--engine-root", str(engine_root)])

    out = capsys.readouterr().out
    assert rc == 0
    assert "unknown" in out
    assert "SHGetKnownFolderPath" in out and "GetUserProfileDirectoryW" in out
    assert "remedy" in out
    assert sorted(p.name for p in temp_root.iterdir()) == before


def test_check_only_with_known_live_homes_still_reaches_the_footprint_simulation(
    nt_world, tmp_path, engine_root, monkeypatch
):
    private = _private_bin(tmp_path)
    called = []
    monkeypatch.setattr(door_install, "_print_check_footprint", lambda *a, **_kw: called.append(a))
    monkeypatch.setattr(door_install, "install_door", lambda bin_dst, *_a, **_kw: Path(bin_dst) / door_install.DOOR_INSTALLED_NAME)

    rc = door_install.main(["--check-only", "--bin-dst", str(private), "--engine-root", str(engine_root)])

    assert rc == 0
    assert len(called) == 1


def test_non_private_run_with_no_live_home_still_warns_and_proceeds(nt_world, no_profile, monkeypatch, tmp_path):
    monkeypatch.delenv("PYTEST_CURRENT_TEST")
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    assert not door_install._under_test_or_sandbox()
    door_install._refuse_live_alias_writes([_private_bin(tmp_path) / door_install.DOOR_INSTALLED_NAME])


def test_known_bin_dirs_keeps_two_explicit_private_also_bin_roots_and_both_live_bins(nt_world, tmp_path):
    private = _private_bin(tmp_path)
    extra_a = tmp_path / "extra-a" / "bin"
    extra_b = tmp_path / "extra-b" / "bin"
    extra_a.mkdir(parents=True)
    extra_b.mkdir(parents=True)
    found = {_norm(p) for p in door_install_crossbin.known_bin_dirs(private, [extra_a, extra_b])}
    assert {_norm(nt_world.live[CANONICAL]), _norm(nt_world.live[LEGACY]), _norm(extra_a), _norm(extra_b)} <= found
    assert _norm(private) not in found


def test_known_bin_dirs_drops_a_missing_also_bin_but_keeps_the_live_bins(nt_world, tmp_path):
    found = {_norm(p) for p in door_install_crossbin.known_bin_dirs(_private_bin(tmp_path), [tmp_path / "absent"])}
    assert found == {_norm(nt_world.live[CANONICAL]), _norm(nt_world.live[LEGACY]), _norm(nt_world.forbid / "bin")}


@pytest.mark.parametrize("home_name", [CANONICAL, LEGACY])
def test_private_apply_with_a_name_linked_to_a_live_bin_file_refuses_before_any_write(
    nt_world, tmp_path, engine_root, stub_install, home_name, capsys
):
    private = _private_bin(tmp_path)
    live_file = nt_world.live[home_name] / f"{home_name}-tool"
    os.link(live_file, private / "aliased-name")
    before = _state(nt_world.live[CANONICAL], nt_world.live[LEGACY], private)

    assert door_install.main(_apply_args(engine_root, private)) == 1

    assert capsys.readouterr().err.strip()
    assert _state(nt_world.live[CANONICAL], nt_world.live[LEGACY], private) == before
    assert not list(private.glob(manifest_mod.BACKUP_PREFIX + "*"))


@pytest.mark.parametrize("home_name", [CANONICAL, LEGACY])
def test_refuse_live_alias_writes_names_a_private_path_sharing_a_live_identity(nt_world, tmp_path, home_name):
    private = _private_bin(tmp_path)
    os.link(nt_world.live[home_name] / f"{home_name}-tool", private / "aliased-name")
    with pytest.raises(door_install.DoorInstallError, match="hardlinked"):
        door_install._refuse_live_alias_writes([private / "aliased-name"])


def test_refuse_live_alias_writes_passes_an_unrelated_private_file(nt_world, tmp_path):
    private = _private_bin(tmp_path)
    door_install._refuse_live_alias_writes(list(door_install_crossbin.regular_files(private)))


def test_private_apply_into_a_live_bin_refuses_under_the_forbid_override(nt_world, engine_root, stub_install):
    before = _state(nt_world.live[CANONICAL], nt_world.live[LEGACY])
    for home_name in (CANONICAL, LEGACY):
        assert door_install.main(_apply_args(engine_root, nt_world.live[home_name])) == 1
    assert _state(nt_world.live[CANONICAL], nt_world.live[LEGACY]) == before


def _applied_manifest(tmp_path, engine_root, *extra) -> tuple:
    private = _private_bin(tmp_path)
    assert door_install.main(_apply_args(engine_root, private, *extra)) == 0
    manifests = sorted(private.glob(manifest_mod.BACKUP_PREFIX + "*/" + manifest_mod.MANIFEST_NAME))
    return private, manifests[-1]


def test_undo_with_a_member_in_a_live_bin_refuses_before_any_write(nt_world, tmp_path, engine_root, stub_install):
    private, manifest = _applied_manifest(tmp_path, engine_root)
    record = json.loads(manifest.read_text(encoding="utf-8"))
    member = nt_world.live[CANONICAL] / f"{CANONICAL}-tool"
    record["cross_bin"] = [{"members": [str(member)]}]
    manifest.write_text(json.dumps(record), encoding="utf-8")
    before = _state(nt_world.live[CANONICAL], nt_world.live[LEGACY], private)

    assert door_install.main(["--undo", str(manifest)]) == 1

    assert _state(nt_world.live[CANONICAL], nt_world.live[LEGACY], private) == before


@pytest.mark.parametrize("home_name", [CANONICAL, LEGACY])
def test_undo_whose_private_entry_is_a_live_alias_refuses_before_any_write(
    nt_world, tmp_path, engine_root, stub_install, home_name
):
    private, manifest = _applied_manifest(tmp_path, engine_root)
    os.link(nt_world.live[home_name] / f"{home_name}-tool", private / "aliased-name")
    record = json.loads(manifest.read_text(encoding="utf-8"))
    record["entries"]["aliased-name"] = {"kind": "absent"}
    manifest.write_text(json.dumps(record), encoding="utf-8")
    before = _state(nt_world.live[CANONICAL], nt_world.live[LEGACY], private)

    assert door_install.main(["--undo", str(manifest)]) == 1

    assert _state(nt_world.live[CANONICAL], nt_world.live[LEGACY], private) == before


def test_undo_with_a_member_outside_the_bound_roots_refuses_before_any_write(
    nt_world, tmp_path, engine_root, stub_install
):
    private, manifest = _applied_manifest(tmp_path, engine_root)
    rogue = tmp_path / "rogue" / "bin"
    rogue.mkdir(parents=True)
    (rogue / "victim").write_bytes(b"rogue-bytes")
    record = json.loads(manifest.read_text(encoding="utf-8"))
    record["cross_bin"] = [{"members": [str(rogue / "victim")]}]
    manifest.write_text(json.dumps(record), encoding="utf-8")
    before = _state(nt_world.live[CANONICAL], nt_world.live[LEGACY], private, rogue)

    assert door_install.main(["--undo", str(manifest)]) == 1

    assert _state(nt_world.live[CANONICAL], nt_world.live[LEGACY], private, rogue) == before


def test_undo_with_a_recorded_bin_outside_the_bound_roots_refuses(nt_world, tmp_path, engine_root, stub_install):
    private, manifest = _applied_manifest(tmp_path, engine_root)
    other = _private_bin(tmp_path, "other")
    before = _state(nt_world.live[CANONICAL], nt_world.live[LEGACY], private, other)
    assert door_install.main(["--undo", str(manifest), "--bin-dst", str(other)]) == 1
    assert _state(nt_world.live[CANONICAL], nt_world.live[LEGACY], private, other) == before


def test_undo_with_an_entry_escaping_the_bound_bin_refuses(nt_world, tmp_path, engine_root, stub_install):
    private, manifest = _applied_manifest(tmp_path, engine_root)
    record = json.loads(manifest.read_text(encoding="utf-8"))
    record["entries"]["../escaped"] = {"kind": "absent"}
    manifest.write_text(json.dumps(record), encoding="utf-8")
    before = _state(nt_world.live[CANONICAL], nt_world.live[LEGACY], private)
    assert door_install.main(["--undo", str(manifest)]) == 1
    assert _state(nt_world.live[CANONICAL], nt_world.live[LEGACY], private) == before
    assert not (private.parent / "escaped").exists()


def test_apply_with_also_bin_prints_an_undo_that_runs_as_printed(
    nt_world, tmp_path, engine_root, stub_install, capsys
):
    private = _private_bin(tmp_path)
    extra_a = tmp_path / "extra-a" / "bin"
    extra_b = tmp_path / "extra-b" / "bin"
    extra_a.mkdir(parents=True)
    extra_b.mkdir(parents=True)
    os.link(private / door_install.DOOR_INSTALLED_NAME, extra_a / "alias-a")
    os.link(private / door_install.DOOR_INSTALLED_NAME, extra_b / "alias-b")
    before = _state(private, extra_a, extra_b, nt_world.live[CANONICAL], nt_world.live[LEGACY])

    rc = door_install.main(_apply_args(engine_root, private, "--also-bin", str(extra_a), "--also-bin", str(extra_b)))
    printed = capsys.readouterr().out
    assert rc == 0
    undo_line = next(l for l in printed.splitlines() if "undo with:" in l)
    argv = shlex.split(undo_line.split("undo with:", 1)[1].strip())
    argv = argv[argv.index("coordinator_core.install.door_install") + 1 :]
    assert argv.count("--also-bin") == 2
    assert (private / door_install.DOOR_INSTALLED_NAME).read_bytes() == b"new-door"

    assert door_install.main(argv) == 0

    after = _state(private, extra_a, extra_b, nt_world.live[CANONICAL], nt_world.live[LEGACY])
    backups = {k for k in after if manifest_mod.BACKUP_PREFIX in k}
    assert {k: v for k, v in after.items() if k not in backups} == {
        k: v for k, v in before.items() if k not in backups
    }
