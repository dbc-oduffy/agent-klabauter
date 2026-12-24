"""codex_runner.resolve -- locate the codex entry: fnm [node_exe, codex_js], else PATH [codex].

Pure filesystem reads: never spawns fnm or a shell. The fnm route has no cmd.exe / .cmd shim on
Windows; the PATH fallback returns whatever which resolves (codex.cmd on Windows) as a bare argv.
"""
from __future__ import annotations

import functools
import json
import os
import shutil
import subprocess
import sys
import warnings
from pathlib import Path
from typing import Optional, Sequence

_CODEX_REL = ("@openai", "codex", "bin", "codex.js")

ALLOW_API_KEY_FLAG = "CODEX_RUNNER_ALLOW_API_KEY"
API_KEY_ENV = ("OPENAI_API_KEY", "CODEX_API_KEY")
_TRUTHY = frozenset({"1", "true", "yes", "on"})


class CodexUnavailable(RuntimeError):
    """fnm, its default node, node itself, or the @openai/codex package is absent."""


def fnm_root(platform: Optional[str] = None, env: Optional[dict] = None) -> Path:
    """FNM_DIR, else the first existing candidate root (see `_fnm_roots`), else the first candidate."""
    roots = _fnm_roots(platform, env)
    return next((r for r in roots if r.is_dir()), roots[0])


def _fnm_roots(platform: Optional[str] = None, env: Optional[dict] = None) -> list[Path]:
    """Candidate fnm roots in search order: FNM_DIR alone when set; Windows %APPDATA%\\fnm; else
    XDG_DATA_HOME or ~/.local/share fnm, plus ~/Library/Application Support/fnm on darwin.
    HOME is read from `env` before Path.home(). Raises CodexUnavailable on Windows without APPDATA."""
    platform = platform or sys.platform
    env = os.environ if env is None else env
    override = env.get("FNM_DIR")
    if override:
        return [Path(override)]
    if platform.startswith("win"):
        appdata = env.get("APPDATA")
        if not appdata:
            raise CodexUnavailable("APPDATA is unset; cannot locate the fnm root")
        return [Path(appdata) / "fnm"]
    home = _home_dir(False, env, None)
    xdg = env.get("XDG_DATA_HOME")
    roots = [(Path(xdg) if xdg else home / ".local" / "share") / "fnm"]
    if platform == "darwin":
        roots.append(home / "Library" / "Application Support" / "fnm")
    return roots


def resolve_codex(platform: Optional[str] = None, env: Optional[dict] = None) -> list[str]:
    """Return [node_exe, codex_js] for the fnm `default` alias, else [which("codex")] from PATH.

    Raises CodexUnavailable only when both miss. The PATH hit is spawned directly, never via a shell;
    on Windows it is the codex.cmd that which resolves.
    """
    try:
        return _resolve_fnm(platform, env)
    except CodexUnavailable as fnm_miss:
        e = os.environ if env is None else env
        path = e.get("PATH", "")
        windows = (platform or sys.platform).startswith("win")
        tried = [str(fnm_miss)]
        try:
            versioned = _resolve_fnm_versions(platform, env, tried)
        except CodexUnavailable as root_miss:
            versioned = None
            if str(root_miss) not in tried:
                tried.append(str(root_miss))
        if versioned:
            return versioned
        if not windows:
            which = lambda name: shutil.which(name, path=path)  # noqa: E731
            prefix_hit = _search_user_prefixes("codex", e, None, which)
            if prefix_hit:
                return [prefix_hit]
            tried.append("no codex in <home>/.local/bin, the npm global prefix bin or the brew bin")
        found = shutil.which("codex", path=path)
        if found:
            if windows and Path(found).suffix.lower() in {".cmd", ".bat"}:
                return [_native_npm_codex(Path(found))]
            return [found]
        raise CodexUnavailable("; ".join(tried) + "; codex not on PATH either") from fnm_miss


def _version_key(name: str) -> tuple:
    parts = name.lstrip("v").split(".")
    return tuple(int(p) if p.isdigit() else -1 for p in parts)


def _resolve_fnm_versions(platform: Optional[str], env: Optional[dict], tried: list[str]) -> Optional[list[str]]:
    """[node, codex.js] of the highest fnm-installed node version carrying @openai/codex, else None.

    Appends the searched directory to `tried`; raises CodexUnavailable only when the fnm root is unknowable.
    """
    platform = platform or sys.platform
    windows = platform.startswith("win")
    for root in _fnm_roots(platform, env):
        versions = root / "node-versions"
        tried.append(f"no fnm node version with @openai/codex under {versions}")
        try:
            names = sorted((p.name for p in versions.iterdir()), key=_version_key, reverse=True)
        except OSError:
            continue
        for name in names:
            install = versions / name / "installation"
            if windows:
                node, codex_js = install / "node.exe", install / "node_modules" / Path(*_CODEX_REL)
            else:
                node, codex_js = install / "bin" / "node", install / "lib" / "node_modules" / Path(*_CODEX_REL)
            if node.is_file() and codex_js.is_file():
                return [str(node), str(codex_js)]
    return None


def darwin_observed_exec(prefix: list[str]) -> list[str]:
    """Spawn the native exec directly so the broker observes the worker PID, not npm's shim."""
    from coordinator_core import host_facts

    entry = Path(prefix[-1]).resolve(strict=True)
    if entry.name != 'codex.js':
        if len(prefix) == 1:
            return [str(entry)]
        raise CodexUnavailable('cannot identify native Codex behind launcher')
    package = entry.parent.parent
    arch = {'arm64': ('arm64', 'aarch64'), 'x86_64': ('x64', 'x86_64')}[host_facts.machine()]
    native = (package / 'node_modules' / '@openai' / ('codex-darwin-' + arch[0]) /
              'vendor' / (arch[1] + '-apple-darwin') / 'bin' / 'codex')
    if not native.is_file() or (os.name != "nt" and not os.access(native, os.X_OK)):
        raise CodexUnavailable('native Codex executable absent beside npm launcher')
    return [str(native.resolve(strict=True))]


def codex_family_stage_argv(prefix: list[str], *tail: str) -> list[str]:
    """argv for a codex family-stage write run, unrestricted: `--dangerously-bypass-approvals-and-sandbox`, no `--sandbox`.

    Single builder for workflow.run_agent, headless_agents.run_agent and execute.run. Any codex sandbox fails every shell call on Windows (CreateFileMapping error 5); `--json` keeps the event stream the runners parse. `tail` follows verbatim (flags, then prompt or `-`).
    """
    return [*prefix, "exec", "--json", "--dangerously-bypass-approvals-and-sandbox", *tail]


def codex_scoped_stage_argv(prefix: list[str], writable_roots: Sequence[str], *tail: str) -> list[str]:
    """argv for a codex family-stage write run confined to `writable_roots`; never the bypass flag.

    `exec --json --sandbox <workspace mode> -c sandbox_workspace_write.writable_roots=[...] -c project_doc_max_bytes=0`,
    roots as a TOML array. The mode string is read from the worker-mode table so no second spawn-site literal
    exists here (test_every_codex_spawn_site_shaped keeps this module argv-only). Raises ValueError on no roots.
    """
    roots = [str(r) for r in writable_roots]
    if not roots:
        raise ValueError("codex_scoped_stage_argv needs at least one writable root")
    from coordinator_core.agent_pipe.worker_mode import _WorkerArgv

    mode = _WorkerArgv._STATIC["codex"][1]
    return [
        *prefix, "exec", "--json", "--sandbox", mode,
        "-c", f"sandbox_workspace_write.writable_roots={json.dumps(roots)}",
        "-c", "project_doc_max_bytes=0", *tail,
    ]


def resolve_native_cli(
    family: str, platform: Optional[str] = None, env: Optional[dict] = None, which=None,
    home: Optional[Path] = None,
) -> Optional[str]:
    """The native executable for `family` (codex, agy, grok).

    Search order: the pin env `COORDINATOR_<FAMILY>_CLI` (an executable file path), then on POSIX
    `<home>/.local/bin`, the npm global prefix bin, the brew bin, then PATH, then `<home>/.<family>/bin`.
    The npm prefix is read from `npm_config_prefix`, `<home>/.npmrc` `prefix=`, else the parent of the
    `node` on PATH, and is memoised per process; npm is never spawned.
    A POSIX directory that exists but is not traversable (EACCES) is skipped and reported once
    through a `UntraversableCliDir` warning naming it.
    POSIX PATH returns which(family). Windows takes a native `<family>.exe` on PATH as-is, else maps the
    npm `.cmd`/`.bat` shim to its native package exe without executing it. Only codex's package layout
    is known; a shim for another family raises CodexUnavailable unless the home bin dir holds the exe.
    `which` is called with one name. `home` defaults to HOME/USERPROFILE of `env`, else Path.home().
    None when every step misses.
    """
    e = os.environ if env is None else env
    if which is None:
        path = e.get("PATH", "")
        which = lambda name: shutil.which(name, path=path)  # noqa: E731
    windows = (platform or sys.platform).startswith("win")
    pinned = e.get(f"COORDINATOR_{family.upper()}_CLI")
    if pinned and os.path.isfile(pinned):
        return pinned
    binary = _binary_name(family)
    if not windows:
        found = _search_user_prefixes(binary, e, home, which)
        if found:
            return found
    try:
        found = _resolve_on_path(binary, windows, which)
    except CodexUnavailable:
        home_exe = _home_bin_exe(binary, windows, env, home)
        if home_exe:
            return home_exe
        raise
    return found or _home_bin_exe(binary, windows, env, home)


def _binary_name(family: str) -> str:
    """The executable a family id installs (mistral -> vibe), from the host registry; an unregistered id names itself."""
    from coordinator_core.install.host_registry import REGISTRY

    for host in REGISTRY:
        if host.id == family:
            return host.binaries[0]
    return family


class UntraversableCliDir(UserWarning):
    """A directory that may hold a family CLI exists but cannot be traversed (EACCES); it was skipped."""


_BREW_BIN = "/opt/homebrew/bin"
_warned_dirs: set[str] = set()


def _warn_untraversable(directory: str) -> bool:
    if not (os.path.isdir(directory) and os.name != "nt" and not os.access(directory, os.X_OK)):
        return False
    if directory not in _warned_dirs:
        _warned_dirs.add(directory)
        warnings.warn(f"skipped untraversable directory {directory}", UntraversableCliDir, stacklevel=3)
    return True


@functools.lru_cache(maxsize=None)
def _npm_global_bin(home: str, env_prefix: str, node: str) -> str:
    prefix = env_prefix
    if not prefix:
        try:
            for line in Path(home, ".npmrc").read_text(encoding="utf-8").splitlines():
                key, sep, value = line.partition("=")
                if sep and key.strip() == "prefix":
                    prefix = value.strip().replace("${HOME}", home)
                    if prefix.startswith("~"):
                        prefix = home + prefix[1:]
                    break
        except OSError:
            pass
    if not prefix and node:
        prefix = str(Path(node).parent.parent)
    return str(Path(prefix, "bin")) if prefix else ""


def _search_user_prefixes(family: str, e: dict, home: Optional[Path], which) -> Optional[str]:
    home_dir = str(home) if home is not None else str(_home_dir(False, e, None))
    node = which("node") or ""
    dirs = [
        str(Path(home_dir, ".local", "bin")),
        _npm_global_bin(home_dir, e.get("npm_config_prefix", "") or e.get("NPM_CONFIG_PREFIX", ""), node),
        _BREW_BIN,
    ]
    for directory in e.get("PATH", "").split(os.pathsep):
        if directory:
            _warn_untraversable(directory)
    for directory in filter(None, dirs):
        if _warn_untraversable(directory):
            continue
        exe = os.path.join(directory, family)
        if os.path.isfile(exe) and (os.name == "nt" or os.access(exe, os.X_OK)):
            return exe
    return None


def _resolve_on_path(family: str, windows: bool, which) -> Optional[str]:
    if not windows:
        return which(family)
    native = which(f"{family}.exe")
    if native:
        return native
    shim = which(family)
    if not shim:
        return None
    if Path(shim).suffix.lower() not in {".cmd", ".bat"}:
        return shim
    if family != "codex":
        raise CodexUnavailable(f"{family} resolves to the shim {shim}; its native package layout is unknown")
    return _native_npm_codex(Path(shim))


def _home_dir(windows: bool, env: Optional[dict], home: Optional[Path]) -> Path:
    if home is not None:
        return Path(home)
    e = os.environ if env is None else env
    raw = e.get("USERPROFILE" if windows else "HOME") or e.get("HOME") or e.get("USERPROFILE")
    return Path(raw) if raw else Path.home()


def _home_bin_exe(family: str, windows: bool, env: Optional[dict], home: Optional[Path]) -> Optional[str]:
    home = _home_dir(windows, env, home)
    exe = Path(home) / f".{family}" / "bin" / (f"{family}.exe" if windows else family)
    return str(exe) if exe.is_file() else None


def _native_npm_codex(shim: Path) -> str:
    """Resolve npm's optional native package without executing its .cmd shim."""
    from coordinator_core import host_facts

    arch = "arm64" if host_facts.machine().lower() in {"arm64", "aarch64"} else "x64"
    triple = "aarch64-pc-windows-msvc" if arch == "arm64" else "x86_64-pc-windows-msvc"
    package = shim.parent / "node_modules" / "@openai" / "codex"
    candidates = (
        package / "node_modules" / "@openai" / f"codex-win32-{arch}" / "vendor" / triple / "bin" / "codex.exe",
        package / "vendor" / triple / "codex" / "codex.exe",
        package / "vendor" / triple / "bin" / "codex.exe",
    )
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    raise CodexUnavailable(f"native Codex binary absent beside {shim}; reinstall @openai/codex with optional dependencies")


def _resolve_fnm(platform: Optional[str], env: Optional[dict]) -> list[str]:
    platform = platform or sys.platform
    windows = platform.startswith("win")
    aliases = [r / "aliases" / "default" for r in _fnm_roots(platform, env)]
    alias = next((a for a in aliases if a.exists()), None)
    if alias is None:
        raise CodexUnavailable("fnm default alias not found: " + ", ".join(str(a) for a in aliases))
    # The alias is a symlink/junction to <version>/installation; realpath follows either.
    install = Path(os.path.realpath(alias))
    if windows:
        node = install / "node.exe"
        codex_js = install / "node_modules" / Path(*_CODEX_REL)
    else:
        node = install / "bin" / "node"
        codex_js = install / "lib" / "node_modules" / Path(*_CODEX_REL)
    if not node.is_file():
        raise CodexUnavailable(f"node not found under fnm default: {node}")
    if not codex_js.is_file():
        raise CodexUnavailable(f"@openai/codex not installed under fnm default: {codex_js}")
    return [str(node), str(codex_js)]


class ApiKeyRefused(RuntimeError):
    """codex is logged in with an API key and the allow_api_key flag is off."""


def allow_api_key(env: Optional[dict] = None, requested: bool = False) -> bool:
    """The allow_api_key feature flag: RunRequest.allow_api_key (`requested`) or env CODEX_RUNNER_ALLOW_API_KEY; default off."""
    if requested is True:
        return True
    env = os.environ if env is None else env
    return str(env.get(ALLOW_API_KEY_FLAG, "")).strip().lower() in _TRUTHY


def auth_mode(env: Optional[dict] = None) -> Optional[str]:
    """Normalised `auth_mode` of CODEX_HOME/auth.json ("chatgpt", "apikey"), None when unreadable."""
    env = os.environ if env is None else env
    home = env.get("CODEX_HOME")
    base = Path(home) if home else Path(env.get("HOME") or env.get("USERPROFILE") or Path.home()) / ".codex"
    try:
        data = json.loads((base / "auth.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    mode = data.get("auth_mode") if isinstance(data, dict) else None
    return mode.replace("_", "").replace("-", "").lower() if isinstance(mode, str) else None


LOGIN_STATUS_TIMEOUT_S = 10


def login_status_mode(argv: Optional[list[str]] = None, env: Optional[dict] = None, run=subprocess.run) -> str:
    """Run `codex login status` once; return "chatgpt", "apikey" or "logged_out" ("unknown" if unclassifiable)."""
    argv = resolve_codex(env=env) if argv is None else argv
    try:
        proc = run(
            [*argv, "login", "status"],
            capture_output=True, text=True, timeout=LOGIN_STATUS_TIMEOUT_S, stdin=subprocess.DEVNULL,
            env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CodexUnavailable(f"codex login status could not run: {exc}") from exc
    text = f"{proc.stdout or ''}\n{proc.stderr or ''}".lower()
    if "not logged in" in text or "logged out" in text:
        return "logged_out"
    if "chatgpt" in text:
        return "chatgpt"
    if "api key" in text or "apikey" in text:
        return "apikey"
    return "unknown"


def require_subscription(
    argv: Optional[list[str]] = None, env: Optional[dict] = None, run=subprocess.run, requested: bool = False
) -> None:
    """Raise CodexUnavailable unless `codex login status` reports a ChatGPT sign-in.

    An API-key login passes only under the allow_api_key flag. Not wired into review/execute:
    their enforced gate is `preflight_auth` (auth.json); this check is for callers that can afford a spawn.
    """
    mode = login_status_mode(argv, env, run)
    if mode == "chatgpt" or (mode == "apikey" and allow_api_key(env, requested)):
        return
    raise CodexUnavailable(
        f"codex login is {mode}; a ChatGPT subscription sign-in is required "
        f"(run `codex login`; API-key billing is refused unless {ALLOW_API_KEY_FLAG}=1)"
    )


def preflight_auth(env: Optional[dict] = None, requested: bool = False) -> None:
    """Raise ApiKeyRefused on an API-key codex login unless the allow_api_key flag is set."""
    if auth_mode(env) == "apikey" and not allow_api_key(env, requested):
        raise ApiKeyRefused(
            f"codex auth_mode is API key; subscription login required (set {ALLOW_API_KEY_FLAG}=1 to allow)"
        )
