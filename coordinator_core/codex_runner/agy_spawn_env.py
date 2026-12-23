"""Per-worker scratch HOME shaping for Agy workflow stages and headless EM launches.

Builds a minimal per-worker HOME under `temp_layout.scratch_root(repo_root)` that links only the
auth, state, keychain, gitconfig, and hook surfaces an Agy process needs. By default
(`keep_em_doctrine=False`), global `GEMINI.md`, `skills`, `agents`, `rules`, and conditional
`mcp_config.json` are omitted for stage workers; `keep_em_doctrine=True` retains `GEMINI.md` and
`plugins/coordinator/rules` for outer headless EM launches.
"""

from __future__ import annotations

import hashlib
import os
import sys
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from coordinator_core import run_scratch, temp_layout
from coordinator_core._settings_home import default_settings_home, settings_home
from coordinator_core.owner_safe_rmtree import fast_rmtree

_GEMINI_ROOT_ENTRIES: tuple[str, ...] = (
    "antigravity-cli",
    "oauth_creds.json",
    "google_accounts.json",
    "settings.json",
    "state.json",
    "installation_id",
)

_GEMINI_CONFIG_ENTRIES: tuple[str, ...] = (
    "hooks.json",
    "config.json",
)

_COORDINATOR_PLUGIN_ENTRIES: tuple[str, ...] = (
    "plugin.json",
    "hooks.json",
    "hooks",
    "bin",
    "scripts",
)


# invariant: guarded by _HOLDERS_LOCK; counts live shaped contexts per scratch HOME so a worker
# sharing a stable path never has it removed by a peer's cleanup.
_HOLDERS: dict[str, int] = {}
_HOLDERS_LOCK = threading.Lock()


def _worker_identity(real_home: Path, profile: str, keep_em_doctrine: bool, omit_mcp: bool, platform: str) -> str:
    """Stable id of a worker's HOME shape: same inputs, same directory name, across spawns."""
    raw = "\0".join((str(real_home), profile, str(keep_em_doctrine), str(omit_mcp), platform))
    return hashlib.sha256(raw.encode("utf-8", "surrogateescape")).hexdigest()[:12]


@dataclass(frozen=True)
class AgyHomeContext:
    """Result of shaping a per-worker Agy scratch HOME."""

    status: Literal["shaped", "skipped"]
    scratch_home: Path | None
    real_home: Path | None
    reason: str | None = None
    omitted_mcp: bool = False


def _key(mapping: Mapping[str, str], name: str) -> str | None:
    target = name.upper()
    return next((k for k in mapping if k.upper() == target), None)


def _resolve_real_home(
    env: Mapping[str, str],
    environ: Mapping[str, str],
    *,
    windows: bool,
    fallback_os_home: bool,
) -> Path | None:
    var_order = ("USERPROFILE", "HOME") if windows else ("HOME", "USERPROFILE")
    for source in (env, environ):
        for var in var_order:
            k = _key(source, var)
            if k and source[k]:
                return Path(source[k])
    if fallback_os_home:
        # trap: Path.home() raises RuntimeError when neither HOME/USERPROFILE nor passwd resolves.
        try:
            return Path.home()
        except RuntimeError:
            return None
    return None


def _make_junction(src: str, dst: str) -> None:
    import _winapi

    _winapi.CreateJunction(src, dst)


def _link_entry(src: Path, dst: Path, *, windows: bool) -> None:
    if not os.path.lexists(src) or os.path.lexists(dst):
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    if os.path.isdir(src):
        if windows:
            try:
                _make_junction(os.path.abspath(src), str(dst))
                return
            except (OSError, ImportError, AttributeError):
                pass
        os.symlink(src, dst, target_is_directory=True)
        return
    try:
        os.symlink(src, dst)
    except OSError:
        if not windows:
            raise
        os.link(os.path.realpath(src), dst)


def shape_agy_child(
    env: dict[str, str],
    *,
    repo_root: Path,
    profile: str,
    omit_mcp: bool | None = None,
    keep_em_doctrine: bool = False,
    environ: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> AgyHomeContext:
    """Shape `env` to use a per-worker scratch HOME for an Agy process.

    Mutates `env` in place when shaping succeeds (pinning `COORDINATOR_SETTINGS_HOME` and
    `ANTIGRAVITY_APP_DATA_DIR`, then pointing `HOME` — and `USERPROFILE` on Windows — at the
    scratch HOME). When `keep_em_doctrine` is True, also links `.gemini/GEMINI.md` and
    `.gemini/config/plugins/coordinator/rules` for outer headless EM launches while still omitting
    `skills`, `agents`, and conditional `mcp_config.json`; when False (default), omits `GEMINI.md`
    and `rules` for stage workers. Leaves `HOME`/`USERPROFILE` untouched and returns
    `status="skipped"` when the real `~/.gemini` is absent or Windows link creation is unavailable.
    """
    environ_explicit = environ is not None
    eff_environ = os.environ if environ is None else environ
    eff_platform = sys.platform if platform is None else platform
    windows = eff_platform.startswith("win")

    real_home = _resolve_real_home(
        env,
        eff_environ,
        windows=windows,
        fallback_os_home=not environ_explicit,
    )
    if real_home is None or not (real_home / ".gemini").is_dir():
        return AgyHomeContext(
            status="skipped",
            scratch_home=None,
            real_home=real_home,
            reason="real ~/.gemini absent",
            omitted_mcp=False,
        )

    # invariant: pin COORDINATOR_SETTINGS_HOME before HOME/USERPROFILE moves to scratch_home so
    # hooks continue resolving the real settings home.
    c_key = _key(env, "COORDINATOR_SETTINGS_HOME")
    if not (c_key and env[c_key]):
        e_key = _key(eff_environ, "COORDINATOR_SETTINGS_HOME")
        if e_key and eff_environ[e_key]:
            env["COORDINATOR_SETTINGS_HOME"] = eff_environ[e_key]
        elif not environ_explicit:
            env["COORDINATOR_SETTINGS_HOME"] = str(settings_home())
        else:
            env["COORDINATOR_SETTINGS_HOME"] = str(default_settings_home(real_home))

    app_env_key = _key(env, "ANTIGRAVITY_APP_DATA_DIR")
    if not (app_env_key and env[app_env_key]):
        app_eff_key = _key(eff_environ, "ANTIGRAVITY_APP_DATA_DIR")
        if app_eff_key and eff_environ[app_eff_key]:
            env["ANTIGRAVITY_APP_DATA_DIR"] = eff_environ[app_eff_key]

    if not windows:
        # invariant: pin COORDINATOR_WARM_RUNTIME_BASE before HOME moves to scratch_home so
        # door_posix and warm.breadcrumb resolve the real ~/.cache warm socket.
        w_key = _key(env, "COORDINATOR_WARM_RUNTIME_BASE")
        if not (w_key and env[w_key]):
            ew_key = _key(eff_environ, "COORDINATOR_WARM_RUNTIME_BASE")
            if ew_key and eff_environ[ew_key]:
                env["COORDINATOR_WARM_RUNTIME_BASE"] = eff_environ[ew_key]
            else:
                localappdata_set = any(
                    (lk := _key(src, "LOCALAPPDATA")) and src[lk]
                    for src in (env, eff_environ)
                )
                settings_dir = env[_key(env, "COORDINATOR_SETTINGS_HOME") or "COORDINATOR_SETTINGS_HOME"]
                override_file = Path(settings_dir) / "machine-local" / ".coordinator-warm-runtime-base"
                has_abs_override = False
                try:
                    override_val = override_file.read_text(encoding="utf-8").strip()
                    has_abs_override = bool(override_val) and Path(override_val).is_absolute()
                except OSError:
                    pass
                if not localappdata_set and not has_abs_override:
                    env["COORDINATOR_WARM_RUNTIME_BASE"] = str(real_home / ".cache")

    effective_omit_mcp = (
        profile == "relay" or not (Path(repo_root) / ".project-rag").exists()
        if omit_mcp is None
        else bool(omit_mcp)
    )

    scratch_home = (
        temp_layout.scratch_root(repo_root)
        / "agy-worker-home"
        / f"agy-{profile}-{_worker_identity(real_home, profile, keep_em_doctrine, effective_omit_mcp, eff_platform)}"
    )

    holder_key = str(scratch_home)
    _HOLDERS_LOCK.acquire()
    reused = _HOLDERS.get(holder_key, 0) > 0
    try:
        if not reused and os.path.lexists(scratch_home):
            fast_rmtree(scratch_home)
        run_scratch.ensure_root_entry(scratch_home.parent, "codex_runner.agy_spawn_env")
        scratch_home.mkdir(parents=True, exist_ok=reused)
        if not windows:
            os.chmod(scratch_home, 0o700)

        real_gemini = real_home / ".gemini"
        scratch_gemini = scratch_home / ".gemini"

        for name in _GEMINI_ROOT_ENTRIES:
            _link_entry(real_gemini / name, scratch_gemini / name, windows=windows)

        if eff_platform == "darwin":
            _link_entry(
                real_home / "Library" / "Keychains",
                scratch_home / "Library" / "Keychains",
                windows=windows,
            )

        real_gitconfig = real_home / ".gitconfig"
        if real_gitconfig.is_file():
            _link_entry(real_gitconfig, scratch_home / ".gitconfig", windows=windows)

        real_config = real_gemini / "config"
        scratch_config = scratch_gemini / "config"
        for name in _GEMINI_CONFIG_ENTRIES:
            _link_entry(real_config / name, scratch_config / name, windows=windows)

        if not effective_omit_mcp:
            _link_entry(
                real_config / "mcp_config.json",
                scratch_config / "mcp_config.json",
                windows=windows,
            )

        real_plugin = real_config / "plugins" / "coordinator"
        scratch_plugin = scratch_config / "plugins" / "coordinator"
        for name in _COORDINATOR_PLUGIN_ENTRIES:
            _link_entry(real_plugin / name, scratch_plugin / name, windows=windows)

        if keep_em_doctrine:
            _link_entry(real_gemini / "GEMINI.md", scratch_gemini / "GEMINI.md", windows=windows)
            _link_entry(real_plugin / "rules", scratch_plugin / "rules", windows=windows)
        _HOLDERS[holder_key] = _HOLDERS.get(holder_key, 0) + 1
    except BaseException as exc:
        if not reused:
            fast_rmtree(scratch_home)
        if windows and isinstance(exc, OSError):
            return AgyHomeContext(
                status="skipped",
                scratch_home=None,
                real_home=real_home,
                reason=f"win32 link unavailable: {exc}",
                omitted_mcp=False,
            )
        raise
    finally:
        _HOLDERS_LOCK.release()

    env[_key(env, "HOME") or "HOME"] = str(scratch_home)
    if windows:
        env[_key(env, "USERPROFILE") or "USERPROFILE"] = str(scratch_home)

    return AgyHomeContext(
        status="shaped",
        scratch_home=scratch_home,
        real_home=real_home,
        reason=None,
        omitted_mcp=effective_omit_mcp,
    )


def cleanup_agy_child(ctx: AgyHomeContext | None) -> bool:
    """Remove the per-worker scratch HOME without following symlinks or junctions."""
    if ctx is None or ctx.scratch_home is None:
        return False
    key = str(ctx.scratch_home)
    with _HOLDERS_LOCK:
        left = _HOLDERS.get(key, 0) - 1
        if left > 0:
            _HOLDERS[key] = left
            return True
        _HOLDERS.pop(key, None)
        return fast_rmtree(ctx.scratch_home)
