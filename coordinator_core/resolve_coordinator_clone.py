"""
coordinator_core.resolve_coordinator_clone — native peer of DoE's
``coordinator/lib/resolve-coordinator-clone.sh`` (the unified coordinator
install-root resolver), CLI-invocation-mode only.

Purpose: the shared DoE-oracle resolver that C11's 13 call sites (this plan's
narrowed surface) fold into rather than each re-deriving its own
``bash resolve-coordinator-clone.sh --clone-root|--content-root`` subshell.
Companion to the already-native ``coordinator_core.state_root``
(``coordinator_state_root`` peer) — together the two modules retire every
"shell out to a DoE resolver lib" bridge in C11's surface.

Scope note — CLI mode only, not sourced mode: all of this plan's call sites
invoke the bash oracle as a standalone subprocess (``bash script.sh
--clone-root``), never ``source`` it. This port therefore covers the
oracle's standalone-CLI branch (``_rcc_resolve_git_ops`` /
``_rcc_resolve_content`` plus their shared mode selector and registry/pointer/
cache helpers) — NOT the sourced-mode branch at the bottom of the bash file
(caller-scope ``COORDINATOR_CLONE``/``COORDINATOR_CONTENT_ROOT`` variable
export, or its ``trusted_root_guard`` fail-open probe). No caller in this
plan's surface sources the oracle, so that branch has no native consumer to
port for; a future caller that needs sourced-mode semantics ports that branch
separately rather than overloading this module's contract.

Port of: resolve-coordinator-clone.sh (DoE 290997c7, 2026-07-22), 804 lines.
This is the Python-native mirror for agent-klabauter-resident callers, exactly as
``coordinator_core.state_root`` and ``coordinator_core.content_root``
are for their oracles.

Public API:
    resolve_clone_root() -> str
        Native peer of ``--clone-root`` (alias ``--for-git-ops``): the
        .git-backed clone directory. Raises ResolveCoordinatorCloneError on
        any failure (ambiguous source mode, no git-backed clone found).

    resolve_content_root() -> str
        Native peer of ``--content-root`` (alias ``--for-content``): the
        highest-precedence readable payload directory. Raises
        ResolveCoordinatorCloneError on any failure.

    main(argv) -> int
        CLI-shaped wrapper preserving the bash oracle's exit codes for parity
        testing: 0 on success (path on stdout, no trailing newline), 1 on a
        resolution failure (remediation on stderr), 2 on a usage error (wrong
        arg count / unknown flag) — mirrors the oracle's ``exit 2`` usage path,
        distinct from ``coordinator_core.state_root``'s 0/1/2 shape (whose rc-2
        means "cross-cutting artifact", not "usage error"; the two modules'
        rc-2 do NOT mean the same thing — do not conflate them).

Five-rung git-ops ladder / seven-rung content ladder, and the shared dev-vs-oss
source-mode selector, are reproduced verbatim from the bash oracle's own
header comment — see docstrings on `_resolve_source_mode`, `resolve_clone_root`,
`resolve_content_root` below for the rung-by-rung mapping.

Negative-spec (faithfully reproduced — do NOT "fix" mid-port):
    - Does NOT implement the sourced-mode branch (caller-scope variable
      export, the inline ``trusted_root_guard`` fail-open subprocess probe at
      the bottom of the bash file) — see Scope note above.
    - Does NOT reimplement the four composed peers this module is a SIBLING
      of (``coordinator_core.state_root``, ``coordinator_core.content_root``,
      ``coordinator_core.engine_root``) — no second settings-home/
      state-root/clone resolver.
    - The pointer-file read (``_read_content_root``) DELEGATES to
      ``coordinator_core.content_root.read_content_root`` rather than
      reimplementing it locally (DR-071): registry `repos.content_root` ->
      durable `<settings-home>/machine-local/.coordinator-content-root` ->
      `${CLAUDE_HOME:-$HOME}/.claude/.coordinator-content-root`, each then
      retried under the pre-rename names, so delegating here deletes what
      would otherwise be a second, drift-prone copy of the same read order.
    - `_registry_content_root` reads the registry canonical key via
      ``coordinator_core.machine_resolver.registry_get`` — a direct-tomllib
      read, not the ``machine-local`` CLI — for the same reset-safety reason
      documented on ``registry_get`` and ``content_root``: the CLI's
      reader/exec bits live under the resettable ``~/.claude/bin/``, so
      "`machine-local get` works" is not proof of reset-survival. The CLI
      subprocess (``_machine_local_get``) is retained as a fallback rung only
      (covers a future/exotic case where `registry_get`'s settings-home
      resolution can't find the registry but the CLI's own resolution can),
      never the primary read.
    - `_rcc_registry_live_path`'s bash original parses ``registry.local.toml``
      directly (nested-table AND flat-dotted-key forms) as a defensive
      fallback for when ``machine-local get`` doesn't surface nested-table
      values. This port instead reads the same key via ``registry_get``
      (direct tomllib, no subprocess) first and only shells out to
      ``machine-local get plugin.mirrors.coordinator-claude.live_path`` when
      that fails to resolve — same two-rung shape ``_registry_content_root``
      above already uses for `repos.content_root`, not a second convention.
      (Originally ported as CLI-only; that was a hot-path spawn defect fixed
      2026-07-28 — see `_registry_live_path`'s own docstring.)
    - Versioned-cache newest-wins comparison is numeric major.minor.patch
      (DR-148-safe), matching the bash oracle's non-``sort -rV`` loop.
    - `--print-map`-shaped standalone modes do not exist on this oracle
      (that flag belongs to ``coordinator_state_root`` only) — not ported.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import List, Optional

from coordinator_core._content_root_primitive import content_root_for as _content_root_for
from coordinator_core._agent_klabauter_root import _machine_local_get
from coordinator_core.content_root import read_content_root as _read_content_root
from coordinator_core.install.plugin_root_trust import _is_cache_root, judge_plugin_root, registry_install_root
from coordinator_core.machine_resolver import registry_get


class ResolveCoordinatorCloneError(RuntimeError):
    """Rc-1 shape: any resolution failure (ambiguous source mode, no
    git-backed clone / no readable content root found, bad
    COORDINATOR_SOURCE_MODE value).

    ``no_source_found``: keyword-only,
    defaults False so every existing positional-message raise site is
    unaffected. True marks the ONE terminal case where this module's own
    candidate search (registry canonical, registry fallback, pointer file,
    flat-layout evidence, dev marker, OSS install) came up completely empty
    -- as opposed to a genuinely actionable failure (ambiguous source,
    invalid COORDINATOR_SOURCE_MODE, OSS install present but not
    git-backed). A caller on a hot dispatch path uses this to distinguish
    "nothing to report, every rung already tried and failed identically"
    from "something worth a reader's attention".
    """

    def __init__(self, message: str, *, no_source_found: bool = False) -> None:
        super().__init__(message)
        self.no_source_found = no_source_found


def _claude_home_dir() -> Optional[str]:
    """``${CLAUDE_HOME:-$HOME}/.claude`` — mirrors `_rcc_claude_home_dir`."""
    home = os.environ.get("CLAUDE_HOME") or os.environ.get("HOME") or os.environ.get("USERPROFILE")
    return os.path.join(home, ".claude") if home else None


def _registry_content_root() -> Optional[str]:
    value = registry_get("repos.content_root")
    if value:
        return value
    return _machine_local_get("repos.content_root")


def _registry_live_path() -> Optional[str]:
    value = registry_get("plugin.mirrors.coordinator-claude.live_path")
    if value:
        return value
    return _machine_local_get("plugin.mirrors.coordinator-claude.live_path")


_CACHE_MARKETS = ("agent-coordinator", "coordinator-claude")


def _newest_cache_dir() -> Optional[str]:
    claude_home = _claude_home_dir()
    if not claude_home:
        return None
    best: Optional[Path] = None
    best_key = (-1, -1, -1)
    for market in _CACHE_MARKETS:
        cache_parent = Path(claude_home, "plugins", "cache", market, "coordinator")
        if not cache_parent.is_dir():
            continue
        for child in cache_parent.iterdir():
            if not child.is_dir():
                continue
            parts = child.name.split(".")
            nums: List[int] = []
            for part in (parts + ["0", "0", "0"])[:3]:
                digits = ""
                for ch in part:
                    if ch.isdigit():
                        digits += ch
                    else:
                        break
                nums.append(int(digits) if digits else 0)
            key = (nums[0], nums[1], nums[2])
            if key > best_key:
                best_key = key
                best = child
    return str(best) if best is not None else None


def _configured_content_checkout(content_root: Optional[str]) -> Optional[str]:
    """The payload directory inside the registry-configured `repos.content_root` checkout, else None. Only a dev
    checkout counts (it carries `.coordinator-dev-repo`); a root under `plugins/cache` is no checkout. File reads only."""
    if not content_root or _is_cache_root(content_root) or not os.path.isfile(os.path.join(content_root, ".coordinator-dev-repo")):
        return None
    found = _content_root_for(content_root)
    return str(found) if found is not None and not _is_cache_root(str(found)) and found.is_dir() else None


def _flat_evidences_coordinator_tree(flat: Optional[str]) -> bool:
    if not flat or not os.path.isdir(flat):
        return False
    if os.path.isdir(os.path.join(flat, ".git")):
        return True
    return os.path.isfile(os.path.join(flat, "schemas", "coordinator-registry.manifest.json"))


def _resolve_source_mode(verb: str) -> str:
    """Returns exactly one of "dev" | "oss" | "passthrough". Raises
    ResolveCoordinatorCloneError on ambiguity, an invalid
    COORDINATOR_SOURCE_MODE value, or no source found at all. Mirrors
    `_rcc_resolve_source_mode` rung-for-rung:

      1. PASSTHROUGH — COORDINATOR_CLONE set (git-ops) or CLAUDE_PLUGIN_ROOT /
         COORDINATOR_ROOT set (content) -> "passthrough", unconditionally.
      2. Explicit COORDINATOR_SOURCE_MODE=dev|oss -> that value verbatim;
         any other non-empty value fails loud.
      3. Marker auto-discovery: a resolvable candidate clone (canonical
         registry -> fallback registry -> pointer, DR-071 rank order) with
         `.coordinator-dev-repo` present -> "dev". Candidate resolved +
         unmarked + OSS install also present -> fail loud (ambiguous). OSS
         install alone -> "oss". Candidate resolved, unmarked, no OSS present
         -> "dev" (sole candidate, non-ambiguous). Neither -> fail loud (no
         source).
    """
    if verb == "git-ops":
        if os.environ.get("COORDINATOR_CLONE"):
            return "passthrough"
    elif verb == "content":
        if os.environ.get("CLAUDE_PLUGIN_ROOT") or os.environ.get("COORDINATOR_ROOT"):
            return "passthrough"
    else:  # pragma: no cover - defense-in-depth, unreachable via public API
        raise ResolveCoordinatorCloneError(
            f"resolve-coordinator-clone: internal error — unknown verb '{verb}'"
        )

    mode_env = os.environ.get("COORDINATOR_SOURCE_MODE")
    if mode_env:
        if mode_env in ("dev", "oss"):
            return mode_env
        raise ResolveCoordinatorCloneError(
            f'resolve-coordinator-clone: COORDINATOR_SOURCE_MODE is set to "{mode_env}" '
            "but must be \"dev\" or \"oss\""
        )

    claude_home = _claude_home_dir()
    flat = os.path.join(claude_home, "plugins", "coordinator-claude") if claude_home else None
    oss_present = bool(flat) and os.path.isfile(os.path.join(flat, ".claude-plugin", "plugin.json"))

    candidate = (
        _registry_content_root()
        or _registry_live_path()
        or _read_content_root()
        or (flat if flat and not oss_present and _flat_evidences_coordinator_tree(flat) else "")
        or ""
    )
    candidate_resolved = bool(candidate) and os.path.isdir(candidate)

    dev_marker_present = candidate_resolved and os.path.isfile(
        os.path.join(candidate, ".coordinator-dev-repo")
    )

    if dev_marker_present:
        return "dev"

    if candidate_resolved and oss_present:
        raise ResolveCoordinatorCloneError(
            "resolve-coordinator-clone: ambiguous coordinator source — an unmarked "
            f'candidate clone was found at "{candidate}" (no .coordinator-dev-repo '
            f'marker) AND an OSS install was found at '
            f'"{os.path.join(claude_home, "plugins", "coordinator-claude")}".\n'
            "  Set COORDINATOR_SOURCE_MODE=dev or COORDINATOR_SOURCE_MODE=oss to disambiguate."
        )

    if oss_present:
        return "oss"

    if candidate_resolved:
        return "dev"

    raise ResolveCoordinatorCloneError(
        "resolve-coordinator-clone: no coordinator source found (no dev marker, no "
        "OSS install); set COORDINATOR_SOURCE_MODE or run coordinator:install.",
        no_source_found=True,
    )


def resolve_clone_root() -> str:
    """The .git-backed clone directory. Mirrors `_rcc_resolve_git_ops`:

    OSS mode: ONLY the flat marketplace clone qualifies, and only if it has
    `.git` (a marketplace byte-copy has none) -> fail loud otherwise, no
    fall-through to the dev rungs.

    dev / passthrough mode, in order:
      1. COORDINATOR_CLONE env var (must have `.git/`, else fail loud)
      2. registry: repos.content_root (canonical) then
         plugin.mirrors.coordinator-claude.live_path (fallback) — gated on
         `.git/`; present-but-not-git-backed falls through, not a hard stop
      3. Content-root pointer (durable-then-legacy) -> that root itself,
         gated on `.git/`
      4. Flat layout `<claude_home>/plugins/coordinator-claude`, gated on
         `.git/`
      5. Fail loud
    """
    mode = _resolve_source_mode("git-ops")

    claude_home = _claude_home_dir()
    flat = os.path.join(claude_home, "plugins", "coordinator-claude") if claude_home else None

    if mode == "oss":
        if flat and os.path.isdir(os.path.join(flat, ".git")):
            return flat
        raise ResolveCoordinatorCloneError(
            "resolve-coordinator-clone --for-git-ops: OSS mode selected but no "
            "git-backed OSS clone found (a marketplace byte-copy install has no .git).\n"
            "  Run: coordinator:install OR set COORDINATOR_CLONE to a git-backed clone path."
        )

    clone_env = os.environ.get("COORDINATOR_CLONE")
    if clone_env:
        if os.path.isdir(os.path.join(clone_env, ".git")):
            return clone_env
        raise ResolveCoordinatorCloneError(
            f'resolve-coordinator-clone: COORDINATOR_CLONE is set to "{clone_env}" but '
            "it has no .git directory"
        )

    live = _registry_content_root() or _registry_live_path()
    if live and os.path.isdir(os.path.join(live, ".git")):
        return live

    content_root = _read_content_root()
    if content_root and os.path.isdir(os.path.join(content_root, ".git")):
        return content_root

    if flat and os.path.isdir(os.path.join(flat, ".git")):
        return flat

    raise ResolveCoordinatorCloneError(
        "resolve-coordinator-clone --for-git-ops: no git-backed coordinator clone found.\n"
        "  Tried: COORDINATOR_CLONE env, registry repos.content_root (canonical),\n"
        "         registry plugin.mirrors.coordinator-claude.live_path (fallback),\n"
        "         ~/.claude/.coordinator-content-root pointer, flat ~/.claude/plugins/coordinator-claude\n"
        "  (no .git in any tried location)\n"
        "  Run: coordinator:install OR set COORDINATOR_CLONE to the clone path."
    )


def _caller_repo_root(repo_root: "Path | str | None" = None) -> str:
    """`repo_root` as given, else the nearest ancestor of the process cwd holding `.git`, else the cwd: the repo the
    bare resolver resolves for, matched against project/local registry records. File reads only."""
    if repo_root:
        return str(repo_root)
    cwd = Path.cwd()
    for candidate in (cwd, *cwd.parents):
        if (candidate / ".git").exists():
            return str(candidate)
    return str(cwd)


def resolve_content_root(repo_root: object = None) -> str:
    """The path `resolve_content_root_explained` returns; see it for the ladder and the trust judging."""
    return resolve_content_root_explained(repo_root)[0]


_NO_CACHE_NOTE = (
    "no cache found under plugins/cache/agent-coordinator/coordinator or "
    "plugins/cache/coordinator-claude/coordinator (the content ladder scans only those two markets)"
)


_REGISTRY_INSTALL_WHY = "registry installPath (validated, scope-applicable, newest)"


def resolve_content_root_explained(repo_root: object = None) -> tuple[str, str, str, tuple[str, ...]]:
    """(path, inner_rung, why, rejected) for the highest-precedence readable payload directory. Mirrors
    `_rcc_resolve_content`:

    OSS mode: newest versioned cache, else the flat marketplace manifest ->
    fail loud otherwise, no fall-through to the dev rungs.

    dev / passthrough mode, in order:
      1. CLAUDE_PLUGIN_ROOT (must exist, else fail loud; a root `judge_plugin_root` rejects is skipped)
      2. COORDINATOR_ROOT (must exist, else fail loud)
      3. registry live_path (dev-loop clone wins over cache), then the registry repos.content_root checkout's payload
         directory: a configured checkout outranks every plugins/cache candidate below
      4. registry installPath (`registry_install_root`: scope-applicable, on disk, judge-trusted, newest)
      5. newest versioned cache (skipped when the judge rejects it)
      6. Content-root pointer -> the coordinator content root inside it, either
         layout (`<root>/coordinator`, else `<root>` itself when it carries the
         `.claude-plugin/plugin.json` manifest marker)
      7. flat layout, gated on `.claude-plugin/plugin.json` manifest marker
      8. Fail loud

    `repo_root` is the repo resolved for (default: the caller's repo, see `_caller_repo_root`); only registry records
    applicable to it count.

    `inner_rung` names the rung that won, `why` says why, and `rejected` lists every skipped candidate as
    `<rung>|<root>|rejected:<reason>`.
    """
    mode = _resolve_source_mode("content")
    repo = _caller_repo_root(repo_root)

    claude_home = _claude_home_dir()
    flat = os.path.join(claude_home, "plugins", "coordinator-claude") if claude_home else None
    rejected: List[str] = []
    no_cache = ""

    def trusted(rung: str, root: str) -> bool:
        ok, reason = judge_plugin_root(root, claude_dir=claude_home, repo_root=repo)
        if not ok:
            rejected.append(f"{rung}|{root}|rejected:{reason}")
        return ok

    def cache(rung: str) -> Optional[str]:
        nonlocal no_cache
        newest = _newest_cache_dir()
        if not newest:
            no_cache = _NO_CACHE_NOTE
            return None
        return newest if trusted(rung, newest) else None

    if mode == "oss":
        installed = registry_install_root(claude_dir=claude_home, repo_root=repo)
        if installed:
            return installed, "registry_install", _REGISTRY_INSTALL_WHY, tuple(rejected)
        newest = cache("newest_cache")
        if newest:
            return newest, "newest_cache", "OSS mode: newest versioned cache", tuple(rejected)
        if flat and os.path.isfile(os.path.join(flat, ".claude-plugin", "plugin.json")):
            return flat, "flat_layout", "OSS mode: flat marketplace manifest", tuple(rejected)
        raise ResolveCoordinatorCloneError(
            "resolve-coordinator-clone --for-content: OSS mode selected but no readable "
            "OSS content root found (tried versioned cache, flat marketplace manifest).\n"
            "  Run: coordinator:install OR set COORDINATOR_ROOT to the coordinator directory."
        )

    plugin_root_env = os.environ.get("CLAUDE_PLUGIN_ROOT")
    if plugin_root_env:
        if os.path.isdir(plugin_root_env):
            if trusted("CLAUDE_PLUGIN_ROOT", plugin_root_env):
                return plugin_root_env, "CLAUDE_PLUGIN_ROOT", "CLAUDE_PLUGIN_ROOT names an existing trusted root", tuple(rejected)
        else:
            raise ResolveCoordinatorCloneError(
                f'resolve-coordinator-clone: CLAUDE_PLUGIN_ROOT is set to "{plugin_root_env}" '
                "but it does not exist"
            )

    coordinator_root_env = os.environ.get("COORDINATOR_ROOT")
    if coordinator_root_env:
        if os.path.isdir(coordinator_root_env):
            return coordinator_root_env, "COORDINATOR_ROOT", "COORDINATOR_ROOT names an existing root", tuple(rejected)
        raise ResolveCoordinatorCloneError(
            f'resolve-coordinator-clone: COORDINATOR_ROOT is set to "{coordinator_root_env}" '
            "but it does not exist"
        )

    live = _registry_live_path()
    if live and os.path.isdir(live):
        return live, "registry_live_path", "registry live_path (dev-loop clone wins over any cache)", tuple(rejected)

    configured = _configured_content_checkout(_registry_content_root())
    if configured:
        return configured, "registry_content_root", "registry repos.content_root checkout (wins over any cache)", tuple(rejected)

    installed = registry_install_root(claude_dir=claude_home, repo_root=repo)
    if installed:
        return installed, "registry_install", _REGISTRY_INSTALL_WHY, tuple(rejected)

    newest = cache("newest_cache")
    if newest:
        return newest, "newest_cache", "newest versioned cache the registry trusts", tuple(rejected)

    content_root = _read_content_root()
    if content_root:
        found = _content_root_for(content_root)
        if found is not None:
            why = "content-root pointer" + (f"; {no_cache}" if no_cache else "")
            return str(found), "content_root_pointer", why, tuple(rejected)

    if flat and os.path.isfile(os.path.join(flat, ".claude-plugin", "plugin.json")):
        return flat, "flat_layout", "flat marketplace layout", tuple(rejected)

    raise ResolveCoordinatorCloneError(
        "resolve-coordinator-clone --for-content: no readable coordinator content root found.\n"
        "  Tried: CLAUDE_PLUGIN_ROOT, COORDINATOR_ROOT, registry live_path,\n"
        "         versioned cache glob, ~/.claude/.coordinator-content-root pointer,\n"
        "         flat ~/.claude/plugins/coordinator-claude\n"
        "  Run: coordinator:install OR set COORDINATOR_ROOT to the coordinator directory."
    )


def _registry_content_root_spawn_free(environ=None) -> Optional[str]:
    return registry_get("repos.content_root", environ=environ)


def _registry_live_path_spawn_free(environ=None) -> Optional[str]:
    return registry_get("plugin.mirrors.coordinator-claude.live_path", environ=environ)


def resolve_content_root_spawn_free(*, environ=None, repo_root: object = None) -> Optional[str]:
    """`resolve_content_root`'s ladder through in-process rungs only; None where it would
    raise or need the `machine-local` CLI. Trap: deliberately shares no code path with
    `_machine_local_get` -- a hot-path caller's static reachability must stay spawn-free.

    `environ` (default: process `os.environ`) is the mapping the root and source-mode variables
    (CLAUDE_PLUGIN_ROOT, COORDINATOR_ROOT, COORDINATOR_SOURCE_MODE, MACHINE_LOCAL_*) are read from.
    `repo_root` is the repo resolved for (default: the caller's repo); only registry records applicable to it count."""
    env = os.environ if environ is None else environ
    repo = _caller_repo_root(repo_root)
    claude_home = _claude_home_dir()
    flat = os.path.join(claude_home, "plugins", "coordinator-claude") if claude_home else None
    oss_present = bool(flat) and os.path.isfile(os.path.join(flat, ".claude-plugin", "plugin.json"))

    for env_key in ("CLAUDE_PLUGIN_ROOT", "COORDINATOR_ROOT"):
        env_val = env.get(env_key)
        if env_val:
            return env_val if os.path.isdir(env_val) else None

    mode_env = env.get("COORDINATOR_SOURCE_MODE")
    if mode_env and mode_env not in ("dev", "oss"):
        return None
    if mode_env == "oss":
        newest = registry_install_root(claude_dir=claude_home, environ=env, repo_root=repo) or _newest_cache_dir()
        if newest:
            return newest
        return flat if oss_present else None

    live = _registry_live_path_spawn_free(environ)
    if not mode_env:
        candidate = (
            _registry_content_root_spawn_free(environ)
            or live
            or _read_content_root()
            or (flat if flat and not oss_present and _flat_evidences_coordinator_tree(flat) else "")
            or ""
        )
        candidate_resolved = bool(candidate) and os.path.isdir(candidate)
        marked = candidate_resolved and os.path.isfile(
            os.path.join(candidate, ".coordinator-dev-repo")
        )
        if not marked:
            if candidate_resolved and oss_present:
                return None
            if oss_present:
                newest = registry_install_root(claude_dir=claude_home, environ=env, repo_root=repo) or _newest_cache_dir()
                if newest:
                    return newest
                return flat
            if not candidate_resolved:
                return None

    if live and os.path.isdir(live):
        return live
    configured = _configured_content_checkout(_registry_content_root_spawn_free(environ))
    if configured:
        return configured
    newest = registry_install_root(claude_dir=claude_home, environ=env, repo_root=repo) or _newest_cache_dir()
    if newest:
        return newest
    content_root = _read_content_root()
    if content_root:
        found = _content_root_for(content_root)
        if found is not None:
            return str(found)
    return flat if oss_present else None


_FLAG_TO_VERB = {
    "--clone-root": "clone-root",
    "--for-git-ops": "clone-root",
    "--content-root": "content-root",
    "--for-content": "content-root",
}


def family_advisory() -> "tuple[str, str]":
    """``(settings_home, advisory)`` for the running machine.

    ``advisory`` is ``advisory: settings-home resolver family missing: <forms>; remedy: <cmd>``
    when ``<settings-home>/bin`` lacks a required resolver form, else ``""``. Stat-only: spawns nothing.
    """
    from coordinator_core._settings_home import settings_home
    from coordinator_core.install import resolver_family

    home = settings_home()
    try:
        engine_root = Path(__file__).resolve().parents[1]
        missing = resolver_family.missing_forms(
            home / "bin", resolver_family.expected_names(engine_root), is_windows=os.name == "nt"
        )
        if not missing:
            return str(home), ""
        forms = ", ".join(f"{m.name}{m.form}" for m in missing)
        remedy = resolver_family.remedy_command(engine_root)
    except Exception as exc:
        return str(home), f"advisory: family check failed: {exc!r}"
    return str(home), f"advisory: settings-home resolver family missing: {forms}; remedy: {remedy}"


def _content_root_fallback(args: List[str], error: ResolveCoordinatorCloneError) -> int:
    from coordinator_core.ops import content_root_resolve

    home, advisory = family_advisory()
    path, _rung = content_root_resolve.resolve_plugin_content_root()
    if path is None:
        sys.stderr.write(str(error) + "\n")
        tried = ", ".join(name for name, _fn in content_root_resolve._RUNGS)
        sys.stderr.write(f"no content root resolved; rungs tried: {tried}\n")
    sys.stderr.write(f"settings_home={home} argv={args!r}\n")
    if advisory:
        sys.stderr.write(advisory + "\n")
    if path is None:
        return 1
    sys.stdout.write(path)
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)

    if len(args) != 1 or args[0] not in _FLAG_TO_VERB:
        sys.stderr.write(
            "Usage: resolve-coordinator-clone.sh --clone-root|--content-root "
            "(aliases: --for-git-ops|--for-content)\n"
        )
        return 2

    is_content = _FLAG_TO_VERB[args[0]] == "content-root"
    try:
        path = resolve_content_root() if is_content else resolve_clone_root()
    except ResolveCoordinatorCloneError as exc:
        if is_content:
            return _content_root_fallback(args, exc)
        sys.stderr.write(str(exc) + "\n")
        return 1

    sys.stdout.write(path)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
