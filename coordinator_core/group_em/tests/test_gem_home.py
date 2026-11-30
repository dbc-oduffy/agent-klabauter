"""Tests for `group_em.gem_home` -- the resolve-only port of DoE `_gem_home`."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from coordinator_core.group_em import gem_home


pytestmark = pytest.mark.complete


@pytest.fixture
def env(tmp_path, monkeypatch):
    settings = tmp_path / "settings"
    reg = tmp_path / "registry"
    settings.mkdir()
    reg.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg))
    for k in ("MACHINE_LOCAL_COORDINATOR_GROUP_EM_HOME", "MACHINE_LOCAL_COORDINATOR_GENERAL_WORK_HOME"):
        monkeypatch.delenv(k, raising=False)

    def write_registry(text: str) -> None:
        (reg / "registry.toml").write_text(text, encoding="utf-8")

    return settings, reg, write_registry


def _toml_path(p: Path) -> str:
    return str(p).replace("\\", "/")


def test_default_home(env):
    settings, _, _ = env
    assert gem_home.resolve_home() == settings / "group-em"


def test_configured_key_wins(env, tmp_path):
    _, _, write = env
    home = tmp_path / "custom-home"
    write(f'[coordinator]\ngroup_em_home = "{_toml_path(home)}"\ngeneral_work_home = "{_toml_path(tmp_path / "old")}"\n')
    assert gem_home.resolve_home() == home


def test_legacy_key_fallback(env, tmp_path):
    _, _, write = env
    old = tmp_path / "old-home"
    write(f'[coordinator]\ngeneral_work_home = "{_toml_path(old)}"\n')
    assert gem_home.resolve_home() == old


def test_empty_string_key_is_unset(env):
    settings, _, write = env
    write('[coordinator]\ngroup_em_home = ""\n')
    assert gem_home.resolve_home() == settings / "group-em"


def test_legacy_dirname_only_when_default_absent(env):
    settings, _, _ = env
    (settings / "general-work").mkdir()
    assert gem_home.resolve_home() == settings / "general-work"
    (settings / "group-em").mkdir()
    assert gem_home.resolve_home() == settings / "group-em"


def test_home_under_git_ancestor_refused(env, tmp_path, monkeypatch):
    _, _, write = env
    checkout = tmp_path / "checkout"
    (checkout / ".git").mkdir(parents=True)
    home = checkout / "sub" / "home"
    write(f'[coordinator]\ngroup_em_home = "{_toml_path(home)}"\n')
    with pytest.raises(gem_home.HomeRefused) as ei:
        gem_home.resolve_home()
    assert Path(ei.value.checkout).resolve() == checkout.resolve()
    assert gem_home.is_home(home) is False


def test_home_equal_to_repos_root_refused(env, tmp_path):
    _, _, write = env
    root = tmp_path / "some-repo"
    root.mkdir()
    write(
        f'[repos]\nsome = "{_toml_path(root)}"\n'
        f'[coordinator]\ngroup_em_home = "{_toml_path(root)}"\n'
    )
    with pytest.raises(gem_home.HomeRefused):
        gem_home.resolve_home()


def test_home_under_repos_root_refused(env, tmp_path):
    _, _, write = env
    root = tmp_path / "some-repo"
    write(
        f'[repos]\nsome = "{_toml_path(root)}"\n'
        f'[coordinator]\ngroup_em_home = "{_toml_path(root / "inner")}"\n'
    )
    with pytest.raises(gem_home.HomeRefused):
        gem_home.resolve_home()


def test_contains_home_child_and_sibling_prefix(tmp_path):
    home = tmp_path / "home"
    assert gem_home.contains(home, home)
    assert gem_home.contains(home, home / "a" / "b")
    assert not gem_home.contains(home, tmp_path / "home-2")
    assert not gem_home.contains(home, tmp_path)


def test_is_home(env):
    settings, _, _ = env
    assert gem_home.is_home(settings / "group-em" / "x")
    assert not gem_home.is_home(settings / "elsewhere")


def test_is_group_em_receiver_case_and_whitespace_insensitive():
    assert gem_home.is_group_em_receiver("group-em-em")
    assert gem_home.is_group_em_receiver("  GROUP-EM-EM ")
    assert not gem_home.is_group_em_receiver("  GENERAL-WORK-EM ")
    assert not gem_home.is_group_em_receiver("coordinator-content-repo-em")
    assert gem_home.SENDER_ID in gem_home.RECEIVER_IDS


def test_home_inbox_dirs_both_layouts(tmp_path):
    assert gem_home.home_inbox_dirs(tmp_path) == (
        tmp_path / "state" / "cross-repo" / "inbox",
        tmp_path / "cross-repo" / "inbox",
    )


def test_alternate_spellings_of_one_home_both_resolve(env):
    settings, _, _ = env
    home = settings / "group-em"
    home.mkdir()
    posix = home.as_posix() + "/child"
    native = str(settings / "other" / ".." / "group-em" / "child")
    assert gem_home.is_home(posix)
    assert gem_home.is_home(native)
    if sys.platform == "win32":
        assert gem_home.is_home(str(home).replace("\\", "/"))
        assert gem_home.is_home(str(home).upper())


@pytest.mark.skipif(sys.platform != "win32", reason="case-insensitive paths are Windows-only")
def test_case_differing_path_contained_on_windows(tmp_path):
    home = tmp_path / "Home"
    assert gem_home.contains(home, str(home).swapcase() + "\\child")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX paths are case-sensitive")
def test_case_differing_path_not_contained_on_posix(tmp_path):
    home = tmp_path / "Home"
    assert not gem_home.contains(home, tmp_path / "home" / "child")


@pytest.fixture
def migrate_env(env, tmp_path, monkeypatch):
    settings, _, _ = env
    monkeypatch.setattr(gem_home.shutil, "which", lambda name: None)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    monkeypatch.setattr(gem_home, "gem_holder", lambda: None)
    from coordinator_core.group_em import session_registry

    monkeypatch.setattr(session_registry, "read_rows", lambda *a, **k: [])
    return settings


def test_migrate_no_legacy(migrate_env):
    assert gem_home.migrate_legacy_home() == "no-legacy"


def test_migrate_moves_legacy(migrate_env):
    (migrate_env / "general-work").mkdir()
    (migrate_env / "general-work" / "keep.txt").write_text("x")
    assert gem_home.migrate_legacy_home() == "moved"
    assert not (migrate_env / "general-work").exists()
    assert (migrate_env / "group-em" / "keep.txt").read_text() == "x"


def test_migrate_both_present_untouched(migrate_env):
    (migrate_env / "general-work").mkdir()
    (migrate_env / "group-em").mkdir()
    assert gem_home.migrate_legacy_home() == "both-present"
    assert (migrate_env / "general-work").exists()


def test_migrate_configured_untouched(env, tmp_path):
    settings, _, write = env
    (settings / "general-work").mkdir()
    write(f'[coordinator]\ngroup_em_home = "{_toml_path(tmp_path / "cfg")}"\n')
    assert gem_home.migrate_legacy_home() == "configured"
    assert (settings / "general-work").exists()


def test_migrate_refused_inside_checkout(migrate_env, tmp_path, monkeypatch):
    (migrate_env / "general-work").mkdir()
    monkeypatch.setattr(gem_home, "inside_checkout", lambda p: str(tmp_path))
    assert gem_home.migrate_legacy_home() == "refused"
    assert (migrate_env / "general-work").exists()


def test_migrate_live_when_cwd_inside_legacy(migrate_env, monkeypatch):
    legacy = migrate_env / "general-work"
    legacy.mkdir()
    monkeypatch.chdir(legacy)
    assert gem_home.migrate_legacy_home() == "live"
    assert legacy.exists()


def test_migrate_live_when_holder_root_inside_legacy(migrate_env, monkeypatch):
    legacy = migrate_env / "general-work"
    legacy.mkdir()
    monkeypatch.setattr(gem_home, "gem_holder", lambda: {"live": True, "repo_root": str(legacy)})
    assert gem_home.migrate_legacy_home() == "live"


def test_migrate_live_when_registry_row_alive(migrate_env, monkeypatch):
    from types import SimpleNamespace

    from coordinator_core.group_em import session_registry

    legacy = migrate_env / "general-work"
    legacy.mkdir()
    monkeypatch.setattr(
        session_registry, "read_rows", lambda *a, **k: [SimpleNamespace(cwd=str(legacy), pid=1)]
    )
    monkeypatch.setattr(session_registry, "pid_alive", lambda pid: True)
    assert gem_home.migrate_legacy_home() == "live"


def test_migrate_live_fails_closed_on_error(migrate_env, monkeypatch):
    (migrate_env / "general-work").mkdir()

    def boom():
        raise RuntimeError

    monkeypatch.setattr(gem_home, "gem_holder", boom)
    assert gem_home.migrate_legacy_home() == "live"


def test_migrate_busy_on_oserror(migrate_env, monkeypatch):
    (migrate_env / "general-work").mkdir()

    def deny(*a, **k):
        raise PermissionError

    monkeypatch.setattr(gem_home.os, "rename", deny)
    assert gem_home.migrate_legacy_home() == "busy"


def test_ensure_home_seeds_and_is_idempotent(migrate_env, tmp_path):
    tpl = tmp_path / "tpl.md"
    tpl.write_text("seed v1", encoding="utf-8")
    home = gem_home.ensure_home(template=tpl)
    assert home == migrate_env / "group-em"
    assert (home / ".git").is_dir() and (home / "state").is_dir()
    assert (home / "AGENTS.md").read_text() == "seed v1"
    assert (home / ".gitignore").read_text().splitlines() == list(gem_home._IGNORED)
    (home / "AGENTS.md").write_text("local edit")
    tpl.write_text("seed v2", encoding="utf-8")
    gem_home.ensure_home(template=tpl)
    assert (home / "AGENTS.md").read_text() == "local edit"
    assert (home / ".gitignore").read_text().splitlines() == list(gem_home._IGNORED)
    rep = gem_home.ensure_home_report(template=tpl, refresh=True)
    assert rep["seed"] == "replaced-diverged"
    assert (home / "AGENTS.md").read_text() == "seed v2"
    assert rep["diverged_copy"].read_bytes() == b"local edit"


def test_refresh_overwrites_unedited_home_and_records_seed(migrate_env, tmp_path):
    tpl = tmp_path / "tpl.md"
    tpl.write_text("seed v1", encoding="utf-8")
    home = gem_home.ensure_home(template=tpl)
    record = home / gem_home.SEEDED_RECORD
    assert record == home / ".coordinator-local" / "home-CLAUDE.last-seeded.md"
    assert record.read_text() == "seed v1"
    tpl.write_text("seed v2", encoding="utf-8")
    rep = gem_home.ensure_home_report(template=tpl, refresh=True)
    assert rep["seed"] == "seeded"
    assert (home / "AGENTS.md").read_text() == "seed v2"
    assert record.read_text() == "seed v2"


def test_refresh_diverged_saves_copy_then_replaces_and_is_idempotent(migrate_env, tmp_path, capsys):
    tpl = tmp_path / "tpl.md"
    tpl.write_text("seed v1", encoding="utf-8")
    home = gem_home.ensure_home(template=tpl)
    (home / "AGENTS.md").write_bytes(b"PM-ruled content\n")
    tpl.write_text("seed v2", encoding="utf-8")
    capsys.readouterr()
    rep = gem_home.ensure_home_report(template=tpl, refresh=True)
    copy = rep["diverged_copy"]
    assert rep["seed"] == "replaced-diverged" and rep["home"] == home
    assert copy.parent == home / gem_home.DIVERGED_DIR and len(copy.stem) == 16
    assert copy.read_bytes() == b"PM-ruled content\n"
    assert str(copy) in capsys.readouterr().err
    assert (home / "AGENTS.md").read_text() == "seed v2"
    assert (home / gem_home.SEEDED_RECORD).read_text() == "seed v2"
    (home / "AGENTS.md").write_bytes(b"PM-ruled content\n")
    copy.write_bytes(b"sentinel")
    tpl.write_text("seed v3", encoding="utf-8")
    rep2 = gem_home.ensure_home_report(template=tpl, refresh=True)
    assert rep2["diverged_copy"] == copy and copy.read_bytes() == b"sentinel"
    assert (home / "AGENTS.md").read_text() == "seed v3"


def test_refresh_failed_diverged_save_keeps_edited_file(migrate_env, tmp_path, monkeypatch, capsys):
    tpl = tmp_path / "tpl.md"
    tpl.write_text("seed v1", encoding="utf-8")
    home = gem_home.ensure_home(template=tpl)
    (home / "AGENTS.md").write_bytes(b"PM-ruled content\n")
    tpl.write_text("seed v2", encoding="utf-8")

    def _boom(self, *a, **k):
        raise OSError("disk full")

    with monkeypatch.context() as m:
        m.setattr(Path, "write_bytes", _boom)
        capsys.readouterr()
        rep = gem_home.ensure_home_report(template=tpl, refresh=True)
    assert rep["seed"] == "kept-diverged" and "diverged_copy" not in rep
    assert (home / "AGENTS.md").read_bytes() == b"PM-ruled content\n"
    assert (home / gem_home.SEEDED_RECORD).read_text() == "seed v1"
    err = capsys.readouterr().err
    assert str(home / "AGENTS.md") in err and "not replaced" in err
    rep2 = gem_home.ensure_home_report(template=tpl, refresh=True)
    assert rep2["seed"] == "replaced-diverged"
    assert (home / "AGENTS.md").read_text() == "seed v2"


def test_refresh_no_record_and_differs_is_saved_then_replaced(migrate_env, tmp_path):
    tpl = tmp_path / "tpl.md"
    tpl.write_text("seed v1", encoding="utf-8")
    home = gem_home.ensure_home(template=tpl)
    (home / gem_home.SEEDED_RECORD).unlink()
    (home / "AGENTS.md").write_text("old seed", encoding="utf-8")
    rep = gem_home.ensure_home_report(template=tpl, refresh=True)
    assert rep["seed"] == "replaced-diverged"
    assert rep["diverged_copy"].read_text() == "old seed"
    assert (home / "AGENTS.md").read_text() == "seed v1"
    assert "diverged_copy" not in gem_home.ensure_home_report(template=tpl, refresh=True)


def _prior_version_setup(migrate_env, tmp_path, listed=True):
    import hashlib

    tpl = tmp_path / "tpl.md"
    tpl.write_text("seed v2", encoding="utf-8")
    prior = "seed v1\nline\n"
    if listed:
        digest = hashlib.sha256(prior.encode("utf-8")).hexdigest()
        (tmp_path / gem_home.KNOWN_VERSIONS_MANIFEST).write_text(
            f"# versions\n{digest} abc123\n", encoding="utf-8"
        )
    home = gem_home.ensure_home(template=tpl)
    (home / gem_home.SEEDED_RECORD).unlink()
    return tpl, home, prior


@pytest.mark.parametrize("eol", ["\n", "\r\n"])
def test_refresh_overwrites_home_equal_to_listed_prior_version(migrate_env, tmp_path, eol):
    tpl, home, prior = _prior_version_setup(migrate_env, tmp_path)
    (home / "AGENTS.md").write_bytes(prior.replace("\n", eol).encode("utf-8"))
    rep = gem_home.ensure_home_report(template=tpl, refresh=True)
    assert rep["seed"] == "seeded"
    assert (home / "AGENTS.md").read_text() == "seed v2"
    assert (home / gem_home.SEEDED_RECORD).read_text() == "seed v2"


def test_refresh_edited_home_with_manifest_is_saved_then_replaced(migrate_env, tmp_path):
    tpl, home, prior = _prior_version_setup(migrate_env, tmp_path)
    edited = (prior + "local edit\n").encode("utf-8")
    (home / "AGENTS.md").write_bytes(edited)
    rep = gem_home.ensure_home_report(template=tpl, refresh=True)
    assert rep["seed"] == "replaced-diverged" and rep["diverged_copy"].read_bytes() == edited
    assert (home / "AGENTS.md").read_text() == "seed v2"


def test_refresh_missing_manifest_prior_version_is_saved_then_replaced(migrate_env, tmp_path):
    tpl, home, prior = _prior_version_setup(migrate_env, tmp_path, listed=False)
    (home / "AGENTS.md").write_bytes(prior.encode("utf-8"))
    rep = gem_home.ensure_home_report(template=tpl, refresh=True)
    assert rep["seed"] == "replaced-diverged" and rep["diverged_copy"].read_bytes() == prior.encode("utf-8")
    assert (home / "AGENTS.md").read_text() == "seed v2"


def test_ensure_home_missing_template_skips_seed(migrate_env, tmp_path):
    home = gem_home.ensure_home(template=tmp_path / "absent.md")
    assert not (home / "AGENTS.md").exists()


def _twin_templates(env, tmp_path, monkeypatch, doe_text, plug_text, doe_lists=(), plug_lists=()):
    """Content-root and plugin templates (plugin via CLAUDE_PLUGIN_ROOT) plus each manifest."""
    import hashlib

    _, _, write = env
    paths = {}
    for name, text, lists in (("doe", doe_text, doe_lists), ("plug", plug_text, plug_lists)):
        tpl = tmp_path / name / "coordinator" / "templates" / "group-em-home" / "home-CLAUDE.md"
        tpl.parent.mkdir(parents=True)
        tpl.write_text(text, encoding="utf-8")
        lines = "".join(f"{hashlib.sha256(t.encode('utf-8')).hexdigest()} c\n" for t in lists)
        (tpl.parent / gem_home.KNOWN_VERSIONS_MANIFEST).write_text(lines, encoding="utf-8")
        paths[name] = tpl
    write(f'[repos]\ncontent_root = "{_toml_path(tmp_path / "doe")}"\n')
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(tmp_path / "plug"))
    return paths["doe"], paths["plug"]


def test_default_template_plugin_newer_wins_and_names_the_lag(migrate_env, env, tmp_path, monkeypatch, capsys):
    doe, plug = _twin_templates(env, tmp_path, monkeypatch, "v1", "v2", plug_lists=("v1", "v2"))
    assert gem_home.default_template() == plug
    err = capsys.readouterr().err
    assert str(doe) in err and str(plug) in err and "lags" in err
    assert gem_home._text_hash("v1") in err and gem_home._text_hash("v2") in err
    home, outcome = gem_home.ensure_home_outcome()
    assert outcome == "seeded" and (home / "AGENTS.md").read_text() == "v2"


def test_default_template_content_root_newer_wins(migrate_env, env, tmp_path, monkeypatch, capsys):
    doe, _ = _twin_templates(env, tmp_path, monkeypatch, "v2", "v1", doe_lists=("v1", "v2"))
    assert gem_home.default_template() == doe
    assert "lags" in capsys.readouterr().err


def test_default_template_identical_twins_print_no_lag_line(migrate_env, env, tmp_path, monkeypatch, capsys):
    doe, _ = _twin_templates(env, tmp_path, monkeypatch, "v1", "v1")
    assert gem_home.default_template() == doe
    assert capsys.readouterr().err == ""


def test_default_template_unlisted_twins_diverged(migrate_env, env, tmp_path, monkeypatch):
    _twin_templates(env, tmp_path, monkeypatch, "a", "b", doe_lists=("a",), plug_lists=("b",))
    with pytest.raises(gem_home.TemplateDiverged):
        gem_home.default_template()


def test_refresh_refuses_diverged_twins_and_leaves_claude_md(migrate_env, env, tmp_path, monkeypatch):
    seed = tmp_path / "seed.md"
    seed.write_text("old", encoding="utf-8")
    home = gem_home.ensure_home(template=seed)
    _twin_templates(env, tmp_path, monkeypatch, "a", "b")
    with pytest.raises(gem_home.TemplateDiverged):
        gem_home.ensure_home_report(refresh=True)
    assert (home / "AGENTS.md").read_text() == "old"


def test_default_template_resolves_from_mirror_shaped_content_root(migrate_env, env, tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    _, _, write = env
    doe = tmp_path / "doe"
    tpl = doe / "coordinator" / "templates" / "group-em-home" / "home-CLAUDE.md"
    tpl.parent.mkdir(parents=True)
    tpl.write_text("doe seed", encoding="utf-8")
    write(f'[repos]\ncontent_root = "{_toml_path(doe)}"\n')
    assert gem_home.default_template() == tpl
    home, outcome = gem_home.ensure_home_outcome()
    assert outcome == "seeded"
    assert (home / "AGENTS.md").read_text() == "doe seed"
    assert gem_home.ensure_home_outcome()[1] == "kept"


def test_default_template_none_reports_no_template(migrate_env, env, tmp_path, monkeypatch):
    _, _, write = env
    empty = tmp_path / "empty-root"
    empty.mkdir()
    write(f'[repos]\ncontent_root = "{_toml_path(empty)}"\n')
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    assert gem_home.default_template() is None
    home, outcome = gem_home.ensure_home_outcome()
    assert outcome == "no-template"
    assert not (home / "AGENTS.md").exists()


def test_ensure_home_migrates_legacy_first(migrate_env, tmp_path):
    (migrate_env / "general-work").mkdir()
    home = gem_home.ensure_home(template=tmp_path / "absent.md")
    assert home == migrate_env / "group-em"
    assert not (migrate_env / "general-work").exists()


def test_remote_status_recorded_url_skips_gh_probe(env, monkeypatch):
    _, _, write = env
    write('[coordinator]\ngroup_em_home_remote_url = "https://example.invalid/g.git"\n')

    def boom(*a, **k):
        raise AssertionError("gh probed")

    monkeypatch.setattr(gem_home.shutil, "which", boom)
    assert gem_home.remote_status() == ("https://example.invalid/g.git", None)


def test_remote_status_gh_absent(env, monkeypatch):
    monkeypatch.setattr(gem_home.shutil, "which", lambda n: None)
    assert gem_home.remote_status() == (None, "gh-absent")


def test_remote_status_gh_unauthenticated_and_ready(env, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(gem_home.shutil, "which", lambda n: "gh")
    monkeypatch.setattr(gem_home.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=1))
    assert gem_home.remote_status() == (None, "gh-unauthenticated")
    monkeypatch.setattr(gem_home.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0))
    assert gem_home.remote_status() == (None, "declined")


def test_remote_status_declined_key_skips_probe(env, monkeypatch):
    _, _, write = env
    write('[coordinator]\ngroup_em_home_remote_declined = "true"\n')
    monkeypatch.setattr(gem_home.shutil, "which", lambda n: "gh")
    assert gem_home.remote_status() == (None, "declined")


def test_ensure_home_refuses_checkout(env, tmp_path):
    _, _, write = env
    checkout = tmp_path / "checkout"
    (checkout / ".git").mkdir(parents=True)
    write(f'[coordinator]\ngroup_em_home = "{_toml_path(checkout / "h")}"\n')
    with pytest.raises(gem_home.HomeRefused):
        gem_home.ensure_home()
    assert not (checkout / "h").exists()


def test_refresh_never_drops_a_gitignore_line(migrate_env, tmp_path):
    tpl = tmp_path / "tpl.md"
    tpl.write_text("seed", encoding="utf-8")
    home = gem_home.ensure_home(template=tpl)
    seeded = [".secrets/", "scratch/", "state/group-em-watch*", "custom-rule", "!keep"]
    (home / ".gitignore").write_text("\n".join(seeded), encoding="utf-8")  # no trailing newline
    gem_home.ensure_home(template=tpl, refresh=True)
    lines = (home / ".gitignore").read_text().splitlines()
    assert lines[: len(seeded)] == seeded
    assert set(gem_home._IGNORED) <= set(lines)


def _tpl(tmp_path, text="seed v1"):
    tpl = tmp_path / "tpl.md"
    tpl.write_text(text, encoding="utf-8")
    return tpl


def test_fresh_home_seeds_agents_md_and_never_claude_md(migrate_env, tmp_path):
    home = gem_home.ensure_home(template=_tpl(tmp_path))
    assert (home / "AGENTS.md").read_text() == "seed v1"
    assert not (home / "CLAUDE.md").exists()


def test_edited_claude_md_becomes_byte_identical_agents_md(migrate_env, tmp_path):
    tpl = _tpl(tmp_path)
    home = gem_home.resolve_home()
    home.mkdir(parents=True)
    body = b"PM-ruled\r\ncontent \xff\xfe\r\n"
    (home / "CLAUDE.md").write_bytes(body)
    rep = gem_home.ensure_home_report(template=tpl)
    assert (home / "AGENTS.md").read_bytes() == body
    assert not (home / "CLAUDE.md").exists()
    assert rep["seed"] == "kept"


@pytest.mark.parametrize("via", ["template", "record", "manifest"])
def test_reseeded_claude_md_equal_to_a_known_version_is_removed_not_appended(migrate_env, tmp_path, via):
    import hashlib

    tpl = _tpl(tmp_path, "seed v2")
    home = gem_home.ensure_home(template=tpl)
    agents = (home / "AGENTS.md").read_bytes()
    stale = {"template": "seed v2", "record": "seed v1", "manifest": "seed v0\n"}[via]
    if via == "record":
        (home / gem_home.SEEDED_RECORD).write_text(stale, encoding="utf-8")
    if via == "manifest":
        digest = hashlib.sha256(stale.encode("utf-8")).hexdigest()
        (tmp_path / gem_home.KNOWN_VERSIONS_MANIFEST).write_text(f"{digest} abc\n", encoding="utf-8")
    (home / "CLAUDE.md").write_bytes(stale.encode("utf-8"))
    gem_home.ensure_home(template=tpl)
    assert not (home / "CLAUDE.md").exists()
    assert (home / "AGENTS.md").read_bytes() == agents


def test_edited_claude_md_beside_agents_md_is_appended_once(migrate_env, tmp_path):
    tpl = _tpl(tmp_path)
    home = gem_home.ensure_home(template=tpl)
    (home / "CLAUDE.md").write_bytes(b"local\n")
    gem_home.ensure_home(template=tpl)
    merged = (home / "AGENTS.md").read_bytes()
    assert merged == b"seed v1\n\nlocal\n" and not (home / "CLAUDE.md").exists()
    gem_home.ensure_home(template=tpl)
    assert (home / "AGENTS.md").read_bytes() == merged


def test_plain_ensure_with_agents_md_never_raises_template_diverged(migrate_env, env, tmp_path, monkeypatch):
    home = gem_home.ensure_home(template=_tpl(tmp_path))
    _twin_templates(env, tmp_path, monkeypatch, "a", "b")
    (home / "CLAUDE.md").write_bytes(b"a")
    rep = gem_home.ensure_home_report()
    assert rep["seed"] == "kept" and not (home / "CLAUDE.md").exists()
    assert gem_home.ensure_home_report()["seed"] == "kept"


def test_blocked_migration_leaves_both_and_names_the_file(migrate_env, tmp_path, capsys):
    home = gem_home.ensure_home(template=_tpl(tmp_path))
    (home / "CLAUDE.md").mkdir()
    capsys.readouterr()
    rep = gem_home.ensure_home_report(template=_tpl(tmp_path), refresh=True)
    assert rep["seed"] == "kept"
    assert (home / "CLAUDE.md").is_dir() and (home / "AGENTS.md").is_file()
    assert str(home / "CLAUDE.md") in capsys.readouterr().err


def test_refresh_saves_non_utf8_agents_md_bytes_before_replacing(migrate_env, tmp_path):
    import hashlib

    tpl = _tpl(tmp_path)
    home = gem_home.ensure_home(template=tpl)
    raw = b"caf\xe9 \xff local\n"
    (home / "AGENTS.md").write_bytes(raw)
    tpl.write_text("seed v2", encoding="utf-8")
    rep = gem_home.ensure_home_report(template=tpl, refresh=True)
    assert rep["seed"] == "replaced-diverged"
    assert rep["diverged_copy"].name == hashlib.sha256(raw).hexdigest()[:16] + ".md"
    assert rep["diverged_copy"].read_bytes() == raw
    assert (home / "AGENTS.md").read_text() == "seed v2"


def test_refresh_non_utf8_agents_md_is_kept_when_the_save_fails(migrate_env, tmp_path, monkeypatch):
    tpl = _tpl(tmp_path)
    home = gem_home.ensure_home(template=tpl)
    raw = b"caf\xe9 \xff local\n"
    (home / "AGENTS.md").write_bytes(raw)

    def _boom(self, *a, **k):
        raise OSError("disk full")

    with monkeypatch.context() as m:
        m.setattr(Path, "write_bytes", _boom)
        rep = gem_home.ensure_home_report(template=tpl, refresh=True)
    assert rep["seed"] == "kept-diverged"
    assert (home / "AGENTS.md").read_bytes() == raw
