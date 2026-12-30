"""
coordinator_core.engine_root — ported from coordinator/lib/coordinator-agent-klabauter-root.sh
(DoE clean-slate migration, sourced-lib variant — DoE .sh is left untouched; its ~60
`source coordinator-agent-klabauter-root.sh` callers switch to `import coordinator_core.engine_root`
in a later gated wave, per port-template variant "SOURCED LIB").

Purpose: resolves the agent-klabauter sibling-repo root, analogous to how CLAUDE_HOME->~/.claude
works for the coordinator meta-repo. Mirror-image of the content-root pointer generator
(which resolves the content root from inside a clone-relative context) — this module resolves
AGENT_KLABAUTER_ROOT for callers already running inside the agent-klabauter engine.

Spec backlink: pln-stop-the-rot-agent-klabauter-state-home-placement-4cc787 § C1 / AC1
Windows portability rung: docs/plans/2026-07-14-agent-klabauter-windows-portability.md § C1

Resolution chain (rung 1 renamed by C14; the rest unchanged from the bash oracle):
  1. COORDINATOR_ENGINE_ROOT env var — if already set, return it unchanged. The
     retired AGENT_KLABAUTER_ROOT is read at this rung only to report itself as retired
     (see `coordinator_engine_root_env`); it never supplies a value.
  2. `repos.agent_klabauter` from registry.local.toml, read in-process
     (`_registry_file_root`), when the program would answer with that same value.
     Otherwise `machine-local get repos.agent_klabauter` (CLI, PATH-resolved), which
     owns the discovery ladder (env override, path-exceptions, registry.local.toml,
     search-root autodiscovery).
  3. Hard error (RuntimeError) with actionable remediation, mirroring the bash oracle's
     stderr message verbatim (module-level constant so callers can print it themselves).

Public API:
    def coordinator_engine_root() -> str   — mirrors the shell function of the same name.
        Returns the resolved absolute path. Raises RuntimeError (message = the bash
        oracle's stderr remediation text) on failure. Unlike the shell function this
        does NOT export AGENT_KLABAUTER_ROOT into os.environ on success as a side effect free
        of caller intent — callers that want the §4b idempotency-gate behavior set
        os.environ["AGENT_KLABAUTER_ROOT"] themselves after a successful call.

Negative-spec:
    - Does NOT reimplement the registry parser or the discovery ladder: the file
      read goes through `machine_resolver`, and everything it cannot answer goes to
      the `machine-local` CLI.
    - Does NOT export AGENT_KLABAUTER_ROOT to os.environ as a side effect (the bash oracle does,
      per its own §4b idempotency-gate docstring) — a pure resolver is safer to import
      from a long-lived process (e.g. a future op) where implicit env mutation on
      import-time-adjacent calls would be a surprising side effect. Callers that need
      the shell's idempotency-gate behavior opt in explicitly.
      A sibling content-root resolver once exported `REPO_CONTENT_ROOT` to
      os.environ on every successful resolution; that was retired on
      2026-07-21 because the export leaked interpreter-global state across
      tests and into every subprocess child's inherited env. Its
      re-resolution guard became an explicit module-scope memo with a reset
      seam, the same choice this module made.
    - Does NOT spawn a subprocess for Rung 1 — only Rung 2's CLI fallback shells out.
    - The bash oracle's `set -uo pipefail` / BASH_VERSINFO guard notes have no meaning
      here — this is a pure-Python module. Omitted intentionally.
"""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
import types
from pathlib import Path
from typing import Optional, Tuple

from coordinator_core._settings_home import machine_local_dir

_RUNG2_TIMEOUT_SECS = 2.0

_REGISTRY_READ_TIMEOUT_TOKEN = "machine-local registry read timed out"

_REMEDIATION = (
    "coordinator_engine_root: cannot resolve AGENT_KLABAUTER_ROOT — repos.agent_klabauter is not set.\n"
    "  The machine-local registry has no 'repos.agent_klabauter' entry on this machine.\n"
    "  Remediate (choose one):\n"
    "    machine-local set repos.agent_klabauter /path/to/agent-klabauter\n"
    "    Re-run /coordinator:install to populate the repos.* registry entries.\n"
    "  Reference: plugins/coordinator-claude/coordinator/docs/wiki/machine-local-registry.md §4c"
)

#: Rung-3 remediation text for the timeout arm — distinguishable from `_REMEDIATION`
#: (the absent-key text) so a caller can tell "no entry" apart from "the read never
#: finished." Names the reader timeout, not `machine-local set`: setting a registry
#: key does nothing for a read that didn't get far enough to see it. Carries
#: `_REGISTRY_READ_TIMEOUT_TOKEN` (AC3b).
_TIMEOUT_REMEDIATION = (
    "coordinator_engine_root: cannot resolve AGENT_KLABAUTER_ROOT — "
    f"{_REGISTRY_READ_TIMEOUT_TOKEN}.\n"
    "  The `machine-local get repos.agent_klabauter` subprocess did not return within "
    f"{_RUNG2_TIMEOUT_SECS}s.\n"
    "  This is a hung/slow read, not a missing registry entry — re-run once the machine's "
    "load has settled.\n"
    "  Reference: plugins/coordinator-claude/coordinator/docs/wiki/machine-local-registry.md §4c"
)


#: Process-scope memo for `coordinator_engine_root()`'s Rung 1.5/Rung 2 answer
#: (finding 8, staff-eng review; state/lessons/2026-07-06-tri-plane-read-ops-
#: must-process-memoize.yaml). Per-call resolution spawns a `machine-local`
#: subprocess on every dispatch, which blows the sub-10ms SLA of a warm,
#: repeatedly-dispatched process — the lesson requires resolving once and
#: memoizing at process scope. Naive SINGLE-SLOT memoization would be the
#: same missing-key COLLISION class C7 fixes for the two git-config caches:
#: a warm server can serve dispatches whose registry state changes mid-
#: process (`machine-local set` landing between two calls), and a bare
#: last-write-wins slot would silently serve a stale root to every caller
#: after that write. Keyed on `_registry_mtime_pair`'s cheap staleness tuple
#: instead, mirroring `_GATE_MEMO`'s shape below — a dict, not a Tuple pair
#: of module globals, so a registry mtime change invalidates only its own
#: key rather than colliding with whatever the last caller happened to see.
_ROOT_MEMO: dict = {}


def _reset_root_memo() -> None:
    _ROOT_MEMO.clear()


#: The checkout root this package was imported from, derived once from this
#: file's own location (`<root>/coordinator_core/engine_root.py`). Sibling
#: modules import this instead of climbing `Path(__file__).parents[N]`
#: themselves: their depth under `coordinator_core/` is free to change, this
#: file's is not. Unlike `coordinator_engine_root()` it is pure (no env, no
#: registry, no subprocess) and does not check that the root is a real engine.
ENGINE_CHECKOUT_ROOT = Path(__file__).resolve().parent.parent


def _self_located_root() -> Optional[str]:
    """The checkout this module was imported from, when it is an engine root
    (`coordinator_core/` beside a `pyproject.toml`); None otherwise."""
    root = ENGINE_CHECKOUT_ROOT
    if (root / "coordinator_core").is_dir() and (root / "pyproject.toml").is_file():
        return str(root)
    return None


_ENGINE_REPO_KEY = "repos.agent_klabauter"


def _registry_file_root() -> Optional[str]:
    """`machine-local get <engine repo key>`'s answer read in-process, or None
    when only the program can give it.

    The program reads `REPO_<SLUG>`, path-exceptions.toml, then the primary
    registry.local.toml; never registry.toml or `MACHINE_LOCAL_<KEY>`. A value
    held by any of those other sources, or one that is not a directory, is None.
    """
    from coordinator_core import machine_resolver
    from coordinator_core.shared_read import read_bytes_shared

    slug = _ENGINE_REPO_KEY.partition(".")[2]
    if "REPO_" + slug.upper() in os.environ:
        return None
    if os.environ.get("MACHINE_LOCAL_" + _ENGINE_REPO_KEY.upper().replace(".", "_")):
        return None

    reg_dir = machine_resolver.registry_dir()
    try:
        import tomllib

        for name in ("registry.toml", "path-exceptions.toml", "registry.local.toml"):
            if (reg_dir / name).exists():
                tomllib.loads(read_bytes_shared(reg_dir / name).decode("utf-8"))
    except (ImportError, OSError, ValueError):
        return None  # the program reports a broken file; never answer past one
    if machine_resolver.load_flat_registry_file(reg_dir / "registry.toml").get(_ENGINE_REPO_KEY):
        return None
    exceptions = machine_resolver.load_flat_registry_file(reg_dir / "path-exceptions.toml")
    if f"{sys.platform}.{slug}" in exceptions:
        return None

    value = machine_resolver.load_flat_registry_file(reg_dir / "registry.local.toml").get(_ENGINE_REPO_KEY)
    if not isinstance(value, str) or not value:
        return None
    resolved = Path(value).as_posix()
    drive = re.match(r"^/(?:cygdrive/)?([A-Za-z])(/.*)?$", resolved) if os.name == "nt" else None
    if drive:
        resolved = drive.group(1).upper() + ":" + (drive.group(2) or "/")
    return resolved if os.path.isdir(os.path.expanduser(resolved)) else None


def coordinator_engine_root() -> str:
    """Resolve the agent-klabauter sibling-repo root via the documented chain.

    Returns the resolved absolute path (as read — no realpath/normalization beyond
    the source's own whitespace-strip, mirroring the bash oracle's behavior).
    Raises RuntimeError with the bash oracle's remediation text on failure.

    Rung 2's answer is memoized process-scope, keyed on
    `_registry_mtime_pair` (see `_ROOT_MEMO`) — resolved once per distinct
    registry state per process, not once globally and not once per call.
    """
    # Rung 1: engine root already set in environment (§4b idempotency gate).
    # Never memoized: this is a direct env read, already as cheap as a memo
    # lookup, and honoring a caller's env override on every call is the
    # entire point of the idempotency gate.
    #
    # READ THROUGH THE C10 ACCESSOR, NEVER THE RAW NAME. A literal
    # "AGENT_KLABAUTER_ROOT" here is rewritten by the publish transform, which splits
    # env-var names as readily as module names — so the mirror's copy of this
    # rung looks for AGENT_KLABAUTER_ROOT and can never see the AGENT_KLABAUTER_ROOT a
    # live-tree caller actually exported. That made Rung 1 inert across the
    # tree boundary, which is precisely the DR-326 case it exists to serve,
    # and the warm server exporting the mirror's root fleet-wide makes the
    # crossing the common path on this box rather than the edge one.
    # COORDINATOR_ENGINE_ROOT is transform-stable, so the accessor crosses
    # intact where the raw name cannot. Surfaced by agent-klabauter-ff,
    # 2026-08-20, reproduced under a synthetic HOME.
    existing = coordinator_engine_root_env("engine_root.coordinator_engine_root") or ""
    if existing:
        return existing

    ml_dir = machine_local_dir()
    memo_key = _registry_mtime_pair(ml_dir)
    cached = _ROOT_MEMO.get(memo_key)
    if cached is not None:
        return cached

    from_file = _registry_file_root()
    if from_file:
        _ROOT_MEMO[memo_key] = from_file
        return from_file

    ml_bin = shutil.which("machine-local")
    if ml_bin is not None:
        try:
            from coordinator_core.win_portability import no_console_creationflags

            result = subprocess.run(
                [ml_bin, "get", "repos.agent_klabauter"],
                capture_output=True,
                text=True,
                check=False,
                timeout=_RUNG2_TIMEOUT_SECS,
                **no_console_creationflags(),
            )
        except OSError:
            result = None
        except subprocess.TimeoutExpired:
            raise RuntimeError(_TIMEOUT_REMEDIATION) from None

        if result is not None and result.returncode == 0:
            resolved = result.stdout.strip()
            if resolved:
                _ROOT_MEMO[memo_key] = resolved
                return resolved

    # Last rung, reached only when every configured rung is empty: the running
    # engine is by definition an engine root, never a different one.
    located = _self_located_root()
    if located:
        _ROOT_MEMO[memo_key] = located
        return located

    raise RuntimeError(_REMEDIATION)


#: `coordinator_core/engine_root.py`'s parent-of-parent is the agent-klabauter repo
#: root — no chicken-and-egg with resolving the very root this module exists
#: to resolve, since the shim's path is fixed relative to this file, not to
#: any already-resolved AGENT_KLABAUTER_ROOT value.
_SHIM_PATH = Path(__file__).resolve().parent.parent / "coordinator" / "lib" / "resolve-agent-klabauter" / "_resolve_agent_klabauter.py"

#: Review: code-reviewer — the free-rung early returns below (Rung 1, Rung
#: 1.5) hardcode this literal rather than importing the shim's
#: `RESOLUTION_LIVE_WORKING_TREE` constant, deliberately: loading the shim
#: just to read a string constant would defeat the hot-path short-circuit
#: those rungs exist to preserve (no shim load, no gate walk). Kept as a
#: named module-level constant instead of an inline literal so the
#: duplication is self-documenting; per the shim's own `RESOLUTION_*`
#: comment, these strings are "part of the contract, not just their names" —
#: if the shim's constant value ever changes, this one must change with it.
_RESOLUTION_LIVE_WORKING_TREE_LITERAL = "live-working-tree"

_RESOLUTION_RESOLVED_ENGINE_LITERAL = "resolved-engine"

#: Sanctioned path-load consumer surface: `coordinator_core` (this module only)
#: reaches the shim's underscore-prefixed `_ml_dir`, `_registry_value`,
#: `_resolve_published_engine` and `_is_stamped_engine_root`, plus
#: `resolve_agent_klabauter_root_with_class` and the `RESOLUTION_*` constants (matching
#: declaration in the shim's module docstring). Changing the shim's rung-0 or
#: published-engine predicate obliges updating this wrapper's rung-0 check in the
#: same change; `test_engine_root_two_tier.py`'s agreement tests are the backstop.

_shim_module: Optional[types.ModuleType] = None


def _load_shim() -> types.ModuleType:
    global _shim_module
    if _shim_module is not None:
        return _shim_module
    if not _SHIM_PATH.is_file():
        raise RuntimeError(
            f"coordinator_engine_root_with_class: shim not found at '{_SHIM_PATH}' — "
            "broken or partial agent-klabauter checkout."
        )
    spec = importlib.util.spec_from_file_location("_agent_klabauter_root_gate_shim", _SHIM_PATH)
    if spec is None or spec.loader is None:
        # A bare `assert` here is stripped under
        # `python -O`/PYTHONOPTIMIZE, degrading this fail-loud check to an
        # unguarded AttributeError two lines below; an explicit raise
        # survives an optimized run.
        # foreign-identity: SUBJECT — root-resolution failure, broadly reachable;
        # remedy names the checkout (agent-klabauter) that must exist (audit row 4,
        # engine_root.py:362, shim-path leg)
        raise RuntimeError(
            f"coordinator_engine_root_with_class: could not build an import spec "
            f"for shim at '{_SHIM_PATH}' — broken or partial agent-klabauter checkout."
        )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _shim_module = module
    return module


def _reset_shim_cache() -> None:
    global _shim_module
    _shim_module = None


def _reset_skew_advisory() -> None:
    if _shim_module is not None and hasattr(_shim_module, "_reset_skew_advisory"):
        _shim_module._reset_skew_advisory()


#: Module-scope memo for the (expensive) two-tier gate answer, keyed on
#: the registry mtime pair. An explicit memo with a reset
#: seam, not an `os.environ` export, so the cache dies with the test/process
#: boundary rather than leaking into subprocess children or across pytest
#: cases.
#:
#: Per-key dict: the key is registry state only (the answer no longer depends
#: on the session root), so interleaved dispatches share one entry safely.
_GATE_MEMO: "dict[Tuple[float, float], Tuple[Optional[str], str]]" = {}


def _reset_gate_memo() -> None:
    _GATE_MEMO.clear()


def _registry_mtime_pair(ml_dir: Path) -> Tuple[float, float]:

    def _mtime(p: Path) -> float:
        try:
            return p.stat().st_mtime
        except OSError:
            return -1.0

    return (
        _mtime(ml_dir / "registry.toml"),
        _mtime(ml_dir / "registry.local.toml"),
    )


_ENGINE_SOURCE_ROOT_KEY = "engine.source_root"


def engine_source_root() -> Optional[str]:
    """The live engine SOURCE tree, resolved through a transform-proof key.

    Answers a different question from `coordinator_engine_root()`. That one
    asks "which engine is THIS process running?" — and for a process running
    out of the published mirror, the mirror is the correct answer. This asks
    "where does engine-owned working substrate belong?", whose answer is the
    live source tree no matter which copy of the engine is asking.

    Returns None when the key is unregistered, which is the normal state on a
    consumer install: there is one engine repo, it is a real checkout, and the
    existing repo-named ladder already resolves it correctly. Callers fall
    back to that ladder rather than treating None as an error.

    NOT `coordinator_engine_source_root_env()`, in this same module. That is the
    LOCATOR axis's read accessor and names the same concept in English, which
    makes the pair easy to confuse — but it reads an ENVIRONMENT variable, and a
    process-inherited value is the precise hazard this whole slate exists to
    close: the warm server exports its own root into the environment it serves
    from, which is how a mirror came to be labelled a live working tree. Write
    routing must resolve off disk, where no other process's inheritance can
    reach it. Same words, opposite trust model; do not collapse them.

    NEGATIVE SPEC — do not put this on `coordinator_engine_root()`'s ladder.
    Import resolution, `sys.path` setup and the warm-serving hot path all want
    the engine that is actually executing; substituting the source tree there
    would make a published engine import a different tree than the one it
    shipped from. This key is for WRITE routing only.
    """
    try:
        shim = _load_shim()
        value = shim._registry_value(shim._ml_dir(), _ENGINE_SOURCE_ROOT_KEY)
    except Exception:
        return None
    value = (value or "").strip()
    if not value or is_published_engine_mirror(value):
        return None
    return value


def is_published_engine_mirror(root: str) -> bool:
    mirror = published_engine_mirror_path()
    if not mirror:
        return False
    # FUNCTION-LOCAL, matching this module's lazy `no_console_creationflags`
    # import in `coordinator_engine_root`'s Rung 2 rather than the module-level
    # form this started as. C0's pin
    # (tests/test_engine_root_module_name_is_not_repo_named.py) allows this
    # ladder exactly ONE module-level cross-package import, `_settings_home`,
    # because a candidate module loaded by file path under a synthetic
    # sys.modules key resolves module-level cross-package imports through
    # whichever coordinator_core package is already cached -- the mixed-root
    # hole. `win_portability` is a stdlib-only leaf, so nothing about the
    # dependency needs the module-level form; deferring it keeps the pin at one
    # entry instead of widening the pin to accept a second. sys.modules makes the
    # repeat cost a dict lookup.
    from coordinator_core.win_portability import same_path

    return same_path(root, mirror)


def coordinator_engine_root_with_class() -> Tuple[Optional[str], str]:
    """Resolve the engine root AND the DR-132 resolution class alongside it.

    Wraps the shim's `resolve_agent_klabauter_root_with_class()` and never reimplements
    its ladder. No rung returns a agent-klabauter tree (PM ruling 2026-11-05):
      1. `COORDINATOR_ENGINE_ROOT` answers only when it is an existing dir
         carrying an engine stamp (the shim's `_is_stamped_engine_root`, the same
         predicate as `warm.engine_root.is_engine_root`); a agent-klabauter tree
         carries no stamp, so the stamp is the never-agent-klabauter test. Class
         `_RESOLUTION_RESOLVED_ENGINE_LITERAL`, matching the shim.
      2. Otherwise the shim's published engine, memoized module-scope on the
         registry mtime pair (see `_reset_gate_memo()`).
    With no stamped published engine the shim returns `(None, 'unresolved')`
    and this function passes it through, never raising; callers print
    `shim.unresolved_engine_message()` (how to fetch agent-klabauter).
    """
    shim = _load_shim()

    existing = coordinator_engine_root_env(
        "engine_root.coordinator_engine_root_with_class"
    ) or ""
    if (
        existing
        and os.path.isdir(existing)
        and shim._is_stamped_engine_root(Path(existing))
    ):
        return existing, _RESOLUTION_RESOLVED_ENGINE_LITERAL

    memo_key = _registry_mtime_pair(shim._ml_dir())
    cached = _GATE_MEMO.get(memo_key)
    if cached is not None:
        return cached

    result = shim.resolve_agent_klabauter_root_with_class()
    # An unresolved answer is not memoized: provisioning a stamp into an already
    # registered engine path leaves the registry mtime pair unchanged.
    if result[0]:
        _GATE_MEMO[memo_key] = result
    return result


# --- C10: dual-read env accessor for the engine-root variable rename -------
#
# Spec backlink: docs/plans/2026-08-20-an-engine-root-is-not-named-for-the-repo.md
# § "Design decision — the variable's new name" / § C10.
#
# WHY THIS EXISTS: the module rename (C1-C9) is atomic within one process; the
# ENV VAR rename cannot be, because the variable crosses a process boundary
# between parents and children running from trees at potentially different
# published versions. `coordinator_engine_root_env()` and
# `coordinator_engine_root_env_exports()` are the ONE seam every reader/writer
# routes through, so the eventual one-line rename (C14) does not require a
# second 256-site sweep.
#
# NEGATIVE SPEC — the dual-read fallback is a TIME-BOXED WINDOW, NOT A SHIM:
#   - The old name (`AGENT_KLABAUTER_ROOT`) is never republished as new API — it is
#     only ever READ here, never the spelling anything is told to write.
#   - The window closes in C14, once a publish round converges the live tree
#     and the published mirror on the new name. A reader that treats this
#     fallback as permanent, or adds a third name to the ladder, is doing the
#     one thing this window is explicitly not for.
#   - `_ENGINE_ROOT_FALLBACK_EMITTED`/`_ENGINE_ROOT_CONFLICT_EMITTED` exist so
#     C14's exit condition is evidence ("no reading site has hit the fallback
#     in N days"), not an unverifiable claim.
_ENGINE_ROOT_NEW_VAR = "COORDINATOR_ENGINE_ROOT"
_ENGINE_ROOT_OLD_VAR = "AGENT_KLABAUTER_ROOT"

_ENGINE_ROOT_FALLBACK_EMITTED: "set[str]" = set()

_ENGINE_ROOT_CONFLICT_EMITTED = False


def _reset_engine_root_env_advisories() -> None:
    global _ENGINE_ROOT_CONFLICT_EMITTED
    _ENGINE_ROOT_FALLBACK_EMITTED.clear()
    _ENGINE_ROOT_CONFLICT_EMITTED = False


def coordinator_engine_root_env(site: str) -> Optional[str]:
    """Read accessor for the engine-root env var. The dual-read window is CLOSED.

    Answers from `COORDINATOR_ENGINE_ROOT` only. `AGENT_KLABAUTER_ROOT` is still READ
    but never RETURNED: a set-but-retired old name produces the retired
    advisory and a census row, then `None`. Returns `None` if neither is set —
    this accessor does not invent a value the caller didn't have before.

    `site` tags the reading call site for the advisories below — pass a short
    stable identifier (e.g. the calling module's `__name__`), not a
    per-invocation value.

    PRECEDENCE IS LOAD-BEARING WHILE BOTH ARE SET: the new name wins, and the
    disagreement advisory fires. A stale `AGENT_KLABAUTER_ROOT` inherited from an
    ancestor process must never override a fresh `COORDINATOR_ENGINE_ROOT` set
    by the immediate parent.

    NEGATIVE SPEC — WHAT THIS SEAM DOES NOT COVER. Closing the window here did
    NOT retire the old name across the engine, and reading this docstring as if
    it did is the error a review caught on 2026-08-20. Eight `ops/` modules
    still read `AGENT_KLABAUTER_ROOT` directly through a module-local `_AGENT_KLABAUTER_ROOT_ENV`
    and never reach this function, and three sites still export it to children.
    Until those are routed or carved out, "the old name no longer answers"
    is true of THIS SEAM and false of the engine.

    See module-level "C10: dual-read env accessor" block for the negative
    spec on why the fallback was a time-boxed window (closed by C14), not a
    permanent shim.
    """
    new_val = os.environ.get(_ENGINE_ROOT_NEW_VAR, "")
    old_val = os.environ.get(_ENGINE_ROOT_OLD_VAR, "")

    if new_val and old_val and new_val != old_val:
        _maybe_emit_engine_root_conflict(new_val, old_val)

    if new_val:
        return new_val
    if old_val:
        _maybe_emit_engine_root_retired(site, old_val)
    return None


def _maybe_emit_engine_root_retired(site: str, root_value: str = "") -> None:
    """Emit the old-name-is-retired advisory (stderr, once per `site` per
    process) and append the same observation to the durable census.

    C14 CHANGED WHAT THIS MEANS, and the change is the point. Before C14 this
    fired when `AGENT_KLABAUTER_ROOT` ANSWERED, and the census existed to evidence that
    nothing was reading it any more so the window could close. C14 closed the
    window on the other three precondition items instead — the mirror ships the
    new name, the deployed settings-home copies were re-provisioned and
    validated live, and the sibling consumers acknowledged — so the old name
    now answers NOTHING. This advisory therefore fires on a read that no longer
    resolves: an operator or an ancestor process still exporting a name the
    engine has retired.

    That inverts the census from *evidence a window may close* into *a
    regression detector for a stale pin*, which is the residual risk the
    close-without-a-soak deliberately accepted. It is the more useful of the
    two: a non-zero count here is now actionable at the point of the stale
    read, naming both the site and the value, rather than surfacing several
    rungs downstream as an unresolvable-root failure against whatever surface
    happened to need it first.

    The census import is LAZY and the call is WRAPPED: this runs on the
    `scoped-git-commit` hot path, and an observability write that can raise
    here turns every ceremony on this box into an outage. A process with no
    stale pin never imports the census at all.
    """
    if site in _ENGINE_ROOT_FALLBACK_EMITTED:
        return
    _ENGINE_ROOT_FALLBACK_EMITTED.add(site)
    print(
        f"coordinator_engine_root_env[{site}]: {_ENGINE_ROOT_OLD_VAR} is set but "
        f"is NO LONGER HONOURED — the dual-read window closed (C14). "
        f"Export {_ENGINE_ROOT_NEW_VAR} instead.",
        file=sys.stderr,
    )
    try:
        from coordinator_core.engine_root_census import record_fallback_read

        record_fallback_read(site, root_value=root_value)
    except ImportError:
        pass


def _maybe_emit_engine_root_conflict(new_val: str, old_val: str) -> None:
    """Emit the both-set-and-disagree advisory (stderr, once per process) —
    fires whenever `COORDINATOR_ENGINE_ROOT` and `AGENT_KLABAUTER_ROOT` are both set
    to different values, naming both and which won."""
    global _ENGINE_ROOT_CONFLICT_EMITTED
    if _ENGINE_ROOT_CONFLICT_EMITTED:
        return
    _ENGINE_ROOT_CONFLICT_EMITTED = True
    print(
        f"coordinator_engine_root_env: COORDINATOR_ENGINE_ROOT={new_val!r} "
        f"AGENT_KLABAUTER_ROOT={old_val!r} disagree — COORDINATOR_ENGINE_ROOT wins.",
        file=sys.stderr,
    )


def coordinator_engine_root_env_exports(value: str) -> dict:
    """Write helper: the dict of env vars to export for `value`.

    C14 CLOSED THE DUAL-WRITE WINDOW: this now exports the NEW NAME ONLY.

    Until C14 it set both names, so a child running from a pre-rename mirror
    (reading only the old name) and one from a post-rename tree both resolved.
    That is no longer needed and is no longer harmless: continuing to export
    the old name is what KEEPS a stale reader working, and therefore what kept
    the precondition open — the 26 fallback reads measured on 2026-08-20 all
    traced to the old name being exported or pinned, never to a consumer that
    could not have used the new one.

    Closed on the other three precondition items rather than on a soak: the
    published mirror ships the new name (its own fallback is the transformed
    `AGENT_KLABAUTER_ROOT`, never `AGENT_KLABAUTER_ROOT`), the deployed settings-home
    copies were re-provisioned and validated by live execution under the new
    name alone, and the sibling consumers acknowledged — DoE's PM ruled the old
    name goes rather than being tolerated to the end of the window.

    The accessor still READS the old name, solely to name it as retired; see
    `_maybe_emit_engine_root_retired`. That is the residual-risk net this
    close deliberately trades the soak for.
    """
    return {_ENGINE_ROOT_NEW_VAR: value}


# --- C18: the two axes get two variables ----------------------------------
#
# Spec backlink: docs/plans/2026-08-20-an-engine-root-is-not-named-for-the-repo.md § C18.
# Canonical axis definition: docs/decisions/DR-326.
#
# THE DEFECT THIS ADDRESSES. One variable has been answering two questions:
#
#   DISPATCH  "which engine executes?"        -> COORDINATOR_ENGINE_ROOT
#   LOCATOR   "where is the source checkout?" -> COORDINATOR_ENGINE_SOURCE_ROOT
#
# They coincide only on a box whose engine IS the live tree. On a stamped-mirror
# box -- the direction this workstream is moving -- they differ, and a locator
# consumer reading the dispatch answer is handed a build output where it wanted
# a working tree. DR-326's 2026-08-19 refinement is explicit that the old name
# dies on the DISPATCH axis.
#
# ON THE OLD NAME'S FATE, corrected 2026-08-20: that refinement also said
# AGENT_KLABAUTER_ROOT SURVIVES on the locator axis. It does not. DR-326's 2026-08-20
# amendment supersedes that clause on PM ruling -- the name is eliminated
# outright and no axis inherits it, so the locator axis gets its own token-free
# spelling (COORDINATOR_ENGINE_SOURCE_ROOT) rather than the legacy one. The
# dispatch/locator SPLIT the refinement draws is untouched and is what this
# block implements; only which spelling survives changed.
#
# NEGATIVE SPEC -- THE INVARIANT THAT MAKES THIS LANDABLE:
# **THE EXISTING VARIABLE NEVER CHANGES MEANING. THE LOCATOR EXPORT IS PURELY
# ADDITIVE.** C10's window is a RENAME window: old and new names carry the SAME
# value, so a fallback read is always correct. C18 is a SEMANTIC SPLIT: afterwards
# there are two facts, and a fallback read is correct for only one of them. If
# this changed what the existing variable means, an unrouted locator consumer in
# the published mirror, the deployed settings home, or coordinator-content-repo would silently
# start getting a different answer -- four parties x two MEANINGS, which is not
# landable in one plan or in ten. Additive-only makes it four parties x two
# VARIABLES: a consumer that ignores the new one behaves exactly as it does today.
#
# DO NOT collapse the two axes "because they are usually the same path". That
# they are usually equal is what makes the divergence dangerous, not what makes
# it safe.
#
# NAME RATIONALE, held to the same discipline as C10's:
#   COORDINATOR_ENGINE_SOURCE_ROOT
#     - No repo token, so the publish depersonalization transform is a no-op on
#       it and both trees ship one spelling -- the property that made
#       `engine_root.py` and `COORDINATOR_ENGINE_ROOT` correct.
#     - Shares the `COORDINATOR_ENGINE_` stem with the dispatch variable, so the
#       pair reads as two facts about one thing rather than two unrelated knobs.
#     - `SOURCE` is the discriminator that carries the axis: a source checkout
#       versus a built engine.
#   Rejected: `COORDINATOR_SOURCE_ROOT` (ambiguous with the CONSUMING project's
#   source, which is what most callers mean by "source root");
#   `COORDINATOR_CHECKOUT_ROOT` (same ambiguity, and "checkout" names a git
#   operation rather than the thing); `AGENT_KLABAUTER_ROOT` retained as the locator name
#   (carries the repo token the PM ruling removes, and the transform rewrites it).
_ENGINE_SOURCE_ROOT_VAR = "COORDINATOR_ENGINE_SOURCE_ROOT"

_LOCATOR_MISREAD_EMITTED: "set[str]" = set()


def _reset_locator_axis_advisories() -> None:
    _LOCATOR_MISREAD_EMITTED.clear()


def coordinator_engine_source_root_env(site: str) -> Optional[str]:
    """Read accessor for the LOCATOR axis -- where the source checkout is.

    Returns `COORDINATOR_ENGINE_SOURCE_ROOT` when set. Falls back to the
    dispatch variable ONLY so an unrouted caller keeps working during the
    transition, and emits once per `site` when it does -- because that fallback
    is exactly the misread C18 exists to retire, and C18's exit condition is
    evidence that it stopped happening rather than an assertion that it did.

    The RETIRED name is not a rung here and never was a legitimate one. The C18
    block below records DR-326's 2026-08-20 amendment as "the name is eliminated
    outright and no axis inherits it"; a locator-axis fallback to it contradicted
    that ruling in the same file that states it. It was invisible to every
    precedence-ORDER check because it sat AFTER the new name, and it answered
    without routing through `_maybe_emit_engine_root_retired`, so the census sink
    built to observe exactly this could not see it.

    Returns None when neither is set: this accessor does not invent a checkout.
    """
    own = os.environ.get(_ENGINE_SOURCE_ROOT_VAR, "")
    if own:
        return own
    shared = os.environ.get(_ENGINE_ROOT_NEW_VAR, "")
    if not shared:
        return None
    _maybe_emit_locator_misread(site)
    return shared


def _maybe_emit_locator_misread(site: str) -> None:
    if site in _LOCATOR_MISREAD_EMITTED:
        return
    _LOCATOR_MISREAD_EMITTED.add(site)
    print(
        f"coordinator_engine_source_root_env[{site}]: no "
        f"{_ENGINE_SOURCE_ROOT_VAR}; answered from the DISPATCH variable, which "
        "names the executing engine and may be a published mirror rather than a "
        "source checkout.",
        file=sys.stderr,
    )


def coordinator_engine_source_root_exports(source_root: Optional[str]) -> dict:
    """Write helper: the locator-axis export, or `{}` when unresolvable.

    ADDITIVE BY CONSTRUCTION -- this returns only the locator key and never the
    dispatch keys, so a caller merging it into an env cannot alter what the
    dispatch variable means. Returning `{}` rather than raising is deliberate: a
    box with no registered source checkout must keep spawning children exactly as
    it does today.
    """
    if not source_root:
        return {}
    return {_ENGINE_SOURCE_ROOT_VAR: source_root}


def published_engine_mirror_path() -> Optional[str]:
    try:
        shim = _load_shim()
        return shim._resolve_published_engine(shim._ml_dir())
    except Exception:
        return None
