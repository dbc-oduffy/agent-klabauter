"""
coordinator_core.ops.fleet._memo_resolver — shared receiver-registry resolver.

Purpose: ONE canonical machine-local-registry → receiver-inbox resolution surface,
factored out of `memo_send.py` (DoE-ratified 2026-07-05 Q1 resolver, already-shipped)
so every memo verb — `memo.send` (memo_send.py), `memo.list` (C2), `memo.draft`/
`memo.compose` (C5) — consumes this ONE implementation rather than forking a second
registry-resolution layer. Landed by C3 of
docs/plans/2026-07-21-memo-tool-rebuild-full-ownership.md (the full-ownership move
ratified by the DR-210 Amendment 2026-07-21, Option A).

Spec backlink:
    docs/decisions/DR-210-agent-klabauter-native-tooling-ownership-strangler.md § Amendment
    2026-07-21 ("the shared registry-resolution mechanics ... factored out of
    memo_send.py and hardened to fail-loud-only").
    docs/plans/2026-07-21-memo-tool-rebuild-full-ownership.md § C3, AC3.
    Parity source (resolution rules only, not the fallback this hardens away):
    DoE coordinator/bin/cross-repo-memo.py receiver-resolution section.

Negative-spec:
  - Does NOT fall back to a sender-parent-folder scan (or ANY directory scan) on
    registry-read failure or on receiver-not-found, in any form — no opt-in flag,
    no environment-variable gate, no default-on-first-run convenience path. This is
    precisely the uncommanded-write safety edge (footgun #3, example-retrieval-repo-em hit it
    live 2026-07-17) this module exists to remove. A future change proposing ANY
    scan-based fallback here is reintroducing that footgun, not fixing a gap.
  - `read_registry_repos()` distinguishes "registry not configured" (no
    registry.toml/registry.local.toml present at all — legitimate, returns `{}`)
    from "registry configured but unreadable" (a present file fails to parse, or
    tomllib is unavailable — a genuine environment/data defect) by RAISING
    `RegistryReadError` in the latter case. The pre-C3 memo_send.py implementation
    silently degraded both cases to `{}`, which could make a corrupt registry file
    look identical to "receiver not registered" to a caller — this is the fail-loud
    hardening AC3 asks for.
  - `resolve_receiver_inbox()` raises `AmbiguousReceiverError` when a central
    receiver id (identity.centralReceiverIds) fans in to MORE THAN ONE distinct
    registered repos.* key across the manifest's central-id set. The pre-C3
    implementation picked the first match found while iterating an unordered
    `set`, which was non-deterministic under genuine multi-registration
    misconfiguration; this replaces silent-arbitrary-pick with fail-loud.
  - Does NOT import DoE's `coordinator_registry` Python loader (DR-210 §1
    negative-spec, reaffirmed) — direct `registry.toml`/`registry.local.toml`
    read via stdlib `tomllib` remains the sanctioned surface.
  - Does NOT hardcode any alias, central-receiver id, or registry key literal —
    all come from the DoE-ratified manifest (`coordinator-registry.manifest.json`)
    or from the pure convention-mapping rule.

Public API
----------
Exceptions (all importable from this module):
  - `RegistryReadError(Exception)` — raised by `read_registry_repos()` when a
    present registry file cannot be parsed, or when `tomllib` is unavailable.
    NEVER raised for "no registry file present" (that is `{}`, not an error).
    `.reason: str` holds the human-readable cause.
  - `AmbiguousReceiverError(Exception)` — RAISED by `resolve_receiver_inbox()` when
    a central receiver id resolves to more than one distinct registered repos.*
    key. `.receiver_em_id: str`, `.candidate_keys: tuple[str, ...]` (sorted).

Functions:
  - `registry_home() -> Path`
        The machine-local registry directory (`<settings-home>/machine-local`).
        Never raises.
  - `read_doe_identity() -> dict`
        The DoE registry manifest's `identity` object — THE one manifest read
        in this module, resolving the content root through
        `coordinator_core.content_root.read_content_root()` (registry
        `repos.content_root`, then the pointer files under settings-home and
        `${CLAUDE_HOME:-$HOME}/.claude`, with the legacy-name read-through).
        Graceful degradation: `{}` on any resolution/read/parse failure.
        Never raises.
  - `read_receiver_aliases() -> dict[str, str]`
        `{shortname: registryKey}` from the DoE manifest's `identity.repoAliases`.
        Graceful degradation: returns `{}` if the manifest does not resolve.
        Never raises.
  - `read_central_receiver_ids() -> set[str]`
        Lowercased `identity.centralReceiverIds` from the DoE manifest (via
        `read_doe_identity()`). Graceful degradation: returns `set()` on any
        read/parse failure. Never raises.
  - `read_redirect_aliases() -> set[str]`
        Lowercased, stripped `identity.redirectAliases` from the DoE manifest —
        the set of receiver ids that redirect to *self* (e.g. `.claude-em`,
        `coordinator-claude`, all redirecting to `centralReceiverIds[0]` —
        `coordinator-content-repo-em` today). Graceful
        degradation: returns `set()` if the manifest does not resolve, is
        unparseable, or the field is absent from a given manifest.
        Never raises. Consumed by `memo.check_addressee`'s redirect-MATCH path
        (defect-1); this module never hardcodes the alias literals themselves —
        DoE promoted `identity.redirectAliases` into the manifest 2026-07-21.
  - `read_registry_repos() -> dict[str, str]`
        `{repos.<key>: <abs-path-string>}` merged from `registry.toml` (baseline)
        + `registry.local.toml` (local overrides win). Returns `{}` when NEITHER
        file is present (legitimate "nothing configured" state — not an error).
        Raises `RegistryReadError` when a present file exists but fails to parse,
        or when `tomllib` is unavailable (Python <3.11). NO folder-scan fallback
        in either branch.
  - `convention_repo_key(receiver_em_id: str) -> str`
        Pure convention mapping: strip trailing `-em`, dashes→underscores, prefix
        `repos.`. Example: `'example-retrieval-repo-em' -> 'repos.project_rag'`. Never raises.
  - `receiver_em_to_repo_key(receiver_em_id: str) -> str`
        Manifest-alias lookup, else `convention_repo_key()` fallback. NON-central
        resolution path only (see `resolve_receiver_inbox` for central fan-in).
        Never raises (aliases/manifest reads degrade gracefully per above).
  - `same_repo_path(a: Path, b: Path) -> bool`
        Cross-platform path-equality check (samefile, normcase+realpath fallback).
        THE ONE path-equality helper in this module — never raises.
  - `resolve_self_em_id(self_root: Path) -> str`
        Path-based self-identity resolution (the agent-klabauter-side `em_id_for_root`
        port) — registered-repo match, else the unregistered-repo `basename +
        '-em'` convention. Best-effort/display-only; never raises.
  - `read_publish_mirror_owners() -> dict[str, str]`
        `{alias: owner_em_id}` merged from `registry.toml` (baseline) + `registry.local.toml`
        (local overrides win) `[publish.mirrors.<key>]` nested tables. Alias set per mirror
        key: the mechanically-derived pair (`<hyphenated-key>`, `<hyphenated-key>-em`) plus
        any explicit `<key>.aliases` list entries — mirrors the DoE cross-repo-memo CLI's
        `_derive_mirror_alias_set` (bin/cross-repo-memo). A mirror key with no `.owner`
        contributes no aliases (an incomplete/malformed mirror table is silently excluded,
        not fail-loud — see negative-spec). Returns `{}` when neither registry file is
        present, or on genuine parse failure of a present file (graceful degradation —
        publish-target detection is an advisory safety layer over `resolve_receiver_inbox`'s
        authoritative resolution, not itself the fail-loud registry surface). Never raises.
  - `read_publish_mirrors() -> dict[str, dict]`
        `{mirror_key: {"owner", "path", "aliases"}}` — sibling of
        `read_publish_mirror_owners()` returning the FULL per-mirror record (not just the
        alias->owner flattening) for callers needing display fields beyond ownership
        routing. Same merge (`registry.toml` + `registry.local.toml`,
        `[publish.mirrors.<key>]` nested tables) as `read_publish_mirror_owners()` — single
        TOML-merge authority, two projections. Never raises.
  - `canonical_receiver_id(receiver_em_id: str) -> str`
        Canonicalize a receiver identity to the ONE central id that actually
        has a registered `repos.*` entry on this machine, when `receiver_em_id`
        is a central id (`identity.centralReceiverIds`) or a redirect alias
        (`identity.redirectAliases`) — both fan in to the same registered
        central repo, so both canonicalize to the SAME id (today, that's
        `coordinator-content-repo-em` -> the doctrine repo's registry key, never hardcoded — derived by
        the same fan-in scan `resolve_receiver_inbox` uses). For any other
        receiver id, returns the input stripped/lowercased, unchanged
        otherwise — this is the addressee-gate normalization: a memo's
        stamped `to:` should be verifiable-by-inspection as ONE name per
        seat, not whichever of several aliases the sender happened to type.
        Graceful degradation: when the manifest/sentinel is absent (both
        `read_central_receiver_ids()` and `read_redirect_aliases()` degrade
        to `set()`), `receiver_em_id` matches neither set and this is a
        pure passthrough — never a crash, never a wrong rewrite.
        Raises `RegistryReadError`/`AmbiguousReceiverError` under the exact
        same conditions `resolve_receiver_inbox` does (shared fan-in logic).
  - `resolve_receiver_inbox(receiver_em_id: str) -> tuple[Optional[Path], Optional[Path], dict[str, str]]`
        A Group EM id (`group_em.gem_home.RECEIVER_IDS`) or a path inside the G-EM home
        resolves to the home's own inbox, `<home>/state/cross-repo/inbox`. `resolve_self_em_id`
        signs the home as `gem_home.SENDER_ID`.
        Resolve a receiver EM identity to `(inbox_dir, receiver_repo_path,
        all_repos)`:
          - `inbox_dir`: `<receiver_repo_path>/cross-repo/inbox` when resolved,
            else `None`.
          - `receiver_repo_path`: the registered repo root `Path` when resolved,
            else `None`. (Callers should use this directly rather than deriving
            it via `inbox_dir.parent.parent`.)
          - `all_repos`: the full `repos.*` dict — always populated (even on a
            zero-match `to`) for containment-check allowed-set construction.
        Resolution order: exact-normalized-name match only (case-insensitive
        strip+lower on central ids; verbatim shortname/convention mapping on
        non-central ids) — no fuzzy/near match here (that is C4's separate
        "did you mean?" layer, built ON TOP of a `None` result from this
        function, not inside it).
        Zero-match (receiver identity does not resolve to any registered
        `repos.*` key) returns `(None, None, all_repos)` — NOT an exception —
        preserving the existing call-site contract in `memo_send.py` (which
        turns the `None` into its own structured `build_setup_error_result`
        envelope; still fail-loud end-to-end, just via a return-value check
        rather than a raised exception at this layer).
        Raises `RegistryReadError` (propagated from `read_registry_repos()`) on
        genuine registry-read failure — callers MUST catch this and turn it into
        a fail-loud error envelope; they MUST NOT catch-and-fall-back to a scan.
        Raises `AmbiguousReceiverError` when a central receiver id fans in to more
        than one distinct registered repos.* key (see negative-spec above).
"""

from __future__ import annotations
import sys

import configparser
import difflib
import json
import logging
import os
from pathlib import Path
from typing import Optional, Tuple

from coordinator_core._settings_home import (
    machine_local_dir,
    normalize_native_path,
)
from coordinator_core.data_root import content_root_for
from coordinator_core.content_root import read_content_root
from coordinator_core.group_em import gem_home
from coordinator_core.machine_resolver import (
    canonical_repo_key_for_root,
    external_workspace_containing,
)
from coordinator_core.memo_corpus import receiver_inbox_root

_LOG = logging.getLogger(__name__)


class RegistryReadError(Exception):

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class ExternalWorkspaceReceiverError(RegistryReadError):
    """A receiver whose repo root is inside a registered external workspace.

    Subclasses RegistryReadError so every caller that already fails loud on a
    registry defect refuses this the same way.
    """

    def __init__(self, receiver: str, workspace_key: str) -> None:
        self.receiver = receiver
        self.workspace_key = workspace_key
        super().__init__(
            f"memo: {receiver!r} resolves into external workspace "
            f"{workspace_key!r}, which is not a repo and has no inbox.\n"
            f"  Send to a registered repo's EM instead."
        )


class NonGitReceiverError(RegistryReadError):
    """A registered receiver root that is missing or carries no `.git` entry.

    Subclasses RegistryReadError so every caller that already fails loud on a
    registry defect refuses this the same way.
    """

    def __init__(self, receiver: str, repo_key: Optional[str], path: Path) -> None:
        self.receiver = receiver
        self.repo_key = repo_key
        self.path = path
        super().__init__(
            f"{receiver!r} resolves to {path}, which is not a git checkout "
            f"(no .git entry); no inbox written.\n"
            f"  Re-register the live checkout: machine-local set "
            f"{repo_key or 'repos.<name>'} <abs-path-to-repo>."
        )


class AmbiguousReceiverError(Exception):

    def __init__(self, receiver_em_id: str, candidate_keys) -> None:
        self.receiver_em_id = receiver_em_id
        self.candidate_keys = tuple(sorted(candidate_keys))
        super().__init__(
            f"receiver {receiver_em_id!r} is ambiguous: central-id fan-in "
            f"matched {len(self.candidate_keys)} distinct registered repos.* "
            f"keys {self.candidate_keys} — register only one, or fix the "
            f"machine-local registry/manifest disagreement."
        )


_MACHINE_LOCAL_IMPL_ENV = "MACHINE_LOCAL_IMPL"


def registry_home() -> Path:
    """Return the machine-local registry directory.

    Resolves `<settings-home>/machine-local` via the C1 bootstrap-safe primitive
    (site 9, the Director of Engineering eng-director review finding #1 audit-gap) — NOT the doomed
    `~/.claude/machine-local` symlink read. `machine_local_dir()` honours
    CLAUDE_HOME/COORDINATOR_SETTINGS_HOME internally for test isolation.

    Also honours `MACHINE_LOCAL_IMPL` (the same test-isolation override ~8
    sibling `coordinator_core/ops/*.py` modules already honour via their own
    `_machine_local_impl()` helper — e.g. `queue_append.py`,
    `deliverable_rollup.py`) so a test fixture that stands up a synthetic
    settings-home for those ops also redirects this module's DIRECT tomllib
    reads to the same synthetic tree, with the ONE documented override. This
    module never shells out to `_machine_local.py` (DR-210 negative-spec:
    direct `registry.toml`/`registry.local.toml` reads via stdlib `tomllib`
    remain the sanctioned surface here) — so `MACHINE_LOCAL_IMPL` cannot be
    honoured by spawning the overridden script the way the subprocess-based
    sibling ops do. Instead it is honoured by mirroring the REAL install's
    directory convention: `<settings-home>/bin/_machine_local.py` sits
    alongside `<settings-home>/machine-local/` (the same settings-home root
    `_machine_local_impl()`'s own default and `machine_local_dir()`'s own
    default both resolve against) — so when the override points at
    `<X>/bin/_machine_local.py`, the registry directory is derived as
    `<X>/machine-local`, the sibling the real layout would put there. Prior to
    this fix, `_enumerate_publish_mirrors()`/`_enumerate_candidates()` (both
    routed through this function) never saw a test's `MACHINE_LOCAL_IMPL`
    fixture at all, so mirror/receiver rows never rendered under a mocked
    machine-local (cross-repo/inbox/2026-07-21-claude-central-em-correction-
    no-live-detector-for-double-list-plus-machine-local-impl-gap.md).

    The override is honoured ONLY when it conforms to that convention — i.e. the
    impl script actually sits in a `bin/` directory, so `<X>/bin/_machine_local.py`
    yields the sibling `<X>/machine-local`. An override pointing anywhere else
    (a bare `<tmpdir>/_mock_machine_local.py`, as several sibling fixtures use to
    redirect the SPAWN target only) carries no settings-home information: deriving
    `parent.parent` from it climbs one level too high and silently resolves the
    registry to an unrelated directory, which reads as "receiver not registered".
    In that case the settings-home resolution (`machine_local_dir()`, honouring
    CLAUDE_HOME/COORDINATOR_SETTINGS_HOME) is authoritative.

    Spec backlink: pln-repoint-coordinator-core-claud-56d805 § C2 (site 9)
    """
    override = os.environ.get(_MACHINE_LOCAL_IMPL_ENV)
    if override:
        impl_path = Path(override).resolve()
        if impl_path.parent.name == "bin":
            return impl_path.parent.parent / "machine-local"
    return machine_local_dir()


def read_doe_identity() -> dict:
    """Return the DoE registry manifest's `identity` object, or `{}`.

    THE ONE DoE-manifest read in this module — `read_receiver_aliases()`,
    `read_central_receiver_ids()` and `read_redirect_aliases()` are three
    projections over it, not three independent sentinel readers.

    Content-root resolution delegates to `coordinator_core.content_root.
    read_content_root()`, the repo's canonical ladder:
        1. registry `repos.content_root`                       (canonical anchor)
        2. <settings-home>/machine-local/.coordinator-content-root (durable file mirror)
        3. ${CLAUDE_HOME:-$HOME}/.claude/.coordinator-content-root (fallback)
    A reader that implements only rung 3 reports "content root not registered
    on this machine" from `--list-receivers` on a machine where delivery to
    that receiver worked: `is_central` is False for every candidate because the
    central-id set is empty.

    Graceful degradation: returns {} if no content root resolves, or the manifest
    is absent/unreadable/unparseable. Intentionally NOT fail-loud (unlike
    read_registry_repos) — the manifest is an ergonomic convenience layer, not
    the load-bearing repos.* registry itself. Never raises.
    """
    try:
        # The full ladder, per this function's own docstring. A bare
        # pointer-file read here would skip the registry rung and disable
        # manifest-backed resolution on a machine where the registry names the root.
        raw_root = read_content_root()
        if not raw_root.strip():
            _LOG.warning(
                "_memo_resolver: no content root resolved (registry repos.content_root "
                "and the content-root pointer files all came back empty) — "
                "manifest-backed receiver identity resolution disabled",
            )
            return {}
        resolved_root = normalize_native_path(raw_root.strip())
        content_root = content_root_for(resolved_root)
        if content_root is None:
            _LOG.warning(
                "_memo_resolver: no coordinator content root under %s (neither a "
                "coordinator/ directory nor a flat .claude-plugin/plugin.json) — "
                "manifest-backed receiver identity resolution disabled",
                resolved_root,
            )
            return {}
        manifest_path = content_root / "schemas" / "coordinator-registry.manifest.json"
        if not manifest_path.exists():
            _LOG.warning(
                "_memo_resolver: coordinator-registry.manifest.json absent at %s "
                "— manifest-backed receiver identity resolution disabled",
                manifest_path,
            )
            return {}
        with open(manifest_path, encoding="utf-8") as f:
            manifest = json.load(f)
        identity = manifest.get("identity", {})
        return identity if isinstance(identity, dict) else {}
    except Exception as exc:
        _LOG.warning(
            "_memo_resolver: failed to read the DoE registry manifest: %s", exc
        )
        return {}


def read_receiver_aliases() -> dict[str, str]:
    try:
        aliases: dict[str, str] = {}
        for entry in read_doe_identity().get("repoAliases", []):
            shortname = entry.get("shortname")
            registry_key = entry.get("registryKey")
            if shortname and registry_key:
                aliases[shortname] = registry_key
        return aliases
    except Exception as exc:
        _LOG.warning(
            "_memo_resolver: failed to read receiver aliases from DoE manifest: %s", exc
        )
        return {}


def _read_identity_id_set(key: str, what: str) -> set[str]:
    """Lowercased, stripped string entries of `identity.<key>`; `set()` on any read failure."""
    try:
        ids: set[str] = set()
        for entry in read_doe_identity().get(key, []):
            if isinstance(entry, str) and entry.strip():
                ids.add(entry.strip().lower())
        return ids
    except Exception as exc:
        _LOG.warning("_memo_resolver: failed to read %s from DoE manifest: %s", what, exc)
        return set()


def read_central_receiver_ids() -> set[str]:
    return _read_identity_id_set("centralReceiverIds", "central receiver ids")


def read_group_em_receiver_ids() -> set[str]:
    """Lowercased `identity.groupEmReceiverIds` from the DoE manifest; `set()` when absent."""
    return _read_identity_id_set("groupEmReceiverIds", "group-em receiver ids")


def read_redirect_aliases() -> set[str]:
    try:
        redirect_aliases: set[str] = set()
        for entry in read_doe_identity().get("redirectAliases", []):
            if isinstance(entry, str) and entry.strip():
                redirect_aliases.add(entry.strip().lower())
        return redirect_aliases
    except Exception as exc:
        _LOG.warning(
            "_memo_resolver: failed to read redirect aliases from DoE manifest: %s", exc
        )
        return set()


def read_retired_central_receiver_ids() -> dict[str, str]:
    try:
        retired: dict[str, str] = {}
        raw = read_doe_identity().get("retiredCentralReceiverIds", {})
        if not isinstance(raw, dict):
            return {}
        for dead, successor in raw.items():
            if (
                isinstance(dead, str)
                and isinstance(successor, str)
                and dead.strip()
                and successor.strip()
            ):
                retired[dead.strip().lower()] = successor.strip().lower()
        return retired
    except Exception as exc:
        _LOG.warning(
            "_memo_resolver: failed to read retired central receiver ids from "
            "DoE manifest: %s",
            exc,
        )
        return {}


def read_registry_repos() -> dict[str, str]:
    try:
        import tomllib
    except ImportError as exc:
        raise RegistryReadError(
            f"tomllib unavailable — requires Python 3.11+: {exc}"
        ) from exc

    reg_dir = registry_home()
    merged: dict[str, str] = {}
    for fname in ("registry.toml", "registry.local.toml"):
        path = reg_dir / fname
        if not path.exists():
            continue
        try:
            with open(path, "rb") as f:
                data = tomllib.load(f)
        except Exception as exc:
            raise RegistryReadError(
                f"could not parse registry file {path}: {exc}"
            ) from exc
        for key, val in data.items():
            if key.startswith("repos.") and isinstance(val, str) and val:
                merged[key] = val
        nested = data.get("repos")
        if isinstance(nested, dict):
            for sub, val in nested.items():
                if isinstance(val, str) and val:
                    merged[f"repos.{sub}"] = val
    return merged


# ---------------------------------------------------------------------------
# Publish-target mirror ownership — shared classification seam (C5 addition)
#
# Publish-target mirrors (OSS distribution destinations, e.g. `coordinator-claude`,
# `deep-research-claude`) are NOT EM working trees — they are outward `publish.sh`
# destinations. A memo addressed `to` a mirror is invisible to any EM and gets
# clobbered on the next publish run (mirrors DoE cross-repo-memo's
# `_is_publish_target_em` / `_get_publish_target_owners` guard, C4 2026-06-30).
# Mirrors live in the SAME `registry.toml`/`registry.local.toml` files
# `read_registry_repos()` reads, under a DISTINCT `[publish.mirrors.<key>]`
# namespace (never `repos.*` — mirrors were removed from `repos.*` by the
# 2026-06-30 registry-publish-vs-working-targets migration).
#
# Spec backlink: pln-memo-tool-rebuild-agent-klabauter-owns--bd5745 § C5 (AC5)
#                 Parity source: DoE coordinator/bin/cross-repo-memo.py
#                 `_get_publish_target_owners` / `_derive_mirror_alias_set`.
# ---------------------------------------------------------------------------

def _read_merged_publish_mirrors() -> dict[str, dict]:
    try:
        import tomllib
    except ImportError:
        print(f"skip: _read_merged_publish_mirrors: import tomllib  # stdlib Python 3.11+ failed: {sys.exc_info()[1]}", file=sys.stderr)
        return {}

    _FLAT_FIELDS = ("owner", "path", "aliases")
    _FLAT_PREFIX = "publish.mirrors."

    reg_dir = registry_home()
    merged_mirrors: dict[str, dict] = {}
    for fname in ("registry.toml", "registry.local.toml"):
        path = reg_dir / fname
        if not path.exists():
            continue
        try:
            with open(path, "rb") as f:
                data = tomllib.load(f)
        except Exception as exc:
            _LOG.warning(
                "_memo_resolver: failed to parse %s while reading publish mirrors: %s",
                path, exc,
            )
            continue

        mirrors = data.get("publish", {})
        mirrors = mirrors.get("mirrors", {}) if isinstance(mirrors, dict) else {}
        if isinstance(mirrors, dict):
            for mirror_key, entry in mirrors.items():
                if not isinstance(entry, dict):
                    continue
                merged_mirrors.setdefault(mirror_key, {}).update(entry)

        for raw_key, val in data.items():
            if not isinstance(raw_key, str) or not raw_key.startswith(_FLAT_PREFIX):
                continue
            remainder = raw_key[len(_FLAT_PREFIX):]
            for field in _FLAT_FIELDS:
                suffix = f".{field}"
                if remainder.endswith(suffix):
                    mirror_key = remainder[: -len(suffix)]
                    if not mirror_key or "." in mirror_key:
                        continue
                    if field == "aliases" and isinstance(val, str):
                        val = [a.strip() for a in val.splitlines() if a.strip()]
                    merged_mirrors.setdefault(mirror_key, {})[field] = val
                    break
    return merged_mirrors


def read_publish_mirror_owners() -> dict[str, str]:
    merged_mirrors = _read_merged_publish_mirrors()
    owners: dict[str, str] = {}
    for mirror_key, entry in merged_mirrors.items():
        owner = entry.get("owner")
        path = entry.get("path")
        if (not owner or not isinstance(owner, str)) and not (
            path and isinstance(path, str)
        ):
            continue
        if not owner or not isinstance(owner, str):
            owner = (
                f"<owner unset — run: machine-local set "
                f"publish.mirrors.{mirror_key}.owner <em-id>>"
            )
        hyphenated = mirror_key.replace("_", "-").lower()
        aliases = {hyphenated, f"{hyphenated}-em"}
        extra_aliases = entry.get("aliases")
        if isinstance(extra_aliases, list):
            for alias in extra_aliases:
                if isinstance(alias, str) and alias.strip():
                    aliases.add(alias.strip().lower())
        for alias in aliases:
            owners[alias] = owner
    return owners


def _path_is_within(candidate: Path, root: Path) -> bool:
    """True if ``candidate`` resolves to ``root`` itself or a path NESTED inside it.

    2026-08-07 nested-subdirectory hardening: `publish_mirror_path_match()`
    previously used `same_repo_path()` alone, which is exact-path-equality
    only — a `repos.<key>` receiver registered at a path INSIDE a declared
    mirror root (rather than equal to it) compared unequal to the mirror
    root and the cross-check silently passed, the original incident shape
    one path segment removed. This adds containment as a second layer.

    Compares RESOLVED path parts (`Path.resolve().parts`), never raw
    strings — a bare `str.startswith`/`in` check would wrongly match a
    sibling directory whose name merely shares a prefix (e.g.
    `/dev/agent-klabauter-notes` vs `/dev/agent-klabauter`, where the
    former is NOT inside the latter). Comparing tuples of path parts avoids
    that false positive because `("dev", "agent-klabauter-notes")` is not
    a superset-prefix of `("dev", "agent-klabauter")`. `.resolve()` is
    used unconditionally (not `same_repo_path`'s samefile-first strategy)
    because containment is a structural relationship between two paths,
    not an existence-sensitive identity check — both paths may be
    not-yet-cloned registry entries, and resolution still normalizes
    separators/case/`..`/symlinks consistently for a pure parts comparison.
    Never raises — any resolution failure returns False (fail-safe: no
    false containment claim on a malformed path).
    """
    try:
        candidate_parts = os.path.normcase(str(candidate.resolve())).split(os.sep)
        root_parts = os.path.normcase(str(root.resolve())).split(os.sep)
    except Exception:
        return False
    candidate_parts = [p for p in candidate_parts if p != ""] or candidate_parts
    root_parts = [p for p in root_parts if p != ""] or root_parts
    if len(root_parts) > len(candidate_parts):
        return False
    return candidate_parts[: len(root_parts)] == root_parts


def publish_mirror_path_match(candidate: Path) -> Optional[str]:
    """Return the mirror key whose declared ``.path`` matches ``candidate``, or None.

    2026-08-07 incident fix: a repo can be double-registered — as an ordinary
    ``repos.<key>`` receiver AND (separately, sometimes incompletely) as a
    ``publish.mirrors.<key>`` entry. `read_publish_mirror_owners()` only
    recognises a mirror once its `.owner` sentinel is set, so a mirror
    declared with `.path` alone (or a `repos.*` entry that happens to point
    at a path some `publish.mirrors.*` table also names) was invisible to
    every owner-gated publish-target check — `resolve_receiver_inbox()`
    happily resolved the receiver via `repos.*` and a memo landed in a
    published OSS mirror's `cross-repo/inbox/` uncaught
    (`agent-klabauter`, 2026-08-07: `repos.agent_klabauter` was registered
    as an ordinary receiver while `publish.mirrors.agent_klabauter.owner`
    was never set — only `.path` was).

    This check is deliberately PATH-based and OWNER-INDEPENDENT — it fires
    on `.path` alone, the one field a mirror declaration cannot omit and
    still be useful (an ownerless mirror is still a publish destination; a
    pathless one guards nothing). Callers needing the owner-attribution
    for a rejection message should follow up with
    `read_publish_mirrors()[key]["owner"]` (may be `None`).

    Uses `same_repo_path()` (samefile, else normcase+realpath fallback) —
    the one path-equality helper this module already standardises on, so a
    ``repos.*`` value and a mirror ``.path`` value written with
    different casing/separators/trailing-slash still compare equal.

    Second layer (2026-08-07 nested-subdirectory hardening): when a
    mirror's declared `.path` does not exact-match `candidate`, also checks
    `_path_is_within(candidate, mirror_root)` — a receiver registered at a
    path NESTED inside a declared mirror clone (not the mirror root itself)
    still resolves to this mirror key. See `_path_is_within()` for why this
    is a parts-comparison, not a string-prefix check (avoids the
    `agent-klabauter` vs `agent-klabauter-notes` sibling-prefix false
    positive).

    Returns the FIRST matching mirror key (deterministic: `dict` insertion
    order from `_read_merged_publish_mirrors()`, itself deterministic per
    TOML-file read order), or `None` if no mirror declares this path, or on
    any read/parse failure (graceful degradation — never raises).
    """
    try:
        mirrors = read_publish_mirrors()
    except Exception:
        return None
    for mirror_key, entry in mirrors.items():
        path = entry.get("path") if isinstance(entry, dict) else None
        if not path or not isinstance(path, str):
            continue
        try:
            mirror_root = Path(path)
            if same_repo_path(candidate, mirror_root) or _path_is_within(
                candidate, mirror_root
            ):
                return mirror_key
        except Exception:
            continue
    return None


def read_publish_mirrors() -> dict[str, dict]:
    """Return {mirror_key: {"owner", "path", "aliases"}} for every declared mirror.

    Sibling of `read_publish_mirror_owners()` returning the FULL per-mirror
    record (not just the alias->owner flattening) for callers that need display
    fields — path, explicit aliases — beyond ownership routing. Consumer:
    `memo.list`'s enumeration-mode candidate listing
    (`_enumerate_publish_mirrors` in `coordinator_core/ops/fleet/memo_list.py`,
    Finding 2 of the 2026-07-21 memo-tool-rebuild review — `memo.list` must not
    re-implement its own TOML merge; this is the single authority both readers
    share). Shares the SAME merge (`_read_merged_publish_mirrors`) as
    `read_publish_mirror_owners()` — single TOML-merge authority, two
    projections.

    Unlike `read_publish_mirror_owners()`, a mirror key with no `.owner` IS
    still included here (`owner: None`) — a display/enumeration listing wants
    to surface an incomplete/malformed mirror table to a human, whereas the
    routing reader correctly excludes ownerless entries (nothing to route to).

    `aliases` here is only the EXPLICIT `<key>.aliases` TOML list (lowercased/
    stripped, sorted) — the mechanically-derived `<hyphenated-key>`/
    `<hyphenated-key>-em` pair is NOT included (that derivation is the
    caller's job, same division of labor `read_publish_mirror_owners()` uses
    internally, just not pre-merged into the return value here since a
    display caller may want to distinguish "explicit" from "derived" aliases).

    Graceful degradation: returns `{}` on any read/parse failure of either
    registry file, or when neither is present. Never raises.
    """
    merged_mirrors = _read_merged_publish_mirrors()
    result: dict[str, dict] = {}
    for mirror_key, entry in merged_mirrors.items():
        owner = entry.get("owner")
        owner = owner if isinstance(owner, str) and owner else None
        path = entry.get("path")
        path = path if isinstance(path, str) and path else None
        aliases_raw = entry.get("aliases")
        aliases = sorted({
            a.strip().lower() for a in aliases_raw if isinstance(a, str) and a.strip()
        }) if isinstance(aliases_raw, list) else []
        result[mirror_key] = {"owner": owner, "path": path, "aliases": aliases}
    return result


def convention_repo_key(receiver_em_id: str) -> str:
    shortname = receiver_em_id[:-3] if receiver_em_id.endswith("-em") else receiver_em_id
    return "repos." + shortname.replace("-", "_")


def receiver_em_to_repo_key(receiver_em_id: str) -> str:
    shortname = receiver_em_id[:-3] if receiver_em_id.endswith("-em") else receiver_em_id

    aliases = read_receiver_aliases()
    if shortname in aliases:
        return "repos." + aliases[shortname]

    return convention_repo_key(receiver_em_id)


def _central_fan_in_matches(
    central_ids: set[str], all_repos: dict[str, str]
) -> dict[str, str]:
    """Shared central-id fan-in scan: which registered repos.* key(s) does the
    manifest's centralReceiverIds set resolve to?

    Factored out of `resolve_receiver_inbox` so `canonical_receiver_id` reuses
    the IDENTICAL derivation rather than a second copy that could silently
    diverge (both must agree on which id is "the" canonical central receiver).

    Returns `{candidate_key: the central id that produced it}`, iterating
    `central_ids` in sorted order for determinism. More than one distinct
    `candidate_key` means the manifest and the machine-local registry
    disagree about which repo is central — callers raise
    `AmbiguousReceiverError` on `len(...) > 1`, they do not resolve this here.
    """
    aliases = read_receiver_aliases()
    matched_keys: dict[str, str] = {}
    for cid in sorted(central_ids):
        shortname = cid[:-3] if cid.endswith("-em") else cid
        candidate_key = (
            "repos." + aliases[shortname] if shortname in aliases
            else convention_repo_key(cid)
        )
        if candidate_key in all_repos:
            # A publish mirror registered as `repos.content_root` is not the central working tree
            # (it has no inbox); counting it makes every central id bounce off the mirror refusal.
            if _is_never_inbox_mirror_path(Path(all_repos[candidate_key])):
                continue
            # Two spellings of one repo (an authoring repo key and the
            # published `repos.content_root`) registered at the same path are
            # one receiver, not a disagreement.
            path = Path(all_repos[candidate_key])
            if any(same_repo_path(Path(all_repos[k]), path) for k in matched_keys):
                continue
            matched_keys.setdefault(candidate_key, cid)
    return matched_keys


def canonical_receiver_id(receiver_em_id: str) -> str:
    normalized = receiver_em_id.strip().lower()
    central_ids = read_central_receiver_ids()
    redirect_aliases = read_redirect_aliases()
    if normalized not in central_ids and normalized not in redirect_aliases:
        return normalized
    all_repos = read_registry_repos()
    matched_keys = _central_fan_in_matches(central_ids, all_repos)
    if len(matched_keys) > 1:
        raise AmbiguousReceiverError(receiver_em_id, matched_keys.keys())
    repo_key = next(iter(matched_keys), None)
    if repo_key is None:
        return normalized
    # The manifest's first central id is canonical (as em_id_for_root reads it), never the
    # registry key's spelling: a box registering the central repo as repos.content_root would
    # otherwise sign `content-root-em`. Not a literal either, since publish rewrites `coordinator-content-repo`.
    ordered = [e.strip().lower() for e in read_doe_identity().get("centralReceiverIds", [])
               if isinstance(e, str) and e.strip()]
    return ordered[0] if ordered else _repo_key_to_receiver_em_id(repo_key)


def reroute_owner(receiver_em_id: str) -> Optional[str]:
    normalized = receiver_em_id.strip().lower()
    if gem_home.is_group_em_receiver(normalized):
        return None
    if normalized in read_redirect_aliases():
        try:
            central = canonical_receiver_id(normalized)
        except AmbiguousReceiverError:
            return None
        return central if central != normalized else None
    owner = read_publish_mirror_owners().get(normalized)
    if owner:
        declared = {m.get("owner") for m in read_publish_mirrors().values()}
        return owner if owner in declared else mirror_source_owner(normalized)
    try:
        repo_key = receiver_em_to_repo_key(receiver_em_id)
        repo_path_str = read_registry_repos().get(repo_key) if repo_key else None
    except RegistryReadError:
        return mirror_source_owner(normalized)
    if not repo_path_str:
        return mirror_source_owner(normalized)
    repo_path = Path(repo_path_str)
    mirror_key = publish_mirror_path_match(repo_path)
    declared_owner = (
        read_publish_mirrors().get(mirror_key, {}).get("owner") if mirror_key else None
    )
    return declared_owner or mirror_source_owner(normalized, repo_path)


_KLABAUTER_MIRROR_BASENAMES = frozenset({"agent-klabauter", "klabauter"})
_KLABAUTER_MIRROR_EM_IDS = frozenset(f"{b}-em" for b in _KLABAUTER_MIRROR_BASENAMES)


def _klabauter_source_key() -> Optional[str]:
    """The source repo's name, found by inverting the codename seed's table.

    The key whose placeholder is the klabauter mirror name; the seed is excluded from the
    publish rewrite, so the answer is the source id even in published code. Longest key wins
    (`project-<codename>` over the bare codename). None when the seed has no such key.
    """
    try:
        from coordinator_core.percolate.codename_provenance_seed import CODENAME_TO_PLACEHOLDER
    except ImportError:
        return None
    keys = [
        k for k, v in CODENAME_TO_PLACEHOLDER.items()
        if v == "agent-klabauter" and k == k.lower() and "_" not in k
    ]
    return max(keys, key=len) if keys else None


def mirror_source_owner(
    receiver_em_id: str, receiver_repo_path: Optional[Path] = None,
) -> Optional[str]:
    """The source EM id a klabauter mirror reroutes to, else None.

    A klabauter mirror is named by id (`agent-klabauter-em`, `klabauter-em`) or by resolved path
    (basename `agent-klabauter`/`klabauter`, or a root carrying PUBLISH_MIRROR). A coordinator-claude
    mirror is never rerouted (None): its refusal stands.
    """
    source_key = _klabauter_source_key()
    if source_key is None:
        return None
    source_id = f"{source_key}-em"
    if receiver_em_id.strip().lower() in _KLABAUTER_MIRROR_EM_IDS:
        return source_id
    if receiver_repo_path is None:
        return None
    basename = os.path.basename(str(receiver_repo_path).rstrip("/\\")).lower()
    if basename == "coordinator-claude":
        return None
    if basename in _KLABAUTER_MIRROR_BASENAMES:
        return source_id
    try:
        marked = (Path(receiver_repo_path) / PUBLISH_MIRROR_MARKER).is_file()
    except OSError:
        marked = False
    return source_id if marked else None


def _clone_origin_dir(clone: Path) -> Optional[Path]:
    """The local checkout `clone`'s `origin` remote names, read from `.git/config` (no spawn); None
    when it is absent, not a path, or not an existing git checkout."""
    parser = configparser.RawConfigParser(strict=False)
    try:
        parser.read(clone / ".git" / "config", encoding="utf-8")
        url = parser.get('remote "origin"', "url")
    except (OSError, configparser.Error):
        return None
    origin = Path(url.strip())
    try:
        return origin if origin.is_dir() and (origin / ".git").exists() else None
    except OSError:
        return None


def owner_source_checkout(path: Path) -> Path:
    """`path`, or the source checkout it was cloned from when `path` is a transient clean-mirror
    clone (`<temp>/clean-mirror/<key>/<repo>` beside its `state.json`): a clone is never a
    receiver's home, the checkout it mirrors is."""
    MIRROR_DIRNAME = "clean-mirror"  # a leftover directory of the retired clean-mirror pool

    try:
        holder = Path(path).resolve().parent
        transient = holder.parent.name == MIRROR_DIRNAME and (holder / "state.json").is_file()
    except OSError:
        return path
    if not transient:
        return path
    return _clone_origin_dir(Path(path)) or path


def explicit_git_repo_path(receiver: str) -> Optional[Path]:
    """The git repo root named by `receiver` when it is a path, else None.

    A receiver spelled as a path (absolute, `~`-, `./`- or `../`-led) that
    is an existing directory carrying a `.git` entry is a valid receiver
    without a registry key. An EM id never contains a path separator, so
    the two forms cannot collide.
    """
    text = receiver.strip()
    if not text or not (
        text.startswith(("/", "~", "./", "../", ".\\", "..\\"))
        or (len(text) > 2 and text[1] == ":" and text[2] in "/\\")
    ):
        return None
    candidate = Path(os.path.expanduser(text))
    if candidate.is_dir() and (candidate / ".git").exists():
        resolved = candidate.resolve()
        _refuse_external_workspace(receiver, str(resolved))
        return resolved
    return None


def _refuse_external_workspace(receiver: str, repo_root: str) -> None:
    """Raise ExternalWorkspaceReceiverError when `repo_root` is in an external workspace."""
    key = external_workspace_containing(repo_root)
    if key is not None:
        raise ExternalWorkspaceReceiverError(receiver, key)


def _group_em_target() -> Tuple[Optional[Path], Optional[Path], dict[str, str]]:
    """The G-EM's own inbox: `<home>/state/cross-repo/inbox`, with the home as the receiver
    root. The home is never a `repos.*` entry. A home refused as inside a checkout resolves
    to no receiver (the UNKNOWN shape)."""
    all_repos = read_registry_repos()
    try:
        home = gem_home.resolve_home()
    except gem_home.HomeRefused:
        return None, None, all_repos
    return gem_home.home_inbox_dirs(home)[0], home, all_repos


def resolve_receiver_inbox(
    receiver_em_id: str,
) -> Tuple[Optional[Path], Optional[Path], dict[str, str]]:
    """Resolve receiver EM identity → (inbox_dir, receiver_repo_path, all_repos_registry).

    A G-EM id (`group-em-em`) or a receiver path inside the G-EM home resolves to the home's
    own inbox, `<home>/state/cross-repo/inbox` (`_group_em_target`).

    A publish mirror or a redirect alias is never a receiver. A memo addressed
    to one routes to its owner (`reroute_owner`): `agent-klabauter-em` resolves
    to `agent-klabauter-em`'s inbox, `coordinator-claude-em` to `coordinator-content-repo-em`'s.
    A known receiver (reroute target, central id, redirect alias, declared mirror) with no
    deliverable non-mirror checkout on this box resolves to the G-EM home inbox, never to a
    mirror's own inbox. An unknown id resolves to no receiver (the `(None, None, all_repos)`
    UNKNOWN shape).

    Returns:
        (inbox_dir, receiver_repo_path, all_repos) where inbox_dir is the
        cross-repo/inbox/ Path for the receiver, receiver_repo_path is the
        registered repo root Path (avoids implicit .parent.parent navigation
        at the call site), and all_repos is the full repos.* dict for the
        containment allowed-set. inbox_dir and receiver_repo_path are None
        when the receiver is not registered (zero-match; NOT an exception —
        see module docstring).

    Central receivers (receiver_em_id in identity.centralReceiverIds, e.g.
    'claude-central-em', 'central-em', 'central', 'coordinator-content-repo-em') fan in to a
    single authoritative registry key: every central id maps through the same
    convention/alias rules any other receiver would use, but only ONE of those
    ids is expected to have a registered repos.* entry on a given machine
    (today, that's 'coordinator-content-repo-em' → the doctrine repo's key — never hardcoded here,
    always derived by scanning the manifest's central-id set, in sorted order,
    against the registered repos). This mirrors the DoE cross-repo-memo CLI's
    "central is not a repos.* key — anchored on the doctrine repo's key" special-case
    without importing DoE's coordinator_registry or hardcoding the literal key.

    Raises:
        RegistryReadError: propagated from read_registry_repos() on genuine
            registry-read failure. Callers MUST fail loud on this — never
            fall back to a folder scan or any other implicit resolution.
        AmbiguousReceiverError: a central receiver id fans in to more than one
            DISTINCT registered repos.* key (manifest/registry disagreement).
    """
    explicit_repo = explicit_git_repo_path(receiver_em_id)
    if gem_home.is_group_em_receiver(receiver_em_id) or (
        explicit_repo is not None and gem_home.is_home(explicit_repo)
    ):
        return _group_em_target()
    if explicit_repo is not None:
        all_repos = read_registry_repos()
        if publish_mirror_path_match(explicit_repo):
            return None, None, all_repos
        corpus_root_str, _ = receiver_inbox_root(str(explicit_repo))
        return Path(corpus_root_str) / "inbox", explicit_repo, all_repos
    owner = reroute_owner(receiver_em_id)
    if owner and owner.strip().lower() != receiver_em_id.strip().lower():
        if reroute_owner(owner) is None:
            routed = resolve_receiver_inbox(owner)
            return routed if routed[0] is not None else _group_em_target()
    all_repos = read_registry_repos()
    central_ids = read_central_receiver_ids()
    normalized_id = receiver_em_id.strip().lower()
    if normalized_id in central_ids:
        matched_keys = _central_fan_in_matches(central_ids, all_repos)
        if len(matched_keys) > 1:
            raise AmbiguousReceiverError(receiver_em_id, matched_keys.keys())
        repo_key = next(iter(matched_keys), None)
    else:
        repo_key = receiver_em_to_repo_key(receiver_em_id)
    repo_path_str = all_repos.get(repo_key) if repo_key else None
    if not repo_path_str:
        if normalized_id in central_ids or normalized_id in read_redirect_aliases():
            return _group_em_target()
        return None, None, all_repos
    receiver_repo_path = Path(repo_path_str)
    _refuse_external_workspace(receiver_em_id, str(receiver_repo_path))
    source = mirror_source_owner(receiver_em_id, receiver_repo_path)
    if source and source != normalized_id:
        routed = resolve_receiver_inbox(source)
        return routed if routed[0] is not None else _group_em_target()
    if publish_mirror_path_match(receiver_repo_path):
        return _group_em_target()
    receiver_repo_path = owner_source_checkout(receiver_repo_path)
    if not _is_never_inbox_mirror_path(receiver_repo_path) and (
        receiver_checkout_defect(receiver_repo_path) == _CHECKOUT_DEFECT_NO_CHECKOUT
    ):
        raise NonGitReceiverError(receiver_em_id, repo_key, receiver_repo_path)
    corpus_root_str, _ = receiver_inbox_root(str(receiver_repo_path))
    inbox_dir = Path(corpus_root_str) / "inbox"
    return inbox_dir, receiver_repo_path, all_repos


def same_repo_path(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(str(a), str(b))
    except OSError:
        return os.path.normcase(os.path.realpath(str(a))) == os.path.normcase(
            os.path.realpath(str(b))
        )


def resolve_self_em_id(self_root: Path) -> str:
    """Resolve a repo root path to its OWN EM identity string — the agent-klabauter-
    side port of the DoE CLI's `_sender_em_id()` / `em_id_for_root()`
    (`bin/cross-repo-memo:1204-1220`, `bin/lib/coordinator_registry.py:
    263-284`).

    Path-matches `self_root` against every registered `repos.*` entry
    through `machine_resolver.canonical_repo_key_for_root`, which picks the
    canonical key when a repo is registered under several (its own key plus
    the receive-only aliases siblings may address it by) — enumeration order
    used to decide that, and the two callers enumerate in different orders
    (central included — the doctrine repo's registered key resolves
    through `_repo_key_to_self_em_id`, i.e.
    `'coordinator-content-repo-em'` today, the SAME id `em_id_for_root`'s dedicated
    central-canonical branch produces, without a second special case here).
    Falls back to the unregistered-repo convention
    (`basename(self_root) + '-em'`) when no registered path matches, or when
    the registry cannot be read at all — self-identity derivation is
    best-effort/display-only (mirrors the DoE CLI's own "self_em is
    best-effort/display-only" comment at the `--check-addressee` call site)
    and must never raise.

    THE ONE self-identity resolver in `coordinator_core` — every in-process
    caller that needs "what is this repo's own EM id" (the addressee gate's
    `self:` display line, the reply-closure sender-id derivation) calls this
    rather than each hand-rolling the `basename + '-em'` convention;
    do not paste a second copy.

    Uses `_repo_key_to_self_em_id` (alias-aware), NOT the lossy
    `_repo_key_to_receiver_em_id` suggestion helper below — a matched repo
    key that requires `REPO_ALIASES` translation (e.g.
    `example_game_workbench_repo` -> `example-game-repo` -> `example-game-repo-em`) must resolve to
    the SAME id the DoE CLI's `repo_key_to_em_id` produces for the same key,
    or `compute_reply_closure`'s sender-id match silently breaks for every
    aliased repo (2026-07-26 review finding 1).
    """
    basename_fallback = os.path.basename(str(self_root).rstrip("/\\")).lower() + "-em"
    try:
        all_repos = read_registry_repos()
    except RegistryReadError:
        return _unregistered_self_em_id(self_root, basename_fallback)
    repo_key = canonical_repo_key_for_root(self_root, all_repos)
    if repo_key is not None:
        return _repo_key_to_self_em_id(repo_key)
    return _unregistered_self_em_id(self_root, basename_fallback)


def _unregistered_self_em_id(self_root: Path, basename_fallback: str) -> str:
    return gem_home.SENDER_ID if gem_home.is_home(self_root) else basename_fallback


def _repo_key_to_self_em_id(repo_key: str) -> str:
    suffix = repo_key[len("repos."):] if repo_key.startswith("repos.") else repo_key
    aliases = read_receiver_aliases()
    reverse_aliases = {registry_key: shortname for shortname, registry_key in aliases.items()}
    canonical = reverse_aliases.get(suffix)
    if canonical is not None:
        return canonical + "-em"
    return suffix.replace("_", "-") + "-em"


def _repo_key_to_receiver_em_id(repo_key: str) -> str:
    """Inverse of `convention_repo_key`: 'repos.agent_klabauter' -> 'agent-klabauter-em'.

    Best-effort/lossy — the forward mapping (alias lookup, then convention) is
    not perfectly invertible when an alias was used, so this only reconstructs
    the CONVENTION form. That is sufficient for a "did you mean?" suggestion
    (which never resolves, only prints a candidate string) even when the
    receiver was originally registered via an alias.

    Not alias-aware on purpose — do NOT use this for `resolve_self_em_id`'s
    load-bearing self-identity derivation; that is `_repo_key_to_self_em_id`
    above (2026-07-26 review finding 1: a load-bearing caller was reusing
    this lossy helper and silently diverging from the CLI for aliased repos).
    """
    suffix = repo_key[len("repos."):] if repo_key.startswith("repos.") else repo_key
    return suffix.replace("_", "-") + "-em"


def _nearest_receiver_matches(
    receiver_em_id: str, all_repos: dict[str, str], n: int
) -> list[str]:
    candidates: set[str] = set()
    for repo_key in all_repos:
        candidates.add(_repo_key_to_receiver_em_id(repo_key))

    aliases = read_receiver_aliases()
    for shortname, registry_key in aliases.items():
        if ("repos." + registry_key) in all_repos:
            candidates.add(shortname if shortname.endswith("-em") else shortname + "-em")

    if not candidates:
        return []

    normalized = receiver_em_id.strip().lower()
    lowered_to_original = {c.lower(): c for c in candidates}
    matches = difflib.get_close_matches(
        normalized, list(lowered_to_original.keys()), n=n, cutoff=0.5
    )
    return [lowered_to_original[m] for m in matches]


def suggest_nearest_receiver(
    receiver_em_id: str, all_repos: dict[str, str]
) -> Optional[str]:
    """Suggest the closest REGISTERED receiver id to an unresolved `receiver_em_id`.

    Design-as-offers (footgun #2): when `resolve_receiver_inbox()` returns a
    zero-match, this gives the caller a candidate to print alongside the
    fail-loud error — e.g. 'agent-klabauter-em' -> suggests 'agent-klabauter-em'.

    This is a SUGGESTION SURFACE ONLY. It must never be used to auto-select a
    receiver or to resolve/deliver a memo — it is purely advisory text for a
    human to read and re-issue the command with the corrected `--to`. Callers
    MUST continue to treat the original resolution as failed regardless of
    whether a suggestion is found. (Callers that want to auto-accept an
    UNAMBIGUOUS suggestion use `unique_nearest_receiver()` instead — see its
    docstring for why that is a distinct, narrower guarantee than this
    function provides.)

    A RETIRED CENTRAL ID IS ANSWERED FROM THE MAP, NEVER FROM EDIT DISTANCE.
    `read_retired_central_receiver_ids()` is consulted first, because fuzzy
    matching a retired id produces a confidently wrong answer rather than no
    answer: measured 2026-08-31 against this box's 20 registered repos,
    `claude-central-em` scored closest to `example-game-workbench-repo-em` and
    `central-em` to `example-retrieval-repo-em`, so the most-cited dead address in this
    tree advised the operator toward an unrelated team. A retirement that looks
    like a typo is worse than one that looks like a retirement.

    This does NOT make a retired id resolve — the send still fails, which is the
    ratified behaviour (DoE b787bf0f0). Only the advisory text changes. Note
    that `unique_nearest_receiver` deliberately does NOT consult the map: it is
    the auto-accept surface, and auto-accepting a retired address would silently
    redirect a send the retirement exists to stop.

    Returns:
        The single closest candidate (case-preserved), or `None` if nothing is
        within a reasonable edit-distance similarity threshold (cutoff 0.5) or
        the registry has no candidates at all.
    """
    successor = read_retired_central_receiver_ids().get(
        receiver_em_id.strip().lower()
    )
    if successor is not None:
        if convention_repo_key(successor) in all_repos:
            return successor
        aliases = read_receiver_aliases()
        shortname = successor[:-3] if successor.endswith("-em") else successor
        if shortname in aliases and ("repos." + aliases[shortname]) in all_repos:
            return successor

    matches = _nearest_receiver_matches(receiver_em_id, all_repos, n=1)
    return matches[0] if matches else None


def unique_nearest_receiver(
    receiver_em_id: str, all_repos: dict[str, str]
) -> Optional[str]:
    """Return the sole did-you-mean candidate, but ONLY when it is unambiguous.

    2026-07-24 papercut fix (sibling-EM report): `cross-repo-memo draft --to
    agent-klabauter-em` hard-failed with UNKNOWN RECEIVER and printed "Did you mean
    'agent-klabauter-em'?" — forcing a manual retype of a suggestion the CLI
    was already confident enough to compute. Unlike `suggest_nearest_receiver`
    (advisory-only, never auto-selected — see its docstring), this function is
    the auto-accept surface: callers MAY treat its return value as the
    resolved receiver id, but ONLY when it returns non-None, which happens
    ONLY when EXACTLY ONE registered candidate clears the similarity cutoff.
    Two or more candidates within cutoff (a genuine ambiguity — e.g. a typo
    equidistant between two registered repos) returns `None` here even though
    `suggest_nearest_receiver` would still offer its top-ranked pick; auto-
    accept requires uniqueness, not just a best-of ranking.

    A RETIRED CENTRAL ID NEVER AUTO-ACCEPTS, on any machine. Not a belt-and-
    braces guard — without it the outcome is REGISTRY-SIZE DEPENDENT, which is
    how it was missed. Against this box's 20 registered repos both
    `coordinator-content-repo-em` and a second repo clear the 0.5 cutoff for
    `claude-central-em`, so the ambiguity gate returns `None` and nothing
    happens. Against a machine registering only a handful, `coordinator-content-repo-em` is
    the sole match, the gate reports it unambiguous, and `memo.draft` would
    SILENTLY ACCEPT a send addressed to an id DoE deliberately retired —
    reinstating by edit-distance accident the redirect they declined to
    provide (b787bf0f0: the aliases "stop resolving and now fail loudly at
    send"). The correct routing target being the same string does not make
    this correct: it is a ratified refusal being skipped, and it would appear
    only on some machines.

    `suggest_nearest_receiver` consults the same map to IMPROVE its advice;
    this one consults it to REFUSE. Opposite uses, one source of truth.

    Returns:
        The single unambiguous candidate (case-preserved), or `None` when zero
        or multiple candidates clear the cutoff, or when `receiver_em_id` is a
        retired central id.
    """
    if receiver_em_id.strip().lower() in read_retired_central_receiver_ids():
        return None
    matches = _nearest_receiver_matches(receiver_em_id, all_repos, n=2)
    if len(matches) != 1:
        return None
    # Auto-accept only an ABBREVIATION of the candidate: every hyphen token
    # typed must appear in it ('agent-klabauter-em' -> 'agent-klabauter-em'). Edit
    # distance alone would redirect a valid-but-unregistered receiver to a
    # different repo ('agent-klabauter-em' -> 'example-retrieval-repo-em' when agent-klabauter is
    # absent from the registry); that must fail loud as UNKNOWN instead.
    typed_tokens = set(receiver_em_id.strip().lower().split("-"))
    if not typed_tokens <= set(matches[0].lower().split("-")):
        return None
    return matches[0]


# ---------------------------------------------------------------------------
# Never-inbox mirrors (PM ruling 2026-09-23) — the ONE chokepoint every
# delivery path (memo.send's `to:` and `cc:` legs, and the `cross-repo-memo`
# CLI which forwards onto memo.send) must call before writing a byte.
#
# coordinator-claude and agent-klabauter are publish mirrors, not EM working
# trees, and must NEVER receive a cross-repo/inbox/ write — on ANY machine,
# regardless of how (or whether) that machine's registry declares them.
# A klabauter mirror reroutes to its source (`mirror_source_owner`) before this
# refusal is reached; a coordinator-claude mirror stays refused.
# `reroute_owner()`/`publish_mirror_path_match()` above already rereoute a
# CORRECTLY-registered mirror to its owner, but that routing is itself
# registry-state-dependent (a mirror's `.path`/`.owner` must be
# set) — the live hole this closes (2026-09-23, reported by example-retrieval-repo-em):
# a `to: coordinator-claude-em` item on a machine where that mirror wasn't
# (fully) declared fell through registry-driven classification entirely,
# resolved as an ordinary `repos.*` receiver, and got written+committed+
# marked `status: sent` into a coordinator-claude clone.
#
# Deliberately hardcoded, unlike every other reader in this module: this is
# not a registry fact to read declaratively, it is a fixed identity these two
# repos always carry (their receiver-EM names, or the mirror's own path
# basename) — no registry state can make a mirror inbox writable. Registry
# state only decides where a klabauter memo lands: the declared owner, else
# the fixed source.
# ---------------------------------------------------------------------------

_NEVER_INBOX_MIRROR_PATH_BASENAMES = frozenset(
    {"coordinator-claude", "agent-klabauter", "klabauter"}
)

#: Root file every klabauter publish ships (source: `dist/klabauter-toplevel/`);
#: never present in an authoring repo. A receiver root carrying it is a mirror
#: under any directory name.
PUBLISH_MIRROR_MARKER = "PUBLISH_MIRROR"

#: Terse alternative every no-delivery refusal ends with: a cloud session has no
#: registry to register a receiver in, and a PR comment is the channel it still has.
PR_COMMENT_FALLBACK = "Fallback: post the memo as a comment on the session's PR."



def never_inbox_mirror_refusal(
    receiver_em_id: str, receiver_repo_path: Optional[Path],
) -> Optional[str]:
    """Return the register-style refusal text if the RESOLVED write target
    `receiver_repo_path` is the coordinator-claude or agent-klabauter clone
    itself, else `None`.

    Deliberately keyed on the RESOLVED repo path, never on `receiver_em_id`
    alone: addressing a correctly-configured mirror by name is legitimate and
    already reroutes to its owner (`reroute_owner`, inside
    `resolve_receiver_inbox`) — checking the addressed NAME would refuse that
    legitimate owner-delivery too. This only fires when the write would
    actually land inside the mirror clone (the live-hole shape: an
    incompletely-registered mirror falling through to ordinary `repos.*`
    resolution instead of rerouting). `receiver_repo_path is None` (nothing
    resolved, or genuinely unregistered) always returns `None` — that case
    is judged by the caller's own UNKNOWN RECEIVER refusal, not this one.

    Callers MUST check this ahead of any write — a `None` result is the only
    "safe to proceed" signal; a non-`None` result names the correct receiver
    and the caller refuses the whole send/cc-leg loud, before any byte moves,
    exactly like the existing UNKNOWN RECEIVER refusal.

    One fact plus the alternative (docs/wiki/guard-messaging.md § Register):
    no self-legitimacy, no apology, no override key.
    """
    if receiver_repo_path is None:
        return None
    if not _is_never_inbox_mirror_path(receiver_repo_path):
        return None
    owner = reroute_owner(receiver_em_id) or mirror_source_owner(receiver_em_id, receiver_repo_path)
    doctrine_em_id = _reachable_doctrine_em_id()
    if owner is not None and owner.strip().lower() != receiver_em_id.strip().lower():
        lead = f"Send it to its owner, {owner}"
    elif doctrine_em_id is None:
        # Naming an id that resolves to the mirror again is a bounce; say what is missing instead.
        lead = "no doctrine receiver resolves to a working tree on this box (register repos.content_root)"
    else:
        lead = f"Send coordinator/doctrine topics to {doctrine_em_id}"
    return (
        "memo: the receiver resolves to a publish mirror, which has no inbox.\n"
        f"  {lead}.\n"
        f"  {PR_COMMENT_FALLBACK}"
    )


def _is_never_inbox_mirror_path(path: Path) -> bool:
    """True when `path` is a publish mirror clone: it carries the PUBLISH_MIRROR marker or a mirror basename."""
    try:
        basename = os.path.basename(str(path).rstrip("/\\")).lower()
    except Exception:
        basename = ""
    try:
        marked = (Path(path) / PUBLISH_MIRROR_MARKER).is_file()
    except OSError:
        marked = False
    return marked or basename in _NEVER_INBOX_MIRROR_PATH_BASENAMES


def _reachable_doctrine_em_id() -> Optional[str]:
    """The canonical central receiver id when a central repo resolves to a non-mirror tree, else None."""
    try:
        central_ids = read_central_receiver_ids()
        if not _central_fan_in_matches(central_ids, read_registry_repos()):
            return None
        return canonical_receiver_id(sorted(central_ids)[0])
    except Exception:
        return None


_CHECKOUT_DEFECT_NO_CHECKOUT = "no-checkout"
_CHECKOUT_DEFECT_PUBLISH_MIRROR = "publish-mirror"


def receiver_checkout_defect(receiver_repo_path: Optional[Path]) -> Optional[str]:
    """Why `receiver_repo_path` is not a receivable EM working tree, or None.

    First match wins: missing/not a dir, or no `.git` -> 'no-checkout';
    `.claude-plugin/plugin.json` at the root (the published-plugin marker) or
    equal to this session's `CLAUDE_PLUGIN_ROOT` -> 'publish-mirror'. A stat
    error counts as the check not firing, never as a refusal.
    """
    if receiver_repo_path is None:
        return _CHECKOUT_DEFECT_NO_CHECKOUT
    try:
        path = Path(receiver_repo_path)
        if not path.is_dir():
            return _CHECKOUT_DEFECT_NO_CHECKOUT
    except Exception:
        return _CHECKOUT_DEFECT_NO_CHECKOUT
    try:
        if not (path / ".git").exists():
            return _CHECKOUT_DEFECT_NO_CHECKOUT
    except Exception:
        return _CHECKOUT_DEFECT_NO_CHECKOUT
    try:
        if (path / ".claude-plugin" / "plugin.json").is_file():
            return _CHECKOUT_DEFECT_PUBLISH_MIRROR
    except Exception:
        pass
    plugin_root_env = os.environ.get("CLAUDE_PLUGIN_ROOT")
    if plugin_root_env:
        try:
            if same_repo_path(path, Path(plugin_root_env)):
                return _CHECKOUT_DEFECT_PUBLISH_MIRROR
        except Exception:
            pass
    return None


def undeliverable_checkout_refusal(
    receiver_em_id: str, receiver_repo_path: Optional[Path],
) -> Optional[str]:
    reason = receiver_checkout_defect(receiver_repo_path)
    if reason is None:
        return None
    if reason == _CHECKOUT_DEFECT_PUBLISH_MIRROR:
        what = "a publish mirror, not an EM working tree"
    else:
        what = "no checkout on this machine"
    return (
        f"memo: {receiver_em_id!r} resolves to {what} — refusing the send.\n"
        f"  Fallback: file a GitHub issue on the receiver's repo, prefixed "
        f"'[session <id>]', or post the memo as a comment on the session's PR."
    )
