"""main()-level re-enroll tests: a re-enroll with no root keeps the last enrolled source or writes nothing."""
import hashlib
import importlib.util
import io
import shutil
import types
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "unimatrix-install.py"
_spec = importlib.util.spec_from_file_location("unimatrix_install_enroll_source_main", _SRC)
ui = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ui)

_HOSTS = ["codex", "grok", "agy", "mistral"]


def _touch(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _flat_source(base):
    """Flat published layout: skills, the peer template and standing doctrine all under `base`."""
    _touch(base / "skills" / "live-peers" / "SKILL.md", "---\nname: live-peers\n---\n# live peers\n")
    _touch(base / "skills" / "codex-core-skills.txt", "live-peers\n")
    _touch(base / "templates" / "unimatrix" / "peer-doctrine.md", "peer {SEND} {INVOKE} {SKILLS_ROOT}\n")
    _touch(base / "templates" / "global-doctrine" / "CLAUDE.md", "# doctrine\n")
    _touch(base / "templates" / "global-doctrine" / "rules" / "rules.md", "- a rule\n")
    return base


def _doe_source(base):
    """DoE authoring layout: global-doctrine beside coordinator/ (skills, peer template)."""
    root = base / "coordinator"
    _touch(root / "skills" / "live-peers" / "SKILL.md", "---\nname: live-peers\n---\n# live peers\n")
    _touch(root / "templates" / "unimatrix" / "peer-doctrine.md", "peer {SEND} {INVOKE} {SKILLS_ROOT}\n")
    _touch(base / "global-doctrine" / "CLAUDE.md", "# doctrine\n")
    _touch(base / "global-doctrine" / "rules" / "rules.md", "- a rule\n")
    return base, root


def _snapshot(tmp_path):
    """sha256 of every file under the managed roots (home, host roots, settings home)."""
    shot = {}
    for sub in ("home", "host-roots", "settings"):
        base = tmp_path / sub
        for p in sorted(base.rglob("*")) if base.exists() else []:
            if p.is_file():
                shot[str(p)] = hashlib.sha256(p.read_bytes()).hexdigest()
    return shot


@pytest.fixture()
def box(tmp_path, monkeypatch):
    from coordinator_core.install import host_install_agy as hia
    from coordinator_core.install import host_install_grok as hig
    from coordinator_core.install import host_install_codex

    for key in ("CLAUDE_PLUGIN_ROOT", "COORDINATOR_DISABLE_MACHINE_MUTATION", "XDG_CONFIG_HOME", "MUSE_HOME",
                "COORDINATOR_ENGINE_ROOT", "ANTIGRAVITY_APP_DATA_DIR", "AGY_BRAIN_DIR"):
        monkeypatch.delenv(key, raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    for variable, name in (("VIBE_HOME", "vibe"), ("CODEX_HOME", "codex"), ("GROK_HOME", "grok"),
                           ("CLAUDE_HOME", "claude")):
        monkeypatch.setenv(variable, str(tmp_path / "host-roots" / name))

    empty = tmp_path / "empty-install" / "coordinator"
    empty.mkdir(parents=True)
    monkeypatch.setattr(ui, "PLUGIN_ROOT", empty)
    monkeypatch.setattr(ui, "SKILLS_ROOT", empty / "skills")
    pointer = {"value": ""}
    monkeypatch.setattr(ui, "_content_root_pointer", lambda: (pointer["value"], ["<pointer file>"] if pointer["value"] else []))

    engine = _SRC.parents[2]
    monkeypatch.setattr(ui, "resolve_engine_root", lambda: (str(engine), "test"))
    monkeypatch.setattr(ui, "_pin_file_present", lambda: True)
    monkeypatch.setattr(ui, "host_present", lambda host: True)
    monkeypatch.setattr(ui, "external_session_capability", lambda root: (True, "ready"))
    monkeypatch.setattr(ui, "link_grok_local_bin", lambda *a, **k: "skipped")
    monkeypatch.setattr(ui, "trust_codex_hook", lambda hp, **kw: (True, "verified"))
    monkeypatch.setattr(ui, "launcher_sac_blocked", lambda: True)
    monkeypatch.setattr(ui, "_pin_value", lambda: ui.sys.executable)
    monkeypatch.setattr(ui, "_resolve_agy_plugin_root", lambda explicit=None: Path(explicit))

    def stage(args, out, dest=None):
        tree = Path(args.out)
        _touch(tree / "plugin.json", '{"version": "1"}')
        return True

    monkeypatch.setattr(ui, "_write_agy_plugin_tree", stage)
    registered = set()

    def register(tree=None, *, check=False, **kw):
        tree = Path(tree)
        if tree in registered:
            return hia.PluginRegistration(hia.PLUGIN_CURRENT, tree)
        if check:
            return hia.PluginRegistration(hia.PLUGIN_WOULD_REGISTER, tree)
        registered.add(tree)
        return hia.PluginRegistration(hia.PLUGIN_REGISTERED, tree)

    monkeypatch.setattr(hia, "register_plugin", register)
    monkeypatch.setattr(hig, "reconcile_plugin", lambda source, *, check=False, **kw: hig.PluginApply(hig.PLUGIN_CURRENT, "coordinator", ()))
    monkeypatch.setattr(hig, "default_checkouts", lambda *a, **k: [engine])
    return types.SimpleNamespace(tmp=tmp_path, pointer=pointer)


def _main(argv):
    out = io.StringIO()
    return ui.main(argv, out=out), out.getvalue()


def _enrolled(tmp_path, host):
    return ui._read_enrolled_source(tmp_path / "settings" / "unimatrix", host)


@pytest.mark.parametrize("host", _HOSTS)
def test_reenroll_with_no_root_keeps_the_last_enrolled_source(box, host):
    root = _flat_source(box.tmp / "published")
    rc, text = _main(["--enroll-runtime", "--hosts", host, "--plugin-root", str(root)])
    assert rc == 0, text
    assert _enrolled(box.tmp, host) == root.absolute()
    first = _snapshot(box.tmp)
    assert any(str(root / "skills") in Path(p).read_text(encoding="utf-8", errors="ignore") for p in first)

    rc, text = _main(["--enroll-runtime", "--hosts", host])
    assert rc == 0, text
    assert _enrolled(box.tmp, host) == root.absolute()
    assert _snapshot(box.tmp) == first


@pytest.mark.parametrize("host", _HOSTS)
def test_reenroll_after_the_prior_root_is_gone_exits_nonzero_and_writes_nothing(box, host):
    root = _flat_source(box.tmp / "published")
    rc, text = _main(["--enroll-runtime", "--hosts", host, "--plugin-root", str(root)])
    assert rc == 0, text
    shutil.rmtree(root)
    before = _snapshot(box.tmp)

    rc, text = _main(["--enroll-runtime", "--hosts", host])
    assert rc != 0
    assert "plugin source unresolved" in text and "last enrolled" in text
    assert _snapshot(box.tmp) == before


@pytest.mark.parametrize("host", _HOSTS)
def test_enroll_with_no_root_and_no_record_exits_nonzero_and_writes_nothing(box, host):
    before = _snapshot(box.tmp)
    rc, text = _main(["--enroll-runtime", "--hosts", host])
    assert rc != 0 and "plugin source unresolved" in text
    assert _snapshot(box.tmp) == before


@pytest.mark.parametrize("layout", ["flat", "doe"])
def test_codex_pointer_without_plugin_root_resolves_one_root_and_reruns_unchanged(box, layout):
    if layout == "flat":
        pointed = _flat_source(box.tmp / "published")
    else:
        pointed, _ = _doe_source(box.tmp / "doe")
    box.pointer["value"] = str(pointed)

    rc, text = _main(["--enroll-runtime", "--hosts", "codex"])
    assert rc == 0, text
    rc, text = _main(["--enroll-runtime", "--hosts", "codex", "--check"])
    assert rc == 0, text
    assert "peer_doctrine=current" in text
    after = _snapshot(box.tmp)

    rc, text = _main(["--enroll-runtime", "--hosts", "codex"])
    assert rc == 0, text
    assert _snapshot(box.tmp) == after
