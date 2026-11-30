"""What is and is not true about `claude-home` and the warm door (C5).

Spec backlink: docs/plans/2026-08-30-twenty-one-bin-names-reach-the-door-or-are-thoroughly-dead.md, chunk C5

`claude-home` is the ONE name of C5's static-family six that agent-klabauter owns
outright (`coordinator/lib/claude-home/`). The other five are owned by
coordinator-claude and the example-game-repo plugin and are routed to those owners by
memo -- see the plan body's ownership table. They are not exercised here.

WHAT SHIPPED: the engine entrypoint. `coordinator/bin/claude-home.py` exists,
which is the only path any door leg resolves, so the name COULD be served by
the door once an owner is settled for `<settings-home>/bin/claude-home`.

WHAT DID NOT SHIP, AND MUST NOT BE QUIETLY RE-ATTEMPTED: un-reserving the
name to let the generic agent-helper scan derive and cut it over. That was
tried and backed out the same day -- see DR-365's 2026-08-30 note for the
findings that killed it and the ownership rule that replaced it. That note's
two prerequisites (a static-family exemption in
`remove_superseded_python_forwarders`, cutover-or-defer in
`_cut_over_to_native_door`) HAVE SHIPPED (389fb3268e) and are pinned by the
tests below; a re-attempt of the un-reservation itself is the live mistake
the last three tests in this file exist to catch.

Negative-spec: this file asserts nothing about a door image being installed
for `claude-home` on either platform, because none is. It pins the entrypoint,
and it pins the reservation that keeps `ch_family` the single writer.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from coordinator_core.install import door_install, substrate

pytestmark = [pytest.mark.cadence]

_REPO_ROOT = Path(__file__).resolve().parents[3]


def test_claude_home_resolves_under_the_same_rule_the_door_uses():
    """`engine_carries_entrypoint_script` is the generator-side stand-in for
    the door's own resolution rule (`<engine_root>/coordinator/bin/
    <name>.py`) -- pinning it against this repo's own tree (self-as-engine)
    is the same check `launcher_is_installable`/`_cut_over_to_native_door`
    perform against a real published engine root at install time. Also pins
    the file's existence -- `engine_carries_entrypoint_script` cannot pass if
    `coordinator/bin/claude-home.py` is absent, which is the door's own
    resolution rule (_resolve_entrypoint_script, door.c :: fall_through,
    door_posix.c) and needs no separate existence check."""
    assert door_install.engine_carries_entrypoint_script(_REPO_ROOT, "claude-home"), (
        "the door's own resolution rule (<engine_root>/coordinator/bin/"
        "<name>.py) does not find claude-home.py -- the entrypoint is not "
        "where the door would look for it."
    )


def test_ch_family_still_owns_the_cmd_leg():
    """The `.cmd` retirement was backed out with the cutover. While
    `claude-home` stays reserved, `ch_family` is the only writer of this
    name, and on Windows its `.cmd` is the only leg that runs -- the
    extensionless sibling is not executable through PATHEXT."""
    names = [name for name, _exec_bit in substrate._CH_FAMILY_FILES]
    for expected in ("claude-home", "_claude_home.py", "claude-home.cmd"):
        assert expected in names, (
            f"_CH_FAMILY_FILES is missing {expected!r}. If this was removed to "
            f"cut the name over to the door, read this module's docstring "
            f"first: dropping the .cmd does not make the door the sole Windows "
            f"leg, it hands the name to the agent-helper loop instead."
        )


def test_claude_home_stays_reserved_on_every_platform():
    """The reservation is what keeps `ch_family` the SINGLE writer of
    `<settings-home>/bin/claude-home`. Gating it per-OS is the specific
    re-attempt this test exists to catch -- see finding 1 in the module
    docstring, which `test_install_substrate_uninstall_legs.py ::
    test_substrate_run_success_path_dual_anchor_populated_tree` observes as
    a lost exec bit on the installed shim."""
    assert "claude-home" in substrate._AGENT_HELPER_RESERVED_NAMES, (
        "claude-home is no longer reserved from the agent-helper derivation. "
        "That makes the agent-helper loop a second writer of the same "
        "<settings-home>/bin/claude-home path ch_family already writes, and "
        "the forwarder stub wins -- replacing a working executable shim with "
        "a non-executable one. A real cutover has to settle who owns that "
        "path BEFORE the name becomes derivable."
    )


def test_reserved_name_is_not_derived_even_with_the_entrypoint_present(tmp_path):
    """The end-to-end statement of the invariant above: `claude-home.py` now
    EXISTS in `coordinator/bin/`, so the raw directory scan would find it.
    The reservation, not the file's absence, is what keeps it out of the
    derived map. This distinction is why creating the entrypoint was safe to
    ship on its own."""
    agent_bin = tmp_path / "coordinator" / "bin"
    agent_bin.mkdir(parents=True)
    (agent_bin / "claude-home.py").write_text("def main(argv):\n    return 0\n", encoding="utf-8")
    (agent_bin / "cross-repo-memo.py").write_text("def main(argv):\n    return 0\n", encoding="utf-8")

    target_map = substrate._derive_agent_helper_target_map(agent_bin)

    assert "claude-home" not in target_map, (
        f"claude-home reached the agent-helper derivation despite being "
        f"reserved -- got {target_map.get('claude-home')!r}. ch_family is no "
        f"longer the single writer of that name."
    )
    assert "cross-repo-memo" in target_map, (
        "control: an ordinary unreserved name must still derive, or this "
        "test would pass on a scan that found nothing at all."
    )


def test_cut_over_to_native_door_defers_for_a_static_family_owned_name():
    """Defect 2's regression pin. `_cut_over_to_native_door` must be able to
    say "do nothing, a static family already serves this name" as something
    OTHER than plain `None` -- `None` alone means "write the Python pair",
    which is wrong for a name a static family owns. This asserts the
    dedicated sentinel, not merely a falsy return, so a future refactor that
    quietly folds the two meanings back into one `None` fails loudly here."""
    result = substrate._cut_over_to_native_door(
        "foo", Path("unused"), False,
        engine_root=None,
        static_family_names=frozenset({"foo"}),
    )
    assert result is substrate._STATIC_FAMILY_ALREADY_SERVED
    assert result is not None, (
        "a static-family-owned name must not collapse to the same None the "
        "doorless-fallback case returns -- the caller cannot tell them apart."
    )


def test_write_agent_helper_forwarders_does_not_overwrite_a_static_family_shim(tmp_path):
    """Defect 2, at the write-loop caller. Reproduces finding 1's unstamped-
    root branch from this module's docstring directly: a name that is both
    static-family-owned (passed in `static_family_names`) and present in the
    derived agent-helper map must not get its file replaced by the doorless
    Python-forwarder fallback."""
    bin_dst = tmp_path / "bin"
    bin_dst.mkdir()
    family_file = bin_dst / "foo"
    family_file.write_text("FAMILY-OWNED-SHIM\n", encoding="utf-8")

    resolved = substrate._write_agent_helper_forwarders(
        {"foo": "foo"}, bin_dst, False,
        engine_root=None,
        static_family_names=frozenset({"foo"}),
    )

    assert resolved == [], (
        "a static-family-owned name must produce no write-surface entry -- "
        "nothing was written for it this call."
    )
    assert family_file.read_text(encoding="utf-8") == "FAMILY-OWNED-SHIM\n", (
        "the doorless fallback overwrote a static-family-owned path with a "
        "Python forwarder body -- this is finding 1's collision from the "
        "module docstring, unstamped-root branch."
    )


def test_remove_superseded_python_forwarders_exempts_static_family_names(tmp_path):
    """Defect 1's regression pin. On a successful cutover, the kill must not
    remove a static-family-owned name's bare/.cmd files -- finding 1's
    stamped-root branch from this module's docstring: `door_install` has no
    knowledge of family membership, so the exemption must be a set the
    caller passes down, not something this function looks up itself."""
    bin_dst = tmp_path
    cmd = bin_dst / "foo.cmd"
    bare = bin_dst / "foo"
    cmd.write_text("@echo off\r\n", encoding="utf-8")
    bare.write_text("FAMILY-OWNED\n", encoding="utf-8")

    removed = door_install.remove_superseded_python_forwarders(
        bin_dst, "foo", exempt_names=frozenset({"foo"})
    )

    assert removed == [], "an exempt name's files must not be reported as removed"
    assert cmd.exists(), "a static-family-exempt name lost its .cmd file to the kill"
    assert bare.exists(), "a static-family-exempt name lost its bare file to the kill"


def test_remove_superseded_python_forwarders_still_removes_without_exemption(tmp_path):
    """Control for the test above: an ordinary (non-exempt) cut-over name's
    superseded pair is still removed -- the exemption must not have widened
    into a global no-op."""
    bin_dst = tmp_path
    cmd = bin_dst / "foo.cmd"
    cmd.write_text("@echo off\r\n", encoding="utf-8")
    if os.name == "nt":
        bare = bin_dst / "foo"
        bare.write_text("stale trampoline\n", encoding="utf-8")

    removed = door_install.remove_superseded_python_forwarders(bin_dst, "foo")

    assert not cmd.exists(), "an ordinary cut-over name's .cmd must still be removed"
    if os.name == "nt":
        assert not (bin_dst / "foo").exists(), (
            "an ordinary cut-over name's bare file must still be removed on Windows"
        )


_FIVE = frozenset({
    "claude-home", "machine-local", "coordinator-settings-home",
    "platform-localize", "resolve-coordinator-clone",
})
_PRESEEDED = {
    "machine-local": b"ML-SHIM",
    "machine-local.cmd": b"ML-CMD",
    "coordinator-settings-home.ps1": b"CSH-PS1",
    "claude-home": b"CH-SHIM",
    "claude-home.cmd": b"CH-CMD",
}


def _door_only_rig(monkeypatch, tmp_path, *, windows=True, carries=_FIVE):
    bin_dst = tmp_path / "bin"
    bin_dst.mkdir()
    for fname, body in _PRESEEDED.items():
        (bin_dst / fname).write_bytes(body)
    calls = []

    def fake_install(bd, engine_root, name, *, check_only=False, source=None):
        calls.append((name, check_only))
        dest = bd / f"{name}.exe"
        if not check_only:
            dest.write_bytes(b"EXE")
        return dest

    monkeypatch.setattr(substrate, "_door_only_platform", lambda: windows)
    monkeypatch.setattr(door_install, "install_named_forwarder", fake_install)
    monkeypatch.setattr(
        door_install, "engine_carries_entrypoint_script", lambda root, n: n in carries
    )
    monkeypatch.setattr("coordinator_core.warm.engine_root.is_engine_root", lambda root: True)
    return bin_dst, calls


def _run_door_only(bin_dst, tmp_path, check_only=False):
    return substrate._write_static_family_door_only_images(
        bin_dst, tmp_path / "engine", substrate._static_bin_family_names(), check_only
    )


def test_door_only_names_are_the_five_reserved_static_family_stems():
    assert substrate._static_family_door_only_names(
        substrate._static_bin_family_names()
    ) == _FIVE


def test_door_only_step_installs_each_name_and_leaves_family_files_untouched(
    monkeypatch, tmp_path
):
    bin_dst, calls = _door_only_rig(monkeypatch, tmp_path)
    _run_door_only(bin_dst, tmp_path)
    assert sorted(n for n, _ in calls) == sorted(_FIVE)
    for fname, body in _PRESEEDED.items():
        assert (bin_dst / fname).read_bytes() == body


def test_door_only_step_is_inert_off_windows(monkeypatch, tmp_path):
    bin_dst, calls = _door_only_rig(monkeypatch, tmp_path, windows=False)
    (bin_dst / "machine-local.exe").write_bytes(b"EXE")
    written = _run_door_only(bin_dst, tmp_path)
    assert calls == [] and written == frozenset()
    assert (bin_dst / "machine-local.exe").exists()


def test_door_only_step_retires_only_the_image_when_engine_lacks_the_entrypoint(
    monkeypatch, tmp_path
):
    bin_dst, calls = _door_only_rig(monkeypatch, tmp_path, carries=_FIVE - {"machine-local"})
    (bin_dst / "machine-local.exe").write_bytes(b"EXE")
    _run_door_only(bin_dst, tmp_path)
    assert "machine-local" not in [n for n, _ in calls]
    assert not (bin_dst / "machine-local.exe").exists()
    assert (bin_dst / "machine-local.cmd").read_bytes() == b"ML-CMD"
    assert (bin_dst / "machine-local").read_bytes() == b"ML-SHIM"


def test_sweep_keeps_extra_protected_door_only_image_and_family_files(tmp_path):
    # Covers the sweep's protection only; the `_install_bin_resolvers` call-site
    # wiring of `door_only_filenames` is not exercised here.
    bin_dst = tmp_path / "bin"
    bin_dst.mkdir()
    for fname in ("machine-local.exe", "machine-local", "machine-local.cmd"):
        (bin_dst / fname).write_bytes(b"X")
    substrate._write_native_forwarder_manifest(bin_dst, {"machine-local"})
    substrate._sweep_orphaned_agent_helpers(
        bin_dst, {}, {}, False, extra_protected_names=frozenset({"machine-local.exe"})
    )
    for fname in ("machine-local.exe", "machine-local", "machine-local.cmd"):
        assert (bin_dst / fname).exists()


def test_door_only_build_failure_degrades_that_name_and_installs_the_rest(
    monkeypatch, tmp_path
):
    bin_dst, _calls = _door_only_rig(monkeypatch, tmp_path)
    real = door_install.install_named_forwarder

    def flaky(bd, engine_root, name, *, check_only=False, source=None):
        if name == "machine-local":
            raise door_install.DoorInstallError("no cargo")
        return real(bd, engine_root, name, check_only=check_only, source=source)

    monkeypatch.setattr(door_install, "install_named_forwarder", flaky)
    _run_door_only(bin_dst, tmp_path)
    assert not (bin_dst / "machine-local.exe").exists()
    assert (bin_dst / "platform-localize.exe").exists()


def test_door_only_oserror_is_raised_after_every_name_was_tried(monkeypatch, tmp_path):
    bin_dst, _calls = _door_only_rig(monkeypatch, tmp_path)
    real = door_install.install_named_forwarder

    def locked(bd, engine_root, name, *, check_only=False, source=None):
        if name == "machine-local":
            raise PermissionError("image in use")
        return real(bd, engine_root, name, check_only=check_only, source=source)

    monkeypatch.setattr(door_install, "install_named_forwarder", locked)
    with pytest.raises(substrate.SubstrateFatalError, match="machine-local"):
        _run_door_only(bin_dst, tmp_path)
    assert (bin_dst / "platform-localize.exe").exists()


def test_door_only_step_check_only_writes_and_removes_nothing(monkeypatch, tmp_path):
    bin_dst, _calls = _door_only_rig(monkeypatch, tmp_path, carries=_FIVE - {"machine-local"})
    (bin_dst / "machine-local.exe").write_bytes(b"EXE")
    before = sorted(p.name for p in bin_dst.iterdir())
    _run_door_only(bin_dst, tmp_path, check_only=True)
    assert sorted(p.name for p in bin_dst.iterdir()) == before


def test_only_windows_separates_the_image_from_the_ch_family_shim(tmp_path):
    """Why the two platforms are not symmetric. `named_forwarder_path` takes
    `.exe` on Windows and NO suffix on POSIX (it branches on `sys.platform`;
    its own docstring states the POSIX path "is the SAME path the Python
    agent-helper forwarder for `name` already occupies", and ch_family's
    extensionless shim occupies it too).

    So on Windows a door image and the shim can coexist as distinct files,
    and only the ownership question in this module's docstring blocks the
    cutover. On POSIX they are one path, and there is a second blocker on top:
    `door_posix.c :: fall_through` has never been compiled (open P2 row
    state/bug-backlog/2026-08-30-door-posix-c-s-rewritten-fall-through-sh-
    152f899034f4.yaml), so the leg that would land there is unverified.

    This test asserts only the branch it can observe on the host it runs on."""
    image = door_install.named_forwarder_path(tmp_path, "claude-home")
    shim = tmp_path / "claude-home"

    if os.name == "nt":
        assert image != shim and image.suffix == ".exe", (
            f"expected a .exe image distinct from the extensionless shim, got "
            f"{image.name!r}. If Windows stopped separating them, the cutover's "
            f"collision analysis in this module's docstring changes with it."
        )
    else:
        assert image == shim, (
            f"expected the POSIX image path ({image}) to be the same path "
            f"ch_family's extensionless shim occupies ({shim}). If this no "
            f"longer holds, the POSIX collision documented in "
            f"_AGENT_HELPER_RESERVED_NAMES' comment has been resolved."
        )
