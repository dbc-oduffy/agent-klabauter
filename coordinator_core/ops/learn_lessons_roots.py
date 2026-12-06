"""
coordinator_core.ops.learn_lessons_roots — Port of: learn-lessons-roots.sh
(DoE a1a568d2, 2026-07-22).

Purpose: emit every on-disk repo root that learn-lessons should process ON THIS
MACHINE, one per line, in a stable de-duplicated order.

Contract (mirrors the bash oracle's own header verbatim):
  1. $CLAUDE_HOME (default $HOME/.claude) is always the first line -- the meta-repo
     is always a lessons source, unconditionally, before any registry call.
  2. Each machine-local repos.* key that resolves to an existing directory is
     included, EXCLUDING publish-target/mirror repos.
  3. Optional supplemental roots from the BEGIN/END learn-lessons-roots sentinel in
     <central-state>/learn-lessons-config.md are appended (empty by default).
  4. The output list is de-duplicated; every emitted line is an existing directory.
  5. Exit 0 always -- graceful degradation if machine-local is absent or returns
     nothing (OSS fresh-install: emits exactly $CLAUDE_HOME).

Companion-resolver call (C11, 2026-07-21 -- bash bridge retired): the shared
`coordinator_core.state_root.coordinator_state_root_central()` helper (centralized
out of this module's and `central_run_due`'s formerly-duplicated private copies)
previously re-derived the DoE coordinator content root and shelled out to the
DoE-resident `coordinator-state-root --central` sourced-lib. It now calls the
native `coordinator_core.state_root.coordinator_state_root(central=True)` peer
in-process (Rule 4 of that module's 5-rule routing -- no subject/artifact given,
so it resolves to `<coordinator_agent_klabauter_root()>/state`, the same default the bash
`--central` form produced), folding `StateRootError` to `""` to preserve the
oracle's unconditional-concat-then-skip contract (see negative-spec below).

Public API: `resolve_roots()` returns the de-duplicated root list in-process (no
stdout parsing) for native callers, e.g. `coordinator_core.ops.central_run_due`,
that previously shelled out to this module's own bash oracle predecessor and
now import this module directly instead.

Negative-spec (faithfully reproduced from the bash oracle -- do NOT "fix" mid-port):
    - The publish-target denylist fallback only checks the REGISTRY KEYS
      `repos.coordinator_claude` / `repos.deep_research_claude`. These keys were
      retired by the 2026-06-30-registry-publish-vs-working-targets.md migration in
      favor of the `publish.mirrors.<name>` path key -- the oracle's own co-located test
      (T4, now `coordinator/tests/test_learn_lessons_roots.py`) resolves via the
      migrated key precisely BECAUSE it knows this denylist fallback no longer does.
      Kept verbatim here for byte-for-byte parity; a follow-up port is a separate item.
    - `_config` (the supplemental-roots sentinel path) is built from
      `coordinator_state_root --central`'s stdout UNCONDITIONALLY, even when that
      call fails (non-empty stderr, empty/garbage stdout) -- the oracle never checked
      the resolver's exit code before string-concatenating the config path. A
      resolution failure degrades to a bogus path (e.g. "/learn-lessons-config.md"),
      which then correctly fails the `os.path.isfile` check below and is skipped.
    - Registry-repo resolution and the supplemental-sentinel read are both
      best-effort / skip-on-any-failure -- this module NEVER raises out of main();
      every failure path degrades to "skip this source", per the oracle's
      `2>/dev/null || true` shape throughout.

Spec backlink: docs/plans/2026-06-19-portability-tracked-per-machine-config.md § C1
             + docs/plans/2026-07-16-bash-clean-slate-residual-migration.md
OSS requirement: works for any coordinator-claude installer with zero registered repos.
"""

from __future__ import annotations

import os
import sys
from typing import Dict, List, Optional

from coordinator_core import machine_local_spawn
from coordinator_core._settings_home import settings_home
from coordinator_core.ops.learn_lessons_cutoff import _claude_home
from coordinator_core.state_root import coordinator_state_root_central
from coordinator_core.win_portability import is_executable

_coordinator_state_root_central = coordinator_state_root_central

_DENYLIST_KEYS = ("coordinator_claude", "deep_research_claude")
_BEGIN_SENTINEL = "BEGIN learn-lessons-roots"
_END_SENTINEL = "END learn-lessons-roots"


def _ml_target(machine_local: str) -> str:
    kernel = machine_local_spawn.kernel_path()
    return kernel if os.path.isfile(kernel) else machine_local


def _publish_target_dests(machine_local: str) -> List[str]:
    value, _ok = machine_local_spawn.get(_ml_target(machine_local), "publish.targets")
    dests: List[str] = []
    for line in (value or "").splitlines():
        fields = line.split("|")
        if len(fields) >= 4:
            dests.append(fields[3])
    return dests


def _denylist_paths(repos: Dict[str, str]) -> List[str]:
    """Denylisted repo paths, read from the already-fetched repos dump (zero spawns)."""
    return [repos[f"repos.{key}"].strip() for key in _DENYLIST_KEYS if repos.get(f"repos.{key}", "").strip()]


def _is_publish_target(candidate: str, pub_dests: List[str], deny_paths: List[str]) -> bool:
    return candidate in pub_dests or candidate in deny_paths


def _machine_local_dump_repos(machine_local: str) -> Dict[str, str]:
    data = machine_local_spawn.dump(_ml_target(machine_local), ("--prefix", "repos", "--format", "json"))
    if not data:
        return {}
    return {k: v for k, v in data.items() if isinstance(v, str) and v}


def _registry_roots(machine_local: str) -> List[str]:
    roots: List[str] = []
    pub_dests = _publish_target_dests(machine_local)
    repos = _machine_local_dump_repos(machine_local)
    deny_paths = _denylist_paths(repos)
    for resolved in repos.values():
        resolved = resolved.strip()
        if not resolved:
            continue
        if not os.path.isdir(resolved):
            continue
        if _is_publish_target(resolved, pub_dests, deny_paths):
            continue
        roots.append(resolved)
    return roots


def _supplemental_roots(config_path: str) -> List[str]:
    if not os.path.isfile(config_path):
        return []
    try:
        with open(config_path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        print(f"skip: _supplemental_roots: with open(config_path, encoding=\"utf-8\") as fh: failed: {sys.exc_info()[1]}", file=sys.stderr)
        return []

    in_block = False
    roots: List[str] = []
    for line in lines:
        if _BEGIN_SENTINEL in line:
            in_block = True
            continue
        if _END_SENTINEL in line:
            in_block = False
            continue
        if not in_block:
            continue
        if line.startswith("- "):
            candidate = line[2:]
            if candidate and os.path.isdir(candidate):
                roots.append(candidate)
    return roots


def resolve_roots() -> List[str]:
    claude_home = _claude_home()
    # Settings-home-first resolution, mirroring `coordinator_core.bare_forwarder.
    # forward`'s two-rung ordering: try `<settings-home>/bin/machine-local`
    # first, fall back to the legacy `<claude_home>/bin/machine-local` rung.
    # (Deliberately NOT `_settings_home.resolve_machine_local_cli`'s PATH-first
    # ladder -- a bare `shutil.which("machine-local")` would resolve whatever
    # is on the CALLING PROCESS's PATH, which on an operator box commonly
    # includes the real settings-home bin dir regardless of which CLAUDE_HOME/
    # COORDINATOR_SETTINGS_HOME a caller or test has pointed elsewhere; the two
    # explicit rungs below are both env-derived and therefore respect a
    # sandboxed CLAUDE_HOME/COORDINATOR_SETTINGS_HOME the way PATH does not.)
    #
    # This module previously hand-rolled a SINGLE-rung probe against ONLY the
    # legacy `<claude_home>/bin/machine-local` location, which `~/.claude/bin`'s
    # 2026-07-28 retirement left permanently unable to find a settings-home-
    # installed CLI. That silently degraded to "no machine-local" on any box
    # installed post-migration, skipping `_registry_roots()` entirely and
    # reporting only `claude_home` as if no peers were registered at all --
    # dbc-oduffy/claude-klabauter#38.
    machine_local_name = "machine-local"
    settings_home_candidate = os.path.join(str(settings_home()), "bin", machine_local_name)
    legacy_candidate = os.path.join(claude_home, "bin", machine_local_name)
    if os.name == "nt":
        # The bare shim is EXTENSION-LESS, so CreateProcess cannot exec it
        # (WinError 193) — prefer the delivered .cmd sibling on Windows.
        settings_home_candidate = settings_home_candidate + ".cmd"
        legacy_candidate = legacy_candidate + ".cmd"
    if os.path.isfile(settings_home_candidate) and is_executable(settings_home_candidate):
        machine_local = settings_home_candidate
    elif os.path.isfile(legacy_candidate) and is_executable(legacy_candidate):
        machine_local = legacy_candidate
    else:
        machine_local = None

    roots: List[str] = [claude_home]
    if machine_local:
        roots.extend(_registry_roots(machine_local))

    central_state_root = _coordinator_state_root_central()
    config_path = os.path.join(central_state_root, "learn-lessons-config.md")
    roots.extend(_supplemental_roots(config_path))

    seen: set = set()
    deduped: List[str] = []
    for r in roots:
        if r not in seen:
            seen.add(r)
            deduped.append(r)
    return deduped


def main(argv: Optional[List[str]] = None) -> int:
    # Machine-wide enumeration with no cwd dependence: ``--repo <path>`` is
    # accepted and ignored so callers can pass it uniformly across the helpers.
    deduped = resolve_roots()
    if deduped:
        sys.stdout.write("\n".join(deduped) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
