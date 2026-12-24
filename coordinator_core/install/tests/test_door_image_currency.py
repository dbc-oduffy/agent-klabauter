"""The installed argv[0] door images must track the door this install landed,
that door must track the sources this tree ships, and the completeness check
must go red when either stops being true -- and ONLY then.

TWO ORACLES, NOT THE PREBUILT (2026-09-02). This file was written against
`_PREBUILT_DOOR_EXE` on a Windows box. Only `door.exe` is committed: the POSIX
`door` is `.gitignore`d at `.gitignore:223`, because a POSIX image bakes an
absolute interpreter path at compile time and one box's binary is wrong on any
other. So on POSIX the prebuilt oracle answered "no readable prebuilt" on a
fresh clone, or answered off whatever stale local build artifact a developer's
tree carried -- and these tests passed either way, because the fixture read the
same file the code did. Measured on machine-b: an install that had just built
all 387 images from current source reported all 387 "a build behind" against a
10-day-old ignored `door`, with a remediation (re-run the installer) that
reproduced the verdict exactly. The per-slot reference is now the installed
door (`_reference_image_bytes`) and the door's own currency is its recorded
source fingerprint (`_current_source_fingerprint`); both hold on every platform.

WHAT WENT WRONG (2026-09-01). A full `scripts/setup.py` run exited 0 and
printed `PASS [settings-home] bin/ forwarders: 384/384 verified` on a box
where 373 of 374 installed `.exe` images were hardlinks to one orphaned
inode carrying the pre-`bc604470c3` door build -- the build without the
mode-gated stdin read. Every invocation of `cross-repo-memo` hung. Two
independent defects produced that, and this file pins both:

  1. `substrate._install_bin_resolvers` fed the native door leg
     `agent_klabauter_root_resolved`, the live agent-klabauter checkout, which carries no
     engine stamp and never will. `_write_native_door_forwarder` rejected
     it for every name and fell through to the Python forwarder, so no
     `.exe` was ever written or refreshed. See `_door_engine_root`.
  2. Nothing anywhere compared an installed image to the prebuilt. The
     forwarder count, `verify_installed_provenance`, and the native
     manifest are all satisfied by a self-consistent stale install -- a
     check whose success signal is satisfied by the failure it exists to
     catch.

DISCRIMINATION IS THE POINT, NOT COVERAGE. Each test below asserts BOTH
polarities against the same fixture: current bytes must pass, divergent
bytes must fail. A test that only asserts the red case cannot tell a
working currency check from one that reports everything stale.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from coordinator_core.install import door_install, settings_home_report, substrate


def _plant(bin_dst: Path, name: str, payload: bytes) -> Path:
    dest = door_install.named_forwarder_path(bin_dst, name)
    dest.write_bytes(payload)
    return dest


def _plant_door(bin_dst: Path, payload: bytes, *, sources: "dict | None" = None) -> Path:
    dest = bin_dst / door_install.DOOR_INSTALLED_NAME
    dest.write_bytes(payload)
    door_install.installed_provenance_path(bin_dst).write_text(
        json.dumps(
            {
                "image_sha256": hashlib.sha256(payload).hexdigest(),
                "sources": door_install._current_source_fingerprint()
                if sources is None
                else sources,
            }
        ),
        encoding="utf-8",
    )
    return dest


@pytest.fixture()
def prebuilt_bytes() -> bytes:
    """The bytes every argv[0] slot is measured against.

    NOT `_PREBUILT_DOOR_EXE`, despite the name this fixture keeps for its
    callers. `coordinator_core/warm/door/door` is `.gitignore`d (only the
    Windows `door.exe` is committed), so on POSIX this fixture used to read
    either nothing at all or whatever stale local build artifact the developer's
    tree happened to carry -- and every assertion below then agreed with that
    artifact rather than with the installer. The reference is the door the
    install lands at `DOOR_INSTALLED_NAME`; see `door_install.
    _reference_image_bytes`. A synthetic payload is enough, but it must lead
    with real native magic: `audit_installed_image_currency` skips any slot that
    is not a compiled image, so a payload without it would be classified as a
    Python forwarder and never reach the comparison under test.
    """
    return door_install.NATIVE_IMAGE_MAGIC[0] + b"door image bytes for this box" * 8


def test_audit_discriminates_current_from_stale(tmp_path, prebuilt_bytes):
    bin_dst = tmp_path / "bin"
    bin_dst.mkdir()
    _plant_door(bin_dst, prebuilt_bytes)
    _plant(bin_dst, "current-one", prebuilt_bytes)
    _plant(bin_dst, "current-two", prebuilt_bytes)
    _plant(bin_dst, "stale-same-size", prebuilt_bytes[:4] + b"\x00" + prebuilt_bytes[5:])
    _plant(bin_dst, "stale-short", door_install.NATIVE_IMAGE_MAGIC[0] + b"short")

    audit = door_install.audit_installed_image_currency(
        bin_dst,
        ["current-one", "current-two", "stale-same-size", "stale-short", "never-installed"],
    )

    assert audit.current == ["current-one", "current-two"]
    assert audit.stale == ["stale-same-size", "stale-short"]
    assert "never-installed" not in audit.current + audit.stale


def test_audit_reads_one_inode_once(tmp_path, prebuilt_bytes, monkeypatch):
    bin_dst = tmp_path / "bin"
    bin_dst.mkdir()
    _plant_door(bin_dst, prebuilt_bytes)
    first = _plant(bin_dst, "a", prebuilt_bytes)
    names = ["a"]
    for name in ("b", "c", "d"):
        link = door_install.named_forwarder_path(bin_dst, name)
        try:
            os.link(first, link)
        except OSError:
            pytest.skip("filesystem does not support hardlinks")
        names.append(name)

    reads: list[Path] = []
    real_read = Path.read_bytes

    def counting_read(self):
        reads.append(Path(self))
        return real_read(self)

    monkeypatch.setattr(Path, "read_bytes", counting_read)
    audit = door_install.audit_installed_image_currency(bin_dst, names)

    assert audit.stale == [] and audit.current == names
    assert len(reads) == 2, reads


def test_provenance_verdict_separates_currency_from_self_consistency(tmp_path, prebuilt_bytes, monkeypatch):
    monkeypatch.setattr(door_install.sys, "platform", "linux")
    bin_dst = tmp_path / "bin"
    bin_dst.mkdir()

    # BOTH PAIRS ARE INTERNALLY PERFECT. What separates them is whether the
    # sources the sidecar records are the sources this tree ships -- the only
    # currency question POSIX can answer, since it ships no prebuilt to compare
    # an image against (see the `prebuilt_bytes` fixture).
    _plant_door(bin_dst, prebuilt_bytes)
    assert door_install.verify_installed_provenance(bin_dst).status == "ok"

    drifted = dict(door_install._current_source_fingerprint())
    drifted["door_posix.c"] = "0" * 64
    _plant_door(bin_dst, prebuilt_bytes[:4] + b"\x00" + prebuilt_bytes[5:], sources=drifted)
    verdict = door_install.verify_installed_provenance(bin_dst)
    assert verdict.status == "stale", verdict
    assert "build behind" in verdict.detail
    assert "door_posix.c" in verdict.detail


def test_report_goes_red_only_when_an_image_diverges(tmp_path, prebuilt_bytes, monkeypatch):
    bin_dst = tmp_path / "bin"
    bin_dst.mkdir()
    monkeypatch.setattr(
        settings_home_report, "expected_forwarders", lambda _root: {"cross-repo-memo": "x"}
    )
    monkeypatch.setattr(
        settings_home_report, "forwarder_body_is_ours", lambda _p, _t: True
    )
    _plant_door(bin_dst, prebuilt_bytes)

    _plant(bin_dst, "cross-repo-memo", prebuilt_bytes)
    report = settings_home_report.check_settings_home(tmp_path, Path("."))
    assert report.door_image_stale == []
    assert not any(
        "build behind" in line for line in settings_home_report.format_report_lines(report)
    )

    _plant(bin_dst, "cross-repo-memo", prebuilt_bytes[:4] + b"\x00" + prebuilt_bytes[5:])
    report = settings_home_report.check_settings_home(tmp_path, Path("."))
    assert report.door_image_stale == ["cross-repo-memo"]
    assert any(
        "build behind" in line for line in settings_home_report.format_report_lines(report)
    )


def test_door_leg_never_installs_from_the_live_agent_klabauter_checkout(monkeypatch):
    from coordinator_core.install import engine_root_for_install

    published = Path("/published/engine")
    monkeypatch.setattr(
        engine_root_for_install,
        "resolve_engine_root_for_install",
        lambda: engine_root_for_install.InstallEngineRoot(
            kind="published", root=published, remediation=None
        ),
    )
    assert substrate._door_engine_root() == published

    monkeypatch.setattr(
        engine_root_for_install,
        "resolve_engine_root_for_install",
        lambda: engine_root_for_install.InstallEngineRoot(
            kind="none", root=None, remediation="do the thing"
        ),
    )
    assert substrate._door_engine_root() is None


def test_a_cut_over_name_counts_as_present_without_a_python_body(tmp_path, prebuilt_bytes, monkeypatch):
    """`remove_superseded_python_forwarders` deletes the Python body on a
    successful cutover -- deliberately, under ONE ENTRYPOINT PER PLATFORM.
    Reading the body first therefore scores a correctly-installed box as
    missing every name it just installed: `17/384 verified` on a box whose
    369 images were all current (2026-09-01, the first run after the door
    leg was rewired)."""
    bin_dst = tmp_path / "bin"
    bin_dst.mkdir()
    monkeypatch.setattr(
        settings_home_report, "expected_forwarders", lambda _root: {"cross-repo-memo": "x"}
    )
    _plant_door(bin_dst, prebuilt_bytes)
    _plant(bin_dst, "cross-repo-memo", prebuilt_bytes)

    report = settings_home_report.check_settings_home(tmp_path, Path("."))

    assert report.forwarder_missing == []
    assert report.forwarder_door_owned == ["cross-repo-memo"]
    assert report.forwarder_present == 1
    assert report.forwarder_expected == 1


def test_an_unanswerable_currency_question_is_not_reported_as_ok(tmp_path, monkeypatch):
    monkeypatch.setattr(door_install.sys, "platform", "linux")
    bin_dst = tmp_path / "bin"
    bin_dst.mkdir()
    payload = door_install.NATIVE_IMAGE_MAGIC[0] + b"whatever this box installed"
    _plant_door(bin_dst, payload)

    def _unreadable() -> "dict[str, str]":
        raise OSError("door sources unreadable in this checkout")

    monkeypatch.setattr(door_install, "_current_source_fingerprint", _unreadable)

    verdict = door_install.verify_installed_provenance(bin_dst)

    assert verdict.status == "unverifiable", verdict
    assert "could not be checked" in verdict.detail


def test_no_installed_door_is_unanswerable_not_every_slot_stale(tmp_path):
    bin_dst = tmp_path / "bin"
    bin_dst.mkdir()
    _plant(bin_dst, "cross-repo-memo", b"#!/usr/bin/env python3\n")

    with pytest.raises(door_install.DoorInstallError) as excinfo:
        door_install.audit_installed_image_currency(bin_dst, ["cross-repo-memo"])

    assert "no installed door" in str(excinfo.value)


def test_a_current_posix_door_is_not_rebuilt(tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("the POSIX build branch is not reached on Windows")
    bin_dst = tmp_path / "bin"
    bin_dst.mkdir()
    _plant_door(bin_dst, door_install.NATIVE_IMAGE_MAGIC[0] + b"already current for these sources")

    monkeypatch.setattr(door_install, "is_engine_root", lambda _root: True)
    builds: list[Path] = []
    monkeypatch.setattr(
        door_install,
        "_sweep_displaced_images",
        lambda _bin: None,
        raising=False,
    )

    def _explode(*_a, **_kw):
        builds.append(bin_dst)
        raise AssertionError("rebuilt a door that was already current")

    import coordinator_core.install.door_install_posix_build as posix_build

    monkeypatch.setattr(posix_build, "build_or_advise", _explode)

    door_install.install_door(bin_dst, tmp_path / "engine")

    assert builds == []


def _posix_bin_with_door_built_from(tmp_path, monkeypatch, *, door_core_sha: "str | None"):
    """A bin whose door sidecar records the current sources, `door_core.c`
    replaced by `door_core_sha` when given."""
    from coordinator_core.warm.door import build as door_build

    bin_dst = tmp_path / "bin"
    bin_dst.mkdir()
    sources = door_install._current_source_fingerprint()
    if door_core_sha is not None:
        sources["door_core.c"] = door_core_sha
    _plant_door(bin_dst, door_install.NATIVE_IMAGE_MAGIC[0] + b"posix door image" * 4, sources=sources)
    (bin_dst / door_build.SIDECAR_FILENAME).write_text("{}", encoding="utf-8")
    monkeypatch.setattr(door_install, "is_engine_root", lambda _root: True)
    monkeypatch.setattr(door_install, "_sweep_displaced_images", lambda _bin: None, raising=False)
    return bin_dst


def test_posix_check_only_reports_a_door_built_from_older_door_core_stale(tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("the POSIX source-fingerprint leg is not reached on Windows")
    bin_dst = _posix_bin_with_door_built_from(tmp_path, monkeypatch, door_core_sha="0" * 64)

    with pytest.raises(door_install.DoorInstallError, match="STALE.*door_core.c"):
        door_install.install_door(bin_dst, tmp_path / "engine", check_only=True)


def test_posix_check_only_passes_a_door_built_from_current_sources(tmp_path, monkeypatch, capsys):
    if os.name == "nt":
        pytest.skip("the POSIX source-fingerprint leg is not reached on Windows")
    bin_dst = _posix_bin_with_door_built_from(tmp_path, monkeypatch, door_core_sha=None)

    door_install.install_door(bin_dst, tmp_path / "engine", check_only=True)

    assert "present (no-op)" in capsys.readouterr().out


def test_posix_install_rebuilds_a_door_built_from_older_door_core(tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("the POSIX build branch is not reached on Windows")
    bin_dst = _posix_bin_with_door_built_from(tmp_path, monkeypatch, door_core_sha="0" * 64)
    monkeypatch.setattr(door_install, "_refuse_live_bin_under_test", lambda _bin: None)
    monkeypatch.setattr(door_install, "is_scratch_engine_root", lambda _root: False)
    import coordinator_core.warm.door.sidecar_guard as sidecar_guard
    import coordinator_core.install.door_install_posix_build as posix_build
    from coordinator_core.warm.door import build as door_build

    monkeypatch.setattr(sidecar_guard, "check_box_sidecar_write", lambda *_a, **_kw: None)
    monkeypatch.setattr(door_build, "write_sidecar", lambda *_a, **_kw: None)
    monkeypatch.setattr(door_build, "write_python_sidecar", lambda *_a, **_kw: None)
    builds: list[Path] = []

    def _fake_build(_engine_root, *, output, python_bin=None):
        builds.append(Path(output))
        return posix_build.PosixDoorBuildResult(True, Path(output), None)

    monkeypatch.setattr(posix_build, "build_or_advise", _fake_build)

    door_install.install_door(bin_dst, tmp_path / "engine")

    assert builds == [bin_dst / door_install.DOOR_INSTALLED_NAME]


def _win32_compile_fresh_install(tmp_path, monkeypatch, *, built_sources):
    """Runs `install_door` on the win32 drift path with the compiler stubbed;
    `built_sources` is the source fingerprint the fresh build's sidecar records."""
    from coordinator_core.warm.door import build as door_build

    monkeypatch.setattr(door_install.sys, "platform", "win32")
    monkeypatch.setattr(door_install, "is_engine_root", lambda _root: True)
    monkeypatch.setattr(door_install, "_sweep_displaced_images", lambda _bin: None, raising=False)
    prebuilt = tmp_path / "door.exe"
    prebuilt.write_bytes(door_install.NATIVE_IMAGE_MAGIC[0] + b"committed prebuilt, behind door.c")
    prebuilt_sidecar = tmp_path / "door.exe.provenance.json"
    prebuilt_sidecar.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(door_install, "_PREBUILT_DOOR_EXE", prebuilt)
    monkeypatch.setattr(door_install, "_WINDOWS_PREBUILT_PROVENANCE", prebuilt_sidecar)
    monkeypatch.setattr(door_install, "_PREBUILT_PROVENANCE", prebuilt_sidecar)
    monkeypatch.setattr(door_install, "committed_prebuilt_source_drift", lambda **_kw: ["door.c"])
    monkeypatch.setattr(door_build, "_find_compiler", lambda _c: "cc")

    fresh = door_install.NATIVE_IMAGE_MAGIC[0] + b"freshly compiled door image" * 4

    def _fake_build(_engine_root, *, output, python_bin=None):
        Path(output).write_bytes(fresh)
        Path(str(output) + ".provenance.json").write_text(
            json.dumps(
                {"image_sha256": hashlib.sha256(fresh).hexdigest(), "sources": built_sources}
            ),
            encoding="utf-8",
        )

    monkeypatch.setattr(door_build, "build", _fake_build)
    bin_dst = tmp_path / "bin"
    door_install.install_door(bin_dst, tmp_path / "engine")
    return bin_dst


def test_win32_compile_fresh_install_passes_its_own_check(tmp_path, monkeypatch):
    from coordinator_core.warm.door import build as door_build

    current = {p.name: door_build.source_sha256(p) for p in door_build.SOURCES}
    bin_dst = _win32_compile_fresh_install(tmp_path, monkeypatch, built_sources=current)
    verdict = door_install.verify_installed_provenance(bin_dst)
    assert verdict.status == "ok", verdict


def test_win32_image_behind_the_checkout_sources_is_still_stale(tmp_path, monkeypatch):
    from coordinator_core.warm.door import build as door_build

    behind = {p.name: door_build.source_sha256(p) for p in door_build.SOURCES}
    behind["door.c"] = "0" * 64
    bin_dst = _win32_compile_fresh_install(tmp_path, monkeypatch, built_sources=behind)
    verdict = door_install.verify_installed_provenance(bin_dst)
    assert verdict.status == "stale", verdict


def _run_install_warm_door(monkeypatch, tmp_path, *, verdict_status, rebuild_exc=None):
    """Drives `scripts/setup.py :: install_warm_door` with the door seams stubbed;
    returns (install_door calls, stderr-visible ADVISORY lines via capsys by caller)."""
    import importlib.util
    import sys

    import coordinator_core._settings_home as settings_home_mod
    import coordinator_core.install.door_route_signal as route_mod
    import coordinator_core.install.engine_root_for_install as eri
    import coordinator_core.warm.election as election_mod
    import coordinator_core.warm.skew as skew_mod

    path = Path(__file__).resolve().parents[3] / "scripts" / "setup.py"
    spec = importlib.util.spec_from_file_location("_setup_under_door_currency_test", path)
    setup_mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = setup_mod
    try:
        spec.loader.exec_module(setup_mod)
    finally:
        sys.modules.pop(spec.name, None)

    published = tmp_path / "published"
    published.mkdir()
    resolved = type("R", (), {"kind": "published", "root": published, "remediation": ""})()
    monkeypatch.setattr(eri, "resolve_engine_root_for_install", lambda: resolved)
    monkeypatch.setattr(settings_home_mod, "settings_home", lambda: tmp_path / "home")
    monkeypatch.setattr(skew_mod, "compute_client_token", lambda _r: "deadbeef")
    monkeypatch.setattr(election_mod, "socket_path", lambda *_a, **_k: tmp_path / "s.sock")
    monkeypatch.setattr(door_install, "is_door_installed", lambda _b: True)
    monkeypatch.setattr(door_install, "claim_bare_name", lambda _b: [])
    monkeypatch.setattr(
        door_install, "verify_installed_provenance",
        lambda _b: door_install.ProvenanceVerdict(verdict_status, "door image is STALE"),
    )
    calls: list[bool] = []

    def _install(_bin, _root, *, check_only=False):
        calls.append(check_only)
        if rebuild_exc is not None:
            raise rebuild_exc

    monkeypatch.setattr(door_install, "install_door", _install)
    fake = type("Route", (), {"route": route_mod.WARM_SERVER, "entry": None, "detail": None})()
    monkeypatch.setattr(route_mod, "read_door_route", lambda *_a, **_k: fake)
    setup_mod.install_warm_door(tmp_path, tmp_path, setup_mod.Args())
    return calls


def test_install_warm_door_rebuilds_a_stale_installed_door(tmp_path, monkeypatch):
    assert _run_install_warm_door(monkeypatch, tmp_path, verdict_status="stale") == [False]


def test_install_warm_door_leaves_a_current_door_unbuilt(tmp_path, monkeypatch):
    assert _run_install_warm_door(monkeypatch, tmp_path, verdict_status="ok") == []


def test_install_warm_door_failed_stale_rebuild_is_an_advisory_not_a_crash(tmp_path, monkeypatch, capsys):
    calls = _run_install_warm_door(
        monkeypatch, tmp_path, verdict_status="stale", rebuild_exc=SystemExit(1)
    )
    assert calls == [False]
    assert "stale door rebuild failed" in capsys.readouterr().err
