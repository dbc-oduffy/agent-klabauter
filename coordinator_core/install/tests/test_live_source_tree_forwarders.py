"""Coverage for the dual-tree install cohort: on an authoring box the running
engine is the published mirror, whose `coordinator/bin/` is a strict subset of
the live source tree's. Names only the source tree serves need a forwarder AND
that tree's own resolver installed beside it -- the mirror's resolver cannot
stand in, because the rename map rewrites its registry key along with its
basename, so its live-working-tree rung resolves to the mirror itself.

See `_install_live_source_tree_forwarders` in
`coordinator_core/install/substrate.py`.
"""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from coordinator_core.install import door_install, substrate
from coordinator_core.install.substrate import (
    _install_live_source_tree_forwarders,
    _live_source_tree_resolver,
)

#: The real manifest, copied into each fabricated tree rather than stubbed.
#: `_install_live_source_tree_forwarders` resolves the static bin-family name
#: set through `_static_bin_family_names(agent_klabauter_root)` (added 2026-08-30,
#: substrate.py `389fb3268e`), which importlib-loads
#: `<root>/coordinator/lib/bin-templates-manifest.py` and raises
#: `SubstrateFatalError` when it is absent. Every real agent-klabauter root and every
#: published mirror carries the file, so a tree without it is not a smaller
#: fixture -- it is a shape that cannot exist. A hand-written stub would pin
#: this test against a name set the installer never sees; the committed file
#: is self-contained (stdlib `typing` only) and is what the product reads.
_REAL_BIN_TEMPLATES_MANIFEST = (
    Path(__file__).resolve().parents[3] / "coordinator" / "lib" / "bin-templates-manifest.py"
)


def _make_tree(root, *, resolver_stem: str, bin_names: "list[str]"):
    lib_root = root / "coordinator" / "lib"
    lib = lib_root / resolver_stem.replace("_resolve_", "resolve-").replace("_", "-")
    lib.mkdir(parents=True)
    (lib / f"{resolver_stem}.py").write_text("def exec_cli(target):\n    pass\n", encoding="utf-8")
    shutil.copyfile(_REAL_BIN_TEMPLATES_MANIFEST, lib_root / "bin-templates-manifest.py")
    bin_dir = root / "coordinator" / "bin"
    bin_dir.mkdir(parents=True)
    for n in bin_names:
        (bin_dir / f"{n}.py").write_text("#\n", encoding="utf-8")
    return root


@pytest.fixture
def dual_tree(monkeypatch, tmp_path):
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    monkeypatch.setattr(
        substrate.tempfile, "gettempdir", lambda: str(tmp_path / "_unrelated-temp-root")
    )
    live = _make_tree(
        tmp_path / "live",
        resolver_stem="_resolve_agent_klabauter",
        bin_names=["shared-cli", "percolate-push"],
    )
    mirror = tmp_path / "mirror"
    _make_tree(mirror, resolver_stem="_resolve_published", bin_names=["shared-cli"])
    bin_dst = tmp_path / "settings-home-bin"
    bin_dst.mkdir()
    monkeypatch.setattr(substrate, "engine_source_root", lambda: str(live))
    return live, mirror, bin_dst


def test_resolver_is_found_by_shape_not_by_name(tmp_path):
    live = _make_tree(tmp_path / "t", resolver_stem="_resolve_anything_at_all", bin_names=[])

    found = _live_source_tree_resolver(live)

    assert found is not None and found.name == "_resolve_anything_at_all.py"


def test_resolver_lookup_returns_none_when_the_shape_is_absent(tmp_path):
    bare = tmp_path / "bare"
    (bare / "coordinator" / "lib").mkdir(parents=True)

    assert _live_source_tree_resolver(bare) is None


def test_only_live_names_get_a_forwarder_bound_to_the_live_resolver(dual_tree):
    live, mirror, bin_dst = dual_tree

    protected = _install_live_source_tree_forwarders(
        bin_dst, mirror, {"shared-cli": "shared-cli.py"}, False
    )

    body = (bin_dst / "percolate-push").read_text(encoding="utf-8")
    assert "from _resolve_agent_klabauter import exec_cli" in body, (
        "the forwarder must import the LIVE tree's resolver, not the running image's"
    )
    assert (bin_dst / "_resolve_agent_klabauter.py").exists(), "the resolver must be installed beside it"
    assert not (bin_dst / "shared-cli").exists(), (
        "a name the running engine already serves is written by the ordinary loop, not here"
    )
    assert {"percolate-push", "shared-cli", "_resolve_agent_klabauter.py"} <= protected


def test_a_renamed_name_is_bound_to_the_published_script(dual_tree, monkeypatch):
    live, mirror, bin_dst = dual_tree
    (live / "coordinator" / "bin" / "check-source-sentinel.py").write_text("#\n", encoding="utf-8")
    (mirror / "coordinator" / "bin" / "check-published-sentinel.py").write_text("#\n", encoding="utf-8")
    monkeypatch.setattr(
        door_install,
        "publish_rename_table",
        lambda: {"check-source-sentinel.py": "check-published-sentinel.py"},
    )
    monkeypatch.setattr(substrate.sys, "platform", "linux")

    _install_live_source_tree_forwarders(
        bin_dst, mirror, {"shared-cli": "shared-cli.py", "check-published-sentinel": "check-published-sentinel.py"}, False
    )

    body = (bin_dst / "check-source-sentinel").read_text(encoding="utf-8")
    assert 'exec_cli("check-published-sentinel.py")' in body
    assert 'exec_cli("percolate-push.py")' in (bin_dst / "percolate-push").read_text(encoding="utf-8")


def test_self_heal_restores_a_renamed_launcher_and_leaves_a_correct_one(dual_tree, monkeypatch, tmp_path):
    from coordinator_core import engine_root
    from coordinator_core.install import forwarder_self_heal

    live, mirror, _ = dual_tree
    (live / "coordinator" / "bin" / "check-source-sentinel.py").write_text("#\n", encoding="utf-8")
    (mirror / "coordinator" / "bin" / "check-published-sentinel.py").write_text("#\n", encoding="utf-8")
    monkeypatch.setattr(
        door_install,
        "publish_rename_table",
        lambda: {"check-source-sentinel.py": "check-published-sentinel.py"},
    )
    monkeypatch.setattr(engine_root, "engine_source_root", lambda: str(live))
    monkeypatch.setattr(
        engine_root, "coordinator_engine_root_with_class", lambda: (str(mirror), "test")
    )
    monkeypatch.setattr(forwarder_self_heal.sys, "platform", "linux")
    settings = tmp_path / "settings"
    (settings / "bin").mkdir(parents=True)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    launcher = settings / "bin" / "check-source-sentinel"

    forwarder_self_heal._self_heal_forwarders_inner()

    assert 'exec_cli("check-published-sentinel.py")' in launcher.read_text(encoding="utf-8")
    stamp = launcher.stat().st_mtime_ns

    forwarder_self_heal._self_heal_forwarders_inner()

    assert launcher.stat().st_mtime_ns == stamp


@pytest.fixture
def stale_mirror_tree(monkeypatch, tmp_path):
    """A mirror that still carries a publisher-only name the live tree owns."""
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    monkeypatch.setattr(
        substrate.tempfile, "gettempdir", lambda: str(tmp_path / "_unrelated-temp-root")
    )
    names = ["shared-cli", "klabauter-promote", "percolate-push"]
    live = _make_tree(tmp_path / "live", resolver_stem="_resolve_agent_klabauter", bin_names=names)
    resolver = live / "coordinator" / "lib" / "resolve-agent-klabauter" / "_resolve_agent_klabauter.py"
    resolver.write_text(
        'PUBLISHER_ONLY_TARGETS = frozenset({"klabauter-promote.py", "percolate-push.py"})\n'
        'PUBLISHER_ONLY_LAUNCHABLE = frozenset({"klabauter-promote.py"})\n'
        "def exec_cli(target):\n    pass\n",
        encoding="utf-8",
    )
    mirror = _make_tree(tmp_path / "mirror", resolver_stem="_resolve_published", bin_names=names)
    bin_dst = tmp_path / "settings-home-bin"
    bin_dst.mkdir()
    monkeypatch.setattr(substrate, "engine_source_root", lambda: str(live))
    return live, mirror, bin_dst


def test_publisher_only_name_in_both_trees_leaves_the_door_leg(stale_mirror_tree):
    live, mirror, bin_dst = stale_mirror_tree
    full_map = substrate._derive_agent_helper_target_map(mirror / "coordinator" / "bin")

    door_map = substrate._door_leg_target_map(full_map, mirror)

    assert "klabauter-promote" not in door_map
    assert "shared-cli" in door_map


def test_publisher_only_name_in_both_trees_gets_the_live_forwarder_and_no_door(stale_mirror_tree):
    live, mirror, bin_dst = stale_mirror_tree
    full_map = substrate._derive_agent_helper_target_map(mirror / "coordinator" / "bin")
    door_map = substrate._door_leg_target_map(full_map, mirror)

    protected = _install_live_source_tree_forwarders(bin_dst, mirror, door_map, False)

    body = (bin_dst / "klabauter-promote").read_text(encoding="utf-8")
    assert "from _resolve_agent_klabauter import exec_cli" in body
    assert not (bin_dst / "klabauter-promote.exe").exists()
    assert "klabauter-promote" in protected


def test_existing_door_image_is_replaced_and_leaves_the_native_manifest(stale_mirror_tree):
    live, mirror, bin_dst = stale_mirror_tree
    (bin_dst / "klabauter-promote").write_bytes(b"\x7fELF-door-image")
    (bin_dst / "klabauter-promote.exe").write_bytes(b"MZ-door-image")
    substrate._write_native_forwarder_manifest(bin_dst, {"klabauter-promote", "shared-cli"})
    full_map = substrate._derive_agent_helper_target_map(mirror / "coordinator" / "bin")
    door_map = substrate._door_leg_target_map(full_map, mirror)

    _install_live_source_tree_forwarders(bin_dst, mirror, door_map, False)

    assert (bin_dst / "klabauter-promote").read_text(encoding="utf-8").startswith("#")
    assert not (bin_dst / "klabauter-promote.exe").exists()
    assert substrate._read_native_forwarder_manifest(bin_dst) == {"shared-cli"}


def test_publisher_only_name_outside_the_launchable_set_gets_no_forwarder(stale_mirror_tree):
    live, mirror, bin_dst = stale_mirror_tree
    (bin_dst / "percolate-push").write_bytes(b"\x7fELF-door-image")
    (bin_dst / "percolate-push.exe").write_bytes(b"MZ-door-image")
    full_map = substrate._derive_agent_helper_target_map(mirror / "coordinator" / "bin")
    door_map = substrate._door_leg_target_map(full_map, mirror)

    protected = _install_live_source_tree_forwarders(bin_dst, mirror, door_map, False)

    assert not (bin_dst / "percolate-push").exists()
    assert not (bin_dst / "percolate-push.exe").exists()
    assert "percolate-push" not in protected
    assert (bin_dst / "klabauter-promote").read_text(encoding="utf-8").startswith("#")


def test_door_leg_keeps_every_name_when_the_engine_is_the_source_tree(stale_mirror_tree):
    live, _mirror, _bin_dst = stale_mirror_tree
    full_map = substrate._derive_agent_helper_target_map(live / "coordinator" / "bin")

    assert substrate._door_leg_target_map(full_map, live) == full_map


def test_single_tree_box_is_a_no_op(monkeypatch, tmp_path):
    monkeypatch.setattr(substrate, "engine_source_root", lambda: None)
    bin_dst = tmp_path / "bin"
    bin_dst.mkdir()

    assert _install_live_source_tree_forwarders(bin_dst, tmp_path, {}, False) == frozenset()
    assert list(bin_dst.iterdir()) == []


def test_running_engine_that_is_the_live_tree_is_a_no_op(monkeypatch, tmp_path):
    """The ordinary loop already serves every name -- installing a second
    cohort against the same tree would be pure duplication."""
    live = _make_tree(tmp_path / "live", resolver_stem="_resolve_agent_klabauter", bin_names=["a"])
    monkeypatch.setattr(substrate, "engine_source_root", lambda: str(live))
    bin_dst = tmp_path / "bin"
    bin_dst.mkdir()

    assert _install_live_source_tree_forwarders(bin_dst, live, {}, False) == frozenset()
    assert list(bin_dst.iterdir()) == []


def test_protection_survives_a_run_that_writes_nothing_new(dual_tree):
    """Protection must not depend on having just written the file: a second
    run whose forwarders are all up to date must still protect them."""
    live, mirror, bin_dst = dual_tree
    full_map = {"shared-cli": "shared-cli.py", "percolate-push": "percolate-push.py"}

    protected = _install_live_source_tree_forwarders(bin_dst, mirror, full_map, False)

    assert not (bin_dst / "percolate-push").exists(), "nothing only-live left to write"
    assert "percolate-push" in protected, "the name must still be protected from the sweep"
