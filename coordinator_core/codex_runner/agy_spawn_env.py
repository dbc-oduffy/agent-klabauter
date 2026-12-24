"""Per-worker scratch HOME shaping for Agy workflow stages and headless EM launches.

Builds a minimal per-worker HOME on the real HOME volume on Windows, or under scratch on POSIX, linking only the
auth, state, keychain, gitconfig, and hook surfaces an Agy process needs. By default
(`keep_em_doctrine=False`), global `GEMINI.md`, `skills`, `agents`, `rules`, and conditional
`mcp_config.json` are omitted for stage workers; `keep_em_doctrine=True` retains `GEMINI.md` and
`plugins/coordinator/rules` and persistent conversation and presence directories for outer
headless EM launches.
"""

from __future__ import annotations

import errno
import hashlib
import os
import re
import stat
import sys
import threading
import time
import uuid
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Literal

from coordinator_core import run_scratch, temp_layout
from coordinator_core._settings_home import default_settings_home, settings_home

_GEMINI_ROOT_ENTRIES: tuple[str, ...] = (
    "oauth_creds.json",
    "google_accounts.json",
    "settings.json",
    "state.json",
    "installation_id",
)

_ANTIGRAVITY_CLI_ENTRIES: tuple[str, ...] = (
    "brain",
    "settings.json",
    "bin",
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


_GENERATION = re.compile(r"generation-(?:default|[0-9a-f]{32})\Z")
_LEASE = re.compile(r"lease-[0-9a-f]{32}\Z")
_REPARSE = 0x400
_LOCK_RETRY_SECONDS = 0.1


class _UnsafeHome(OSError):
    pass


class _HomeBusy(OSError):
    pass


@dataclass
class _Lifetime:
    identity: Path
    generation: Path
    lease: BinaryIO
    lease_path: Path
    pid: int
    lock: threading.Lock = field(default_factory=threading.Lock)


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
    _lifetime: _Lifetime | None = field(default=None, repr=False, compare=False)


def safe_shape_reason(reason: str | None) -> str:
    if reason and re.fullmatch(
        r"real ~/\.gemini absent|unsafe home metadata|home identity busy|"
        r"(?:win32 link unavailable|home shape unavailable)(?: \(WinError [0-9]+\))?",
        reason,
    ):
        return reason
    return "home shape unavailable"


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


def _volume(path: Path) -> int:
    return path.resolve(strict=True).stat().st_dev


def _plain_dir(path: Path, *, create: bool = False) -> None:
    for directory in (*reversed(path.parents), path):
        try:
            st = directory.lstat()
        except FileNotFoundError:
            if not create:
                raise
            directory.mkdir(mode=0o700, exist_ok=True)
            st = directory.lstat()
        if not stat.S_ISDIR(st.st_mode) or getattr(st, "st_file_attributes", 0) & _REPARSE:
            raise _UnsafeHome()


def _worker_root(repo_root: Path, real_home: Path, env, environ, *, windows: bool) -> Path:
    if not windows:
        root = temp_layout.scratch_root(repo_root).resolve() / "agy-worker-home"
        run_scratch.ensure_root_entry(root, "codex_runner.agy_spawn_env")
        _plain_dir(root, create=True)
        return root
    for source in (env, environ):
        key = _key(source, "LOCALAPPDATA")
        if key and source[key]:
            try:
                base = Path(source[key]).resolve(strict=True)
                if _volume(base) == _volume(real_home):
                    root = base / "agy-worker-home"
                    _plain_dir(root, create=True)
                    return root
            except (OSError, RuntimeError):
                pass
            break
    root = real_home / ".agy-worker-home"
    _plain_dir(root, create=True)
    return root


def _regular(path: Path) -> os.stat_result:
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or getattr(st, "st_file_attributes", 0) & _REPARSE:
        raise _UnsafeHome()
    return st


def _open_metadata(path: Path, *, create: bool = False, exclusive: bool = False) -> BinaryIO:
    try:
        _regular(path)
    except FileNotFoundError:
        if not create:
            raise
    flags = os.O_RDWR | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    if create:
        flags |= os.O_CREAT
    if exclusive:
        flags |= os.O_EXCL
    fd = os.open(path, flags, 0o600)
    try:
        if not os.path.samestat(_regular(path), os.fstat(fd)):
            raise _UnsafeHome()
        return os.fdopen(fd, "r+b", buffering=0)
    except BaseException:
        os.close(fd)
        raise


def _try_lock(handle: BinaryIO) -> bool:
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN) or getattr(exc, "winerror", None) == 33:
            return False
        raise


@contextmanager
def _identity_lock(identity: Path, *, create: bool = False):
    _plain_dir(identity, create=create)
    with _open_metadata(identity / "lock", create=create) as lock:
        deadline = time.monotonic() + _LOCK_RETRY_SECONDS
        while not _try_lock(lock):
            if time.monotonic() >= deadline:
                raise _HomeBusy()
            time.sleep(0.005)
        yield


def _owned(generation: Path) -> None:
    if not _GENERATION.fullmatch(generation.name):
        raise _UnsafeHome()
    _plain_dir(generation)
    with _open_metadata(generation / "owned") as marker:
        if marker.read(64) != generation.parent.name.encode("ascii"):
            raise _UnsafeHome()


def _current(identity: Path) -> Path | None:
    try:
        with _open_metadata(identity / "current") as handle:
            name = handle.read(64).decode("ascii")
    except FileNotFoundError:
        return None
    except UnicodeError as exc:
        raise _UnsafeHome() from exc
    if not _GENERATION.fullmatch(name):
        raise _UnsafeHome()
    generation = identity / name
    _owned(generation)
    return generation


def _publish(generation: Path) -> None:
    temporary = generation.parent / f"publish-{uuid.uuid4().hex}"
    with _open_metadata(temporary, create=True, exclusive=True) as handle:
        handle.write(generation.name.encode("ascii"))
    os.replace(temporary, generation.parent / "current")


def _has_holders(generation: Path) -> bool:
    _owned(generation)
    live = False
    for entry in generation.iterdir():
        if not _LEASE.fullmatch(entry.name):
            continue
        with _open_metadata(entry) as lease:
            stale = _try_lock(lease)
        if stale:
            entry.unlink()
        else:
            live = True
    return live


def fast_rmtree(path: Path) -> bool:
    """Remove an owned tree without changing attributes on linked files or reparse points."""
    try:
        st = path.lstat()
        is_dir = stat.S_ISDIR(st.st_mode)
        reparse = getattr(st, "st_file_attributes", 0) & _REPARSE
        if is_dir and not reparse:
            for child in path.iterdir():
                fast_rmtree(child)
            path.rmdir()
        elif is_dir:
            path.rmdir()
        else:
            path.unlink()
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False


def _remove_generation(generation: Path) -> bool:
    _owned(generation)
    if not fast_rmtree(generation / "home"):
        return False
    # Keep ownership metadata until the HOME is gone. Never remove unfamiliar entries.
    try:
        if any(entry.name != "owned" for entry in generation.iterdir()):
            return False
        (generation / "owned").unlink()
        generation.rmdir()
    except OSError:
        return False
    return True


def _retire(generation: Path) -> bool:
    # Unpublish before touching any part of the HOME, including on crash recovery.
    (generation.parent / "current").unlink()
    if _remove_generation(generation):
        return True
    try:
        generation.rename(generation.with_name(f"generation-{uuid.uuid4().hex}"))
    except OSError:
        pass
    return False


def _retry_retired(identity: Path, current: Path | None) -> None:
    attempts = 0
    for generation in identity.iterdir():
        if generation == current or not _GENERATION.fullmatch(generation.name):
            continue
        if attempts == 4:
            break
        attempts += 1
        try:
            if not _has_holders(generation):
                _remove_generation(generation)
        except OSError:
            continue


def _new_generation(identity: Path) -> Path:
    generation = identity / "generation-default"
    try:
        generation.mkdir(mode=0o700)
    except FileExistsError:
        generation = identity / f"generation-{uuid.uuid4().hex}"
        generation.mkdir(mode=0o700)
    with _open_metadata(generation / "owned", create=True, exclusive=True) as marker:
        marker.write(identity.name.encode("ascii"))
    (generation / "home").mkdir(mode=0o700)
    return generation


def _lease_generation(identity: Path, generation: Path) -> _Lifetime:
    path = generation / f"lease-{uuid.uuid4().hex}"
    lease = _open_metadata(path, create=True, exclusive=True)
    try:
        if not _try_lock(lease):
            raise _HomeBusy()
    except BaseException:
        lease.close()
        raise
    return _Lifetime(identity, generation, lease, path, os.getpid())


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
    `.gemini/config/plugins/coordinator/rules` and persistent Agy conversations and presence for
    outer headless EM launches while still omitting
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

    reason = "win32 link unavailable" if windows else "home shape unavailable"
    try:
        resolved_home = real_home.resolve(strict=True)
        root = _worker_root(repo_root, resolved_home, env, eff_environ, windows=windows)
        # A live v2 EM home can contain private conversation files instead of links.
        shape_version = "v3" if keep_em_doctrine else "v2"
        identity = root / f"{shape_version}-{_worker_identity(resolved_home, profile, keep_em_doctrine, effective_omit_mcp, eff_platform)}"
        with _identity_lock(identity, create=True):
            generation = _current(identity)
            _retry_retired(identity, generation)
            if generation is not None and not _has_holders(generation):
                _retire(generation)
                generation = None
            if generation is None:
                generation = _new_generation(identity)
                scratch_home = generation / "home"
                try:
                    _populate_home(resolved_home, scratch_home, windows, eff_platform, effective_omit_mcp, keep_em_doctrine)
                    lifetime = _lease_generation(identity, generation)
                    try:
                        _publish(generation)
                    except BaseException:
                        lifetime.lease.close()
                        raise
                except BaseException:
                    if not _has_holders(generation):
                        _remove_generation(generation)
                    raise
            else:
                scratch_home = generation / "home"
                _plain_dir(scratch_home)
                lifetime = _lease_generation(identity, generation)
    except (OSError, RuntimeError) as exc:
        if isinstance(exc, _UnsafeHome):
            reason = "unsafe home metadata"
        elif isinstance(exc, _HomeBusy):
            reason = "home identity busy"
        elif isinstance(getattr(exc, "winerror", None), int):
            reason += f" (WinError {exc.winerror})"
        return AgyHomeContext(
            status="skipped", scratch_home=None, real_home=real_home, reason=reason,
            omitted_mcp=False,
        )

    env[_key(env, "HOME") or "HOME"] = str(scratch_home)
    if windows:
        env[_key(env, "USERPROFILE") or "USERPROFILE"] = str(scratch_home)

    return AgyHomeContext(
        status="shaped",
        scratch_home=scratch_home,
        real_home=real_home,
        reason=None,
        omitted_mcp=effective_omit_mcp,
        _lifetime=lifetime,
    )


def _populate_home(real_home: Path, scratch_home: Path, windows: bool, eff_platform: str,
                   effective_omit_mcp: bool, keep_em_doctrine: bool) -> None:
    real_gemini = real_home / ".gemini"
    scratch_gemini = scratch_home / ".gemini"

    for name in _GEMINI_ROOT_ENTRIES:
        _link_entry(real_gemini / name, scratch_gemini / name, windows=windows)

    real_app_dir = real_gemini / "antigravity-cli"
    scratch_app_dir = scratch_gemini / "antigravity-cli"
    if keep_em_doctrine:
        for name in ("conversations", "presence"):
            target = real_app_dir / name
            target.mkdir(mode=0o700, parents=True, exist_ok=True)
            _link_entry(target, scratch_app_dir / name, windows=windows)
    if real_app_dir.is_dir():
        scratch_app_dir.mkdir(parents=True, exist_ok=True)
        for name in _ANTIGRAVITY_CLI_ENTRIES:
            _link_entry(real_app_dir / name, scratch_app_dir / name, windows=windows)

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


def cleanup_agy_child(ctx: AgyHomeContext | None) -> bool:
    """Remove the per-worker scratch HOME without following symlinks or junctions."""
    if ctx is None or ctx._lifetime is None:
        return False
    lifetime = ctx._lifetime
    if lifetime.pid != os.getpid():
        return False
    with lifetime.lock:
        if lifetime.lease.closed:
            return False
        return _release_lifetime(lifetime)


def _release_lifetime(lifetime: _Lifetime) -> bool:
    try:
        with _identity_lock(lifetime.identity):
            generation = _current(lifetime.identity)
            if generation != lifetime.generation:
                return False
            if not os.path.samestat(_regular(lifetime.lease_path), os.fstat(lifetime.lease.fileno())):
                return False
            lifetime.lease.close()
            lifetime.lease_path.unlink()
            _retry_retired(lifetime.identity, generation)
            if _has_holders(generation):
                return True
            return _retire(generation)
    except OSError:
        return False
    finally:
        lifetime.lease.close()
