"""Tests for the shared drive-root / home new-top-level-entry predicate."""

from __future__ import annotations

import os

import pytest

from coordinator_core.bash_guards import _write_bump_sink_shapes as sinks
from coordinator_core.machine_profile import _NUDGE_MAX
from coordinator_core.write_guards import _drive_root as dr
from pathlib import Path


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    root = tmp_path / "root"
    home = tmp_path / "home"
    root.mkdir()
    home.mkdir()
    (root / "existing").mkdir()
    (home / "dotdir").mkdir()
    monkeypatch.setenv("COORDINATOR_DRIVE_ROOTS", str(root))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr("pathlib.Path.home", classmethod(lambda cls: home))
    registry = tmp_path / "registry"
    registry.mkdir()
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(registry))
    return root, home


def test_new_top_level_under_root_returns_name(world) -> None:
    root, _ = world
    assert dr.new_top_level_entry(str(root / "fresh" / "f.txt"), None) == "fresh"
    assert dr.new_top_level_entry(str(root / "fresh"), None) == "fresh"


def test_existing_nested_and_root_itself_allowed(world) -> None:
    root, _ = world
    assert dr.new_top_level_entry(str(root / "existing" / "a" / "b.txt"), None) is None
    assert dr.new_top_level_entry(str(root / "existing"), None) is None
    assert dr.new_top_level_entry(str(root), None) is None


def test_placed_checkout_is_existing_entry(world) -> None:
    root, _ = world
    (root / "placed" / ".git").mkdir(parents=True)
    assert dr.new_top_level_entry(str(root / "placed" / "x" / "f"), None) is None
    assert dr.is_checkout_or_link(str(root / "placed"))
    assert not dr.is_checkout_or_link(str(root / "existing"))


def test_home_depth_two_new_first_component(world) -> None:
    _, home = world
    assert dr.new_top_level_entry(str(home / "newdir" / "f.txt"), None) == "newdir"
    assert dr.new_top_level_entry(str(home / "dotdir" / "f.txt"), None) is None


def test_home_depth_one_left_to_home_root_pair(world) -> None:
    _, home = world
    assert dr.new_top_level_entry(str(home / "f.txt"), None) is None


def test_relative_target_with_cwd_at_root(world) -> None:
    root, _ = world
    assert dr.new_top_level_entry("fresh", str(root)) == "fresh"
    assert dr.new_top_level_entry("existing/x", str(root)) is None
    assert dr.new_top_level_entry("fresh", "") is None


def test_outside_configured_roots_allowed(world, tmp_path: Path) -> None:
    assert dr.new_top_level_entry(str(tmp_path / "elsewhere" / "f"), None) is None


def test_payload_env_pins_roots(world, tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    env = {"COORDINATOR_DRIVE_ROOTS": str(other)}
    assert dr.new_top_level_entry(str(other / "n" / "f"), None, env=env) == "n"


def test_windows_bare_slash_rerooted_on_cwd_drive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sinks, "_host_is_windows", lambda: True)
    # `configured_drive_roots` splits on `os.pathsep`; a POSIX ":" would cut "Z:\\" into "Z" and "\\".
    monkeypatch.setattr(os, "pathsep", ";")
    z, y, q = ("%s:\\" % c for c in "ZYQ")  # abs-path-ok: synthetic nonexistent drives
    env = {"COORDINATOR_DRIVE_ROOTS": z, "HOME": q + "nohome", "USERPROFILE": q + "nohome"}
    kw = {"bare_slash_is_drive_root": True, "env": env}
    assert dr.new_top_level_entry("/newdir/f", z + "work", **kw) == "newdir"
    assert dr.new_top_level_entry("/newdir/f", y + "work", **kw) is None
    assert dr.new_top_level_entry("/z/newdir/f", y + "work", **kw) == "newdir"
    assert dr.new_top_level_entry("//server/share/x", z + "work", **kw) is None
    assert dr.new_top_level_entry("/newdir/f", z + "work", env=env) is None


def test_override_active_is_caller_keyed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(dr.OVERRIDE_KEY, raising=False)
    assert dr.override_active({"env": {dr.OVERRIDE_KEY: "1"}})
    monkeypatch.setenv(dr.OVERRIDE_KEY, "1")
    assert not dr.override_active({"env": {}})
    assert dr.override_active({})
    assert dr.override_active(None)
    monkeypatch.delenv(dr.OVERRIDE_KEY)
    assert not dr.override_active({"env": {dr.OVERRIDE_KEY: "0"}})


def test_configured_drive_roots(monkeypatch: pytest.MonkeyPatch) -> None:
    assert dr.configured_drive_roots({}) == ()
    joined = os.pathsep.join(["a", "", "b"])
    assert dr.configured_drive_roots({"COORDINATOR_DRIVE_ROOTS": joined}) == ("a", "b")


def test_deny_reason_names_scratch_and_leaks_nothing() -> None:
    text = dr.deny_reason("fresh")
    assert "<repo>/scratch/" in text
    assert "fresh" in text
    for key in ("paths.scratch_root", "paths.build_root", "paths.durable_root", "paths.tools_root"):
        assert key in text
    assert "COORDINATOR_" not in text
    assert not any(tok.startswith((os.sep, "/")) and len(tok) > 1 for tok in text.split())


def test_a_tools_folder_is_sent_to_the_tools_root() -> None:
    text = dr.deny_reason("ml-tools")
    assert "`paths.tools_root`, in <tool>/" in text and "scratch" not in text


def _pin(monkeypatch, value) -> None:
    from coordinator_core.session import general_work_scope as gws

    monkeypatch.setattr(gws, "general_work_root", lambda: value)


def test_pinned_general_work_root_is_exempt(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _ = world
    _pin(monkeypatch, str(root / "_general-work"))
    assert dr.new_top_level_entry(str(root / "_general-work" / "a" / "f.txt"), None) is None
    assert dr.new_top_level_entry(str(root / "_general-work"), None) is None
    assert dr.new_top_level_entry(str(root / "other" / "f.txt"), None) == "other"


def test_unset_or_unreadable_pin_exempts_nothing(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _ = world
    _pin(monkeypatch, None)
    assert dr.new_top_level_entry(str(root / "_general-work" / "f"), None) == "_general-work"


def test_general_work_cwd_is_exempt_other_cwd_is_not(world, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.session import general_work_scope as gws

    root, _ = world
    gw = root / "gw-home"
    gw.mkdir()
    monkeypatch.setattr(gws, "general_work_root", lambda: str(gw))
    target = str(root / "fresh" / "f.txt")
    assert dr.new_top_level_entry(target, str(gw)) is None
    assert dr.new_top_level_entry(target, str(gw / "sub")) is None
    assert dr.new_top_level_entry(target, str(root / "existing")) == "fresh"
    assert dr.new_top_level_entry(target, None) == "fresh"


def test_group_em_cwd_is_not_exempt(world, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.group_em import gem_home
    from coordinator_core.session import general_work_scope as gws

    root, _ = world
    gem = root / "gem-home"
    gem.mkdir()
    monkeypatch.setattr(gws, "general_work_root", lambda: None)
    monkeypatch.setattr(gem_home, "gem_root", lambda: str(gem))
    target = str(root / "fresh" / "f.txt")
    assert dr.new_top_level_entry(target, str(gem)) == "fresh"
    assert dr.new_top_level_entry(target, str(gem / "sub")) == "fresh"
    assert dr._cwd_is_exempt_session(str(gem))


def test_unreadable_exemption_sources_exempt_nothing(world, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.session import general_work_scope as gws

    root, _ = world

    def boom(*_args):
        raise RuntimeError("registry down")

    monkeypatch.setattr(gws, "general_work_root", lambda: None)
    monkeypatch.setattr(gws, "in_general_work_session", boom)
    assert dr.new_top_level_entry(str(root / "fresh" / "f"), str(root / "existing")) == "fresh"


@pytest.mark.parametrize(
    "key",
    ["paths.scratch_root", "paths.build_root", "stores.lake.path", "external_workspaces.ws.path"],
)
def test_documented_home_and_what_holds_it_is_not_new(world, tmp_path: Path, key: str) -> None:
    root, _ = world
    declared = (root / "outer" / "home-dir").as_posix()
    (tmp_path / "registry" / "registry.toml").write_text(f'"{key}" = "{declared}"\n', encoding="utf-8")
    assert dr.new_top_level_entry(str(root / "outer" / "home-dir" / "f"), None) is None
    assert dr.new_top_level_entry(str(root / "outer"), None) is None
    assert dr.new_top_level_entry(str(root / "outer-sibling" / "f"), None) == "outer-sibling"


def test_home_declared_as_the_root_itself_exempts_no_entry(world, tmp_path: Path) -> None:
    root, _ = world
    (tmp_path / "registry" / "registry.toml").write_text(
        f'"external_workspaces.ws.path" = "{root.as_posix()}"\n', encoding="utf-8"
    )
    assert dr.new_top_level_entry(str(root / "fresh" / "f"), None) == "fresh"


def test_other_keys_and_keyref_values(world, tmp_path: Path) -> None:
    root, _ = world
    (tmp_path / "registry" / "registry.toml").write_text(
        '"repos.thing" = "%s"\n"paths.base" = "%s"\n"paths.durable_root" = "${paths.base}/kept"\n'
        % ((root / "repo-dir").as_posix(), (root / "based").as_posix()),
        encoding="utf-8",
    )
    assert dr.new_top_level_entry(str(root / "repo-dir" / "f"), None) == "repo-dir"
    assert dr.new_top_level_entry(str(root / "based" / "kept" / "f"), None) is None


def test_scope_equals_enforcement(world) -> None:
    root, home = world
    in_scope = [
        str(root / "n1"),
        str(root / "n2" / "deep" / "f.txt"),
        str(home / "n3" / "f.txt"),
    ]
    out_of_scope = [
        str(root / "existing" / "deep" / "f.txt"),
        str(root / "existing"),
        str(root),
        str(home / "dotdir" / "x"),
        str(home / "top.txt"),
        "",
    ]
    assert all(dr.new_top_level_entry(t, None) for t in in_scope)
    assert not any(dr.new_top_level_entry(t, None) for t in out_of_scope)


@pytest.mark.parametrize(
    "words,key",
    [
        (("scratch", "tmp", "temp", "staging"), "paths.scratch_root"),
        (("build", "builds", "cook", "cooked", "bake", "dist"), "paths.build_root"),
        (("durable", "archive", "store", "data", "dataset"), "paths.durable_root"),
        (("tool", "tools", "weights"), "paths.tools_root"),
    ],
)
def test_each_word_group_names_its_key(words, key) -> None:
    for word in words:
        for part in (word, word.upper(), "x-%s_y" % word, "a.%s b" % word):
            assert dr.documented_key_for(part) == key, part


def test_word_must_be_whole() -> None:
    assert dr.documented_key_for("rebuilder") is None


@pytest.mark.parametrize("name", ["build", "data", "scratch", "tools", "stuff"])
def test_deny_reason_fits_the_nudge_cut(name) -> None:
    reason = " ".join(dr.deny_reason(name).split())
    assert len(reason) <= _NUDGE_MAX and " Instead: " in reason


def test_deny_reason_names_the_matching_key() -> None:
    assert "`paths.build_root`" in dr.deny_reason("builds")
    assert "`paths.scratch_root`" in dr.deny_reason("x-staging")
    kept = dr.deny_reason("durable")
    assert "`paths.durable_root`" in kept and "scratch/" not in kept
    unknown = dr.deny_reason("fresh")
    assert "<repo>/scratch/" in unknown and "paths.<category>_root" in unknown
