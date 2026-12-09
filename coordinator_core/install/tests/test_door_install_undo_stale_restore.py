"""End-to-end `door_install.main` --apply / --undo tests for apply-owned rename-aside displacements.

A mapped image is simulated by patched `os.replace` / `os.unlink` seams: the replace over a
canonical name is refused once, so the apply renames the old image aside, and the stale file's
unlink refuses while it is "mapped". Undo then moves the stale file back (original file id), or
names a typed residual, and never touches an unowned `.stale-` sibling. Cross-bin variants link a
member in a second bin to the canonical group.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from coordinator_core.install import door_install, door_install_crossbin, door_install_manifest as manifest_mod
from coordinator_core.install import door_install_posix_build
from coordinator_core.install.tests.test_door_install_reversible import (
    NAMES,
    _args,
    _fake_build,
    _manifest_of,
    _no_live_settings_homes,  # noqa: F401 -- autouse fixture
    scratch,  # noqa: F401 -- fixture
)

MAPPED_NAME = NAMES[0]


class _MappedImage:
    """Patches `os.replace`/`os.unlink`: refuse the replace over `MAPPED_NAME` once, and refuse
    to unlink any `.stale-` file while `mapped` is set."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, bin_dst: Path) -> None:
        self.bin_dst = bin_dst
        self.mapped = False
        self.refuse_replace_over_name = True
        self.refuse_stale_rename = False
        self._real_replace = os.replace
        self._real_unlink = os.unlink
        monkeypatch.setattr(os, "replace", self._replace)
        monkeypatch.setattr(os, "unlink", self._unlink)

    def _replace(self, src, dst, *a, **k):
        src_p, dst_p = Path(src), Path(dst)
        if self.refuse_replace_over_name and dst_p == self.bin_dst / MAPPED_NAME and ".stale-" not in src_p.name:
            self.refuse_replace_over_name = False
            raise PermissionError("mapped image")
        if self.refuse_stale_rename and ".stale-" in src_p.name:
            raise PermissionError("mapped image")
        return self._real_replace(src, dst, *a, **k)

    def _unlink(self, path, *a, **k):
        if self.mapped and ".stale-" in Path(path).name:
            raise PermissionError("mapped image")
        return self._real_unlink(path, *a, **k)


def _stale_names(bin_dst: Path) -> list[Path]:
    return sorted(bin_dst.glob("*.stale-*"))


def _apply_with_mapped_name(scratch, monkeypatch):
    engine_root, bin_dst = scratch
    name = bin_dst / MAPPED_NAME
    pre_identity = door_install_crossbin.file_identity(name)
    pre_bytes = name.read_bytes()
    before = manifest_mod.fingerprint(bin_dst)
    mapped = _MappedImage(monkeypatch, bin_dst)
    mapped.mapped = True
    assert door_install.main(_args(engine_root, bin_dst, "--apply")) == 0
    manifest = _manifest_of(bin_dst)
    record = json.loads(manifest.read_text(encoding="utf-8"))
    return engine_root, bin_dst, manifest, record, mapped, pre_identity, pre_bytes, before


def test_mapped_at_apply_released_at_undo_restores_original_file_id(scratch, monkeypatch, capsys) -> None:
    _, bin_dst, manifest, record, mapped, pre_identity, pre_bytes, before = _apply_with_mapped_name(
        scratch, monkeypatch
    )
    displacements = record["displacements"]
    assert displacements, "the apply recorded no displacement"
    stale = [bin_dst / d["stale"] if not Path(d["stale"]).is_absolute() else Path(d["stale"]) for d in displacements]
    assert all(p.exists() for p in stale)
    capsys.readouterr()

    mapped.mapped = False
    assert door_install.main(["--undo", str(manifest)]) == 0
    out = capsys.readouterr().out

    assert "undo: restored" in out
    assert door_install_crossbin.file_identity(bin_dst / MAPPED_NAME) == pre_identity
    assert (bin_dst / MAPPED_NAME).read_bytes() == pre_bytes
    assert not any(p.exists() for p in stale)
    assert _stale_names(bin_dst) == []
    assert manifest_mod.fingerprint(bin_dst) == before


def test_still_mapped_at_undo_is_residual_busy(scratch, monkeypatch, capsys) -> None:
    _, bin_dst, manifest, record, mapped, *_ = _apply_with_mapped_name(scratch, monkeypatch)
    stale_rel = record["displacements"][0]["stale"]
    stale = bin_dst / stale_rel if not Path(stale_rel).is_absolute() else Path(stale_rel)
    stale_identity = door_install_crossbin.file_identity(stale)
    stale_bytes = stale.read_bytes()
    capsys.readouterr()

    mapped.refuse_stale_rename = True
    assert door_install.main(["--undo", str(manifest)]) == 3
    out = capsys.readouterr().out

    assert f"residual-busy {stale}" in out
    assert "restored" not in out
    assert stale.exists()
    assert door_install_crossbin.file_identity(stale) == stale_identity
    assert stale.read_bytes() == stale_bytes
    assert json.loads(manifest.read_text(encoding="utf-8"))["status"] == "residual"


def test_stale_with_changed_bytes_is_residual_identity_mismatch(scratch, monkeypatch, capsys) -> None:
    _, bin_dst, manifest, record, mapped, *_ = _apply_with_mapped_name(scratch, monkeypatch)
    stale_rel = record["displacements"][0]["stale"]
    stale = bin_dst / stale_rel if not Path(stale_rel).is_absolute() else Path(stale_rel)
    with open(stale, "r+b") as handle:
        handle.write(b"tampered")
    tampered = stale.read_bytes()
    tampered_identity = door_install_crossbin.file_identity(stale)
    capsys.readouterr()

    mapped.mapped = False
    assert door_install.main(["--undo", str(manifest)]) == 3
    out = capsys.readouterr().out

    assert f"residual-identity-mismatch {stale}" in out
    assert "restored" not in out
    assert stale.read_bytes() == tampered
    assert door_install_crossbin.file_identity(stale) == tampered_identity


def test_unlinkable_undo_created_displaced_name_is_residual_busy_then_a_later_undo_clears_it(
    scratch, monkeypatch, capsys
) -> None:
    _, bin_dst, manifest, record, mapped, pre_identity, pre_bytes, before = _apply_with_mapped_name(
        scratch, monkeypatch
    )
    mapped.mapped = False
    capsys.readouterr()
    canonical = bin_dst / MAPPED_NAME
    real_unlink = os.unlink
    state = {"refuse": True}

    def unlink(path, *a, **k):
        name = Path(path).name
        if state["refuse"] and (Path(path) == canonical or ".stale-" in name):
            raise PermissionError("mapped image")
        return real_unlink(path, *a, **k)

    monkeypatch.setattr(os, "unlink", unlink)

    assert door_install.main(["--undo", str(manifest)]) == 3
    out = capsys.readouterr().out
    data = json.loads(manifest.read_text(encoding="utf-8"))

    assert "residual-busy " in out
    assert "undo: restored" not in out
    assert data["status"] == "residual" and len(data["displaced"]) == 1
    residual = bin_dst / data["displaced"][0]
    assert residual.name in out and residual.exists()
    assert door_install_crossbin.file_identity(canonical) == pre_identity
    assert canonical.read_bytes() == pre_bytes

    state["refuse"] = False
    assert door_install.main(["--undo", str(manifest)]) == 0

    assert not residual.exists()
    assert _stale_names(bin_dst) == []
    assert door_install_crossbin.file_identity(canonical) == pre_identity
    assert manifest_mod.fingerprint(bin_dst) == before


def test_unowned_preexisting_stale_sibling_survives_apply_and_undo(scratch, monkeypatch, capsys) -> None:
    engine_root, bin_dst = scratch
    unowned = bin_dst / f"{door_install.DOOR_INSTALLED_NAME}.stale-1-1"
    unowned.write_bytes(b"unowned stale residue")
    unowned_identity = door_install_crossbin.file_identity(unowned)
    before = manifest_mod.fingerprint(bin_dst)
    mapped = _MappedImage(monkeypatch, bin_dst)
    mapped.mapped = True

    assert door_install.main(_args(engine_root, bin_dst, "--apply")) == 0
    manifest = _manifest_of(bin_dst)
    assert unowned.read_bytes() == b"unowned stale residue"
    assert door_install_crossbin.file_identity(unowned) == unowned_identity
    capsys.readouterr()

    mapped.mapped = False
    assert door_install.main(["--undo", str(manifest)]) == 0

    assert unowned.read_bytes() == b"unowned stale residue"
    assert door_install_crossbin.file_identity(unowned) == unowned_identity
    assert manifest_mod.fingerprint(bin_dst) == before
    assert _stale_names(bin_dst) == [unowned]


def test_drop_displacement_quietly_survives_corrupt_manifest(scratch, monkeypatch, capsys) -> None:
    _engine_root, bin_dst = scratch
    victim = bin_dst / f"{door_install.DOOR_INSTALLED_NAME}.stale-9-9"

    def corrupt(_displaced):
        raise json.JSONDecodeError("bad manifest", "", 0)

    monkeypatch.setattr(door_install, "_drop_displacement", corrupt)
    door_install._drop_displacement_quietly(victim)
    assert "could not update the install manifest" in capsys.readouterr().err


def _retained_replacement_residual(scratch, monkeypatch, capsys):
    _, bin_dst, manifest, record, mapped, pre_identity, pre_bytes, before = _apply_with_mapped_name(
        scratch, monkeypatch
    )
    mapped.mapped = False
    capsys.readouterr()
    canonical = bin_dst / MAPPED_NAME
    real_unlink = os.unlink

    def unlink(path, *a, **k):
        if Path(path) == canonical or ".stale-" in Path(path).name:
            raise PermissionError("mapped image")
        return real_unlink(path, *a, **k)

    monkeypatch.setattr(os, "unlink", unlink)
    assert door_install.main(["--undo", str(manifest)]) == 3
    monkeypatch.setattr(os, "unlink", real_unlink)
    data = json.loads(manifest.read_text(encoding="utf-8"))
    assert data["displaced_ids"][data["displaced"][0]] is not None
    capsys.readouterr()
    return bin_dst, manifest, data, canonical, pre_identity, before


def test_cleanup_with_unrelated_file_id_at_owned_stale_path_is_identity_mismatch(
    scratch, monkeypatch, capsys
) -> None:
    bin_dst, manifest, data, canonical, pre_identity, before = _retained_replacement_residual(
        scratch, monkeypatch, capsys
    )
    residual = bin_dst / data["displaced"][0]
    impostor = bin_dst / "impostor.tmp"
    impostor.write_bytes(b"someone else's file")
    os.replace(impostor, residual)
    impostor_identity = door_install_crossbin.file_identity(residual)

    assert door_install.main(["--undo", str(manifest)]) == 3
    out = capsys.readouterr().out
    after = json.loads(manifest.read_text(encoding="utf-8"))

    assert f"residual-identity-mismatch {residual}" in out
    assert residual.read_bytes() == b"someone else's file"
    assert door_install_crossbin.file_identity(residual) == impostor_identity
    assert after["status"] == "residual" and after["displaced"] == data["displaced"]
    assert door_install_crossbin.file_identity(canonical) == pre_identity


def test_cleanup_swap_between_verify_and_delete_is_residual_and_swapped_object_survives(
    scratch, monkeypatch, capsys
) -> None:
    bin_dst, manifest, data, canonical, pre_identity, before = _retained_replacement_residual(
        scratch, monkeypatch, capsys
    )
    residual = bin_dst / data["displaced"][0]

    def swap(path):
        other = bin_dst / "swapped.tmp"
        other.write_bytes(b"swapped in after verify")
        os.replace(other, path)

    monkeypatch.setattr(manifest_mod, "_between_verify_and_delete", swap)
    assert door_install.main(["--undo", str(manifest)]) == 3
    out = capsys.readouterr().out

    assert f"residual-identity-mismatch {residual}" in out
    assert residual.read_bytes() == b"swapped in after verify"
    assert json.loads(manifest.read_text(encoding="utf-8"))["displaced"] == data["displaced"]


def test_cleanup_with_matching_id_removes_exactly_the_owned_stale_path(scratch, monkeypatch, capsys) -> None:
    bin_dst, manifest, data, canonical, pre_identity, before = _retained_replacement_residual(
        scratch, monkeypatch, capsys
    )
    residual = bin_dst / data["displaced"][0]
    assert door_install.main(["--undo", str(manifest)]) == 0
    assert not residual.exists()
    assert door_install_crossbin.file_identity(canonical) == pre_identity
    assert manifest_mod.fingerprint(bin_dst) == before


@pytest.fixture
def xscratch(scratch, tmp_path, monkeypatch):
    engine_root, bin_dst = scratch
    canonical_home, legacy_home = tmp_path / "canonical-home", tmp_path / "legacy-home"
    (canonical_home / "bin").mkdir(parents=True)
    (legacy_home / "bin").mkdir(parents=True)
    monkeypatch.setattr(door_install_crossbin, "_settings_homes", lambda: [canonical_home, legacy_home])
    member = legacy_home / "bin" / "sizing-assemble"
    os.link(bin_dst / MAPPED_NAME, member)
    return engine_root, bin_dst, member


def _cross_bin_residual(xscratch, monkeypatch, capsys):
    _, bin_dst, member = xscratch
    result = _retained_replacement_residual(xscratch[:2], monkeypatch, capsys)
    assert door_install_crossbin.file_identity(member) == door_install_crossbin.file_identity(bin_dst / MAPPED_NAME)
    return (*result, member)


def test_cross_bin_retained_replacement_is_residual_then_a_later_undo_clears_it_keeping_links(
    xscratch, monkeypatch, capsys
) -> None:
    bin_dst, manifest, data, canonical, pre_identity, before, member = _cross_bin_residual(
        xscratch, monkeypatch, capsys
    )
    residual = bin_dst / data["displaced"][0]
    assert data["status"] == "residual" and residual.exists()
    assert door_install_crossbin.file_identity(canonical) == pre_identity
    assert door_install_crossbin.file_identity(member) == pre_identity

    assert door_install.main(["--undo", str(manifest)]) == 0

    assert not residual.exists()
    assert _stale_names(bin_dst) == []
    assert door_install_crossbin.file_identity(canonical) == pre_identity
    assert door_install_crossbin.file_identity(member) == pre_identity
    assert manifest_mod.fingerprint(bin_dst) == before


def test_cross_bin_cleanup_with_unrelated_id_at_owned_stale_path_is_identity_mismatch(
    xscratch, monkeypatch, capsys
) -> None:
    bin_dst, manifest, data, canonical, pre_identity, before, member = _cross_bin_residual(
        xscratch, monkeypatch, capsys
    )
    residual = bin_dst / data["displaced"][0]
    impostor = bin_dst / "impostor.tmp"
    impostor.write_bytes(b"someone else's file")
    os.replace(impostor, residual)
    impostor_identity = door_install_crossbin.file_identity(residual)

    assert door_install.main(["--undo", str(manifest)]) == 3
    out = capsys.readouterr().out
    after = json.loads(manifest.read_text(encoding="utf-8"))

    assert f"residual-identity-mismatch {residual}" in out
    assert residual.read_bytes() == b"someone else's file"
    assert door_install_crossbin.file_identity(residual) == impostor_identity
    assert after["status"] == "residual" and after["displaced"] == data["displaced"]
    assert door_install_crossbin.file_identity(canonical) == pre_identity
    assert door_install_crossbin.file_identity(member) == pre_identity


def test_cross_bin_cleanup_with_matching_id_removes_exactly_the_owned_stale_path(
    xscratch, monkeypatch, capsys
) -> None:
    bin_dst, manifest, data, canonical, pre_identity, before, member = _cross_bin_residual(
        xscratch, monkeypatch, capsys
    )
    residual = bin_dst / data["displaced"][0]
    bystander = bin_dst / f"{door_install.DOOR_INSTALLED_NAME}.stale-1-1"
    bystander.write_bytes(b"unowned")

    assert door_install.main(["--undo", str(manifest)]) == 0

    assert not residual.exists()
    assert bystander.read_bytes() == b"unowned"
    assert door_install_crossbin.file_identity(member) == pre_identity
    assert manifest_mod.fingerprint(bin_dst) == before
