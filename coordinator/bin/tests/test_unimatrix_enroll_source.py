"""Resolver and record tests for the enroll-source chooser in unimatrix-install.py."""
import importlib.util
import io
import shutil
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "unimatrix-install.py"
_spec = importlib.util.spec_from_file_location("unimatrix_install_enroll_source", _SRC)
ui = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ui)


def _touch(path, text="x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def make_doe(base):
    """DoE authoring layout: <base>/global-doctrine beside <base>/coordinator (skills, template)."""
    root = base / "coordinator"
    _touch(root / "skills" / "live-peers" / "SKILL.md")
    _touch(root / "templates" / "unimatrix" / "peer-doctrine.md")
    _touch(base / "global-doctrine" / "CLAUDE.md")
    return base, root


def make_flat(base, doctrine_name="CLAUDE.md"):
    """Flat published layout: everything under <base>, doctrine in templates/global-doctrine."""
    _touch(base / "skills" / "live-peers" / "SKILL.md")
    _touch(base / "templates" / "unimatrix" / "peer-doctrine.md")
    _touch(base / "templates" / "global-doctrine" / doctrine_name)
    return base


@pytest.fixture(autouse=True)
def closed_environment(monkeypatch, tmp_path):
    empty = tmp_path / "empty-install" / "bin-parent"
    empty.mkdir(parents=True)
    monkeypatch.setattr(ui, "PLUGIN_ROOT", empty)
    monkeypatch.setattr(ui, "SKILLS_ROOT", empty / "skills")
    monkeypatch.setattr(ui, "_content_root_pointer", lambda: ("", ["<no pointer>"]))
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)


def test_explicit_root_wins_over_pointer(tmp_path, monkeypatch):
    explicit = make_flat(tmp_path / "explicit")
    _, content_root = make_doe(tmp_path / "doe")
    monkeypatch.setattr(ui, "_content_root_pointer", lambda: (str(tmp_path / "doe"), []))
    src = ui._enroll_source("codex", str(explicit), tmp_path / "dest")
    assert src.root == explicit.absolute()
    assert src.skills == explicit.absolute() / "skills"
    assert "--plugin-root" in src.origin


def test_explicit_root_that_fails_raises_without_falling_through(tmp_path, monkeypatch):
    bare = tmp_path / "bare"
    bare.mkdir()
    flat = make_flat(tmp_path / "flat")
    monkeypatch.setattr(ui, "_content_root_pointer", lambda: (str(flat), []))
    with pytest.raises(ui.EnrollSourceUnresolved, match="bare"):
        ui._enroll_source("codex", str(bare), tmp_path / "dest")


def test_env_root_is_the_explicit_rung(tmp_path, monkeypatch):
    flat = make_flat(tmp_path / "flat")
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(flat))
    assert ui._enroll_source("codex", None, tmp_path / "dest").origin.startswith("CLAUDE_PLUGIN_ROOT")
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(tmp_path / "missing"))
    with pytest.raises(ui.EnrollSourceUnresolved):
        ui._enroll_source("codex", None, tmp_path / "dest")


def test_pointer_resolves_doe_layout_from_one_root(tmp_path, monkeypatch):
    base, root = make_doe(tmp_path / "doe")
    monkeypatch.setattr(ui, "_content_root_pointer", lambda: (str(base), []))
    src = ui._enroll_source("codex", None, tmp_path / "dest")
    assert src.root == root.absolute()
    assert src.skills == root.absolute() / "skills"
    assert src.template == root.absolute() / "templates" / "unimatrix" / "peer-doctrine.md"
    assert src.doctrine_root == base.absolute()


def test_pointer_resolves_flat_published_layout_from_one_root(tmp_path, monkeypatch):
    flat = make_flat(tmp_path / "flat")
    monkeypatch.setattr(ui, "_content_root_pointer", lambda: (str(flat), []))
    src = ui._enroll_source("codex", None, tmp_path / "dest")
    assert src.root == flat.absolute()
    assert src.doctrine_root == flat.absolute() / "templates"
    assert src.template.is_file() and src.skills.is_dir()


def test_resolve_doctrine_pointer_accepts_flat_templates_layout(tmp_path, monkeypatch):
    flat = make_flat(tmp_path / "flat")
    monkeypatch.setattr(ui, "_content_root_pointer", lambda: (str(flat), []))
    root, rung, _ = ui.resolve_doctrine()
    assert root == flat / "templates" and rung == "published root pointer"


def test_resolve_doctrine_still_refuses_pointer_without_doctrine(tmp_path, monkeypatch):
    bare = tmp_path / "bare"
    bare.mkdir()
    monkeypatch.setattr(ui, "_content_root_pointer", lambda: (str(bare), []))
    assert ui.resolve_doctrine()[0] is None


def test_pointer_missing_template_does_not_resolve(tmp_path, monkeypatch):
    flat = make_flat(tmp_path / "flat")
    (flat / "templates" / "unimatrix" / "peer-doctrine.md").unlink()
    monkeypatch.setattr(ui, "_content_root_pointer", lambda: (str(flat), []))
    with pytest.raises(ui.EnrollSourceUnresolved):
        ui._enroll_source("codex", None, tmp_path / "dest")


def test_beside_install_rung(tmp_path, monkeypatch):
    flat = make_flat(tmp_path / "install")
    monkeypatch.setattr(ui, "PLUGIN_ROOT", flat)
    assert ui._enroll_source("codex", None, tmp_path / "dest").origin.startswith("beside install")


def test_last_enrolled_source_used_when_nothing_else_resolves(tmp_path):
    flat = make_flat(tmp_path / "flat")
    dest = tmp_path / "dest"
    ui._record_enrolled_source(dest, "codex", flat)
    src = ui._enroll_source("codex", None, dest)
    assert src.root == flat.absolute()
    assert src.origin.startswith("last enrolled")


def test_record_is_per_host(tmp_path):
    flat = make_flat(tmp_path / "flat")
    dest = tmp_path / "dest"
    ui._record_enrolled_source(dest, "codex", flat)
    assert ui._read_enrolled_source(dest, "codex") == flat
    assert ui._read_enrolled_source(dest, "grok") is None
    with pytest.raises(ui.EnrollSourceUnresolved):
        ui._enroll_source("grok", None, dest)
    ui._record_enrolled_source(dest, "grok", flat)
    assert ui._read_enrolled_source(dest, "codex") == flat


def test_deleted_recorded_source_raises_naming_every_rung(tmp_path, monkeypatch):
    flat = make_flat(tmp_path / "flat")
    dest = tmp_path / "dest"
    ui._record_enrolled_source(dest, "codex", flat)
    shutil.rmtree(flat)
    monkeypatch.setattr(ui, "_content_root_pointer", lambda: (str(tmp_path / "ptr"), ["ptrfile"]))
    with pytest.raises(ui.EnrollSourceUnresolved) as err:
        ui._enroll_source("codex", None, dest)
    text = str(err.value)
    for rung in ("--plugin-root", "CLAUDE_PLUGIN_ROOT", str(tmp_path / "ptr"), "ptrfile",
                 str(tmp_path / "empty-install"), f"last enrolled {flat}"):
        assert rung in text


def test_resolution_and_read_write_nothing(tmp_path):
    dest = tmp_path / "dest"
    with pytest.raises(ui.EnrollSourceUnresolved):
        ui._enroll_source("codex", None, dest)
    assert not dest.exists()


def test_corrupt_record_is_ignored(tmp_path):
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "enrolled-source.json").write_text("{not json", encoding="utf-8")
    assert ui._read_enrolled_source(dest, "codex") is None
    ui._record_enrolled_source(dest, "codex", tmp_path)
    assert ui._read_enrolled_source(dest, "codex") == tmp_path


def test_agents_md_only_package_resolves_through_enroll_source_and_resolve_doctrine(tmp_path):
    flat = make_flat(tmp_path / "flat", "AGENTS.md")
    assert not (flat / "templates" / "global-doctrine" / "CLAUDE.md").exists()
    src = ui._enroll_source("codex", str(flat), tmp_path / "dest")
    assert src.doctrine_root == flat.absolute() / "templates"
    root, rung, _ = ui.resolve_doctrine(str(flat))
    assert root == flat / "templates" and rung == "--plugin-root"


def test_agents_md_only_doe_layout_resolves(tmp_path, monkeypatch):
    base, root = make_doe(tmp_path / "doe")
    (base / "global-doctrine" / "CLAUDE.md").rename(base / "global-doctrine" / "AGENTS.md")
    monkeypatch.setattr(ui, "_content_root_pointer", lambda: (str(base), []))
    assert ui._enroll_source("codex", None, tmp_path / "dest").doctrine_root == base.absolute()
    assert ui.resolve_doctrine()[0] == base


def test_package_with_neither_doctrine_name_is_refused_naming_agents_md(tmp_path):
    flat = make_flat(tmp_path / "flat")
    (flat / "templates" / "global-doctrine" / "CLAUDE.md").unlink()
    with pytest.raises(ui.EnrollSourceUnresolved, match="AGENTS.md"):
        ui._enroll_source("codex", str(flat), tmp_path / "dest")
    assert ui.resolve_doctrine(str(flat))[0] is None


def test_agents_md_source_wins_over_legacy_claude_md_in_the_same_dir(tmp_path):
    flat = make_flat(tmp_path / "flat", "AGENTS.md")
    _touch(flat / "templates" / "global-doctrine" / "CLAUDE.md", "legacy")
    slots = ui._doctrine_slots()
    assert slots.doctrine_source_file(flat / "templates" / "global-doctrine").name == "AGENTS.md"


def test_agents_md_only_pointer_enrolls_codex_and_installs_the_block(tmp_path, monkeypatch):
    flat = make_flat(tmp_path / "flat", "AGENTS.md")
    _touch(flat / "templates" / "global-doctrine" / "AGENTS.md", "agents doctrine marker\n")
    _touch(flat / "templates" / "unimatrix" / "peer-doctrine.md", "peer {SEND} {INVOKE} {SKILLS_ROOT}\n")
    _touch(flat / "templates" / "global-doctrine" / "rules" / "rules.md", "- a rule\n")
    monkeypatch.setattr(ui, "_content_root_pointer", lambda: (str(flat), []))
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(ui, "host_present", lambda name: True)
    monkeypatch.setattr(ui, "external_session_capability", lambda root: (True, "ready"))
    monkeypatch.setattr(ui, "install_scripts", lambda *a: [])
    monkeypatch.setattr(ui, "trust_codex_hook", lambda hp, **kw: (True, "verified"))

    out = io.StringIO()
    assert ui.enroll_codex_runtime(tmp_path / "engine", consent=True, out=out) == 0, out.getvalue()

    text = ui.codex_rules_path().read_text(encoding="utf-8")
    assert "agents doctrine marker" in text
    assert "global-doctrine/ not found" not in out.getvalue()


def test_flat_published_pointer_enrolls_codex_with_no_plugin_root_and_rerun_is_stable(tmp_path, monkeypatch):
    flat = make_flat(tmp_path / "flat")
    _touch(flat / "templates" / "unimatrix" / "peer-doctrine.md", "peer {SEND} {INVOKE} {SKILLS_ROOT}\n")
    _touch(flat / "templates" / "global-doctrine" / "rules" / "rules.md", "- a rule\n")
    monkeypatch.setattr(ui, "_content_root_pointer", lambda: (str(flat), []))
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(ui, "host_present", lambda name: True)
    monkeypatch.setattr(ui, "external_session_capability", lambda root: (True, "ready"))
    monkeypatch.setattr(ui, "install_scripts", lambda *a: [])
    monkeypatch.setattr(ui, "trust_codex_hook", lambda hp, **kw: (True, "verified"))
    engine = tmp_path / "engine"

    out = io.StringIO()
    assert ui.enroll_codex_runtime(engine, consent=True, out=out) == 0, out.getvalue()
    rules = ui.codex_rules_path()
    hooks = ui.codex_hooks_path()
    after_apply = (rules.read_bytes(), hooks.read_bytes())

    out = io.StringIO()
    assert ui.enroll_codex_runtime(engine, check=True, out=out) == 0, out.getvalue()
    assert "peer_doctrine=current" in out.getvalue()

    out = io.StringIO()
    assert ui.enroll_codex_runtime(engine, consent=True, out=out) == 0, out.getvalue()
    assert (rules.read_bytes(), hooks.read_bytes()) == after_apply
