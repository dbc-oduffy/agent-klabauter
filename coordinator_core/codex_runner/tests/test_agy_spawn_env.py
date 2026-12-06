"""Unit tests for per-worker Agy scratch HOME shaping and cleanup."""

from __future__ import annotations

import errno
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.codex_runner import agy_spawn_env as ase

REPO_ROOT = Path(__file__).resolve().parents[3]
PRETOOL_HOOK = REPO_ROOT / "coordinator" / "bin" / "unimatrix-agy-hook-pretool.py"


@pytest.fixture(autouse=True)
def _isolated_scratch_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    scratch = tmp_path / "scratch-root"
    monkeypatch.setattr(ase.temp_layout, "scratch_root", lambda _repo=None: scratch)
    return scratch


def _seed_real_home(tmp_path: Path, *, with_keychains: bool = True, with_gitconfig: bool = True) -> Path:
    home = tmp_path / "real-home"
    gemini = home / ".gemini"
    (gemini / "antigravity-cli" / "brain").mkdir(parents=True)
    for name in (
        "oauth_creds.json",
        "google_accounts.json",
        "settings.json",
        "state.json",
        "installation_id",
    ):
        (gemini / name).write_text(f"content:{name}", encoding="utf-8")
    (gemini / "GEMINI.md").write_text("# global em doctrine\n", encoding="utf-8")

    cfg = gemini / "config"
    cfg.mkdir(parents=True)
    (cfg / "hooks.json").write_text('{"PreToolUse": []}', encoding="utf-8")
    (cfg / "config.json").write_text('{"hooks": true}', encoding="utf-8")
    (cfg / "mcp_config.json").write_text('{"mcpServers": {"project-rag": {}}}', encoding="utf-8")

    plugin = cfg / "plugins" / "coordinator"
    plugin.mkdir(parents=True)
    (plugin / "plugin.json").write_text('{"name": "coordinator"}', encoding="utf-8")
    (plugin / "hooks.json").write_text('{"hooks": {}}', encoding="utf-8")
    for sub in ("hooks", "bin", "scripts"):
        (plugin / sub).mkdir()
        (plugin / sub / f"{sub}.txt").write_text(f"in-{sub}", encoding="utf-8")
    for omitted in ("skills", "agents", "rules"):
        (plugin / omitted).mkdir()
        (plugin / omitted / f"{omitted}.md").write_text(f"omitted-{omitted}", encoding="utf-8")

    if with_keychains:
        kc = home / "Library" / "Keychains"
        kc.mkdir(parents=True)
        (kc / "login.keychain-db").write_text("kc-data", encoding="utf-8")

    if with_gitconfig:
        (home / ".gitconfig").write_text("[user]\nname = Test\n", encoding="utf-8")

    return home


def test_required_links_omissions_and_permissions_from_environ(tmp_path: Path) -> None:
    real_home = _seed_real_home(tmp_path)
    repo = tmp_path / "repo"
    (repo / ".project-rag").mkdir(parents=True)

    env: dict[str, str] = {}
    ctx = ase.shape_agy_child(
        env,
        repo_root=repo,
        profile="code",
        environ={
            "HOME": str(real_home),
            "ANTIGRAVITY_APP_DATA_DIR": str(real_home / ".gemini" / "antigravity-cli"),
        },
        platform="darwin",
    )

    assert ctx.status == "shaped"
    assert ctx.scratch_home is not None
    assert ctx.real_home == real_home
    assert ctx.reason is None
    assert ctx.omitted_mcp is False
    assert env["HOME"] == str(ctx.scratch_home)
    assert env["COORDINATOR_SETTINGS_HOME"] == str(real_home / ".agent-coordinator-settings")
    assert env["ANTIGRAVITY_APP_DATA_DIR"] == str(real_home / ".gemini" / "antigravity-cli")

    if os.name != "nt":
        assert stat.S_IMODE(os.stat(ctx.scratch_home).st_mode) == 0o700

    sh = ctx.scratch_home
    for rel in (
        ".gemini/antigravity-cli",
        ".gemini/oauth_creds.json",
        ".gemini/google_accounts.json",
        ".gemini/settings.json",
        ".gemini/state.json",
        ".gemini/installation_id",
        "Library/Keychains",
        ".gitconfig",
        ".gemini/config/hooks.json",
        ".gemini/config/config.json",
        ".gemini/config/mcp_config.json",
        ".gemini/config/plugins/coordinator/plugin.json",
        ".gemini/config/plugins/coordinator/hooks.json",
        ".gemini/config/plugins/coordinator/hooks",
        ".gemini/config/plugins/coordinator/bin",
        ".gemini/config/plugins/coordinator/scripts",
    ):
        assert (sh / rel).exists(), f"missing expected link: {rel}"

    for omitted_rel in (
        ".gemini/GEMINI.md",
        ".gemini/config/plugins/coordinator/skills",
        ".gemini/config/plugins/coordinator/agents",
        ".gemini/config/plugins/coordinator/rules",
    ):
        assert not os.path.lexists(sh / omitted_rel), f"omitted path leaked: {omitted_rel}"


def test_absent_optional_files_and_non_file_gitconfig_skipped_cleanly(tmp_path: Path) -> None:
    real_home = tmp_path / "minimal-home"
    (real_home / ".gemini" / "antigravity-cli").mkdir(parents=True)
    (real_home / ".gitconfig").mkdir()  # directory, not a file
    repo = tmp_path / "repo"
    repo.mkdir()

    env: dict[str, str] = {"HOME": str(real_home)}
    ctx = ase.shape_agy_child(env, repo_root=repo, profile="read", environ={}, platform="linux")

    assert ctx.status == "shaped"
    assert ctx.scratch_home is not None
    assert (ctx.scratch_home / ".gemini" / "antigravity-cli").is_dir()
    assert not os.path.lexists(ctx.scratch_home / ".gitconfig")
    assert not os.path.lexists(ctx.scratch_home / ".gemini" / "oauth_creds.json")
    assert not os.path.lexists(ctx.scratch_home / "Library" / "Keychains")


def test_missing_real_gemini_returns_skipped_without_mutating_home(tmp_path: Path) -> None:
    bare_home = tmp_path / "bare-home"
    bare_home.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()

    env = {"HOME": str(bare_home)}
    ctx = ase.shape_agy_child(env, repo_root=repo, profile="code", environ={}, platform="darwin")

    assert ctx == ase.AgyHomeContext(
        status="skipped",
        scratch_home=None,
        real_home=bare_home,
        reason="real ~/.gemini absent",
        omitted_mcp=False,
    )
    assert env["HOME"] == str(bare_home)


@pytest.mark.parametrize(
    ("profile", "has_rag", "omit_mcp", "expect_omitted"),
    [
        ("relay", True, None, True),
        ("relay", False, None, True),
        ("read", False, None, True),
        ("code", False, None, True),
        ("read", True, None, False),
        ("code", True, None, False),
        ("code", True, True, True),
        ("relay", False, False, False),
    ],
)
def test_mcp_config_omission_matrix(
    tmp_path: Path,
    profile: str,
    has_rag: bool,
    omit_mcp: bool | None,
    expect_omitted: bool,
) -> None:
    real_home = _seed_real_home(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    if has_rag:
        (repo / ".project-rag").mkdir()

    env: dict[str, str] = {"HOME": str(real_home)}
    ctx = ase.shape_agy_child(
        env,
        repo_root=repo,
        profile=profile,
        omit_mcp=omit_mcp,
        environ={},
        platform="linux",
    )

    assert ctx.status == "shaped"
    assert ctx.scratch_home is not None
    assert ctx.omitted_mcp is expect_omitted
    mcp_path = ctx.scratch_home / ".gemini" / "config" / "mcp_config.json"
    assert os.path.lexists(mcp_path) is (not expect_omitted)


def test_transcript_write_through_lands_in_real_brain(tmp_path: Path) -> None:
    real_home = _seed_real_home(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()

    env: dict[str, str] = {"HOME": str(real_home)}
    ctx = ase.shape_agy_child(env, repo_root=repo, profile="read", environ={}, platform="darwin")
    assert ctx.status == "shaped" and ctx.scratch_home is not None

    conv_dir = ctx.scratch_home / ".gemini" / "antigravity-cli" / "brain" / "conv-abc"
    conv_dir.mkdir(parents=True, exist_ok=True)
    (conv_dir / "transcript.jsonl").write_text('{"turn": 1}\n', encoding="utf-8")

    real_transcript = real_home / ".gemini" / "antigravity-cli" / "brain" / "conv-abc" / "transcript.jsonl"
    assert real_transcript.read_text(encoding="utf-8") == '{"turn": 1}\n'


def test_pretool_and_posttool_hooks_fire_and_resolve_real_settings_home(tmp_path: Path) -> None:
    real_home = _seed_real_home(tmp_path)
    real_settings = real_home / ".agent-coordinator-settings"
    real_settings.mkdir(parents=True)
    repo = tmp_path / "repo"
    repo.mkdir()

    base_env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(real_home),
        "COORDINATOR_SETTINGS_HOME": str(real_settings),
    }
    if os.name == "nt":
        for k in ("SYSTEMROOT", "COMSPEC", "WINDIR"):
            if k in os.environ:
                base_env[k] = os.environ[k]

    ctx = ase.shape_agy_child(base_env, repo_root=repo, profile="code", environ={}, platform=sys.platform)
    assert ctx.status == "shaped" and ctx.scratch_home is not None
    assert base_env["HOME"] == str(ctx.scratch_home)
    assert base_env["COORDINATOR_SETTINGS_HOME"] == str(real_settings)

    conv_id = "conv-hook-proof-01"
    payload = json.dumps(
        {
            "conversationId": conv_id,
            "toolCall": {"name": "run_command", "args": {"CommandLine": "echo hi"}},
        }
    )

    pre = subprocess.run(
        [sys.executable, str(PRETOOL_HOOK)],
        input=payload,
        text=True,
        capture_output=True,
        env=base_env,
        timeout=15,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert pre.returncode == 0, pre.stderr
    pre_out = json.loads(pre.stdout)
    assert pre_out.get("decision") == "allow"

    post = subprocess.run(
        [sys.executable, str(PRETOOL_HOOK), "--event", "PostToolUse"],
        input=payload,
        text=True,
        capture_output=True,
        env=base_env,
        timeout=15,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert post.returncode == 0, post.stderr
    assert json.loads(post.stdout) == {}

    log_file = real_settings / "unimatrix" / "agy-legs" / f"{conv_id}.log"
    assert log_file.is_file()
    log_text = log_file.read_text(encoding="utf-8")
    assert "hook PreToolUse" in log_text
    assert "hook PostToolUse" in log_text
    assert not (ctx.scratch_home / ".agent-coordinator-settings").exists()


def test_darwin_links_keychains_and_linux_omits_keychains(tmp_path: Path) -> None:
    real_home = _seed_real_home(tmp_path, with_keychains=True)
    repo = tmp_path / "repo"
    repo.mkdir()

    darwin_env = {"HOME": str(real_home)}
    darwin_ctx = ase.shape_agy_child(darwin_env, repo_root=repo, profile="read", environ={}, platform="darwin")
    assert darwin_ctx.scratch_home is not None
    assert (darwin_ctx.scratch_home / "Library" / "Keychains" / "login.keychain-db").is_file()

    linux_env = {"HOME": str(real_home)}
    linux_ctx = ase.shape_agy_child(linux_env, repo_root=repo, profile="read", environ={}, platform="linux")
    assert linux_ctx.scratch_home is not None
    assert not os.path.lexists(linux_ctx.scratch_home / "Library" / "Keychains")


def test_windows_uses_junctions_and_hardlink_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_home = _seed_real_home(tmp_path, with_keychains=False)
    repo = tmp_path / "repo"
    repo.mkdir()

    junctions: list[tuple[str, str]] = []
    real_symlink = os.symlink

    def fake_junction(src: str, dst: str) -> None:
        junctions.append((src, dst))
        real_symlink(src, dst, target_is_directory=True)

    def failing_file_symlink(src, dst, target_is_directory: bool = False) -> None:
        if not target_is_directory:
            raise OSError(1314, "A required privilege is not held by the client")
        real_symlink(src, dst, target_is_directory=True)

    monkeypatch.setattr(ase, "_make_junction", fake_junction)
    monkeypatch.setattr(os, "symlink", failing_file_symlink)

    env = {"USERPROFILE": str(real_home), "HOME": str(real_home)}
    ctx = ase.shape_agy_child(env, repo_root=repo, profile="read", environ={}, platform="win32")

    assert ctx.status == "shaped"
    assert ctx.scratch_home is not None
    assert env["USERPROFILE"] == str(ctx.scratch_home)
    assert env["HOME"] == str(ctx.scratch_home)
    junction_names = {Path(dst).name for _, dst in junctions}
    assert {"antigravity-cli", "hooks", "bin", "scripts"}.issubset(junction_names)

    linked_oauth = ctx.scratch_home / ".gemini" / "oauth_creds.json"
    assert linked_oauth.is_file()
    assert not linked_oauth.is_symlink()
    assert os.path.samefile(linked_oauth, real_home / ".gemini" / "oauth_creds.json")


def test_windows_link_failure_cleans_up_and_returns_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _isolated_scratch_root: Path
) -> None:
    real_home = _seed_real_home(tmp_path, with_keychains=False)
    repo = tmp_path / "repo"
    repo.mkdir()

    def fail_junction(_src: str, _dst: str) -> None:
        raise OSError(errno.EACCES, "junction denied")

    def fail_symlink(_src, _dst, target_is_directory: bool = False) -> None:
        raise OSError(1314, "symlink privilege unavailable")

    def fail_link(_src, _dst) -> None:
        raise OSError(errno.EXDEV, "cross-device link")

    monkeypatch.setattr(ase, "_make_junction", fail_junction)
    monkeypatch.setattr(os, "symlink", fail_symlink)
    monkeypatch.setattr(os, "link", fail_link)

    env = {"USERPROFILE": str(real_home), "HOME": str(real_home)}
    ctx = ase.shape_agy_child(env, repo_root=repo, profile="code", environ={}, platform="win32")

    assert ctx.status == "skipped"
    assert ctx.scratch_home is None
    assert ctx.real_home == real_home
    assert ctx.omitted_mcp is False
    assert ctx.reason is not None and "win32 link unavailable" in ctx.reason
    assert env["USERPROFILE"] == str(real_home)
    assert env["HOME"] == str(real_home)

    worker_root = _isolated_scratch_root / "agy-worker-home"
    if worker_root.exists():
        assert list(worker_root.iterdir()) == []


def test_cleanup_deletes_scratch_home_and_preserves_real_home(tmp_path: Path) -> None:
    real_home = _seed_real_home(tmp_path, with_keychains=True)
    brain_file = real_home / ".gemini" / "antigravity-cli" / "brain" / "existing.jsonl"
    brain_file.write_text('{"keep": true}\n', encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()

    env = {"HOME": str(real_home)}
    ctx = ase.shape_agy_child(env, repo_root=repo, profile="code", environ={}, platform="darwin")
    assert ctx.status == "shaped" and ctx.scratch_home is not None

    assert ase.cleanup_agy_child(ctx) is True
    assert not ctx.scratch_home.exists()
    assert brain_file.read_text(encoding="utf-8") == '{"keep": true}\n'
    assert (real_home / ".gemini" / "config" / "plugins" / "coordinator" / "hooks" / "hooks.txt").read_text(
        encoding="utf-8"
    ) == "in-hooks"
    assert (real_home / "Library" / "Keychains" / "login.keychain-db").read_text(encoding="utf-8") == "kc-data"

    assert ase.cleanup_agy_child(None) is False
    assert ase.cleanup_agy_child(
        ase.AgyHomeContext(status="skipped", scratch_home=None, real_home=real_home, reason="x")
    ) is False


def test_posix_pins_warm_runtime_base_to_real_cache_when_unset(tmp_path: Path) -> None:
    real_home = _seed_real_home(tmp_path, with_keychains=False)
    repo = tmp_path / "repo"
    repo.mkdir()

    env: dict[str, str] = {"HOME": str(real_home)}
    ctx = ase.shape_agy_child(env, repo_root=repo, profile="read", environ={}, platform="linux")

    assert ctx.status == "shaped"
    assert env["COORDINATOR_WARM_RUNTIME_BASE"] == str(real_home / ".cache")


def test_posix_preserves_existing_or_environ_warm_runtime_base(tmp_path: Path) -> None:
    real_home = _seed_real_home(tmp_path, with_keychains=False)
    repo = tmp_path / "repo"
    repo.mkdir()

    env_existing: dict[str, str] = {
        "HOME": str(real_home),
        "COORDINATOR_WARM_RUNTIME_BASE": "/custom/env-base",
    }
    ase.shape_agy_child(
        env_existing,
        repo_root=repo,
        profile="read",
        environ={"COORDINATOR_WARM_RUNTIME_BASE": "/custom/environ-base"},
        platform="darwin",
    )
    assert env_existing["COORDINATOR_WARM_RUNTIME_BASE"] == "/custom/env-base"

    env_from_environ: dict[str, str] = {"HOME": str(real_home)}
    ase.shape_agy_child(
        env_from_environ,
        repo_root=repo,
        profile="read",
        environ={"COORDINATOR_WARM_RUNTIME_BASE": "/custom/environ-base"},
        platform="linux",
    )
    assert env_from_environ["COORDINATOR_WARM_RUNTIME_BASE"] == "/custom/environ-base"


def test_posix_skips_pin_when_machine_local_override_is_absolute_or_localappdata_set(
    tmp_path: Path,
) -> None:
    real_home = _seed_real_home(tmp_path, with_keychains=False)
    repo = tmp_path / "repo"
    repo.mkdir()

    settings_dir = real_home / ".agent-coordinator-settings"
    override_file = settings_dir / "machine-local" / ".coordinator-warm-runtime-base"
    override_file.parent.mkdir(parents=True)
    override_file.write_text("/opt/warm-runtime\n", encoding="utf-8")

    env_override: dict[str, str] = {"HOME": str(real_home)}
    ase.shape_agy_child(env_override, repo_root=repo, profile="read", environ={}, platform="linux")
    assert "COORDINATOR_WARM_RUNTIME_BASE" not in env_override

    override_file.write_text("relative/path\n", encoding="utf-8")
    env_relative: dict[str, str] = {"HOME": str(real_home)}
    ase.shape_agy_child(env_relative, repo_root=repo, profile="read", environ={}, platform="linux")
    assert env_relative["COORDINATOR_WARM_RUNTIME_BASE"] == str(real_home / ".cache")

    override_file.unlink()
    env_localappdata: dict[str, str] = {"HOME": str(real_home)}
    ase.shape_agy_child(
        env_localappdata,
        repo_root=repo,
        profile="read",
        environ={"LOCALAPPDATA": "/some/localappdata"},
        platform="linux",
    )
    assert "COORDINATOR_WARM_RUNTIME_BASE" not in env_localappdata


def test_windows_does_not_pin_warm_runtime_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_home = _seed_real_home(tmp_path, with_keychains=False)
    repo = tmp_path / "repo"
    repo.mkdir()

    real_symlink = os.symlink
    monkeypatch.setattr(ase, "_make_junction", lambda src, dst: real_symlink(src, dst, target_is_directory=True))

    env: dict[str, str] = {"USERPROFILE": str(real_home), "HOME": str(real_home)}
    ctx = ase.shape_agy_child(env, repo_root=repo, profile="read", environ={}, platform="win32")

    assert ctx.status == "shaped"
    assert "COORDINATOR_WARM_RUNTIME_BASE" not in env


def test_keep_em_doctrine_links_gemini_md_and_rules_while_omitting_skills_agents_and_mcp(
    tmp_path: Path,
) -> None:
    real_home = _seed_real_home(tmp_path)
    repo_with_rag = tmp_path / "repo-with-rag"
    (repo_with_rag / ".project-rag").mkdir(parents=True)
    repo_no_rag = tmp_path / "repo-no-rag"
    repo_no_rag.mkdir()

    # Default keep_em_doctrine=False omits GEMINI.md and rules.
    env_default: dict[str, str] = {"HOME": str(real_home)}
    ctx_default = ase.shape_agy_child(
        env_default, repo_root=repo_with_rag, profile="code", environ={}, platform="linux"
    )
    assert ctx_default.status == "shaped" and ctx_default.scratch_home is not None
    assert not os.path.lexists(ctx_default.scratch_home / ".gemini" / "GEMINI.md")
    assert not os.path.lexists(
        ctx_default.scratch_home / ".gemini" / "config" / "plugins" / "coordinator" / "rules"
    )

    # keep_em_doctrine=True with profile="code" and .project-rag links GEMINI.md, rules, and mcp_config.json.
    env_code: dict[str, str] = {"HOME": str(real_home)}
    ctx_code = ase.shape_agy_child(
        env_code,
        repo_root=repo_with_rag,
        profile="code",
        keep_em_doctrine=True,
        environ={},
        platform="darwin",
    )
    assert ctx_code.status == "shaped" and ctx_code.scratch_home is not None
    assert ctx_code.omitted_mcp is False
    sh_code = ctx_code.scratch_home
    assert (sh_code / ".gemini" / "GEMINI.md").read_text(encoding="utf-8") == "# global em doctrine\n"
    assert (
        sh_code / ".gemini" / "config" / "plugins" / "coordinator" / "rules" / "rules.md"
    ).read_text(encoding="utf-8") == "omitted-rules"
    assert os.path.lexists(sh_code / ".gemini" / "config" / "mcp_config.json")
    assert not os.path.lexists(sh_code / ".gemini" / "config" / "plugins" / "coordinator" / "skills")
    assert not os.path.lexists(sh_code / ".gemini" / "config" / "plugins" / "coordinator" / "agents")

    # Conditional mcp_config.json omission still holds when .project-rag is absent or profile="relay".
    env_no_rag: dict[str, str] = {"HOME": str(real_home)}
    ctx_no_rag = ase.shape_agy_child(
        env_no_rag,
        repo_root=repo_no_rag,
        profile="code",
        keep_em_doctrine=True,
        environ={},
        platform="linux",
    )
    assert ctx_no_rag.status == "shaped" and ctx_no_rag.scratch_home is not None
    assert ctx_no_rag.omitted_mcp is True
    assert not os.path.lexists(ctx_no_rag.scratch_home / ".gemini" / "config" / "mcp_config.json")
    assert (ctx_no_rag.scratch_home / ".gemini" / "GEMINI.md").is_file()

    env_relay: dict[str, str] = {"HOME": str(real_home)}
    ctx_relay = ase.shape_agy_child(
        env_relay,
        repo_root=repo_with_rag,
        profile="relay",
        keep_em_doctrine=True,
        environ={},
        platform="linux",
    )
    assert ctx_relay.status == "shaped" and ctx_relay.scratch_home is not None
    assert ctx_relay.omitted_mcp is True
    assert not os.path.lexists(ctx_relay.scratch_home / ".gemini" / "config" / "mcp_config.json")
    assert (ctx_relay.scratch_home / ".gemini" / "GEMINI.md").is_file()


def test_keep_em_doctrine_skips_absent_gemini_md_and_rules_cleanly(tmp_path: Path) -> None:
    real_home = tmp_path / "minimal-home"
    (real_home / ".gemini" / "antigravity-cli").mkdir(parents=True)
    repo = tmp_path / "repo"
    repo.mkdir()

    env: dict[str, str] = {"HOME": str(real_home)}
    ctx = ase.shape_agy_child(
        env, repo_root=repo, profile="code", keep_em_doctrine=True, environ={}, platform="linux"
    )

    assert ctx.status == "shaped" and ctx.scratch_home is not None
    assert not os.path.lexists(ctx.scratch_home / ".gemini" / "GEMINI.md")
    assert not os.path.lexists(
        ctx.scratch_home / ".gemini" / "config" / "plugins" / "coordinator" / "rules"
    )


def test_keep_em_doctrine_windows_junction_hardlink_and_cleanup_preserves_real_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_home = _seed_real_home(tmp_path, with_keychains=False)
    repo = tmp_path / "repo"
    repo.mkdir()

    junctions: list[tuple[str, str]] = []
    real_symlink = os.symlink

    def fake_junction(src: str, dst: str) -> None:
        junctions.append((src, dst))
        real_symlink(src, dst, target_is_directory=True)

    def failing_file_symlink(src, dst, target_is_directory: bool = False) -> None:
        if not target_is_directory:
            raise OSError(1314, "A required privilege is not held by the client")
        real_symlink(src, dst, target_is_directory=True)

    monkeypatch.setattr(ase, "_make_junction", fake_junction)
    monkeypatch.setattr(os, "symlink", failing_file_symlink)

    env = {"USERPROFILE": str(real_home), "HOME": str(real_home)}
    ctx = ase.shape_agy_child(
        env, repo_root=repo, profile="code", keep_em_doctrine=True, environ={}, platform="win32"
    )

    assert ctx.status == "shaped" and ctx.scratch_home is not None
    assert "rules" in {Path(dst).name for _, dst in junctions}

    linked_gemini_md = ctx.scratch_home / ".gemini" / "GEMINI.md"
    assert linked_gemini_md.is_file()
    assert not linked_gemini_md.is_symlink()
    assert os.path.samefile(linked_gemini_md, real_home / ".gemini" / "GEMINI.md")

    assert ase.cleanup_agy_child(ctx) is True
    assert not ctx.scratch_home.exists()
    assert (real_home / ".gemini" / "GEMINI.md").read_text(encoding="utf-8") == "# global em doctrine\n"
    assert (
        real_home / ".gemini" / "config" / "plugins" / "coordinator" / "rules" / "rules.md"
    ).read_text(encoding="utf-8") == "omitted-rules"
