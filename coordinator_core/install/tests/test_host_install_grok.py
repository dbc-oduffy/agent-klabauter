"""host_install_grok.apply: trust tables appended, existing bytes kept, idempotent, lock-gated, check mode."""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from coordinator_core.install import host_install_grok as hig
from coordinator_core.testing import git_setup
from coordinator_core.install.host_install_agy import HostInstallRefused
from coordinator_core.win_portability import no_console_creationflags


@pytest.fixture(autouse=True)
def _mutation_allowed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The suite sets COORDINATOR_DISABLE_MACHINE_MUTATION=1; these tests write only under tmp_path.
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))


def _managed(tmp_path: Path, name: str = "coord-demo") -> Path:
    return tmp_path / "settings" / "unimatrix" / "grok-plugin" / name


def _beside(tmp_path: Path) -> list[str]:
    """What lies in the managed folder's parent, without the rebuild lock, which stays in place."""
    return sorted(p.name for p in _managed(tmp_path).parent.iterdir() if p.suffix != ".lock")


def _env(tmp_path: Path, **extra: str) -> dict[str, str]:
    env = {"PATH": str(tmp_path / "emptybin"), "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
    env.update(extra)
    return env


def _file(tmp_path: Path) -> Path:
    return tmp_path / ".grok" / "trusted_folders.toml"


def _dirs(tmp_path: Path) -> tuple[Path, Path]:
    a, b = tmp_path / "repo-a", tmp_path / "repo-b"
    a.mkdir()
    b.mkdir()
    return a, b


def test_publish_workflow_stubs_links_js_and_leaves_a_personal_file(tmp_path: Path) -> None:
    plugin = tmp_path / "plugin" / "workflows"
    plugin.mkdir(parents=True)
    (plugin / "bug-blitz.js").write_text("export const meta = {}\n", encoding="utf-8")
    (plugin / "engine-ask.js").write_text("export const meta = {}\n", encoding="utf-8")
    (plugin / "plan-blitz.mjs").write_text("not a grok workflow\n", encoding="utf-8")
    home = tmp_path / ".grok"
    (home / "workflows").mkdir(parents=True)
    personal = home / "workflows" / "bug-blitz.js"
    personal.write_text("mine\n", encoding="utf-8")
    notes = hig.publish_workflow_stubs(home, tmp_path / "plugin")
    assert personal.read_text(encoding="utf-8") == "mine\n"
    link = home / "workflows" / "engine-ask.js"
    assert link.is_symlink() and link.resolve() == (plugin / "engine-ask.js").resolve()
    assert not (home / "workflows" / "plan-blitz.js").exists()
    assert "left existing workflow bug-blitz.js" in notes
    again = hig.publish_workflow_stubs(home, tmp_path / "plugin")
    assert "workflow engine-ask.js already linked" in again


def test_fresh_home_writes_a_trusted_table_per_checkout(tmp_path: Path) -> None:
    a, b = _dirs(tmp_path)
    r = hig.apply(tmp_path, _env(tmp_path), checkouts=[a, b], now=1700000000)
    assert r.mcp == hig.MCP_WRITTEN
    assert r.config_path == _file(tmp_path)
    folders = tomllib.loads(_file(tmp_path).read_text())["folders"]
    assert folders == {
        str(a.resolve()): {"trusted": True, "decided_at": 1700000000},
        str(b.resolve()): {"trusted": True, "decided_at": 1700000000},
    }
    assert isinstance(folders[str(a.resolve())]["decided_at"], int)
    assert not (tmp_path / ".grok" / hig.LOCK_FILE).exists()


def test_existing_tables_are_kept_byte_for_byte_and_not_redecided(tmp_path: Path) -> None:
    a, b = _dirs(tmp_path)
    pre = f"[folders.'{a.resolve()}']\ntrusted = false\ndecided_at = 5\n".encode()
    _file(tmp_path).parent.mkdir()
    _file(tmp_path).write_bytes(pre)
    r = hig.apply(tmp_path, _env(tmp_path), checkouts=[a, b], now=9)
    assert r.mcp == hig.MCP_WRITTEN
    got = _file(tmp_path).read_bytes()
    assert got.startswith(pre)
    folders = tomllib.loads(got.decode())["folders"]
    assert folders[str(a.resolve())] == {"trusted": False, "decided_at": 5}
    assert folders[str(b.resolve())] == {"trusted": True, "decided_at": 9}


def test_missing_trailing_newline_still_parses(tmp_path: Path) -> None:
    a, _ = _dirs(tmp_path)
    _file(tmp_path).parent.mkdir()
    _file(tmp_path).write_bytes(b"[other]\nx = 1")
    hig.apply(tmp_path, _env(tmp_path), checkouts=[a], now=1)
    doc = tomllib.loads(_file(tmp_path).read_text())
    assert doc["other"] == {"x": 1}
    assert str(a.resolve()) in doc["folders"]


def test_rerun_is_byte_identical(tmp_path: Path) -> None:
    a, b = _dirs(tmp_path)
    hig.apply(tmp_path, _env(tmp_path), checkouts=[a, b], now=1)
    first = _file(tmp_path).read_bytes()
    r = hig.apply(tmp_path, _env(tmp_path), checkouts=[a, b], now=2)
    assert r.mcp == hig.MCP_CURRENT
    assert _file(tmp_path).read_bytes() == first


def test_held_lock_skips_with_a_deferral_note_and_writes_nothing(tmp_path: Path) -> None:
    import os

    a, _ = _dirs(tmp_path)
    lock = tmp_path / ".grok" / hig.LOCK_FILE
    lock.parent.mkdir()
    lock.write_text("held")
    holder = os.open(lock, os.O_RDWR)
    try:
        assert hig._try_lock(holder)
        r = hig.apply(tmp_path, _env(tmp_path), checkouts=[a])
        assert r.mcp == hig.MCP_SKIPPED
        assert any("deferred" in n and "held" in n for n in r.notes)
        assert not _file(tmp_path).exists()
    finally:
        hig._unlock(holder)
        os.close(holder)
    assert lock.read_text() == "held"


def test_persistent_unheld_lock_file_is_taken_by_advisory_lock_and_never_removed(tmp_path: Path) -> None:
    # Grok's other *.lock files persist between runs (advisory-lock files), so an existing unheld
    # lock must not block the write, and a lock this writer did not create is never unlinked.
    a, _ = _dirs(tmp_path)
    lock = tmp_path / ".grok" / hig.LOCK_FILE
    lock.parent.mkdir()
    lock.write_text("grok-owned")
    r = hig.apply(tmp_path, _env(tmp_path), checkouts=[a], now=1)
    assert r.mcp == hig.MCP_WRITTEN
    assert str(a.resolve()) in tomllib.loads(_file(tmp_path).read_text())["folders"]
    assert lock.read_text() == "grok-owned"


def test_old_lock_is_not_removed_by_age(tmp_path: Path) -> None:
    import os
    import time

    a, _ = _dirs(tmp_path)
    lock = tmp_path / ".grok" / hig.LOCK_FILE
    lock.parent.mkdir()
    lock.write_text("old")
    old = time.time() - 86400
    os.utime(lock, (old, old))
    hig.apply(tmp_path, _env(tmp_path), checkouts=[a], now=1)
    assert lock.exists()


def test_check_mode_writes_nothing(tmp_path: Path) -> None:
    a, _ = _dirs(tmp_path)
    r = hig.apply(tmp_path, _env(tmp_path), check=True, checkouts=[a])
    assert r.mcp == hig.MCP_WOULD_WRITE
    assert not (tmp_path / ".grok").exists()


def test_path_with_single_quote_is_skipped_with_a_note(tmp_path: Path) -> None:
    quoted = tmp_path / "it's"
    quoted.mkdir()
    ok, _ = _dirs(tmp_path)
    r = hig.apply(tmp_path, _env(tmp_path), checkouts=[quoted, ok], now=1)
    assert r.mcp == hig.MCP_WRITTEN
    assert any("quote" in n for n in r.notes)
    assert list(tomllib.loads(_file(tmp_path).read_text())["folders"]) == [str(ok.resolve())]


def test_malformed_file_is_left_byte_identical(tmp_path: Path) -> None:
    a, _ = _dirs(tmp_path)
    _file(tmp_path).parent.mkdir()
    _file(tmp_path).write_bytes(b"[folders.\nnot toml")
    r = hig.apply(tmp_path, _env(tmp_path), checkouts=[a])
    assert r.mcp == hig.MCP_MALFORMED
    assert _file(tmp_path).read_bytes() == b"[folders.\nnot toml"
    assert not (tmp_path / ".grok" / hig.LOCK_FILE).exists()


def test_grok_home_override_wins(tmp_path: Path) -> None:
    a, _ = _dirs(tmp_path)
    gh = tmp_path / "elsewhere"
    r = hig.apply(tmp_path, _env(tmp_path, GROK_HOME=str(gh)), checkouts=[a], now=1)
    assert r.config_path == gh / "trusted_folders.toml"
    assert r.config_path.exists()
    assert not _file(tmp_path).exists()


def test_mutation_switch_refuses_the_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    a, _ = _dirs(tmp_path)
    monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
    with pytest.raises(HostInstallRefused):
        hig.apply(tmp_path, _env(tmp_path), checkouts=[a])
    assert not _file(tmp_path).exists()
    assert not (tmp_path / ".grok" / hig.LOCK_FILE).exists()


def test_default_checkouts_include_the_agent_klabauter_root(tmp_path: Path) -> None:
    root = tmp_path / "agent-klabauter"
    root.mkdir()
    assert root in hig.default_checkouts(root)


class FakeGrok:
    """The `grok plugin` / `grok inspect` behaviour observed on grok 1.0.92, driven against a private GROK_HOME.

    Observed: install of an already-registered source key exits 1; uninstall by name removes the first
    registry entry carrying the name; update of a local plugin prints "already live" and exits 0 without
    refreshing the copy; any change to `plugins.enabled` rewrites config.toml without its comments.
    """

    def __init__(self, home: Path) -> None:
        self.dir = home / ".grok"
        self.calls: list[list[str]] = []
        self.fail: str | None = None
        self.mangle_config = False
        self.untrusted = False

    @property
    def registry(self) -> Path:
        return self.dir / "installed-plugins" / "registry.json"

    def _repos(self) -> dict:
        return json.loads(self.registry.read_text())["repos"] if self.registry.exists() else {}

    def _save(self, repos: dict) -> None:
        self.registry.parent.mkdir(parents=True, exist_ok=True)
        self.registry.write_text(json.dumps({"version": 1, "repos": repos}, indent=2))

    def __call__(self, argv, env):
        args = list(argv[1:])
        self.calls.append(args)
        if args[:1] == ["inspect"]:
            return 0, json.dumps(self._inspect())
        if len(args) > 1 and self.fail == args[1]:
            return 1, f"Error: {args[1]} refused"
        if args[:2] == ["plugin", "update"]:
            return 0, "plug: local symlink, already live"
        if args[:2] == ["plugin", "uninstall"]:
            repos = self._repos()
            for key, entry in repos.items():
                if args[2] in entry["plugins"]:
                    shutil.rmtree(Path(entry["path"]))
                    del repos[key]
                    self._save(repos)
                    self._rewrite_config(args[2], enabled=any(args[2] in e["plugins"] for e in repos.values()))
                    return 0, f"Uninstalled 1 plugin(s): {args[2]}"
            return 1, f'Error: Plugin "{args[2]}" not found.'
        if args[:2] == ["plugin", "install"]:
            return self._install(Path(args[2]))
        if args[:3] == ["plugin", "marketplace", "remove"]:
            repos = self._repos()
            for key in [k for k in repos if k.startswith(args[3])]:
                shutil.rmtree(Path(repos[key]["path"]))
                del repos[key]
            self._save(repos)
            return 0, f"Removed marketplace {args[3]}"
        return 2, "unknown"

    def _install(self, src: Path):
        manifest = json.loads((src / ".grok-plugin" / "plugin.json").read_text())
        key = f"{src.name}-{abs(hash(os.path.realpath(src))) % 10**8:08d}"
        repos = self._repos()
        if key in repos:
            return 1, f"Error: repo '{key}' already installed"
        dest = self.dir / "installed-plugins" / key
        shutil.copytree(src, dest)
        repos[key] = {"kind": {"type": "Local", "source_path": str(src)}, "path": str(dest),
                      "plugins": {manifest["name"]: {"version": manifest.get("version")}}}
        self._save(repos)
        self._rewrite_config(manifest["name"], enabled=True)
        return 0, f"Installed 1 plugin(s) from {src}: {manifest['name']}"

    def _rewrite_config(self, name: str, enabled: bool) -> None:
        config = self.dir / "config.toml"
        text = config.read_text() if config.exists() else ""
        if enabled == (f'"{name}"' in text):
            return
        kept = [ln.split(" #")[0] for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")
                and not ln.startswith("[plugins]") and not ln.startswith("enabled")]
        if self.mangle_config:
            kept = [ln.replace('"x"', '"changed"') for ln in kept]
        tail = f'\n[plugins]\nenabled = ["{name}"]\n' if enabled else ""
        config.write_text("\n".join(kept) + "\n" + tail)

    def _inspect(self) -> dict:
        plugins, skills = [], []
        for entry in self._repos().values():
            for name in entry["plugins"]:
                plugins.append({"name": name, "path": entry["path"], "enabled": True, "trusted": not self.untrusted})
                for skill in sorted(Path(entry["path"]).glob("skills/*/SKILL.md")):
                    skills.append({"name": skill.parent.name, "source": {"type": "plugin", "plugin_name": name, "path": str(skill)}})
                for command in sorted(Path(entry["path"]).glob("commands/*.md")):
                    skills.append({"name": command.stem, "source": {"type": "plugin", "plugin_name": name, "path": str(command)}})
        rules = [{"path": str(p), "scope": "global", "fileType": "rules"} for p in sorted((self.dir / "rules").glob("*.md"))
                 if p.name != "hidden.md"]
        return {"plugins": plugins, "skills": skills, "projectInstructions": rules}


def _plugin(root: Path, name: str = "coord-demo", body: str = "body\n") -> Path:
    (root / ".grok-plugin").mkdir(parents=True, exist_ok=True)
    (root / ".grok-plugin" / "plugin.json").write_text(json.dumps({"name": name, "version": "1.0.0"}))
    (root / "skills" / "demo").mkdir(parents=True, exist_ok=True)
    (root / "skills" / "demo" / "SKILL.md").write_text(f"---\nname: demo\n---\n{body}")
    return root


PERSONAL_CONFIG = '# my comment\n[ui]\ntheme = "x" # inline\n'


def _personal(fake: FakeGrok) -> None:
    fake.dir.mkdir(parents=True, exist_ok=True)
    (fake.dir / "config.toml").write_text(PERSONAL_CONFIG)
    (fake.dir / "skills" / "mine").mkdir(parents=True)
    (fake.dir / "skills" / "mine" / "SKILL.md").write_text("personal skill\n")
    (fake.dir / "rules").mkdir()
    (fake.dir / "rules" / "personal.md").write_text("personal rule\n")


def _tree(path: Path) -> dict[str, bytes]:
    return {p.relative_to(path).as_posix(): p.read_bytes() for p in sorted(path.rglob("*")) if p.is_file()}


def _reconcile(tmp_path: Path, fake: FakeGrok, source: Path, **kw):
    return hig.reconcile_plugin(source, home=tmp_path, env=_env(tmp_path), runner=fake, now=7, **kw)


def _mutating(fake: FakeGrok) -> list[list[str]]:
    return [c for c in fake.calls if c[:2] in (["plugin", "install"], ["plugin", "uninstall"])]


def test_fresh_home_registers_one_effective_copy_matching_the_source(tmp_path: Path) -> None:
    fake, src = FakeGrok(tmp_path), _plugin(tmp_path / "src")
    _personal(fake)
    r = _reconcile(tmp_path, fake, src)
    assert (r.status, r.ok) == (hig.PLUGIN_REGISTERED, True)
    (entry,) = fake._repos().values()
    assert entry["kind"]["source_path"] == str(_managed(tmp_path))
    assert _tree(_managed(tmp_path)) == _tree(src)
    assert _tree(Path(entry["path"])) == _tree(src)
    assert (fake.dir / "config.toml").read_text().startswith(PERSONAL_CONFIG)


def test_repeat_setup_is_current_and_spawns_nothing(tmp_path: Path) -> None:
    fake, src = FakeGrok(tmp_path), _plugin(tmp_path / "src")
    _reconcile(tmp_path, fake, src)
    before, config = len(fake.calls), (fake.dir / "config.toml").read_bytes()
    r = _reconcile(tmp_path, fake, src)
    assert (r.status, r.ok) == (hig.PLUGIN_CURRENT, True)
    assert len(fake.calls) == before and (fake.dir / "config.toml").read_bytes() == config


@pytest.mark.parametrize("git_file", [False, True])
def test_repair_replaces_copy_with_git_metadata_and_keeps_source(tmp_path: Path, git_file: bool) -> None:
    fake, source = FakeGrok(tmp_path), _plugin(tmp_path / "src")
    assert _reconcile(tmp_path, fake, source).status == hig.PLUGIN_REGISTERED
    (entry,) = fake._repos().values()
    installed = Path(entry["path"])
    for root in (source, installed):
        git = root / ".git"
        if git_file:
            git.write_text("gitdir: elsewhere\n", encoding="utf-8")
        else:
            git.mkdir()
            (git / "config").write_text("[core]\n", encoding="utf-8")
    source_before = _tree(source)
    assert hig.tree_digest(source) == hig.tree_digest(installed)
    assert _reconcile(tmp_path, fake, source, check=True).status == hig.PLUGIN_WOULD_CHANGE
    fake.calls.clear()
    result = _reconcile(tmp_path, fake, source)
    assert result.status == hig.PLUGIN_REGISTERED
    assert [call[1] for call in _mutating(fake)] == ["uninstall", "install"]
    assert not (installed / ".git").exists()
    assert _tree(source) == source_before
    fake.calls.clear()
    assert _reconcile(tmp_path, fake, source).status == hig.PLUGIN_CURRENT
    assert not fake.calls


@pytest.mark.parametrize(
    ("layout", "reason"),
    [
        ("external", "outside its managed registry directory"),
        ("symlink", "outside its managed registry directory"),
        ("absolute-key", "registry.json unreadable after install"),
    ],
)
def test_reconcile_refuses_to_clean_an_unmanaged_copy(tmp_path: Path, layout: str, reason: str) -> None:
    source = _plugin(tmp_path / "src")
    outside = _plugin(tmp_path / "unmanaged")
    (outside / ".git").write_text("gitdir: preserve-me\n", encoding="utf-8")
    outside_before = _tree(outside)

    class UnmanagedGrok(FakeGrok):
        def _install(self, src):
            code, output = super()._install(src)
            repos = self._repos()
            ((key, entry),) = repos.items()
            managed = Path(entry["path"])
            shutil.rmtree(managed)
            if layout == "symlink":
                managed.symlink_to(outside, target_is_directory=True)
            else:
                entry["path"] = str(outside)
                if layout == "absolute-key":
                    repos[str(outside)] = repos.pop(key)
                self._save(repos)
            return code, output

    if layout == "symlink" and os.name == "nt":
        probe = tmp_path / "probe-link"
        try:
            probe.symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            pytest.skip(f"Directory symlinks unavailable: {exc}")
        probe.unlink()
    fake = UnmanagedGrok(tmp_path)

    result = _reconcile(tmp_path, fake, source)

    assert result.status == hig.PLUGIN_FAILED
    assert reason in " ".join(result.notes)
    assert _tree(outside) == outside_before
    assert not fake._repos()


def test_a_plugin_with_skills_and_commands_verifies_when_grok_loads_both(tmp_path: Path) -> None:
    fake, src = FakeGrok(tmp_path), _plugin(tmp_path / "src")
    (src / "commands").mkdir()
    for n in ("one", "two"):
        (src / "commands" / f"{n}.md").write_text(f"---\ndescription: {n}\n---\nbody\n")
    r = _reconcile(tmp_path, fake, src)
    assert (r.status, r.ok) == (hig.PLUGIN_REGISTERED, True)
    view = hig.native_view(fake, _env(tmp_path), "grok")
    installed = Path(next(p["path"] for p in view["plugins"]))
    assert hig._native_fault(view, "coord-demo", installed, src) is None
    assert len([s for s in view["skills"] if s["source"]["plugin_name"] == "coord-demo"]) == 3


def test_a_command_sharing_a_skills_name_is_counted_once(tmp_path: Path) -> None:
    src, installed = tmp_path / "src", tmp_path / "installed"
    for n in ("alpha", "beta"):
        (src / "skills" / n).mkdir(parents=True)
        (src / "skills" / n / "SKILL.md").write_text(f"---\nname: {n}\n---\nbody\n")
    (src / "commands").mkdir()
    (src / "commands" / "alpha.md").write_text("---\ndescription: alpha\n---\nbody\n")
    installed.mkdir()
    view = {
        "plugins": [{"name": "coord-demo", "enabled": True, "trusted": True, "path": str(installed)}],
        "skills": [{"name": n, "source": {"plugin_name": "coord-demo"}} for n in ("alpha", "beta")],
    }
    assert hig._native_fault(view, "coord-demo", installed, src) is None


def test_a_grok_that_loads_fewer_than_skills_plus_commands_is_a_fault(tmp_path: Path) -> None:
    fake, src = FakeGrok(tmp_path), _plugin(tmp_path / "src")
    _reconcile(tmp_path, fake, src)
    (src / "commands").mkdir()
    (src / "commands" / "one.md").write_text("---\ndescription: one\n---\nbody\n")
    view = hig.native_view(fake, _env(tmp_path), "grok")
    fault = hig._native_fault(view, "coord-demo", Path(next(p["path"] for p in view["plugins"])), src)
    assert fault == "grok inspect loads 1 of 2 skills from coord-demo"


def test_deep_check_of_a_current_registration_reads_native_inventory(tmp_path: Path) -> None:
    fake, src = FakeGrok(tmp_path), _plugin(tmp_path / "src")
    _reconcile(tmp_path, fake, src)
    fake.untrusted = True
    r = _reconcile(tmp_path, fake, src, deep=True)
    assert r.status == hig.PLUGIN_FAILED and "trusted=False" in r.notes[-1]


def test_stale_bytes_after_a_successful_update_are_refreshed(tmp_path: Path) -> None:
    fake, src = FakeGrok(tmp_path), _plugin(tmp_path / "src")
    _reconcile(tmp_path, fake, src)
    (src / "skills" / "demo" / "SKILL.md").write_text("---\nname: demo\n---\nchanged\n")
    code, out = fake(["grok", "plugin", "update", "coord-demo"], {})
    assert code == 0 and "already live" in out
    (entry,) = fake._repos().values()
    assert _tree(Path(entry["path"])) != _tree(src)
    r = _reconcile(tmp_path, fake, src)
    assert r.status == hig.PLUGIN_REGISTERED and any("differs from the source" in n for n in r.notes)
    (entry,) = fake._repos().values()
    assert _tree(Path(entry["path"])) == _tree(src)
    assert len(list((fake.dir / hig.BACKUP_DIR).glob("coord-demo-*"))) == 1


def test_moved_source_leaves_one_registration_and_keeps_personal_files(tmp_path: Path) -> None:
    fake, old = FakeGrok(tmp_path), _plugin(tmp_path / "old")
    _personal(fake)
    _reconcile(tmp_path, fake, old)
    new = tmp_path / "new"
    shutil.move(str(old), str(new))
    # Grok's own reaction to the moved source: a second registration beside the dangling first.
    fake._install(new)
    assert len(fake._repos()) == 2
    skills, rules = _tree(fake.dir / "skills"), _tree(fake.dir / "rules")
    r = _reconcile(tmp_path, fake, new)
    assert (r.status, r.ok) == (hig.PLUGIN_REGISTERED, True)
    assert any(f"registered from {new}" in n for n in r.notes)
    (entry,) = fake._repos().values()
    assert entry["kind"]["source_path"] == str(_managed(tmp_path)) and _tree(Path(entry["path"])) == _tree(new)
    assert _tree(fake.dir / "skills") == skills and _tree(fake.dir / "rules") == rules
    assert (fake.dir / "config.toml").read_text().startswith(PERSONAL_CONFIG)


def test_refused_overwrite_of_the_same_source_key_is_resolved_by_replacing(tmp_path: Path) -> None:
    fake, src = FakeGrok(tmp_path), _plugin(tmp_path / "src")
    _reconcile(tmp_path, fake, src)
    (src / "skills" / "demo" / "SKILL.md").write_text("---\nname: demo\n---\nv2\n")
    assert fake._install(_managed(tmp_path))[0] == 1
    assert _reconcile(tmp_path, fake, src).status == hig.PLUGIN_REGISTERED
    assert [c[1] for c in _mutating(fake)] == ["install", "uninstall", "install"]


def _snapshot_state(fake: FakeGrok) -> dict[str, bytes]:
    return _tree(fake.dir)


@pytest.mark.parametrize("step", ["uninstall", "install"])
def test_a_refused_cli_step_rolls_back_to_the_prior_install(tmp_path: Path, step: str) -> None:
    fake, src = FakeGrok(tmp_path), _plugin(tmp_path / "src")
    _personal(fake)
    _reconcile(tmp_path, fake, src)
    (src / "skills" / "demo" / "SKILL.md").write_text("---\nname: demo\n---\nv2\n")
    before = _snapshot_state(fake)
    fake.fail = step
    r = _reconcile(tmp_path, fake, src)
    assert (r.status, r.ok) == (hig.PLUGIN_FAILED, False)
    assert "restored from" in r.notes[-1]
    after = {k: v for k, v in _snapshot_state(fake).items() if not k.startswith(hig.BACKUP_DIR)}
    assert after == {k: v for k, v in before.items() if not k.startswith(hig.BACKUP_DIR)}


def test_install_failure_on_a_fresh_home_leaves_no_registration(tmp_path: Path) -> None:
    fake, src = FakeGrok(tmp_path), _plugin(tmp_path / "src")
    fake.fail = "install"
    r = _reconcile(tmp_path, fake, src)
    assert r.status == hig.PLUGIN_FAILED and not r.ok
    assert fake._repos() == {} and not (fake.dir / "config.toml").exists()


def test_grok_dropping_personal_comments_from_config_is_repaired(tmp_path: Path) -> None:
    fake, src = FakeGrok(tmp_path), _plugin(tmp_path / "src")
    _personal(fake)
    r = _reconcile(tmp_path, fake, src)
    assert r.status == hig.PLUGIN_REGISTERED
    text = (fake.dir / "config.toml").read_text()
    assert text.startswith(PERSONAL_CONFIG) and tomllib.loads(text)["plugins"]["enabled"] == ["coord-demo"]
    stale_src = _plugin(tmp_path / "again", body="v2\n")
    again = _reconcile(tmp_path, fake, stale_src)
    assert again.ok and (fake.dir / "config.toml").read_text().startswith(PERSONAL_CONFIG)


def test_grok_changing_another_config_key_is_rolled_back(tmp_path: Path) -> None:
    fake, src = FakeGrok(tmp_path), _plugin(tmp_path / "src")
    _personal(fake)
    fake.mangle_config = True
    r = _reconcile(tmp_path, fake, src)
    assert r.status == hig.PLUGIN_FAILED and "config.toml changed outside [plugins]" in r.notes[-1]
    assert (fake.dir / "config.toml").read_text() == PERSONAL_CONFIG
    assert fake._repos() == {}


@pytest.mark.parametrize("raw, expected", [
    (b"", b'\n[plugins]\nenabled = ["p"]\n'),
    (b"# c\n[ui]\na = 1", b'# c\n[ui]\na = 1\n\n[plugins]\nenabled = ["p"]\n'),
    (b'[plugins]\n# keep\nother = 1\n', b'[plugins]\nenabled = ["p"]\n# keep\nother = 1\n'),
    (b'[plugins]\nenabled = ["a"] # note\n', b'[plugins]\nenabled = ["a", "p"] # note\n'),
    (b'[plugins]\nenabled = []\n[ui]\nx = 1\n', b'[plugins]\nenabled = ["p"]\n[ui]\nx = 1\n'),
    (b'[plugins]\nenabled = ["p"]\n', b'[plugins]\nenabled = ["p"]\n'),
])
def test_enable_in_config_edits_only_the_enabled_line(raw: bytes, expected: bytes) -> None:
    assert hig._enable_in_config(raw, "p") == expected


def test_enable_in_config_declines_a_multiline_array_it_cannot_edit_line_wise() -> None:
    assert hig._enable_in_config(b'[plugins]\nenabled = [\n  "a",\n]\n', "p") is None


def test_untrusted_native_view_fails_the_installer_and_restores(tmp_path: Path) -> None:
    fake, src = FakeGrok(tmp_path), _plugin(tmp_path / "src")
    fake.untrusted = True
    r = _reconcile(tmp_path, fake, src)
    assert r.status == hig.PLUGIN_FAILED and "trusted=False" in r.notes[-1]
    assert fake._repos() == {}


def test_personal_rule_grok_does_not_list_makes_the_result_not_ok(tmp_path: Path) -> None:
    fake, src = FakeGrok(tmp_path), _plugin(tmp_path / "src")
    _personal(fake)
    (fake.dir / "rules" / "hidden.md").write_text("never listed\n")
    r = _reconcile(tmp_path, fake, src)
    assert r.status == hig.PLUGIN_REGISTERED and not r.ok
    assert [Path(p).name for p in r.rules_undiscovered] == ["hidden.md"]


def test_check_mode_reports_the_drift_and_runs_nothing(tmp_path: Path) -> None:
    fake, src = FakeGrok(tmp_path), _plugin(tmp_path / "src")
    r = _reconcile(tmp_path, fake, src, check=True)
    assert r.status == hig.PLUGIN_WOULD_CHANGE and fake.calls == [] and not fake.dir.exists()
    assert not (tmp_path / "settings").exists()


def test_absent_grok_cli_is_unavailable_and_writes_nothing(tmp_path: Path) -> None:
    src = _plugin(tmp_path / "src")
    r = hig.reconcile_plugin(src, home=tmp_path, env=_env(tmp_path))
    assert (r.status, r.ok) == (hig.PLUGIN_UNAVAILABLE, False)
    assert not (tmp_path / ".grok").exists()


def test_malformed_registry_is_refused_and_left_alone(tmp_path: Path) -> None:
    fake, src = FakeGrok(tmp_path), _plugin(tmp_path / "src")
    fake.registry.parent.mkdir(parents=True)
    fake.registry.write_text("{not json")
    r = _reconcile(tmp_path, fake, src)
    assert r.status == hig.PLUGIN_REFUSED and fake.calls == [] and fake.registry.read_text() == "{not json"


def test_source_without_a_manifest_name_is_refused(tmp_path: Path) -> None:
    (tmp_path / "bare").mkdir()
    r = _reconcile(tmp_path, FakeGrok(tmp_path), tmp_path / "bare")
    assert r.status == hig.PLUGIN_REFUSED


def test_mutation_switch_refuses_the_registration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake, src = FakeGrok(tmp_path), _plugin(tmp_path / "src")
    monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
    with pytest.raises(HostInstallRefused):
        _reconcile(tmp_path, fake, src)
    assert _mutating(fake) == [] and not fake.dir.exists()
    assert not (tmp_path / "settings").exists()


def test_tree_digest_tracks_bytes_and_paths_and_skips_git(tmp_path: Path) -> None:
    a, b = _plugin(tmp_path / "a"), _plugin(tmp_path / "b")
    assert hig.tree_digest(a) == hig.tree_digest(b)
    (b / ".git").mkdir()
    (b / ".git" / "HEAD").write_text("x")
    assert hig.tree_digest(a) == hig.tree_digest(b)
    (b / "skills" / "demo" / "SKILL.md").write_text("other")
    assert hig.tree_digest(a) != hig.tree_digest(b)
    assert hig.tree_digest(tmp_path / "missing") is None


def test_stale_pre_rename_registration_is_migrated_and_its_marketplace_removed(tmp_path: Path) -> None:
    fake, new = FakeGrok(tmp_path), _plugin(tmp_path / "agent-coordinator")
    _personal(fake)
    dead = fake.dir / "installed-plugins" / "coordinator-claude-032a4ba1"
    shutil.copytree(new, dead)
    fake._save({"coordinator-claude-032a4ba1": {
        "kind": {"type": "Local", "source_path": str(tmp_path / "gone" / "coordinator-claude")},
        "path": str(dead), "plugins": {"coord-demo": {"version": "1.0.0"}}}})
    r = _reconcile(tmp_path, fake, new)
    assert (r.status, r.ok) == (hig.PLUGIN_REGISTERED, True)
    assert ["plugin", "marketplace", "remove", "coordinator-claude"] in fake.calls
    (entry,) = fake._repos().values()
    assert entry["kind"]["source_path"] == str(_managed(tmp_path))


def test_a_moved_non_legacy_source_does_not_touch_marketplaces(tmp_path: Path) -> None:
    fake, old = FakeGrok(tmp_path), _plugin(tmp_path / "old")
    _reconcile(tmp_path, fake, old)
    new = tmp_path / "new"
    shutil.move(str(old), str(new))
    _reconcile(tmp_path, fake, new)
    assert not [c for c in fake.calls if c[:2] == ["plugin", "marketplace"]]


def test_digest_ignores_the_local_settings_file(tmp_path: Path) -> None:
    src = _plugin(tmp_path / "src")
    before = hig.tree_digest(src)
    (src / ".claude").mkdir()
    (src / ".claude" / "settings.local.json").write_text("{}")
    assert hig.tree_digest(src) == before
    (src / ".claude" / "settings.json").write_text("{}")
    assert hig.tree_digest(src) != before


def test_the_installed_copy_drops_the_raw_claude_tree_and_a_leftover_is_a_fault(tmp_path: Path) -> None:
    fake, src = FakeGrok(tmp_path), _plugin(tmp_path / "src")
    (src / "tests").mkdir()
    (src / "tests" / "test_x.py").write_text("x")
    (src / "hooks").mkdir()
    (src / "hooks" / "hooks.json").write_text("{}")
    (src / "hooks" / "keep.py").write_text("k")
    r = _reconcile(tmp_path, fake, src)
    assert (r.status, r.ok) == (hig.PLUGIN_REGISTERED, True)
    (entry,) = fake._repos().values()
    installed = Path(entry["path"])
    assert not (installed / "tests").exists() and not (installed / "hooks" / "hooks.json").exists()
    assert (installed / "hooks" / "keep.py").is_file()
    assert _reconcile(tmp_path, fake, src, check=True).status == hig.PLUGIN_CURRENT
    (installed / "tests").mkdir()
    assert _reconcile(tmp_path, fake, src, check=True).status == hig.PLUGIN_WOULD_CHANGE


def _raw_source(root: Path) -> Path:
    src = _plugin(root)
    (src / "tests").mkdir()
    (src / "tests" / "test_x.py").write_text("x")
    (src / "hooks").mkdir()
    (src / "hooks" / "hooks.json").write_text("{}")
    (src / "workflows").mkdir()
    (src / "workflows" / "ask.js").write_text("export const meta = {}\n")
    return src


def _refresh(fake: FakeGrok) -> Path:
    """What Grok does on session open: copy again from the recorded source_path."""
    (entry,) = fake._repos().values()
    installed = Path(entry["path"])
    shutil.rmtree(installed)
    shutil.copytree(entry["kind"]["source_path"], installed)
    return installed


def test_a_refresh_from_the_recorded_source_leaves_no_raw_entry(tmp_path: Path) -> None:
    fake, src = FakeGrok(tmp_path), _raw_source(tmp_path / "src")
    source_before = _tree(src)
    assert _reconcile(tmp_path, fake, src).status == hig.PLUGIN_REGISTERED
    assert hig.raw_leftovers(_refresh(fake)) == []
    assert hig.raw_leftovers(_managed(tmp_path)) == []
    assert _tree(src) == source_before
    assert _reconcile(tmp_path, fake, src, check=True).status == hig.PLUGIN_CURRENT


def test_a_source_change_reaches_the_managed_and_the_installed_copy(tmp_path: Path) -> None:
    fake, src = FakeGrok(tmp_path), _plugin(tmp_path / "src")
    _reconcile(tmp_path, fake, src)
    (src / "skills" / "demo" / "SKILL.md").write_text("---\nname: demo\n---\nv2\n")
    before = _tree(_managed(tmp_path))
    drift = _reconcile(tmp_path, fake, src, check=True)
    assert drift.status == hig.PLUGIN_WOULD_CHANGE and any("differs from the source" in n for n in drift.notes)
    assert _tree(_managed(tmp_path)) == before
    assert _reconcile(tmp_path, fake, src).status == hig.PLUGIN_REGISTERED
    (entry,) = fake._repos().values()
    assert _tree(_managed(tmp_path)) == _tree(src) == _tree(Path(entry["path"]))
    assert _beside(tmp_path) == ["coord-demo"]


@pytest.mark.parametrize("damage", ["missing", "raw"])
def test_managed_copy_drift_is_reported_and_repaired(tmp_path: Path, damage: str) -> None:
    fake, src = FakeGrok(tmp_path), _plugin(tmp_path / "src")
    _reconcile(tmp_path, fake, src)
    if damage == "missing":
        shutil.rmtree(_managed(tmp_path))
    else:
        (_managed(tmp_path) / "tests").mkdir()
    drift = _reconcile(tmp_path, fake, src, check=True)
    assert drift.status == hig.PLUGIN_WOULD_CHANGE and any(n.startswith("managed copy") for n in drift.notes)
    assert _reconcile(tmp_path, fake, src).status == hig.PLUGIN_REGISTERED
    assert _tree(_managed(tmp_path)) == _tree(src) and hig.raw_leftovers(_managed(tmp_path)) == []


def test_an_old_registration_from_the_live_source_is_moved_over(tmp_path: Path) -> None:
    fake, src = FakeGrok(tmp_path), _raw_source(tmp_path / "src")
    assert fake._install(src)[0] == 0
    (old,) = fake._repos().values()
    workflows = fake.dir / "workflows"
    workflows.mkdir()
    try:
        (workflows / "ask.js").symlink_to(Path(old["path"]) / "workflows" / "ask.js")
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")
    (workflows / "gone.js").symlink_to(Path(old["path"]) / "workflows" / "gone.js")
    personal = tmp_path / "personal.js"
    personal.write_text("mine\n")
    (workflows / "mine.js").symlink_to(personal)

    r = _reconcile(tmp_path, fake, src)

    assert (r.status, r.ok) == (hig.PLUGIN_REGISTERED, True)
    (entry,) = fake._repos().values()
    assert entry["kind"]["source_path"] == str(_managed(tmp_path))
    assert entry["path"] != old["path"]
    assert (workflows / "ask.js").resolve() == (Path(entry["path"]) / "workflows" / "ask.js").resolve()
    assert not (workflows / "gone.js").is_symlink()
    assert (workflows / "mine.js").resolve() == personal.resolve()


@pytest.mark.parametrize("had_copy", [False, True])
def test_a_failed_install_leaves_a_complete_managed_copy(tmp_path: Path, had_copy: bool) -> None:
    fake, src = FakeGrok(tmp_path), _raw_source(tmp_path / "src")
    if had_copy:
        _reconcile(tmp_path, fake, src)
        (src / "skills" / "demo" / "SKILL.md").write_text("---\nname: demo\n---\nv2\n")
    fake.fail = "install"
    assert _reconcile(tmp_path, fake, src).status == hig.PLUGIN_FAILED
    assert hig.tree_digest(_managed(tmp_path)) == hig.tree_digest(src)
    assert hig.raw_leftovers(_managed(tmp_path)) == []


def test_a_copy_that_fails_keeps_the_old_managed_copy_and_grok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake, src = FakeGrok(tmp_path), _plugin(tmp_path / "src")
    _reconcile(tmp_path, fake, src)
    old = _tree(_managed(tmp_path))
    (src / "skills" / "demo" / "SKILL.md").write_text("---\nname: demo\n---\nv2\n")

    def partial(source, dest, **kw):
        Path(dest).mkdir()
        raise OSError("disk full")

    fake.calls.clear()
    real = shutil.copytree
    monkeypatch.setattr(hig.shutil, "copytree", lambda s, d, *a, **kw: partial(s, d) if Path(s) == src else real(s, d, *a, **kw))
    r = _reconcile(tmp_path, fake, src)
    assert r.status == hig.PLUGIN_FAILED and "managed copy not built" in r.notes[-1]
    assert _mutating(fake) == []
    assert _tree(_managed(tmp_path)) == old
    assert _beside(tmp_path) == ["coord-demo"]


def test_a_publish_rename_that_fails_puts_the_old_managed_copy_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, src = FakeGrok(tmp_path), _plugin(tmp_path / "src")
    _reconcile(tmp_path, fake, src)
    old = _tree(_managed(tmp_path))
    (src / "skills" / "demo" / "SKILL.md").write_text("---\nname: demo\n---\nv2\n")
    real = os.rename

    def fail_publish(source, dest):
        if Path(source).name == "new":
            raise OSError("busy")
        real(source, dest)

    fake.calls.clear()
    monkeypatch.setattr(hig.os, "rename", fail_publish)
    r = _reconcile(tmp_path, fake, src)
    assert r.status == hig.PLUGIN_FAILED and "managed copy not built" in r.notes[-1]
    assert _mutating(fake) == []
    assert _tree(_managed(tmp_path)) == old
    assert _beside(tmp_path) == ["coord-demo"]


def test_the_managed_copy_leaves_local_only_files_behind(tmp_path: Path) -> None:
    fake, src = FakeGrok(tmp_path), _plugin(tmp_path / "src")
    (src / ".claude").mkdir()
    (src / ".claude" / "settings.local.json").write_text("{}")
    assert _reconcile(tmp_path, fake, src).status == hig.PLUGIN_REGISTERED
    assert not (_managed(tmp_path) / ".claude" / "settings.local.json").exists()


def _backups(fake: FakeGrok) -> list[Path]:
    return sorted(p for p in (fake.dir / hig.BACKUP_DIR).glob("*-*") if p.is_dir())


def test_a_verified_reconcile_keeps_only_registry_and_config_in_the_backups(tmp_path: Path) -> None:
    fake, src = FakeGrok(tmp_path), _plugin(tmp_path / "src")
    _personal(fake)
    (src / "blob.bin").write_bytes(b"x" * (2 * 1024 * 1024))
    _reconcile(tmp_path, fake, src)
    (src / "skills" / "demo" / "SKILL.md").write_text("---\nname: demo\n---\nv2\n")
    r = _reconcile(tmp_path, fake, src)
    assert r.status == hig.PLUGIN_REGISTERED
    backups = _backups(fake)
    assert backups
    for b in backups:
        assert not (b / "repos").exists()
        assert {p.name for p in b.iterdir()} <= {"registry.json", "config.toml"}
    assert hig._tree_bytes(fake.dir / hig.BACKUP_DIR) < hig.BACKUP_MAX_BYTES


def test_prune_strips_repo_trees_from_old_backups_and_bounds_the_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / hig.BACKUP_DIR
    for stamp in (1, 2, 3, 4):
        (root / f"plug-{stamp}" / "repos" / "k").mkdir(parents=True)
        (root / f"plug-{stamp}" / "repos" / "k" / "f").write_bytes(b"x" * 1000)
        (root / f"plug-{stamp}" / "registry.json").write_bytes(b"r" * 100)
    monkeypatch.setattr(hig, "BACKUP_MAX_BYTES", 250)
    hig._prune(root, "plug")
    left = sorted(p.name for p in root.iterdir())
    assert left == ["plug-3", "plug-4"]
    assert all(not (root / n / "repos").exists() for n in left)
    monkeypatch.setattr(hig, "BACKUP_MAX_BYTES", 1)
    hig._prune(root, "plug")
    assert [p.name for p in root.iterdir()] == ["plug-4"]


def test_a_failed_verify_still_restores_from_the_full_snapshot(tmp_path: Path) -> None:
    fake, src = FakeGrok(tmp_path), _plugin(tmp_path / "src")
    _personal(fake)
    _reconcile(tmp_path, fake, src)
    (src / "skills" / "demo" / "SKILL.md").write_text("---\nname: demo\n---\nv2\n")
    before = {k: v for k, v in _tree(fake.dir).items() if not k.startswith(hig.BACKUP_DIR)}
    fake.untrusted = True
    r = _reconcile(tmp_path, fake, src)
    assert r.status == hig.PLUGIN_FAILED and "restored from" in r.notes[-1]
    assert {k: v for k, v in _tree(fake.dir).items() if not k.startswith(hig.BACKUP_DIR)} == before
    assert any((b / "repos").is_dir() for b in _backups(fake))


def test_trash_is_a_raw_tree_dir_and_never_reaches_the_skill_walk(tmp_path: Path) -> None:
    assert ".trash" in hig.RAW_TREE_DIRS
    (tmp_path / ".trash" / "old").mkdir(parents=True)
    (tmp_path / ".trash" / "old" / "SKILL.md").write_text("x")
    assert hig.raw_leftovers(tmp_path) == [".trash"]
    empty = tmp_path / "e"
    empty.mkdir()
    assert hig.tree_digest(tmp_path) == hig.tree_digest(empty)


@pytest.mark.parametrize("name", [".", "..", ".hidden", "a/b", "a\\b"])
def test_a_manifest_name_that_is_not_one_plain_folder_is_refused(tmp_path: Path, name: str) -> None:
    fake, src = FakeGrok(tmp_path), _plugin(tmp_path / "src")
    for rel in hig._MANIFESTS:
        if (src / rel).is_file():
            (src / rel).write_text(json.dumps({"name": name}))
    assert _reconcile(tmp_path, fake, src).status == hig.PLUGIN_REFUSED
    assert fake.calls == [] and not (tmp_path / "settings").exists()


def test_a_copy_that_cannot_be_put_back_is_kept_and_named(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake, src = FakeGrok(tmp_path), _plugin(tmp_path / "src")
    _reconcile(tmp_path, fake, src)
    old = _tree(_managed(tmp_path))
    (src / "skills" / "demo" / "SKILL.md").write_text("---\nname: demo\n---\nv2\n")
    real = os.rename

    def fail_both(source, dest):
        if Path(source).name in ("new", "old"):
            raise OSError("busy")
        real(source, dest)

    monkeypatch.setattr(hig.os, "rename", fail_both)
    r = _reconcile(tmp_path, fake, src)
    assert r.status == hig.PLUGIN_FAILED and "the previous copy is at" in r.notes[-1]
    (kept,) = _managed(tmp_path).parent.glob(".coord-demo.*/old")
    assert _tree(kept) == old


def _installer():
    path = Path(__file__).resolve().parents[3] / "coordinator" / "bin" / "unimatrix-install.py"
    spec = importlib.util.spec_from_file_location("unimatrix_install_grok_refresh", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git(repo: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
         "-c", "core.autocrlf=false", "-C", str(repo), *args],
        check=True, capture_output=True, **no_console_creationflags())


def _register(tmp_path: Path, source_path: Path) -> None:
    registry = tmp_path / ".grok" / hig.REGISTRY_FILE
    registry.parent.mkdir(parents=True, exist_ok=True)
    entry = {"kind": {"type": "Local", "source_path": str(source_path)}, "plugins": {"coord-demo": {}}}
    registry.write_text(json.dumps({"repos": {"coord-demo-1": entry}}), encoding="utf-8")


def _launch_refresh(tmp_path: Path, **kw):
    return hig.refresh_managed_plugin(home=tmp_path, env=_env(tmp_path), **kw)


def _enrolled(tmp_path: Path, *, git: bool = True) -> Path:
    """A recorded grok source in a repo subfolder, its managed copy built, and Grok registered from it."""
    repo = tmp_path / "repo"
    source = _raw_source(repo / "plugin")
    if git:
        _git(repo, "init", "-q")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "one")
    _installer()._record_enrolled_source(None, "grok", source)
    hig._build_managed(source, _managed(tmp_path), hig.tree_digest(source))
    _register(tmp_path, _managed(tmp_path))
    return source


def _no_digest(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hig, "tree_digest", lambda root: pytest.fail(f"digested {root}"))


def _assert_matches(tmp_path: Path, source: Path) -> None:
    assert hig.tree_digest(_managed(tmp_path)) == hig.tree_digest(source)
    assert hig.raw_leftovers(_managed(tmp_path)) == []
    assert not (_managed(tmp_path) / "hooks" / "hooks.json").exists()


def test_an_unchanged_source_is_answered_without_a_digest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _enrolled(tmp_path)
    assert _launch_refresh(tmp_path).status == hig.PLUGIN_CURRENT  # first launch may digest once
    (tmp_path / "repo" / "elsewhere.txt").write_text("not the plugin")
    _git(tmp_path / "repo", "add", "-A")
    _git(tmp_path / "repo", "commit", "-qm", "elsewhere")
    before = os.stat(_managed(tmp_path)).st_ino
    _no_digest(monkeypatch)
    assert _launch_refresh(tmp_path).status == hig.PLUGIN_CURRENT
    assert os.stat(_managed(tmp_path)).st_ino == before


def test_an_unchanged_dirty_source_is_answered_without_a_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _enrolled(tmp_path)
    (source / "skills" / "demo" / "SKILL.md").write_text("dirty\n")
    assert _launch_refresh(tmp_path).status == hig.PLUGIN_REFRESHED
    _no_digest(monkeypatch)
    assert _launch_refresh(tmp_path).status == hig.PLUGIN_CURRENT


def test_an_inherited_git_dir_does_not_hide_a_change(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = _enrolled(tmp_path)
    _launch_refresh(tmp_path)
    (source / "skills" / "demo" / "SKILL.md").write_text("changed\n")
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere.git"))
    assert _launch_refresh(tmp_path).status == hig.PLUGIN_REFRESHED
    _assert_matches(tmp_path, source)


def test_a_source_renamed_away_from_the_registration_is_reported(tmp_path: Path) -> None:
    source = _enrolled(tmp_path)
    old = _tree(_managed(tmp_path))
    manifest = source / ".grok-plugin" / "plugin.json"
    manifest.write_text(json.dumps({"name": "renamed"}), encoding="utf-8")
    result = _launch_refresh(tmp_path)
    assert result.status == hig.PLUGIN_FAILED and "renamed" in result.notes[0]
    assert _tree(_managed(tmp_path)) == old


@pytest.mark.parametrize("change", ["commit", "unstaged", "staged", "untracked", "deleted"])
def test_each_kind_of_source_change_rebuilds_the_copy(tmp_path: Path, change: str) -> None:
    source = _enrolled(tmp_path)
    _launch_refresh(tmp_path)
    skill = source / "skills" / "demo" / "SKILL.md"
    if change == "untracked":
        (source / "skills" / "demo" / "new file.md").write_text("new")
    elif change == "deleted":
        (source / "workflows" / "ask.js").unlink()
    else:
        skill.write_text("changed\n")
        if change != "unstaged":
            _git(tmp_path / "repo", "add", "-A")
        if change == "commit":
            _git(tmp_path / "repo", "commit", "-qm", "two")
    assert _launch_refresh(tmp_path).status == hig.PLUGIN_REFRESHED
    _assert_matches(tmp_path, source)


def test_a_second_edit_and_a_revert_of_a_dirty_file_both_reach_the_copy(tmp_path: Path) -> None:
    source = _enrolled(tmp_path)
    skill = source / "skills" / "demo" / "SKILL.md"
    original = skill.read_bytes()
    for body in (b"first edit\n", b"other edit\n", original):
        skill.write_bytes(body)
        assert _launch_refresh(tmp_path).status == hig.PLUGIN_REFRESHED
        assert (_managed(tmp_path) / "skills" / "demo" / "SKILL.md").read_bytes() == body


def test_a_rebuild_by_enrolment_voids_the_recorded_match(tmp_path: Path) -> None:
    source = _enrolled(tmp_path)
    _launch_refresh(tmp_path)
    skill = source / "skills" / "demo" / "SKILL.md"
    original = skill.read_bytes()
    skill.write_bytes(b"enrolled while edited\n")
    hig._build_managed(source, _managed(tmp_path), hig.tree_digest(source))
    skill.write_bytes(original)
    assert _launch_refresh(tmp_path).status == hig.PLUGIN_REFRESHED
    _assert_matches(tmp_path, source)


def test_an_edit_during_the_copy_is_picked_up_by_the_next_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _enrolled(tmp_path)
    skill = source / "skills" / "demo" / "SKILL.md"
    skill.write_text("one\n")
    build = hig._build_managed

    def build_then_edit(*args):
        build(*args)
        skill.write_text("two\n")

    monkeypatch.setattr(hig, "_build_managed", build_then_edit)
    _launch_refresh(tmp_path)
    monkeypatch.setattr(hig, "_build_managed", build)
    assert _launch_refresh(tmp_path).status == hig.PLUGIN_REFRESHED
    _assert_matches(tmp_path, source)


def test_a_source_outside_git_is_still_compared(tmp_path: Path) -> None:
    source = _enrolled(tmp_path, git=False)
    assert _launch_refresh(tmp_path).status == hig.PLUGIN_CURRENT
    (source / "skills" / "demo" / "SKILL.md").write_text("changed\n")
    assert _launch_refresh(tmp_path).status == hig.PLUGIN_REFRESHED
    _assert_matches(tmp_path, source)


def test_a_missing_managed_folder_is_rebuilt(tmp_path: Path) -> None:
    source = _enrolled(tmp_path)
    _launch_refresh(tmp_path)
    shutil.rmtree(_managed(tmp_path))
    assert _launch_refresh(tmp_path).status == hig.PLUGIN_REFRESHED
    _assert_matches(tmp_path, source)


@pytest.mark.parametrize("fault", ["copy", "publish", "missing source", "refused", "locked"])
def test_a_failed_refresh_keeps_the_old_copy_and_the_next_launch_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    source = _enrolled(tmp_path)
    old = _tree(_managed(tmp_path))
    (source / "skills" / "demo" / "SKILL.md").write_text("changed\n")
    manifest = source / ".grok-plugin" / "plugin.json"
    manifest_bytes = manifest.read_bytes()

    def boom(*args, **kwargs):
        raise OSError("no space")

    with monkeypatch.context() as broken:
        kw = {}
        if fault == "copy":
            broken.setattr(hig.shutil, "copytree", boom)
        elif fault == "publish":
            rename = os.rename
            broken.setattr(hig.os, "rename", lambda a, b: boom() if Path(a).name == "new" else rename(a, b))
        elif fault == "missing source":
            manifest.unlink()
        elif fault == "refused":
            broken.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
        else:
            broken.setattr(hig, "_try_lock", lambda fd: False)
            kw["lock_wait"] = 0
        result = _launch_refresh(tmp_path, **kw)
    assert not result.ok and result.notes
    assert _tree(_managed(tmp_path)) == old
    if fault == "missing source":
        manifest.write_bytes(manifest_bytes)
    assert _launch_refresh(tmp_path).status == hig.PLUGIN_REFRESHED
    _assert_matches(tmp_path, source)


@pytest.mark.parametrize("state", ["no registration", "live source", "git registration", "unreadable", "no record"])
def test_a_box_not_registered_from_the_managed_folder_is_left_alone(tmp_path: Path, state: str) -> None:
    source = _enrolled(tmp_path)
    (source / "skills" / "demo" / "SKILL.md").write_text("changed\n")
    registry = tmp_path / ".grok" / hig.REGISTRY_FILE
    if state == "no registration":
        registry.unlink()
    elif state == "live source":
        _register(tmp_path, source)
    elif state == "git registration":
        registry.write_text(registry.read_text().replace('"Local"', '"Git"'))
    elif state == "unreadable":
        registry.write_text("{not json")
    else:
        (tmp_path / "settings" / "unimatrix" / hig.ENROLLED_SOURCE_FILE).unlink()
    before = _tree(tmp_path / "settings"), _tree(tmp_path / ".grok")
    result = _launch_refresh(tmp_path)
    assert result is None if state != "unreadable" else result.status == hig.PLUGIN_REFUSED
    assert (_tree(tmp_path / "settings"), _tree(tmp_path / ".grok")) == before


def test_two_launches_at_once_leave_one_complete_copy(tmp_path: Path) -> None:
    source = _enrolled(tmp_path)
    (source / "skills" / "demo" / "SKILL.md").write_text("changed\n")
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: _launch_refresh(tmp_path), range(2)))
    assert all(r.ok for r in results), [r.notes for r in results]
    _assert_matches(tmp_path, source)
    assert not list(_managed(tmp_path).parent.glob(".coord-demo.*"))


@pytest.mark.parametrize("registry_text", [None, "registered", "{not json"])
def test_full_uninstall_keeps_the_managed_copy_unless_grok_is_known_not_to_use_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registry_text: str | None
) -> None:
    from coordinator_core.install import uninstall_legs

    monkeypatch.delenv("GROK_HOME", raising=False)
    monkeypatch.delenv("VIBE_HOME", raising=False)
    managed = _managed(tmp_path)
    managed.mkdir(parents=True)
    unimatrix = tmp_path / "settings" / "unimatrix"
    (unimatrix / "peers").mkdir()
    (unimatrix / "state.json").write_text("{}")
    if registry_text is not None:
        registry = tmp_path / ".grok" / hig.REGISTRY_FILE
        registry.parent.mkdir(parents=True)
        entry = {"kind": {"source_path": str(managed)}, "plugins": {"coord-demo": {}}}
        text = json.dumps({"repos": {"coord-demo-1": entry}}) if registry_text == "registered" else registry_text
        registry.write_text(text)
    errors: list[str] = []
    uninstall_legs._uninstall_remove_receipt_surfaces(str(tmp_path), str(tmp_path / "settings"), errors)
    assert errors == []
    assert managed.is_dir() is (registry_text is not None)
    assert not (unimatrix / "peers").exists() and not (unimatrix / "state.json").exists()


def test_a_rebuild_removes_the_work_folders_of_killed_ones(tmp_path: Path) -> None:
    fake = FakeGrok(tmp_path)
    source = _plugin(tmp_path / "src")
    managed = _managed(tmp_path)
    left = managed.parent / f".{managed.name}.ab12_xyz"
    other = managed.parent / f".{managed.name}.notes"
    for folder in (left, other):
        (folder / "new").mkdir(parents=True)
    assert _reconcile(tmp_path, fake, source).status == hig.PLUGIN_REGISTERED
    assert managed.is_dir() and not left.exists() and other.is_dir()


def test_enrolment_does_not_build_while_a_refresh_holds_the_lock(tmp_path: Path) -> None:
    fake = FakeGrok(tmp_path)
    source = _plugin(tmp_path / "src")
    managed = _managed(tmp_path)
    with hig._managed_lock(managed, 0.0):
        r = _reconcile(tmp_path, fake, source, lock_wait=0.0)
    assert r.status == hig.PLUGIN_FAILED and "holds the lock" in r.notes[-1]
    assert not managed.exists() and _mutating(fake) == []
