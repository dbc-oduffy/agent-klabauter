"""A name the engine cannot resolve gets no launcher at all.

Bug backlog: state/bug-backlog/2026-08-29-a-door-image-is-installed-for-names-the-engine-cannot-resolve.yaml

THE DIVERGENCE. The name a door image is installed under comes from the
GENERATOR's `coordinator/bin/`. The image dials the PUBLISHED engine, and
`ops/invoke_from_argv.py :: _resolve_entrypoint_script` resolves
`<engine_root>/coordinator/bin/<name>.py` there. Those namespaces differ two
ways -- a publisher-side CLI excluded from the product it publishes (`publish`,
`percolate-push`, `percolate-round`, `coordinator-publish`), and a
repo-identifying name rewritten by `percolate-store.yaml`'s `substitute`
section (`check-agent-klabauter-doctor-sentinel` lands as
`check-agent-klabauter-doctor-sentinel`). Measured 2026-08-29: 14 names.

Such a name fails BOTH ways -- warm raises a plain `ValueError` (-32603),
which the door rightly declines to read as proof of non-dispatch, so it emits
-32004 and fails rather than degrading; cold, `door.c :: fall_through` spawns
the same absent path.

C1 addendum (docs/plans/2026-08-30-twenty-one-bin-names-reach-the-door-or-
are-thoroughly-dead.md): a KILLED op (`.py` deleted from both trees, not
merely publish-excluded) reads as the same "no `.py` HERE" shape this file's
predicate tests already cover, and `launcher_is_installable` therefore
cannot tell it apart from the extensionless twelve. The tests below pin the
separate, roster- and manifest-independent mechanism
(`_sweep_orphaned_agent_helpers`'s `_KILLED_OP_ORPHAN_NAMES` match) that
actually retires a killed op's stale image.

SO NEITHER GETS A DOOR IMAGE. A renamed name (the engine carries its script
under the published spelling) gets a Python forwarder on macOS and Linux; an
excluded name gets no launcher at all.

EXCLUDED NAMES GET NO LAUNCHER (PM ruling 2026-08-29, on `publish`: "we shouldn't
need a publish.exe nor a publish.cmd"). Under ONE ENTRYPOINT PER PLATFORM the
door image is the only launcher a name gets -- no `.cmd` is written for any
name and `_write_agent_cmd_forwarder` is deleted -- so declining to write it
takes the name off PATH entirely. That is the intended end state here: these
are repo-side tools, run from their own checkout as
`python coordinator/bin/<name>.py`, and a launcher for them only ever produced
one that fails.

An intermediate revision of this file asserted the opposite, on the reasoning
that an absent launcher is worse than a broken one. It is not, for THESE
names -- they were never PATH tools. What that revision got right, and what
the `check_only` test below still pins, is that the removal must be
deliberate and never a side effect of a read-only probe.

NO SUITE-LEVEL ASSERTION OVER THE LIVE ROSTER AND THE LIVE ENGINE. The obvious
test is a trap: asked from a checkout, `warm.engine_root.current_engine_clone()`
answers with the CHECKOUT, where every name's script exists by construction, so
the assertion passes vacuously and certifies the state it exists to catch. The
honest oracle is the `door.engine-root.txt` sidecar beside the installed images,
and `coordinator_core/conftest.py` points nearly every test's
`COORDINATOR_SETTINGS_HOME` at a registry-less `tmp_path`, so a suite run cannot
read it (measured: it skipped, it did not pass). A permanently-skipped test
reads as coverage while providing none.
"""

from __future__ import annotations

import pytest
from pathlib import Path

pytestmark = pytest.mark.complete

from coordinator_core.install import door_install, substrate


def _skip_if_no_prebuilt() -> None:
    if not door_install._PREBUILT_DOOR_EXE.exists():
        pytest.skip("no committed prebuilt door for this platform in this checkout")


def _engine_root(tmp_path, *, names=(), stamped: bool = True):
    root = tmp_path / "engine"
    (root / "coordinator" / "bin").mkdir(parents=True)
    if stamped:
        (root / "coordinator_core").mkdir(parents=True, exist_ok=True)
        (root / "coordinator_core" / "_engine_stamp").write_text("stamp\n", encoding="utf-8")
    for name in names:
        (root / "coordinator" / "bin" / f"{name}.py").write_text(
            "def main(argv):\n    return 0\n", encoding="utf-8"
        )
    return root


@pytest.fixture
def generator_bin_carrying_publish(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A generator `coordinator/bin/` that carries `publish.py` while the engine under
    test does not: the publish-excluded shape, independent of which tree runs the suite."""
    generator_bin = tmp_path / "generator-bin"
    generator_bin.mkdir()
    (generator_bin / "publish.py").write_text("def main(argv):\n    return 0\n", encoding="utf-8")
    monkeypatch.setattr(door_install, "_GENERATOR_BIN_DIR", generator_bin)
    return generator_bin


def test_engine_carries_entrypoint_script_is_keyed_on_the_name_the_door_sends(tmp_path: Path) -> None:
    root = _engine_root(tmp_path, names=["check-widget-doctor-sentinel"])

    assert door_install.engine_carries_entrypoint_script(
        root, "check-widget-doctor-sentinel"
    )
    assert not door_install.engine_carries_entrypoint_script(
        root, "check-gadget-doctor-sentinel"
    )


def test_a_name_the_engine_cannot_serve_gets_no_launcher(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], generator_bin_carrying_publish
) -> None:
    root = _engine_root(tmp_path, names=["coordinator-invoke"])
    bin_dst = tmp_path / "bin"
    bin_dst.mkdir()

    result = substrate._write_native_door_forwarder(
        "publish", bin_dst, check_only=False, engine_root=root
    )

    # `is _NO_LAUNCHER_FOR_THIS_NAME`, not `is None`. This assertion read
    # `is None` until 2026-09-06 and was a FALSE GREEN over the defect the
    # docstring above already forbade: `None` is the caller's DOORLESS-
    # FALLBACK signal ("no door, write the Python pair"), so
    # `_write_agent_helper_forwarders` answered this branch by writing an
    # extensionless Python forwarder -- unexecutable on Windows, no PATHEXT
    # match -- for the same 14 names it had just printed "no launcher
    # installed" for. The test could not see it because it only checked the
    # NATIVE image path, which this function indeed never wrote; the bad
    # file came from the caller, one layer up. Both halves are now pinned:
    # the identity here, and the end state in the caller-level test below.
    assert result is substrate._NO_LAUNCHER_FOR_THIS_NAME
    assert not door_install.named_forwarder_path(bin_dst, "publish").exists()
    assert not (bin_dst / "publish").exists()
    err = capsys.readouterr().err
    assert "no launcher installed" in err
    assert "python coordinator/bin/publish.py" in err


def test_the_forwarder_loop_writes_nothing_at_all_for_an_unservable_name(
    tmp_path: Path, generator_bin_carrying_publish
) -> None:
    """The regression this file's unit tests could not see.

    `_write_native_door_forwarder` declining to write the native image is
    only half the end state; the other half is the CALLER not writing a
    Python forwarder in its place. Until 2026-09-06 it did: the decline
    returned `None`, which is the doorless-fallback signal, so
    `_write_agent_helper_forwarders` printed "no launcher installed",
    removed the stale image, and then wrote `<bin_dst>/publish` -- an
    extensionless Python file Windows cannot execute at all, for 14 names.

    Every unit test in this file passed throughout, because each one asks
    the function that correctly wrote nothing. This one asks the loop, and
    asserts over the DIRECTORY rather than a return value: an unservable
    name must leave no file behind under any extension, while a servable
    one in the same pass still gets its launcher (so the assertion cannot
    be satisfied by the loop simply doing nothing).
    """
    root = _engine_root(tmp_path, names=["coordinator-invoke"])
    bin_dst = tmp_path / "bin"
    bin_dst.mkdir()

    substrate._write_agent_helper_forwarders(
        {"publish": "coordinator/bin/publish.py"},
        bin_dst,
        False,
        engine_root=root,
    )

    left_behind = sorted(
        p.name for p in bin_dst.iterdir() if p.name == "publish" or p.name.startswith("publish.")
    )
    assert left_behind == [], (
        "an unservable name must leave NO launcher of any kind -- found "
        f"{left_behind}. An extensionless entry here is the Windows-"
        "unexecutable Python forwarder this test exists to keep out."
    )


@pytest.mark.parametrize(
    "platform, launched", [("darwin", True), ("linux", True), ("win32", False)]
)
def test_a_renamed_name_gets_a_forwarder_to_the_published_script(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str, launched: bool
) -> None:
    root = _engine_root(tmp_path, names=["check-published-sentinel"], stamped=True)
    bin_dst = tmp_path / "bin"
    bin_dst.mkdir()
    (bin_dst / "check-source-sentinel").write_bytes(b"MZ-an-earlier-image")
    monkeypatch.setattr(
        door_install,
        "publish_rename_table",
        lambda: {"check-source-sentinel.py": "check-published-sentinel.py"},
    )
    monkeypatch.setattr(door_install, "install_door", lambda *a, **k: None)
    monkeypatch.setattr(door_install, "install_named_forwarder", lambda *a, **k: None)
    monkeypatch.setattr(substrate.sys, "platform", platform)

    substrate._write_agent_helper_forwarders(
        {"check-source-sentinel": "check-source-sentinel.py"},
        bin_dst,
        False,
        engine_root=root,
    )

    body = bin_dst / "check-source-sentinel"
    if launched:
        assert 'exec_cli("check-published-sentinel.py")' in body.read_text(encoding="utf-8")
    else:
        assert not body.exists()


def test_a_stale_launcher_from_an_earlier_install_is_taken_back(
    tmp_path: Path, generator_bin_carrying_publish
) -> None:
    root = _engine_root(tmp_path, names=["coordinator-invoke"])
    bin_dst = tmp_path / "bin"
    bin_dst.mkdir()
    stale = door_install.named_forwarder_path(bin_dst, "publish")
    stale.write_bytes(b"MZ-an-earlier-image")

    substrate._write_native_door_forwarder(
        "publish", bin_dst, check_only=False, engine_root=root
    )

    assert not stale.exists()


def test_check_only_removes_nothing(tmp_path: Path, generator_bin_carrying_publish) -> None:
    root = _engine_root(tmp_path, names=["coordinator-invoke"])
    bin_dst = tmp_path / "bin"
    bin_dst.mkdir()
    stale = door_install.named_forwarder_path(bin_dst, "publish")
    stale.write_bytes(b"MZ-an-earlier-image")

    substrate._write_native_door_forwarder(
        "publish", bin_dst, check_only=True, engine_root=root
    )

    assert stale.exists()

def test_a_name_the_engine_carries_still_gets_its_launcher(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _skip_if_no_prebuilt()
    root = _engine_root(tmp_path, names=["coordinator-invoke", "handoff-housekeeping"])
    bin_dst = tmp_path / "bin"
    bin_dst.mkdir()

    dest = substrate._write_native_door_forwarder(
        "handoff-housekeeping", bin_dst, check_only=False, engine_root=root
    )

    assert dest is not None and dest.exists()
    assert "no launcher installed" not in capsys.readouterr().err


def test_a_name_with_no_py_twin_in_either_tree_keeps_its_launcher(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _skip_if_no_prebuilt()
    root = _engine_root(tmp_path, names=["coordinator-invoke"])
    bin_dst = tmp_path / "bin"
    bin_dst.mkdir()

    dest = substrate._write_native_door_forwarder(
        "with-suite-mutex", bin_dst, check_only=False, engine_root=root
    )

    assert dest is not None and dest.exists()
    assert "no launcher installed" not in capsys.readouterr().err


def test_a_killed_op_image_is_reaped_by_the_orphan_sweep_even_without_manifest_membership(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    bin_dst = tmp_path / "bin"
    bin_dst.mkdir()
    stale = bin_dst / "repair-empty-review-trail-ranges.exe"
    stale.write_bytes(b"MZ-a-killed-ops-image")

    substrate._sweep_orphaned_agent_helpers(bin_dst, {}, {}, check_only=False)

    assert not stale.exists()


def test_the_auto_push_forwarder_is_reaped_in_all_three_shapes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    bin_dst = tmp_path / "bin"
    bin_dst.mkdir()
    stale = [
        bin_dst / "coordinator-auto-push",
        bin_dst / "coordinator-auto-push.cmd",
        bin_dst / "coordinator-auto-push.ps1",
    ]
    for entry in stale:
        entry.write_text("a forwarder whose target no longer exists\n", encoding="utf-8")

    substrate._sweep_orphaned_agent_helpers(bin_dst, {}, {}, check_only=False)

    assert [e for e in stale if e.exists()] == []


def test_a_killed_op_image_check_only_reports_but_does_not_remove(tmp_path: Path) -> None:
    bin_dst = tmp_path / "bin"
    bin_dst.mkdir()
    stale = bin_dst / "list-review-trail-records.exe"
    stale.write_bytes(b"MZ-a-killed-ops-image")

    raised = False
    try:
        substrate._sweep_orphaned_agent_helpers(bin_dst, {}, {}, check_only=True)
    except substrate.SubstrateFatalError:
        raised = True

    assert raised
    assert stale.exists()


def test_the_canonical_door_is_never_removed_as_stale(tmp_path: Path) -> None:
    bin_dst = tmp_path / "bin"
    bin_dst.mkdir()
    canonical = bin_dst / door_install.DOOR_INSTALLED_NAME
    canonical.write_bytes(b"MZ-the-real-door")

    removed = door_install.remove_stale_named_forwarder(bin_dst, canonical.stem)

    assert removed is None
    assert canonical.exists()


def test_a_renamed_native_image_is_reaped_on_windows_not_only_posix(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Condition 0 (native-forwarder manifest match) must identify a native
    image by the FILENAME it was written under, not by the bare name the
    manifest records.

    The defect this pins, measured live 2026-09-01: `native_written.add(f)`
    stores the bare installed name while `named_forwarder_path` writes
    `<f>.exe` on Windows, so `entry.name in native_forwarder_names` was
    unsatisfiable there. The image then fell through to the text-marker
    branch, whose `read_text()` raises `UnicodeDecodeError` on an opaque
    binary and is silently skipped -- leaving every renamed-away native
    launcher on a Windows box unsweepable by construction. Four survivors
    were found on the reporting box, each an OSS-renamed name with a live
    source-named counterpart (`check-agent-klabauter-doctor-sentinel.exe`,
    `gen-agent-klabauter-root-pointer.exe`,
    `remove-agent-klabauter-precommit-hook.exe`,
    `probe-cwd-example-retrieval-repo-relevance.exe`).

    POSIX passed throughout, because there `named_forwarder_path` adds no
    suffix and the filename IS the bare name -- which is why the platform is
    forced here rather than left to the host.
    """
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    monkeypatch.setattr(door_install.sys, "platform", "win32")
    bin_dst = tmp_path / "bin"
    bin_dst.mkdir()

    substrate._write_native_forwarder_manifest(bin_dst, {"renamed-away-cli"})
    stale = bin_dst / "renamed-away-cli.exe"
    stale.write_bytes(b"MZ-an-opaque-native-image")

    substrate._sweep_orphaned_agent_helpers(bin_dst, {}, {}, check_only=False)

    assert not stale.exists()


def test_a_native_image_this_run_still_writes_survives_the_sweep(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The other half, and the one that makes the fix safe: broadening
    condition 0's identification must not broaden DELETION. Condition 2
    (absence from this run's complete write set) still gates it, and a
    door-eligible name's `.exe` reaches that gate via
    `extra_protected_names`. Without this, the fix above would sweep every
    native image on the same run that wrote it."""
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    monkeypatch.setattr(door_install.sys, "platform", "win32")
    bin_dst = tmp_path / "bin"
    bin_dst.mkdir()

    substrate._write_native_forwarder_manifest(bin_dst, {"still-installed-cli"})
    live = bin_dst / "still-installed-cli.exe"
    live.write_bytes(b"MZ-an-opaque-native-image")

    substrate._sweep_orphaned_agent_helpers(
        bin_dst, {}, {}, check_only=False,
        extra_protected_names=frozenset({"still-installed-cli.exe"}),
    )

    assert live.exists()
