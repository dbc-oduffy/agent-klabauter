"""The three project seeders at default arguments: repo.setup through ipc.dispatch_message with root only,
group-em-home `main(["ensure"])`, and new-project-scaffold `main`. Each leaves AGENTS.md and never CLAUDE.md.

Fixtures only (tmp_path, isolated HOME and settings home); no seeder function is stubbed.
"""

from __future__ import annotations

import asyncio
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core import ipc
from coordinator_core.testing import git_setup
from coordinator_core.ops import new_project_scaffold
from coordinator_core.ops import repo_setup as setup_mod

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

ENGINE_BIN = Path(__file__).resolve().parents[2] / "coordinator" / "bin"
USER_BYTES = b"mine\r\n\xff\xfe user text\r\n"
AGENTS_BYTES = b"# agents\r\nexisting\r\n"


def _snapshot(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file() and ".git" not in p.relative_to(root).parts
    }


def _git_init(path: Path) -> None:
    git_setup.run(["git", "init", "-q", str(path)], check=True, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


@pytest.fixture
def setup_box(tmp_path, monkeypatch):
    home = tmp_path / "home"
    claude_home = home / ".claude"
    claude_home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))

    plugin = tmp_path / "plugin"
    templates = plugin / "skills" / "repo-setup" / "templates"
    templates.mkdir(parents=True)
    (templates / "CLAUDE.md.template").write_text("# {{PROJECT_NAME}}\n", encoding="utf-8")
    (templates / "README.md.template").write_text("# [PROJECT_NAME]\n", encoding="utf-8")
    (templates / "gitignore.project.template").write_text(".coordinator-local/\n", encoding="utf-8")

    monkeypatch.setattr(setup_mod, "_plugin_root", lambda: plugin)
    monkeypatch.setattr(setup_mod, "_machine_profile", lambda: "consumer")
    monkeypatch.setattr(setup_mod, "_claude_home_env", lambda: {"CLAUDE_CONFIG_DIR": str(claude_home)})
    monkeypatch.setattr("coordinator_core.machine_resolver.merged_flat_registry", lambda: {})
    ghi = setup_mod._git_hook_install()
    assert ghi is not None
    monkeypatch.setattr(ghi, "_resolve_coord_bin", lambda bin_dir, script, **kw: str(ENGINE_BIN))
    return tmp_path


def _dispatch_setup(repo: Path, origin: Path) -> dict:
    msg = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "repo.setup",
        "params": {"root": str(repo)},
        "_origin_worktree": str(origin),
    }
    d = asyncio.run(ipc.dispatch_message(msg))
    assert "error" not in d, d
    return d["result"]


def _repo(box: Path, claude: bytes | None = None, agents: bytes | None = None) -> Path:
    repo = box / "target"
    repo.mkdir()
    _git_init(repo)
    if claude is not None:
        (repo / "CLAUDE.md").write_bytes(claude)
    if agents is not None:
        (repo / "AGENTS.md").write_bytes(agents)
    return repo


def test_repo_setup_fresh_root_gets_agents_md_only_and_a_rerun_changes_nothing(setup_box) -> None:
    repo = _repo(setup_box)
    result = _dispatch_setup(repo, setup_box)
    assert result["created"], result
    assert (repo / "AGENTS.md").read_bytes().startswith(b"# ")
    assert not (repo / "CLAUDE.md").exists()
    first = _snapshot(repo)
    _dispatch_setup(repo, setup_box)
    assert _snapshot(repo) == first


def test_repo_setup_claude_md_only_becomes_agents_md_byte_for_byte(setup_box) -> None:
    repo = _repo(setup_box, claude=USER_BYTES)
    _dispatch_setup(repo, setup_box)
    assert (repo / "AGENTS.md").read_bytes() == USER_BYTES
    assert not (repo / "CLAUDE.md").exists()
    first = _snapshot(repo)
    _dispatch_setup(repo, setup_box)
    assert _snapshot(repo) == first
    assert not (repo / "CLAUDE.md").exists()


def test_repo_setup_with_both_files_keeps_both_texts_and_a_rerun_appends_nothing(setup_box) -> None:
    repo = _repo(setup_box, claude=USER_BYTES, agents=AGENTS_BYTES)
    _dispatch_setup(repo, setup_box)
    merged = (repo / "AGENTS.md").read_bytes()
    assert merged.startswith(AGENTS_BYTES) and merged.endswith(USER_BYTES)
    assert merged.count(USER_BYTES) == 1 and merged.count(AGENTS_BYTES) == 1
    assert not (repo / "CLAUDE.md").exists()
    first = _snapshot(repo)
    _dispatch_setup(repo, setup_box)
    assert _snapshot(repo) == first


def _load_group_em_home(monkeypatch):
    spec = importlib.util.spec_from_file_location("geh_seeders_e2e", ENGINE_BIN / "group-em-home.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    sys.path.insert(0, str(ENGINE_BIN / "lib"))
    import engine_bootstrap

    engine = str(Path(__file__).resolve().parents[2])
    monkeypatch.setattr(engine_bootstrap, "_resolve_engine_root", lambda caller_file=None: engine)
    return mod


@pytest.fixture
def gem_box(tmp_path, monkeypatch):
    from coordinator_core.group_em import gem_home

    home = tmp_path / "gem-home"
    tpl = tmp_path / "home-CLAUDE.md"
    tpl.write_text("# group em home template\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path / "userhome"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setattr(gem_home, "resolve_home", lambda: home)
    monkeypatch.setattr(gem_home, "migrate_legacy_home", lambda: "none")
    monkeypatch.setattr(gem_home, "default_template", lambda: tpl)
    monkeypatch.setattr(gem_home, "remote_status", lambda: (None, "gh-absent"))
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.delitem(sys.modules, "engine_bootstrap", raising=False)
    return home, _load_group_em_home(monkeypatch)


def _ensure(mod, capsys) -> int:
    rc = mod.main(["ensure"])
    capsys.readouterr()
    return rc


def test_group_em_home_fresh_gets_agents_md_only_and_a_rerun_changes_nothing(gem_box, capsys) -> None:
    home, mod = gem_box
    assert _ensure(mod, capsys) == 0
    assert (home / "AGENTS.md").read_text(encoding="utf-8") == "# group em home template\n"
    assert not (home / "CLAUDE.md").exists()
    first = _snapshot(home)
    assert _ensure(mod, capsys) == 0
    assert _snapshot(home) == first


def test_group_em_home_claude_md_only_becomes_agents_md_byte_for_byte(gem_box, capsys) -> None:
    home, mod = gem_box
    home.mkdir()
    (home / "CLAUDE.md").write_bytes(USER_BYTES)
    assert _ensure(mod, capsys) == 0
    assert (home / "AGENTS.md").read_bytes() == USER_BYTES
    assert not (home / "CLAUDE.md").exists()
    first = _snapshot(home)
    assert _ensure(mod, capsys) == 0
    assert _snapshot(home) == first


def test_group_em_home_with_both_files_keeps_both_texts_and_a_rerun_appends_nothing(gem_box, capsys) -> None:
    home, mod = gem_box
    home.mkdir()
    (home / "CLAUDE.md").write_bytes(USER_BYTES)
    (home / "AGENTS.md").write_bytes(AGENTS_BYTES)
    assert _ensure(mod, capsys) == 0
    merged = (home / "AGENTS.md").read_bytes()
    assert merged.startswith(AGENTS_BYTES) and merged.endswith(USER_BYTES)
    assert not (home / "CLAUDE.md").exists()
    first = _snapshot(home)
    assert _ensure(mod, capsys) == 0
    assert _snapshot(home) == first


@pytest.fixture
def scaffold_box(tmp_path, monkeypatch):
    monkeypatch.setattr(new_project_scaffold, "read_content_root", lambda: "")
    monkeypatch.setattr(new_project_scaffold, "_register_repo", lambda *a, **k: 0)
    monkeypatch.delenv("COORDINATOR_PROJECTS_ROOT", raising=False)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    return tmp_path


_CONVENTIONS = b"# sib\r\n\r\n## Runtime conventions\r\n\r\n- naked Python\r\n"


def _sibling(root: Path, *, claude: bytes | None = None, agents: bytes | None = None) -> Path:
    root.mkdir()
    (root / "coordinator.local.md").write_text("---\nproject_type: game-dev\n---\n", encoding="utf-8")
    if claude is not None:
        (root / "CLAUDE.md").write_bytes(claude)
    if agents is not None:
        (root / "AGENTS.md").write_bytes(agents)
    return root


def _scaffold(box: Path, sib: Path, name: str) -> int:
    parent = box / "parent"
    parent.mkdir(exist_ok=True)
    return new_project_scaffold.main(
        ["--name", name, "--parent", str(parent), "--template", "empty", "--no-smoke", "--like", str(sib)]
    )


@pytest.mark.parametrize(
    "claude,agents,expected",
    [
        (None, b"# sib\n\n## Runtime conventions\n\n- from agents\n", b"- from agents"),
        (_CONVENTIONS, None, b"naked Python"),
        (b"# sib\n\n## Runtime conventions\n\n- from claude\n", b"# sib\n\n## Runtime conventions\n\n- from agents\n", b"- from agents"),
    ],
    ids=["agents-only", "claude-only", "both-files"],
)
def test_new_project_scaffold_writes_agents_md_never_claude_md(scaffold_box, claude, agents, expected) -> None:
    sib = _sibling(scaffold_box / "sib", claude=claude, agents=agents)
    assert _scaffold(scaffold_box, sib, "X") == 0
    target = scaffold_box / "parent" / "X"
    assert expected in (target / "AGENTS.md").read_bytes()
    assert not (target / "CLAUDE.md").exists()


def test_new_project_scaffold_without_sibling_conventions_writes_neither_and_a_rerun_refuses(scaffold_box) -> None:
    sib = _sibling(scaffold_box / "sib")
    assert _scaffold(scaffold_box, sib, "X") == 0
    target = scaffold_box / "parent" / "X"
    assert not (target / "AGENTS.md").exists() and not (target / "CLAUDE.md").exists()
    first = _snapshot(target)
    assert _scaffold(scaffold_box, sib, "X") != 0
    assert _snapshot(target) == first
