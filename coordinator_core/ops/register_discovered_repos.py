"""
coordinator_core.ops.register_discovered_repos — DOE-PORT, variant #1 — direct-import
trampoline, no registered op.

Purpose: bridges `discover-working-repos.sh`'s tier-gated discovery output into the
machine-local `repos.*` registry that cross-repo addressing (cross-repo-memo
--list-receivers, sibling-path resolution) depends on. Closes F16: coordinator:install
Step 4 ran three-tier discovery but never registered any discovered repo into
`repos.*`, leaving a fresh-machine operator unable to address any fleet sibling by
name until manually running `machine-local set repos.<name> <path>`.

Design (unchanged from the bash oracle):
  - Tier-gated: repos come ONLY from discover-working-repos.sh's own three-tier
    qualification (activity record / registry / dev-folder probe). This module does
    NOT walk the filesystem itself — a stray git clone that discover-working-repos.sh
    doesn't already surface is never registered. Over-registration is bounded by
    that upstream script.
  - Only-if-absent: never clobbers an existing repos.<key> value. A prior manual
    registration (possibly pointing elsewhere on purpose) always wins. Re-runs are
    no-ops for anything already registered.
  - Key derivation matches cross-repo-memo's `_receiver_repo_key` resolver: lowercase
    basename, non-alnum runs collapsed to a single `_`, leading/trailing `_` stripped.

Modes:
  (default)          interactive when stdin is a tty: prints the list of not-yet-
                      registered repos, asks Y/n, registers on accept (or on any
                      non-interactive/non-tty context).
  --non-interactive   silent absent-only seed, no prompt.
  --check-only        report what WOULD register; writes nothing.

Prune: `repos.*` keys under the plugin cache are unset on every run; keys whose path
is missing are unset on a consumer-profile box only. Install-clone candidates are
skipped with one stdout line.

Install-path p4 leg: after the repos.* work, on every path through main() (not the
unknown-argument exit), it calls coordinator_core.ops.register_p4_workspaces, which seeds
external_workspaces.* for this host's p4 clients. Honours --check-only; its failures never
change the exit code.

Negative-spec: this module does not read or write ~/.claude/working-repos.yaml (that
manifest is a separate concern — see install.md Step 4). It only reads
coordinator_core.ops.discover_working_repos's discovery output and the machine-local
registry.

Negative-spec: does NOT reimplement discover-working-repos.sh's tier-gating logic —
calls the canonical native port (coordinator_core.ops.discover_working_repos.main, an
in-process import, not a subprocess) so there is exactly one implementation of the
tier-gating logic. Retired the `bash discover-working-repos.sh` subprocess bridge
(2026-07-21, sh_argv-class retirement, docs/plans/2026-07-21-agent-klabauter-pure-python-shop-
retire-all-bash.md C18): the DoE-side `.sh` this used to shell out to is itself only a
polyglot trampoline back onto this exact same agent-klabauter module (see that file's own
header), so the subprocess hop was pure indirection with no logic on the other end to
preserve. Registry reads are in-process (machine_resolver); all prunes are one
`machine-local replace` and all registrations another: process count is independent of
repo count.

Never-block contract: like the bash oracle, almost every failure mode (discovery
error, machine-local missing, no candidates, operator declines) is a silent skip that
exits 0 — this bridge is advisory best-effort registration during install, never a
gate. The one exception (preserved from the oracle) is an unrecognized CLI flag,
which exits 1 with a usage message.

Spec backlink: F16 (install discovers working repos but never registers them into the
machine-local repos.* registry).
Port of: register-discovered-repos.sh (DoE b644d5a9, 2026-07-22)
"""

from __future__ import annotations

import io
import os
import re
import sys
from contextlib import redirect_stdout
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from coordinator_core import machine_profile, repo_standing
from coordinator_core._settings_home import home_dir
from coordinator_core.machine_resolver import merged_flat_registry, registry_set_many, registry_unset_many
from coordinator_core.install.resolution_journal import record_resolution
from coordinator_core.install.write_surface import (
    ShapedClause,
    WriteSurfaceDeclaration,
    WriteSurfaceEntry,
)
from coordinator_core.install.live_plugin_registration import installed_plugin_paths
from coordinator_core.ops.discover_working_repos import main as _discover_working_repos_main
from coordinator_core.path_identity import same_dir

_PROG = "register-discovered-repos.sh"

WRITE_SURFACE = WriteSurfaceDeclaration(
    writer_id="register-discovered-repos",
    source_module="coordinator_core.ops.register_discovered_repos",
    clauses=(
        ShapedClause(
            discovered_by="discover_working_repos",
            entry_template=WriteSurfaceEntry(
                kind="machine-local-key",
                key="repos.<derived-key>",
            ),
        ),
    ),
)
"""This writer's surface is not knowable in source — it depends on which
not-yet-registered repos `discover_working_repos` (tier-gated activity
record / registry / dev-folder probe, never a filesystem walk of its own)
finds on the machine running install. `<derived-key>` is `_derive_key`'s
lowercase, non-alnum-collapsed basename. Only-if-absent: a key already
present in `repos.*` is never clobbered, so this clause's runtime set is a
subset of "discovered minus already-registered," not "discovered."
Retired keys (`_RETIRED_KEYS`) are excluded from the set entirely.
"""


_SHAPED_CLAUSE_INDEX = 0
"""Index of `WRITE_SURFACE`'s sole `ShapedClause` within its `clauses`
tuple — the index `record_resolution`/`derive_receipt_entries` key
resolutions by. Kept as a named constant (not a bare `0` at each call
site) so a future second clause on this declaration cannot silently
misroute a call site that forgot to update it."""


def _journal_registered(keys: Sequence[str]) -> None:
    entries = tuple(
        WriteSurfaceEntry(kind="machine-local-key", key=f"repos.{key}") for key in keys
    )
    record_resolution(WRITE_SURFACE.writer_id, _SHAPED_CLAUSE_INDEX, entries)


_RETIRED_KEYS = frozenset({"coordinator_claude"})
"""`repos.*` keys the fleet has retired: discovery must never re-provision one.

`repos.coordinator_claude` is retired by `ops.setup_chain_walker`
(`_COORDINATOR_ROOT_LADDER_REMEDIATION`) -- coordinator-claude's location is
the `publish.mirrors.coordinator_claude` path key (a publish mirror) or
`engine.working_repos.content_root` (the working checkout), never a `repos.*`
rung. `_derive_key` collapses a BASENAME, so any `coordinator-claude` clone on
the box derives this key, and `_prefer_platform_install_paths` then re-points
it at the platform's `installPath` -- which for the `coordinator` plugin is
`~/.claude` itself, the Claude Central home the PM ruled is not a working repo
(2026-09-02). `repos.*` is how the fleet enumerates working trees, so the stray
key sends fleet-sweeping sessions into a tree that is not for active work, and
it self-heals in the wrong direction: an operator who unsets it gets it back at
the next `coordinator:install`, silently.

Negative spec: this excludes the key from being WRITTEN, never removes one an
operator or a prior run already set -- the only-if-absent contract owns that
value, and unsetting it is `machine-local unset`'s job, not this bridge's.
"""


def _derive_key(basename: str) -> str:
    lowered = basename.lower()
    collapsed = re.sub(r"[^a-z0-9]+", "_", lowered)
    return collapsed.strip("_")


def _prefer_platform_install_paths(
    pending: List[Tuple[str, str]],
) -> List[Tuple[str, str]]:
    """Re-point any pending registration whose key belongs to an installed
    plugin at the path the PLATFORM records for that plugin.

    WHY. `repos.<key>` is how the fleet addresses a repo by name. When the
    key names a repo that is also an installed plugin, there is an
    authority on where that plugin lives -- Claude Code's own
    `installed_plugins.json` -- and discovery is not it: discovery finds
    every clone on the box and cannot tell the live one from a bystander.
    On the box that produced klabauter#2 there were two `coordinator-claude`
    clones, the plugin ran from a third path named in the manifest, and
    registration wrote a clone the platform was not loading. Nothing failed
    loudly, because a registry value that resolves to a real directory looks
    correct from every angle except the platform's.

    Negative spec: this does NOT widen the module's source set. Repos still
    come only from `discover_working_repos`' tiers (see the module
    docstring's tier-gated contract) -- this corrects the VALUE of a key
    that was already going to be written, and never introduces a key for a
    plugin that discovery did not surface. A manifest that names no
    installPath for a pending key leaves that entry exactly as discovery
    produced it.
    """
    try:
        installed = installed_plugin_paths(Path(home_dir()) / ".claude")
    except Exception as exc:  # noqa: BLE001 — never-block contract
        print(f"{_PROG}: could not read installed_plugins.json: {exc}", file=sys.stderr)
        return pending
    if not installed:
        return pending
    # Keyed off the installPath's BASENAME, not the plugin name: `repos.*`
    # keys are derived from repo basenames, and a plugin's declared name is
    # routinely not its clone's directory name (the `coordinator` plugin
    # lives in a `coordinator-claude` clone -- exactly the pair that broke
    # on the reporting box). Matching on the name would have missed the only
    # case this exists for.
    by_key = {}
    for path in installed.values():
        k = _derive_key(os.path.basename(path.replace("\\", "/").rstrip("/")))
        if k:
            by_key[k] = path

    corrected: List[Tuple[str, str]] = []
    for key, path in pending:
        live = by_key.get(key)
        if not live or same_dir(live, path):
            corrected.append((key, path))
            continue
        print(
            f"{_PROG}: {key!r} — discovery found {path}, but the platform loads "
            f"this plugin from {live}. Registering the platform's path.",
            file=sys.stderr,
        )
        corrected.append((key, live))
    return corrected


def _registry_snapshot() -> Dict[str, str]:
    """Every `repos.*` key in the merged registry, read once in-process.
    Only-if-absent depends on this being complete: an unreadable file
    degrades to {} per `merged_flat_registry`'s best-effort contract.
    """
    return {
        k: v
        for k, v in merged_flat_registry().items()
        if k.startswith("repos.") and isinstance(v, str)
    }


def _stale_keys(snapshot: Dict[str, str]) -> List[str]:
    """`repos.*` keys under the plugin cache (always) or, on a consumer box, whose
    path no longer exists. An author box keeps a missing path: the repo may be on
    an unmounted drive."""
    try:
        consumer = machine_profile.machine_profile() == "consumer"
        cache = str(repo_standing.plugin_cache_root())
    except Exception:  # noqa: BLE001 -- never-block contract
        return []
    stale: List[str] = []
    for full_key, path in snapshot.items():
        if not full_key.startswith("repos."):
            continue
        try:
            in_cache = repo_standing._is_within(path, cache)
        except Exception:  # noqa: BLE001
            in_cache = False
        if in_cache or (consumer and not os.path.isdir(path)):
            stale.append(full_key)
    return stale


def _register_p4_workspaces(check_only: bool) -> None:
    """Install-path p4 leg: registers this host's p4 client workspaces into
    `external_workspaces.*` via the sibling module. Swallows every exception
    (never-block); the lazy import keeps p4 off every other import path."""
    try:
        from coordinator_core.ops import register_p4_workspaces

        register_p4_workspaces.main(["--check-only"] if check_only else [])
    except Exception as exc:  # noqa: BLE001 — never-block contract
        print(f"{_PROG}: p4 workspace registration failed: {exc}", file=sys.stderr)


def main(argv: Sequence[str], self_dir: Optional[Path] = None) -> int:
    non_interactive = False
    check_only = False
    for arg in argv:
        if arg == "--non-interactive":
            non_interactive = True
        elif arg == "--check-only":
            check_only = True
        else:
            print(f"{_PROG}: unknown argument: {arg}", file=sys.stderr)
            print(f"Usage: {_PROG} [--non-interactive] [--check-only]", file=sys.stderr)
            return 1

    try:
        return _register_repos(non_interactive, check_only)
    finally:
        _register_p4_workspaces(check_only)


def _register_repos(non_interactive: bool, check_only: bool) -> int:
    buf = io.StringIO()
    try:
        with redirect_stdout(buf):
            _discover_working_repos_main([])
    except Exception as exc:  # noqa: BLE001 — never-block contract (matches discover_working_repos.main()'s own posture)
        print(f"{_PROG}: working-repo discovery failed: {exc}", file=sys.stderr)
        return 0

    snapshot = _registry_snapshot()

    stale = _stale_keys(snapshot)
    if check_only:
        for full_key in stale:
            print(f"{_PROG}: would prune {full_key} = {snapshot[full_key]}")
    elif stale:
        try:
            registry_unset_many(stale)
        except OSError:
            pass
        else:
            for full_key in stale:
                print(f"{_PROG}: pruned {full_key} = {snapshot.pop(full_key)}")

    candidates = [line for line in buf.getvalue().splitlines() if line.strip()]
    if not candidates:
        _journal_registered([])
        return 0

    to_register: List[Tuple[str, str]] = []
    claimed_by: Dict[str, str] = {}
    for repo_path in candidates:
        key = _derive_key(os.path.basename(repo_path.rstrip("/")))
        if not key:
            print(
                f"{_PROG}: skipping {repo_path!r} — basename yields an empty key",
                file=sys.stderr,
            )
            continue
        if repo_standing.is_install_clone(repo_path):
            print(f"{_PROG}: {repo_path} — install clone, not a working repo")
            continue
        if key in _RETIRED_KEYS:
            print(
                f"{_PROG}: skipping {repo_path!r} — repos.{key} is a retired key; "
                "see engine.working_repos.*",
                file=sys.stderr,
            )
            continue
        if f"repos.{key}" in snapshot:
            continue
        claimed = claimed_by.get(key)
        if claimed is not None:
            if same_dir(claimed, repo_path):
                continue
            print(
                f"{_PROG}: WARNING: {key!r} names two different directories "
                f"— keeping {claimed}, ignoring {repo_path}. "
                f"Register the other explicitly under a distinct key: "
                f"machine-local set repos.<name> {repo_path}",
                file=sys.stderr,
            )
            continue
        claimed_by[key] = repo_path
        to_register.append((key, repo_path))

    to_register = _prefer_platform_install_paths(to_register)

    if not to_register:
        _journal_registered([])
        return 0

    if check_only:
        print(f"{_PROG}: would register {len(to_register)} repo(s):")
        for key, path in to_register:
            print(f"  repos.{key} = {path}")
        return 0

    if not non_interactive and sys.stdin.isatty():
        print(
            f"{_PROG}: {len(to_register)} discovered repo(s) not yet in the "
            "machine-local registry:"
        )
        for key, path in to_register:
            print(f"  repos.{key} = {path}")
        try:
            reply = input("Register them now? [Y/n] ").strip().lower()
        except EOFError:
            reply = ""
        if reply not in ("", "y", "yes"):
            print(
                f"{_PROG}: registration skipped by operator. Register later: "
                "machine-local set repos.<name> <path>"
            )
            _journal_registered([])
            return 0

    for key, path in to_register:
        print(f"{_PROG}: registering repos.{key} = {path}")
    sys.stdout.flush()
    try:
        failed = registry_set_many({f"repos.{key}": path for key, path in to_register})
    except (OSError, ValueError):
        failed = [f"repos.{key}" for key, _ in to_register]
    for full_key in failed:
        print(f"{_PROG}: WARNING: failed to register {full_key} — skipping.", file=sys.stderr)
    registered = [key for key, _ in to_register if f"repos.{key}" not in failed]

    _journal_registered(registered)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], self_dir=Path(__file__).resolve().parent))
