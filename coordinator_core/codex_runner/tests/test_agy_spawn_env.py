"""Unit tests for per-worker Agy scratch HOME shaping and cleanup."""

from __future__ import annotations

import errno
import json
import os
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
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


def test_parent_conversations_sqlite_dir_is_not_linked_into_worker_home(tmp_path: Path) -> None:
    real_home = _seed_real_home(tmp_path)
    conv_dir = real_home / ".gemini" / "antigravity-cli" / "conversations"
    conv_dir.mkdir(parents=True, exist_ok=True)
    (conv_dir / "em-live.db").write_bytes(b"sqlite")
    repo = tmp_path / "repo"
    repo.mkdir()

    env: dict[str, str] = {"HOME": str(real_home)}
    ctx = ase.shape_agy_child(env, repo_root=repo, profile="code", environ={}, platform="linux")
    assert ctx.status == "shaped" and ctx.scratch_home is not None
    assert not (ctx.scratch_home / ".gemini" / "antigravity-cli").is_symlink()
    assert not os.path.lexists(ctx.scratch_home / ".gemini" / "antigravity-cli" / "conversations")


@pytest.mark.parametrize("platform", ["linux", "win32"])
@pytest.mark.parametrize("initial", ["existing", "missing-dirs", "missing-app"])
def test_em_conversations_and_presence_survive_worker_home_cleanup(tmp_path, monkeypatch, platform, initial):
    real_home = tmp_path / "real-home"
    gemini = real_home / ".gemini"
    gemini.mkdir(parents=True)
    app = gemini / "antigravity-cli"
    names = ("conversations", "presence")
    if initial != "missing-app":
        app.mkdir()
    if initial == "existing":
        for name in names:
            (app / name).mkdir()
            (app / name / "prior").write_text(name, encoding="utf-8")

    junctions = []
    native_junction = ase._make_junction

    def junction(src, dst):
        junctions.append((Path(src), Path(dst)))
        if os.name == "nt":
            native_junction(src, dst)
        else:
            os.symlink(src, dst, target_is_directory=True)

    monkeypatch.setattr(ase, "_make_junction", junction)

    def shape(keep):
        env = {"HOME": str(real_home), "USERPROFILE": str(real_home)}
        ctx = ase.shape_agy_child(env, repo_root=tmp_path, profile="code", keep_em_doctrine=keep,
                                  environ={}, platform=platform)
        assert ctx.status == "shaped" and ctx.scratch_home == Path(env["HOME"])
        if platform == "win32":
            assert Path(env["USERPROFILE"]) == ctx.scratch_home
        return ctx

    worker = shape(False)
    worker_app = worker.scratch_home / ".gemini" / "antigravity-cli"
    for name in names:
        assert not os.path.lexists(worker_app / name)
        (worker_app / name).mkdir(parents=True)
        (worker_app / name / "worker").write_text(name, encoding="utf-8")
        assert not (app / name / "worker").exists()
    if initial != "existing":
        assert all(not (app / name).exists() for name in names)

    em = shape(True)
    em_app = em.scratch_home / ".gemini" / "antigravity-cli"
    assert em.scratch_home != worker.scratch_home
    for name in names:
        assert (em_app / name).is_dir()
        assert os.path.samefile(em_app / name, app / name)
        if initial == "existing":
            assert (em_app / name / "prior").read_text(encoding="utf-8") == name
        (em_app / name / "em").write_text(name, encoding="utf-8")
        assert (app / name / "em").read_text(encoding="utf-8") == name
        assert not (worker_app / name / "em").exists()
        if platform == "win32":
            assert (app / name, em_app / name) in junctions

    assert ase.cleanup_agy_child(worker)
    assert ase.cleanup_agy_child(em)
    assert not worker.scratch_home.exists() and not em.scratch_home.exists()
    resumed = shape(True)
    resumed_app = resumed.scratch_home / ".gemini" / "antigravity-cli"
    for name in names:
        assert (app / name / "em").read_text(encoding="utf-8") == name
        assert (resumed_app / name / "em").read_text(encoding="utf-8") == name
        assert not (app / name / "worker").exists()
        if initial == "existing":
            assert (app / name / "prior").read_text(encoding="utf-8") == name
    assert ase.cleanup_agy_child(resumed)


def test_new_em_home_does_not_reuse_live_pre_persistence_generation(tmp_path):
    real_home = tmp_path / "real-home"
    real_app = real_home / ".gemini" / "antigravity-cli"
    real_app.mkdir(parents=True)
    root = ase._worker_root(tmp_path, real_home.resolve(), {}, {}, windows=False)
    old_id = ase._worker_identity(real_home.resolve(), "code", True, True, "linux")
    identity = root / f"v2-{old_id}"
    with ase._identity_lock(identity, create=True):
        generation = ase._new_generation(identity)
        old_app = generation / "home" / ".gemini" / "antigravity-cli"
        (old_app / "conversations").mkdir(parents=True)
        (old_app / "conversations" / "active").write_text("old EM", encoding="utf-8")
        lifetime = ase._lease_generation(identity, generation)
        ase._publish(generation)

    try:
        env = {"HOME": str(real_home)}
        ctx = ase.shape_agy_child(env, repo_root=tmp_path, profile="code", keep_em_doctrine=True,
                                  omit_mcp=True, environ={}, platform="linux")
        try:
            assert ctx.status == "shaped"
            assert ctx.scratch_home != generation / "home"
            new_app = ctx.scratch_home / ".gemini" / "antigravity-cli"
            for name in ("conversations", "presence"):
                assert os.path.samefile(new_app / name, real_app / name)
            assert (old_app / "conversations" / "active").read_text(encoding="utf-8") == "old EM"
        finally:
            ase.cleanup_agy_child(ctx)
    finally:
        assert ase._release_lifetime(lifetime)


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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _isolated_scratch_root: Path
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
    foreign = tmp_path / "foreign-localappdata"
    foreign.mkdir()
    def volume(path):
        return "C:" if path == real_home or real_home in path.parents else "D:"

    real_link = os.link
    def same_volume_link(src, dst):
        if volume(Path(src)) != volume(Path(dst)):
            raise OSError(errno.EXDEV, "cross-volume link")
        real_link(src, dst)

    monkeypatch.setattr(ase, "_volume", volume)
    monkeypatch.setattr(os, "link", same_volume_link)

    env = {"USERPROFILE": str(real_home), "HOME": str(real_home)}
    ctx = ase.shape_agy_child(env, repo_root=repo, profile="read", environ={"localappdata": str(foreign)}, platform="win32")

    assert ctx.status == "shaped"
    assert ctx.scratch_home is not None
    assert env["USERPROFILE"] == str(ctx.scratch_home)
    assert env["HOME"] == str(ctx.scratch_home)
    junction_names = {Path(dst).name for _, dst in junctions}
    assert {"brain", "hooks", "bin", "scripts"}.issubset(junction_names)

    linked_oauth = ctx.scratch_home / ".gemini" / "oauth_creds.json"
    assert linked_oauth.is_file()
    assert not linked_oauth.is_symlink()
    assert os.path.samefile(linked_oauth, real_home / ".gemini" / "oauth_creds.json")
    assert real_home in ctx.scratch_home.parents
    assert _isolated_scratch_root not in ctx.scratch_home.parents
    assert ctx.omitted_mcp
    assert ase.cleanup_agy_child(ctx)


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

    assert "cross-device" not in ctx.reason
    assert str(real_home) not in ctx.reason
    assert not list(real_home.glob(".agy-worker-home/**/home"))


def _shape(home: Path, repo: Path, *, platform: str = "linux", environ=None):
    return ase.shape_agy_child(
        {"HOME": str(home)}, repo_root=repo, profile="read", platform=platform,
        environ={} if environ is None else environ,
    )


def test_locked_leftover_and_stale_cleanup(tmp_path, monkeypatch):
    home = _seed_real_home(tmp_path)
    monkeypatch.setattr(ase, "_make_junction", lambda src, dst: os.symlink(src, dst, target_is_directory=True))
    first = _shape(home, tmp_path, platform="win32")
    assert first.scratch_home is not None
    updater = first.scratch_home / ".gemini/antigravity-cli/updater/update.lock"
    updater.parent.mkdir()
    updater.write_text("held")
    unlink = os.unlink
    rename = os.rename

    def locked_unlink(path, *args, **kwargs):
        if Path(path) == updater:
            raise PermissionError("updater held")
        return unlink(path, *args, **kwargs)

    def locked_rename(src, dst, *args, **kwargs):
        if Path(src) == first.scratch_home.parent:
            raise PermissionError("updater held")
        return rename(src, dst, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", locked_unlink)
        patch.setattr(os, "rename", locked_rename)
        assert not ase.cleanup_agy_child(first)
        assert updater.exists()
        second = _shape(home, tmp_path, platform="win32")
        third = _shape(home, tmp_path, platform="win32")
        assert second.scratch_home == third.scratch_home != first.scratch_home
        assert second.scratch_home is not None
        assert (second.scratch_home / ".gemini/oauth_creds.json").read_text() == "content:oauth_creds.json"
        assert not ase.cleanup_agy_child(first)
        assert ase.cleanup_agy_child(second)
        assert third.scratch_home.exists()
    assert ase.cleanup_agy_child(third)
    assert not first.scratch_home.exists()
    assert (home / ".gemini/oauth_creds.json").exists()


def test_interrupted_cleanup_cannot_republish_partial_home(tmp_path, monkeypatch):
    home = _seed_real_home(tmp_path)
    first = _shape(home, tmp_path)
    assert first.scratch_home is not None
    pointer = first.scratch_home.parent.parent / "current"

    def interrupted(path):
        assert path == first.scratch_home
        assert not pointer.exists()
        (path / ".gemini/oauth_creds.json").unlink()
        raise SystemExit(7)

    with monkeypatch.context() as patch:
        patch.setattr(ase, "fast_rmtree", interrupted)
        with pytest.raises(SystemExit):
            ase.cleanup_agy_child(first)
    assert not pointer.exists()
    assert first.scratch_home.exists()
    second = _shape(home, tmp_path)
    assert second.scratch_home is not None
    assert second.scratch_home == first.scratch_home
    assert (second.scratch_home / ".gemini/oauth_creds.json").read_text() == "content:oauth_creds.json"
    assert ase.cleanup_agy_child(second)
    assert (home / ".gemini/oauth_creds.json").exists()


def test_same_volume_localappdata(tmp_path, monkeypatch):
    home = _seed_real_home(tmp_path)
    local = tmp_path / "localappdata"
    local.mkdir()
    monkeypatch.setattr(ase, "_make_junction", lambda src, dst: os.symlink(src, dst, target_is_directory=True))
    context = _shape(home, tmp_path, platform="win32", environ={"localAppData": str(local)})
    assert context.scratch_home is not None
    assert local in context.scratch_home.parents
    assert ase.cleanup_agy_child(context)


@pytest.mark.skipif(os.name == "nt", reason="synthetic parent substitution needs rename of an open directory")
def test_substituted_parent(tmp_path, monkeypatch):
    home = _seed_real_home(tmp_path)
    local = tmp_path / "localappdata"
    local.mkdir()
    monkeypatch.setattr(ase, "_make_junction", lambda src, dst: os.symlink(src, dst, target_is_directory=True))
    context = _shape(home, tmp_path, platform="win32", environ={"localAppData": str(local)})
    assert context.scratch_home is not None
    identity = context.scratch_home.parent.parent
    moved = identity.with_name("moved-identity")
    identity.rename(moved)
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    sentinel = unrelated / "sentinel"
    sentinel.write_text("untouched")
    os.symlink(unrelated, identity, target_is_directory=True)
    assert not ase.cleanup_agy_child(context)
    assert sentinel.read_text() == "untouched"
    refused = _shape(home, tmp_path, platform="win32", environ={"localAppData": str(local)})
    assert refused.status == "skipped"
    assert refused.reason == "unsafe home metadata"


def test_unknown_lease_error_does_not_retire_live_generation(tmp_path, monkeypatch):
    home = _seed_real_home(tmp_path)
    original = _shape(home, tmp_path)
    assert original.scratch_home is not None
    open_metadata = ase._open_metadata

    def fail_lease_open(path, **kwargs):
        if path.name.startswith("lease-"):
            raise OSError(errno.EIO, "private error")
        return open_metadata(path, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(ase, "_open_metadata", fail_lease_open)
        refused = _shape(home, tmp_path)
        assert refused.status == "skipped"
        assert refused.reason == "home shape unavailable"
        assert (original.scratch_home / ".gemini/oauth_creds.json").exists()
    assert ase.cleanup_agy_child(original)


def test_identity_lock_contention_and_untrusted_pointer(tmp_path):
    home = _seed_real_home(tmp_path)
    original = _shape(home, tmp_path)
    assert original.scratch_home is not None
    identity = original.scratch_home.parent.parent
    env = {"HOME": str(home)}
    with ase._identity_lock(identity):
        refused = ase.shape_agy_child(env, repo_root=tmp_path, profile="read", environ={}, platform="linux")
    assert refused.status == "skipped"
    assert refused.reason == "home identity busy"
    assert env["HOME"] == str(home)
    assert (original.scratch_home / ".gemini/oauth_creds.json").exists()

    pointer = identity / "current"
    current = pointer.read_text(encoding="ascii")
    outside = tmp_path / "generation-default"
    outside.mkdir()
    sentinel = outside / "sentinel"
    sentinel.write_text("untouched")
    pointer.write_text(str(outside), encoding="ascii")
    refused = _shape(home, tmp_path)
    assert refused.status == "skipped"
    assert refused.reason == "unsafe home metadata"
    assert sentinel.read_text() == "untouched"
    pointer.write_text(current, encoding="ascii")
    assert ase.cleanup_agy_child(original)


def test_readonly_link_left_untouched(tmp_path, monkeypatch):
    home = _seed_real_home(tmp_path)
    target = home / ".gemini/oauth_creds.json"
    target.chmod(0o400)
    symlink = os.symlink
    monkeypatch.setattr(ase, "_make_junction", lambda src, dst: symlink(src, dst, target_is_directory=True))
    monkeypatch.setattr(os, "symlink", lambda *args, **kwargs: (_ for _ in ()).throw(OSError(errno.EACCES, "denied")))
    context = _shape(home, tmp_path, platform="win32")
    assert context.scratch_home is not None
    linked = context.scratch_home / ".gemini/oauth_creds.json"
    assert os.path.samefile(target, linked)
    unlink = os.unlink

    def blocked(path, *args, **kwargs):
        if Path(path) == linked:
            raise PermissionError("read only")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", blocked)
    assert not ase.cleanup_agy_child(context)
    assert stat.S_IMODE(target.stat().st_mode) & stat.S_IWUSR == 0
    assert target.read_text() == "content:oauth_creds.json"


@pytest.mark.parametrize("last_action", ["cleanup", "crash"])
def test_independent_holders_and_crash_recovery(tmp_path, _isolated_scratch_root, last_action):
    home = _seed_real_home(tmp_path)
    module = REPO_ROOT / "coordinator_core" / "codex_runner" / "agy_spawn_env.py"
    assert Path(ase.__file__).resolve() == module
    script = """
import os
import sys
import json
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from coordinator_core.codex_runner import agy_spawn_env as ase
module, home, repo, scratch = map(Path, sys.argv[2:])
assert Path(ase.__file__).resolve() == module, ase.__file__
ase.temp_layout.scratch_root = lambda _: scratch
input()
ctx = ase.shape_agy_child({'HOME': str(home)}, repo_root=repo, profile='read', environ={}, platform='linux')
assert ctx.status == 'shaped', ctx.reason
for name in ('oauth_creds.json', 'google_accounts.json', 'settings.json', 'state.json', 'installation_id',
             'antigravity-cli/brain', 'config/hooks.json', 'config/config.json',
             'config/plugins/coordinator/hooks', 'config/plugins/coordinator/bin', 'config/plugins/coordinator/scripts'):
    assert (ctx.scratch_home / '.gemini' / name).exists()
print(json.dumps({'module': str(Path(ase.__file__).resolve()), 'home': str(ctx.scratch_home)}), flush=True)
assert (ctx.scratch_home / '.gemini/oauth_creds.json').read_text() == 'content:oauth_creds.json'
action = input()
assert (ctx.scratch_home / '.gemini/oauth_creds.json').read_text() == 'content:oauth_creds.json'
if action == 'cleanup':
    assert ase.cleanup_agy_child(ctx)
else:
    os._exit(0)
"""
    children = [subprocess.Popen(
        [sys.executable, "-P", "-c", script, str(REPO_ROOT), str(module), str(home), str(tmp_path), str(_isolated_scratch_root)],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) for _ in range(2)]
    reader = ThreadPoolExecutor(max_workers=2)
    try:
        for child in children:
            child.stdin.write("start\n")
            child.stdin.flush()
        pending = [reader.submit(child.stdout.readline) for child in children]
        published = [result.result(timeout=10).strip() for result in pending]
        assert all(published), "a holder exited before publishing its HOME"
        receipts = [json.loads(line) for line in published]
        assert all(Path(receipt["module"]) == module for receipt in receipts)
        paths = [Path(receipt["home"]) for receipt in receipts]
        assert all(path.parent.name.startswith("generation-") for path in paths)
        print(f"holder provenance ({last_action}): {json.dumps(receipts)}")
        assert paths[0] == paths[1]
        assert (paths[0] / ".gemini/oauth_creds.json").exists()
        children[0].communicate("cleanup\n", timeout=10)
        assert children[0].returncode == 0
        assert (paths[1] / ".gemini/oauth_creds.json").exists()
        children[1].communicate(last_action + "\n", timeout=10)
        assert children[1].returncode == 0
        if last_action == "cleanup":
            assert not paths[1].exists()
        recovered = _shape(home, tmp_path)
        assert recovered.scratch_home is not None
        assert recovered.scratch_home == paths[1]
        assert (recovered.scratch_home / ".gemini/oauth_creds.json").exists()
        assert ase.cleanup_agy_child(recovered)
        assert not recovered.scratch_home.exists()
        assert (home / ".gemini/oauth_creds.json").exists()
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)
        reader.shutdown(wait=True)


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
