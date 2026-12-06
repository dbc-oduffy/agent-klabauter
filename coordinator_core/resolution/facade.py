"""
coordinator_core.resolution.facade — Tier-A resolution facade with TWO
structurally-distinct guard methods.

Purpose: collapse the "what kind of root is this?" question every
resolution call site in the canonical-resolution-engine migration has to
answer, into exactly two methods whose NAMES carry the provenance
discriminator — never a single generic ``validate_root()`` that would hide
it:

    resolve_operator_config()   — operator-authored, gitignored, per-machine
                                   config (settings home, agent-klabauter root/bin,
                                   content root). Corruption-checked ONLY: these
                                   values are typo'd or stale, never
                                   adversarial, so this method never touches
                                   the trust boundary.

    guard_plugin_root(root, *, mode)
                                 — a HARNESS-SUPPLIED (CLAUDE_PLUGIN_ROOT)
                                   root. Trust-checked via the shared,
                                   already-tested
                                   ``coordinator_core.trusted_root_guard``
                                   trust-core — this method is a THIN
                                   ADAPTER, not a re-derivation (see its
                                   docstring below for why re-deriving would
                                   be a correctness risk, not just
                                   duplication).

The discriminator is PROVENANCE, not operation: both methods answer "is this
path OK to use?", but one path comes from the operator's own machine config
and the other arrives from a caller this process does not fully trust
(a ``--plugin-dir`` spike, or any harness invocation the guard's own
docstring enumerates). Conflating the two into one ``validate_root()`` would
either over-apply the trust boundary to operator config (irrelevant — the
operator cannot attack their own machine) or under-apply it to harness input
(a real security regression). Keeping them as two named methods makes that
choice visible at every call site rather than buried in an argument.

Spec backlink: docs/plans/2026-07-21-canonical-resolution-engine.md § W1-A1 [DEAD-CITATION: plan file never committed to this repo]

Negative-spec:
  - Does NOT add symlink or world-writable checks to
    ``resolve_operator_config`` — those are trust concerns that blur the
    provenance boundary this module exists to keep sharp, and
    world-writable-bit checks are not Windows-portable (DR-148 lens).
  - Does NOT re-derive the four-anchor / ``/..`` / Windows ``_norm`` / mode
    logic inline in ``guard_plugin_root`` — it delegates to
    ``coordinator_trusted_root_guard`` so there is exactly one
    implementation of that trust-core, tested exactly once
    (``coordinator_core/test_trusted_root_guard.py``).
  - Does NOT author a fourth TOML/sentinel parser — composes the
    already-shipped readers (``coordinator_core.content_root.read_content_root``
    and ``coordinator_core.trusted_root_guard._agent_klabauter_root``, which reuse
    ``coordinator_core.machine_resolver._flatten`` / ``._load_toml``) rather
    than re-implementing registry/sentinel resolution here.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional

from coordinator_core.content_root import migrate_legacy_config, read_content_root
from coordinator_core.trusted_root_guard import (
    _agent_klabauter_root,
    _agent_klabauter_root_rungs,
    _settings_home_dir_from_env,
    coordinator_trusted_root_guard,
)


class OperatorConfigError(RuntimeError):
    pass


def _corruption_reason(value: str) -> Optional[str]:
    if "\n" in value:
        return "embedded newline (multi-line/list-valued registry value)"
    if not value.strip():
        return "empty or whitespace-only"
    if "/.." in value or "\\.." in value:
        return "contains a '..' traversal segment"
    if not os.path.isdir(value):
        return "does not exist as a directory on disk"
    return None


def _checked(name: str, value: str) -> str:
    reason = _corruption_reason(value)
    if reason is not None:
        raise OperatorConfigError(
            f"resolve_operator_config: '{name}' resolved to a corrupt value "
            f"{value!r} ({reason}) — this is operator-authored, per-machine "
            "config (registry.local.toml / registry.toml / sentinel files "
            "under machine-local/), not a harness-supplied value; fix it via "
            "'machine-local set <key> <path>' or by editing the sentinel "
            "file directly. Re-run coordinator:install if unsure."
        )
    return value


_ENV_KEYS_READ = (
    "CLAUDE_HOME",
    "HOME",
    "USERPROFILE",
    "COORDINATOR_SETTINGS_HOME",
    "MACHINE_LOCAL_REGISTRY_DIR",
    "CLAUDE_PLUGIN_ROOT",
)


def _content_root_unchecked(env: dict) -> str:
    """The content root via ``read_content_root()``, after a legacy migration.

    ``migrate_legacy_config()`` runs first so an empty ``repos.content_root``
    with a legacy pointer resolves instead of reading as corrupt. ``""`` means
    unset (a fresh box), which the caller must not treat as corruption.
    Both readers consult ``os.environ`` only, so a caller-supplied ``env`` is
    overlaid for the duration of the read and restored after.
    """
    if env is os.environ:
        migrate_legacy_config()
        return read_content_root()
    saved = {k: os.environ.get(k) for k in _ENV_KEYS_READ}
    try:
        for k in _ENV_KEYS_READ:
            if k in env:
                os.environ[k] = env[k]
            else:
                os.environ.pop(k, None)
        migrate_legacy_config()
        return read_content_root()
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def resolve_operator_config(*, env: dict | None = None) -> dict:
    """Resolve the four operator-authored config paths — CORRUPTION-CHECKED
    ONLY, never trust-checked (see module docstring's provenance
    discriminator). This method must NEVER call
    ``coordinator_trusted_root_guard``/``is_trusted`` — that is
    ``guard_plugin_root``'s exclusive concern (see
    ``coordinator_core/resolution/test_facade.py``'s AC-2 regression test).

    Composes the already-shipped readers (``trusted_root_guard._agent_klabauter_root``,
    built on ``machine_resolver._flatten``/``._load_toml``, and
    ``content_root.read_content_root``) rather than re-deriving a fourth
    parser.

    Returns a plain dict: ``{settings_home, agent_klabauter_bin, agent_klabauter_root,
    content_root}``. Raises ``OperatorConfigError`` naming the first corrupt
    value found (checked in that same order). An unset content root is ``""``,
    not an error.
    """
    env = os.environ if env is None else env

    settings_home = _checked("settings_home", _settings_home_dir_from_env(env))
    agent_klabauter_root = _checked("agent_klabauter_root", _agent_klabauter_root(env))
    agent_klabauter_bin = _checked(
        "agent_klabauter_bin", os.path.join(agent_klabauter_root, "coordinator", "bin")
    )
    content_root = _content_root_unchecked(env)
    if content_root:
        content_root = _checked("content_root", content_root)

    return {
        "settings_home": settings_home,
        "agent_klabauter_bin": agent_klabauter_bin,
        "agent_klabauter_root": agent_klabauter_root,
        "content_root": content_root,
    }


def guard_plugin_root(
    root: str,
    *,
    mode: str,
    site: str = "coordinator root",
    env: dict | None = None,
) -> bool:
    """Trust-check a HARNESS-SUPPLIED (``CLAUDE_PLUGIN_ROOT``) *root* — a
    THIN ADAPTER that delegates the entire decision to
    ``coordinator_core.trusted_root_guard.coordinator_trusted_root_guard``.

    Does NOT re-derive the four-anchor / ``/..`` / Windows ``_norm`` / mode
    logic — a re-implementation here would silently risk dropping the
    Windows backslash-traversal check, the single-trailing-slash parity
    quirk, or the fail-loud/fail-open mode tail (see
    ``coordinator_core/test_trusted_root_guard.py`` for the full fixture
    matrix this delegation stays parity-locked against).

    ``mode`` is keyword-only with NO default — inherited automatically via
    delegation to ``coordinator_trusted_root_guard``, which raises
    ``ValueError`` on empty/unknown ``mode``. The no-default is what stops a
    fail-open call site being silently promoted to fail-loud during the
    frontage migration.
    """
    return coordinator_trusted_root_guard(mode=mode, root=root, site=site, env=env)


#: Named RUNNABLE SCRIPT for the unreachable verdict — never a slash command
#: (agent-klabauter#31 item 2; a cold path with no engine can have no session
#: to run one in). ``scripts/setup.py`` is agent-klabauter's own standalone
#: installer (see its module docstring, Responsibility 3): it idempotently
#: writes the ``repos.agent_klabauter`` registry key this probe checks, so
#: running it from a agent-klabauter checkout is what would flip the verdict.
_UNREACHABLE_REMEDIATION_SCRIPT = "scripts/setup.py"


@dataclass(frozen=True)
class EngineReachability:
    """Structured verdict from :func:`probe_engine_reachability`.

    ``reachable`` — whether some resolution rung produced a agent-klabauter root that
    also exists as a directory on disk right now. Existence only, deliberately
    NOT the fuller corruption walk ``resolve_operator_config`` performs (no
    ``/..`` check, no embedded-newline check): those catch a typo'd or stale
    value on a root this probe has already found, and paying for them here
    would defeat the point of a CHEAP probe a caller runs before committing to
    a whole skill invocation.

    ``rung`` — the resolution rung that answered, taken verbatim from
    ``trusted_root_guard._agent_klabauter_root_rungs`` (e.g. ``"registry
    repos.agent_klabauter"``). ``None`` when ``reachable`` is ``False``.

    ``root`` — the path the answering rung produced. ``None`` when
    ``reachable`` is ``False``.

    ``remediation`` — a named RUNNABLE SCRIPT path, never a slash command,
    for the caller to hand an operator when ``reachable`` is ``False``.
    ``None`` when ``reachable`` is ``True``.
    """

    reachable: bool
    rung: Optional[str]
    root: Optional[str]
    remediation: Optional[str]


def probe_engine_reachability(*, env: dict | None = None) -> EngineReachability:
    """Cheap probe: is the agent-klabauter engine reachable AT ALL, before a caller
    spends a whole skill invocation discovering it is not (agent-klabauter#31
    item 2 — the concrete engine ask; items 1 and 3 of that issue are PM
    routing calls, out of scope here).

    Reuses ``trusted_root_guard._agent_klabauter_root``/``._agent_klabauter_root_rungs`` —
    the same registry-only resolution chain ``resolve_operator_config``
    walks for ``agent_klabauter_root`` — rather than authoring a second resolution
    ladder. Never raises: unlike
    ``resolve_operator_config`` this is a probe, not a corruption gate, so an
    unreachable engine is a normal, expected verdict rather than an
    ``OperatorConfigError``.

    Does NOT call ``coordinator_trusted_root_guard`` — that answers a
    different question (is a HARNESS-SUPPLIED root trustworthy) than this one
    (does ANY rung resolve an engine root that exists on disk). See the
    module docstring's provenance discriminator.
    """
    env = os.environ if env is None else env
    root = _agent_klabauter_root(env)
    if root and os.path.isdir(root):
        for label, value in _agent_klabauter_root_rungs(env):
            if value and not value.startswith("<"):
                return EngineReachability(
                    reachable=True, rung=label, root=root, remediation=None
                )
    return EngineReachability(
        reachable=False,
        rung=None,
        root=None,
        remediation=(
            "engine unreachable — no resolution rung (registry "
            "repos.agent_klabauter) produced a agent-klabauter root that exists on "
            "disk. Run "
            f"'python3 {_UNREACHABLE_REMEDIATION_SCRIPT}' from a agent-klabauter "
            "checkout to register repos.agent_klabauter."
        ),
    )
