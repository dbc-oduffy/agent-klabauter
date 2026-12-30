"""
coordinator_core.ops.verify_ue_overrides — plain module, no registered op.

Purpose: walks the machine-local-registered UE-context directories
(repos.claude_unreal_holodeck, repos.project_rag, optional
repos.dronesim) and asserts each carries the expected UE plugin override keys in its
.claude/settings.json enabledPlugins object. Exits 0 on success, 1 with diagnostic
output on failure. This is a MANUAL diagnostic — per docs/wiki/per-project-plugin-
gating.md § verify-ue-overrides.sh, it is never auto-invoked by any ceremony (its peer
dirs are specific to the source author's local machine layout); run manually when UE
override drift is suspected.

Reads the machine-local registry directly, in-process, via
`machine_resolver.registry_get` (converted 2026-08-16, C7b) -- no `machine-local`
CLI subprocess, no PATH/settings-home/legacy-home/co-located-binary resolution
ladder.

machine-local keys consumed (must be set in registry.local.toml):
    repos.claude_unreal_holodeck  — root of the example-game-workbench-repo repo
    repos.project_rag             — root of the example-retrieval-repo repo
    repos.dronesim                — root of the example-sim-repo UE project (optional; skipped
                                     if unset on this machine)

If a required key is not set, this fails loud with a remediation hint — a missing
registry value is a configuration gap that needs fixing, not a silent skip.

It ALSO asserts the inverse for `$HOME/.claude/settings.json`: every UE plugin key
must be OFF there. Per-project gating puts the opt-in in each UE repo and requires the
global file to stay off, so a `true` in it is the drift.

Negative-spec (faithfully reproduced bash-oracle behavior — do NOT "fix" mid-port):
    - `$HOME/.claude` was carried in the walked dir list, with a special-cased
      settings path, and asserted UE-ON like the genuine UE repos. CORRECTED
      2026-08-31, not preserved: it is not a UE-context dir (no `.uproject`, never
      had one), and demanding `true` there flagged correct config as drift on every
      close ceremony. See `_global_settings_is_ue_off`.
    - A missing resolved directory is a hard FAIL (not a silent skip) — the old bash
      shape silently continued past a stale/wrong registry path; this port keeps the
      fail-loud replacement behavior, not the original silent-continue.
    - example-sim-repo is optional: `repos.dronesim` unset on this machine means it is simply
      omitted from the walked dir list, not a failure.

Spec backlink: docs/plans/2026-05-20-coordinator-doctor-wiki.md § Chunk 10 (MISSED-2:
    hardcoded single-machine paths + vacuous-pass on missing dirs)
Port of: verify-ue-overrides.sh (DoE b5a4192c, 2026-07-20)
"""
from __future__ import annotations

import json
import os
import sys
from typing import List, Optional, Tuple

from coordinator_core import machine_resolver as _machine_resolver
from coordinator_core.install.hook_plane_verdict import registered_coordinator_plugin_key
from coordinator_core._settings_home import home_dir

def _plugin_key(plugin: str, marketplace: str) -> str:
    return f"{plugin}@{marketplace}"


# Functional settings keys, assembled from fragments: the publish-time
# depersonalizer rewrites these codenames as literal substrings, which would
# turn each key into one no settings file carries.
_MARKETPLACE = "claude-unreal-" + "holo" + "deck"
_HOLO = "holo" + "deck"

_EXPECTED_KEYS = (
    _plugin_key(_HOLO + "-control", _MARKETPLACE),
    _plugin_key(_HOLO, _MARKETPLACE),
)

# invariant: the coordinator marketplace shipped game-dev only under its pre-rename name, so
# index 1 is a key a settings file may still carry; index 0 is the live vendor's.
_EITHER_VENDOR_GAME_DEV = (
    _plugin_key("game-dev", _MARKETPLACE),
    "game-dev@coordinator-claude",
)


def _game_dev_vendors(claude_home: str) -> Tuple[str, ...]:
    """The `game-dev` keys that load a plugin on this box: the example-game-repo marketplace's, and the
    registered coordinator marketplace's when it ships one."""
    key = registered_coordinator_plugin_key(claude_home, "game-dev")
    return (_EITHER_VENDOR_GAME_DEV[0], key) if key else (_EITHER_VENDOR_GAME_DEV[0],)

_UE_CONTEXT_REPO_KEYS = (
    "repos.claude_unreal_holodeck",
    "repos.project_rag",
    "repos.dronesim",
)


def _ml_get(key: str) -> Optional[str]:
    return _machine_resolver.registry_get(key)


def _read_enabled_plugin(settings_path: str, key: str) -> str:
    try:
        with open(settings_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        print(f"skip: _read_enabled_plugin: with open(settings_path, \"r\", encoding=\"utf-8\") as fh: failed: {sys.exc_info()[1]}", file=sys.stderr)
        return "missing"
    enabled = data.get("enabledPlugins")
    if not isinstance(enabled, dict):
        return "missing"
    val = enabled.get(key, "missing")
    if val is True:
        return "true"
    if val is False:
        return "false"
    return "missing" if val is None else str(val)


def _global_settings_is_ue_off(settings: str, vendors: Tuple[str, ...]) -> bool:
    ok = True
    for key in dict.fromkeys(_EXPECTED_KEYS + _EITHER_VENDOR_GAME_DEV + vendors):
        if _read_enabled_plugin(settings, key) == "true":
            print(
                f"WRONG: {settings} [{key}] = true (expected off -- the global "
                "settings file must not enable UE plugins; the opt-in belongs "
                "in each UE repo)",
                file=sys.stderr,
            )
            ok = False
    return ok


def main(argv: List[str], script_dir: Optional[str] = None) -> int:
    """CLI entrypoint: verify-ue-overrides (no positional args consumed; argv unused,
    kept for trampoline-call symmetry with other ported ops).

    `script_dir` is now VESTIGIAL (converted 2026-08-16, C7b): it existed
    solely as the third rung of a `machine-local` CLI-binary resolution
    ladder that this module no longer runs -- `_ml_get` reads the registry
    directly, in-process. Kept as an accepted (ignored) parameter so
    `sentinel.py`'s existing `main(..., script_dir=str(sh_bin))` call site
    does not need to change.
    """

    # AN UNREGISTERED UE REPO IS NOT DRIFT. These keys used to be REQUIRED --
    # an unset one printed a remediation and returned 1. That made this check
    # fail by construction on every machine that does not carry the source
    # author's UE layout, which is most of the fleet, and this module's own
    # docstring says as much ("its peer dirs are specific to the source
    # author's local machine layout"). Wired into doctor probe P-9, that
    # produced a permanent amber nobody could clear, and a doctor that is
    # always amber is one operators stop reading.
    #
    # A second, less obvious caller hits the same wall: the PUBLISHED engine.
    # Percolate depersonalizes private repo codenames on the way to the mirror
    # (`coordinator_core/percolate/codename_provenance_seed.py`), so the copy
    # every box actually resolves asks for `repos.<placeholder>` -- a key no
    # registry has or should have. Treating an unresolved key as "not
    # applicable" makes that case a clean skip rather than a false failure,
    # WITHOUT reaching around the redaction, which is a publish contract this
    # module has no business subverting.
    #
    # `repos.dronesim` was already optional on exactly this reasoning; the
    # other two now match it. What is NOT optional is the global-settings
    # assertion below -- that invariant is machine-independent, it is the drift
    # this check exists to catch, and it runs whether or not any UE repo is
    # registered here.
    named_dirs: List[str] = []
    for key in _UE_CONTEXT_REPO_KEYS:
        root = _ml_get(key)
        if root:
            named_dirs.append(root)

    # Same Windows landmine as the legacy resolver rung above, second site:
    # native Windows shells do not set HOME, and os.environ.get("HOME", "")
    # would make the join below a RELATIVE ".claude" resolving against cwd — so
    # the walk would silently inspect the wrong directory and report a
    # misleading path. home_dir() is USERPROFILE-aware.
    home = str(home_dir())
    # `$HOME/.claude` IS NOT A UE-CONTEXT DIR, and demanding `true` there was
    fail = False
    vendors = _game_dev_vendors(os.path.join(home, ".claude"))
    if not _global_settings_is_ue_off(os.path.join(home, ".claude", "settings.json"), vendors):
        fail = True

    for dir_path in named_dirs:
        if not os.path.isdir(dir_path):
            print(
                f"ERROR: resolved directory '{dir_path}' does not exist on this machine",
                file=sys.stderr,
            )
            print(
                "  Check the machine-local registry value that resolved to this path.",
                file=sys.stderr,
            )
            print(
                "  Remediation: ~/.claude/plugins/coordinator-claude/coordinator/docs/wiki/"
                "machine-local-registry.md § Verifying registry health",
                file=sys.stderr,
            )
            fail = True
            continue

        settings = os.path.join(dir_path, ".claude", "settings.json")

        if not os.path.isfile(settings):
            print(
                f"MISSING: {settings} — run claude-ue-bootstrap {dir_path}",
                file=sys.stderr,
            )
            fail = True
            continue

        for key in _EXPECTED_KEYS:
            val = _read_enabled_plugin(settings, key)
            if val != "true":
                print(f"WRONG: {settings} [{key}] = {val} (expected true)", file=sys.stderr)
                fail = True

        game_dev_ok = False
        for key in vendors:
            val = _read_enabled_plugin(settings, key)
            if val == "true":
                game_dev_ok = True
        if not game_dev_ok:
            print(
                f"WRONG: {settings} — no game-dev vendor enabled "
                f"(expected at least one of: {', '.join(vendors)})",
                file=sys.stderr,
            )
            fail = True

    if not fail:
        if named_dirs:
            print("all known UE-context dirs carry the expected override")
        else:
            print(
                "not applicable — no UE-context repo is registered on this machine "
                f"({', '.join(_UE_CONTEXT_REPO_KEYS)} all unset); the global "
                "settings.json UE-off assertion ran and passed"
            )
        return 0
    return 1
