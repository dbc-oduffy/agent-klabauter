"""coordinator_core.trusted_root_guard — shared trusted-prefix guard for every
site that resolves a coordinator content root via CLAUDE_PLUGIN_ROOT.

Purpose: promotes the trust-core (previously duplicated inline at ~68 bash
call sites) into ONE function, so a Python caller decides trust without
shelling out to the bash sourced-lib.

Parity with that bash leg is NO LONGER byte-identical, deliberately, and only
for the registry anchors: see ``_at_or_under``. A flat checkout's own root is
trusted here and would be rejected by an unwidened bash inline check. Any
surviving bash counterpart needs the same widening — a maintainer reading a
parity claim would otherwise conclude the two legs cannot disagree, which is
exactly how the silent hook plane this fixes would come back.

Trust boundary: a resolved root is trusted iff it sits under one of five
anchors:
  1. the marketplace-cache install (``${CLAUDE_HOME:-$HOME}/.claude/``),
     descendants only — that directory is a container, never a plugin root,
  2. the content clone at the content-root pointer's content, read registry-first
     per DR-071 (2026-07-22 — the settings-home machine-local registry key
     ``repos.content_root`` is the canonical, authoritative coordinator-root
     anchor; the pointer file is a demoted, non-authoritative mirror),
     with the durable/legacy file rungs retained as fallbacks:
     ``repos.content_root`` registry key first, then
     ``<settings-home>/machine-local/.coordinator-content-root``, then
     ``${CLAUDE_HOME:-$HOME}/.claude/.coordinator-content-root``, each then
     retried under the pre-rename pointer name an un-migrated box carries,
  3. the registry-resolved agent-klabauter root (2026-07-22 — the settings-home
     machine-local registry key ``repos.agent_klabauter``, the same anchor
     ``coordinator_core.engine_root.coordinator_engine_root()`` resolves for
     in-process callers). Absence of the ``repos.agent_klabauter`` key
     degrades cleanly to "this anchor contributes nothing" — it never
     raises and never widens trust on its own; agent-klabauter's own bin scripts
     (and every consolidated caller in this module's docstring) live under
     this root, so without this anchor every one of them false-rejects its
     own repo as untrusted, or
  4. the registry-resolved coordinator plugin mirror
     (``plugin.mirrors.agent-coordinator.live_path``) — the SERVED plugin
     tree, which is a different thing from the authoring checkout anchor
     2 names and needs its own anchor wherever the two diverge (a cloud
     container serves a flat published mirror while ``repos.content_root``
     names an authoring tree that carries the doctrine corpus the mirror does
     not publish), or
  5. an arbitrary ``--plugin-dir`` checkout with the explicit
     ``COORDINATOR_PLUGIN_ROOT_TRUSTED=1`` developer opt-out —
AND does not contain a ``/..`` traversal segment (closes the
``$HOME/.claude/../../tmp/evil`` bypass that plain prefix-matching would
miss; realpath is banned per DR-148, so this is a textual traversal check,
not a filesystem resolution). That traversal clause is GLOBAL — it applies to
every anchor and runs after all of them.

Anchors 2, 3 and 4 match the anchor path ITSELF as well as its descendants
(``_at_or_under``): each names a clone whose own root is a legitimate plugin
root in a flat checkout. Anchor 1 stays descendants-only — that directory is a
container of plugin roots, never a plugin root itself.

--mode is REQUIRED and has NO default, mirroring the bash sourced-lib's
own hard rule: the two modes are NOT interchangeable safety levels — they
are byte-identical trust-core checks wired to two functionally opposite
tails (fail-loud raises; fail-open degrades and warns, never raising). A
defaulted mode is exactly the mechanism by which a fail-open-shaped
advisory call site would get silently promoted to fail-loud during
mechanical migration, terminating a hook chain it must never terminate.

Negative-spec:
  - Does NOT call ``os.path.realpath`` / ``Path.resolve()`` — the
    traversal check is textual (mirrors the bash ``case "$_root" in
    *"/.."*`` check), per the realpath ban (DR-148).
  - Does NOT mutate any caller-side variable by reference — the bash
    sourced-lib's "no bash-4 nameref" constraint doesn't apply to Python,
    but the function still returns trust status rather than reaching into
    caller state, keeping call-site shape symmetric with the bash version
    for anyone porting a caller later.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Optional

from coordinator_core._settings_home import (
    LEGACY_SETTINGS_DIR_NAME,
    SETTINGS_DIR_NAME,
    default_settings_home,
)
from coordinator_core.content_root import _LEGACY_POINTER, POINTER_NAME
from coordinator_core.machine_resolver import _flatten, _load_toml, expand_keyref


class UntrustedRootError(RuntimeError):
    pass


def _settings_home_dir_from_env(env: dict) -> str:
    """Resolve the settings-home directory from an INJECTED ``env`` mapping —
    the single shared implementation of the ``COORDINATOR_SETTINGS_HOME``
    override -> ``${CLAUDE_HOME:-$HOME}/.agent-coordinator-settings`` (the
    legacy ``.coordinator-claude-settings`` while only that directory exists)
    precedence used by ``_content_root``, ``_agent_klabauter_root``, and
    ``coordinator_core.resolution.facade.resolve_operator_config``.

    AC-3). Consolidates what used to
    be a 3x/4x-duplicated inline branch (``_content_root``, ``_agent_klabauter_root``, and
    ``facade._settings_home_dir`` each carried an independent copy) into one
    env-parametrized helper. Reads from the injected ``env`` dict rather than
    calling ``coordinator_core._settings_home.settings_home()`` (which reads
    ``os.environ`` directly) so every call site stays unit-testable without
    mutating process-global env.
    """
    override = env.get("COORDINATOR_SETTINGS_HOME")
    home = _home_from_env(env)
    if override:
        stale = _stale_legacy_override(override, home)
        return stale or override
    if home:
        return str(default_settings_home(Path(home)))
    return ""


def _stale_legacy_override(override: str, home: str) -> str:
    if not home:
        return ""
    legacy = os.path.join(home, LEGACY_SETTINGS_DIR_NAME)
    if os.path.normcase(os.path.normpath(override)) != os.path.normcase(os.path.normpath(legacy)):
        return ""
    new = os.path.join(home, SETTINGS_DIR_NAME)
    return new if os.path.exists(new) else ""


def _home_from_env(env: dict) -> str:
    """Resolve the user's home directory from an injected ``env`` mapping.

    ``CLAUDE_HOME`` -> ``HOME`` -> ``USERPROFILE``.

    The ``USERPROFILE`` rung is why this is a named helper rather than an inline
    ``env.get("CLAUDE_HOME") or env.get("HOME")``. ``HOME`` is a POSIX convention:
    Git-Bash/MSYS set it, but **native Windows shells (PowerShell, cmd.exe) do not** —
    they set ``USERPROFILE``. Without this rung a native-Windows invocation resolves
    home to ``""``, which makes ``_settings_home_dir_from_env`` return ``""``, which
    skips *every* rung of ``_content_root``/``_agent_klabauter_root`` — including the canonical
    registry rung whose value is present and correct. One absent env var silently
    disabled the whole resolution chain, so the trust anchor rejected the operator's
    real clone and aborted the installer, with an error naming neither the pointer
    nor the anchors.

    This restores parity with the canonical ``coordinator_core._settings_home.settings_home()``,
    which reaches the same outcome via ``Path.home()`` (``USERPROFILE``-aware on
    Windows). The docstrings here previously claimed to mirror that helper's
    ``${CLAUDE_HOME:-$HOME}`` precedence — they mirrored the *bash* spelling, and
    bash-form ``$HOME`` is exactly the token with no native-Windows analogue.

    Kept env-injected (not ``Path.home()``) so the guard's env-injection tests stay
    able to drive resolution without mutating process-global env.
    """
    return env.get("CLAUDE_HOME") or env.get("HOME") or env.get("USERPROFILE") or ""


def _registry_key(settings_home_dir: str, key: str) -> Optional[str]:
    value = _registry_key_exact(settings_home_dir, key)
    return value and (expand_keyref(value, lambda ref: _registry_key_exact(settings_home_dir, ref)) or None)


def _registry_key_exact(settings_home_dir: str, key: str) -> Optional[str]:
    reg_dir = Path(settings_home_dir) / "machine-local"
    for fname in ("registry.local.toml", "registry.toml"):
        flat = _flatten(_load_toml(reg_dir / fname))
        if key in flat:
            val = flat[key]
            if isinstance(val, list):
                val = "\n".join(str(i) for i in val)
            s = str(val)
            if s:
                return s
    return None


CONTENT_ROOT_KEY = "repos.content_root"
AGENT_KLABAUTER_KEY = "repos.agent_klabauter"


#: The registry key naming the coordinator plugin tree a machine SERVES, as
#: distinct from `repos.content_root`, which names the content authoring
#: checkout. On a workstation both spellings resolve to one tree and the
#: distinction is invisible; where they diverge, only this key can say which
#: directory a session's `CLAUDE_PLUGIN_ROOT` legitimately came from.
PLUGIN_MIRROR_LIVE_PATH_KEY = "plugin.mirrors.agent-coordinator.live_path"


def _plugin_mirror_root(env: dict) -> str:
    settings_home_dir = _settings_home_dir_from_env(env)
    content = ""
    if settings_home_dir:
        content = _registry_key(settings_home_dir, PLUGIN_MIRROR_LIVE_PATH_KEY) or ""
    content = content.rstrip("\n")
    if content.endswith("/"):
        content = content[:-1]
    return content


def _self_located_engine_root() -> str:
    """Last-resort rung: this module's own on-disk location, no registry
    entry required.

    ``trusted_root_guard.py`` lives at ``<root>/coordinator_core/
    trusted_root_guard.py``, so its ``__file__`` always names a valid root
    for an installed copy — the exact fact a fresh box with no
    machine-local registry at all (no env var, no registry.toml, nothing
    configured) can still lean on. Sanity-checked (``coordinator/`` and
    ``coordinator_core/`` siblings must both exist) rather than trusted
    blindly — this is the engine's own on-disk shape, not harness-supplied
    input. Returns "" if the layout doesn't match; never raises.
    """
    try:
        candidate = Path(__file__).resolve().parent.parent
    except Exception:
        return ""
    if (candidate / "coordinator_core").is_dir() and (candidate / "coordinator").is_dir():
        return str(candidate)
    return ""


PUBLISHED_ENGINE_KEY = "repos.agent_klabauter"
ENGINE_STAMP_RELATIVE_PARTS = ("coordinator_core", "_engine_stamp")


def _has_engine_stamp(root: str) -> bool:
    try:
        return len(Path(root).joinpath(*ENGINE_STAMP_RELATIVE_PARTS).read_bytes()) > 0
    except OSError:
        return False


def _published_engine_root(env: dict) -> str:
    """Registry ``repos.agent_klabauter`` iff that tree carries a non-empty
    ``coordinator_core/_engine_stamp`` (no stamp, no engine); else "".
    Never raises."""
    settings_home_dir = _settings_home_dir_from_env(env)
    if not settings_home_dir:
        return ""
    root = (_registry_key(settings_home_dir, PUBLISHED_ENGINE_KEY) or "").rstrip("\n").replace("\\", "/")
    if root.endswith("/"):
        root = root[:-1]
    if not root or not _has_engine_stamp(root):
        return ""
    return root


def _published_engine_root_rungs(env: dict) -> list[tuple[str, str]]:
    settings_home_dir = _settings_home_dir_from_env(env)
    if not settings_home_dir:
        return [(f"registry {PUBLISHED_ENGINE_KEY}", "<skipped: settings-home dir resolved empty>")]
    raw = _registry_key(settings_home_dir, PUBLISHED_ENGINE_KEY)
    rungs = [(f"registry {PUBLISHED_ENGINE_KEY}", raw or "<absent>")]
    if raw:
        stamped = _has_engine_stamp(raw.rstrip("\n").rstrip("/"))
        rungs.append(("engine stamp", "present" if stamped else "absent"))
        rungs.append(("verdict", "trusted anchor" if stamped else "not an anchor (no stamp)"))
    return rungs


def _agent_klabauter_root(env: dict) -> str:
    """Read the registry-resolved agent-klabauter root — same shape as ``_content_root``
    below, minus the legacy ``${CLAUDE_HOME:-$HOME}/.claude/`` rung (agent-klabauter
    has no such legacy sentinel; ``coordinator_core.engine_root.
    coordinator_engine_root()`` is the in-process analog for callers that
    also want the ``AGENT_KLABAUTER_ROOT`` env-var rung and the machine-local CLI
    subprocess rung — this function stays subprocess-free like ``_content_root``,
    so a missing/absent registry key degrades to "" rather than raising or
    shelling out):
        1. registry ``repos.agent_klabauter``               (canonical anchor)
        2. this module's own on-disk location (``_self_located_engine_root``)
           — last resort, closes the gap on a box with no registry at all;
           see that function's docstring.
    Returns "" if no rung resolves — the caller (``is_trusted``)
    treats an empty agent-klabauter root as "this anchor contributes nothing," never
    as an error. No pointer-file fallback beyond that: absence must fail
    loudly rather than carry a false sense of security (PM ruling).
    """
    content = ""
    settings_home_dir = _settings_home_dir_from_env(env)

    if settings_home_dir:
        registry_value = _registry_key(settings_home_dir, AGENT_KLABAUTER_KEY)
        if registry_value:
            content = registry_value

    if not content:
        content = _self_located_engine_root()

    content = content.rstrip("\n")
    if content.endswith("/"):
        content = content[:-1]
    return content


def _content_root(env: dict) -> str:
    """Read the content-root pointer content, trailing-slash normalized.

    Registry-first per DR-071 (2026-07-22 — the settings-home machine-local
    registry key ``repos.content_root`` is the canonical, authoritative
    coordinator-root anchor; the pointer file is a demoted, non-authoritative
    mirror), durable-file-then-legacy-file fallback (Port of:
    coordinator-trusted-root-guard.sh (DoE bd8cc0e9, 2026-07-22),
    updated for DR-071):
        1. registry ``repos.content_root``                   (canonical anchor)
        2. <settings-home>/machine-local/<pointer>           (durable file mirror)
        3. the pointer file under the legacy .claude dir of the Claude home (legacy fallback)
    where ``<pointer>`` is the content-root pointer name, retried under the
    pre-rename name for a box that has not migrated.
    Mirrors the bash ``cat ... || true`` (missing sentinel -> empty string)
    plus the single trailing-slash strip (``${_cc_doe%/}``) for the two file
    rungs; the registry rung short-circuits before that normalization matters
    (a registry value is never expected to carry a trailing slash, but the
    normalization below still applies uniformly to whichever rung supplied
    ``content``).

    Computes the durable path FROM the injected ``env`` dict (mirroring the
    ``COORDINATOR_SETTINGS_HOME`` -> ``${CLAUDE_HOME:-$HOME}/.agent-coordinator-settings``
    precedence in ``coordinator_core._settings_home.settings_home()``) rather
    than calling ``settings_home()`` directly — that helper reads
    ``os.environ``, which would ignore this function's injected ``env`` and
    break the guard's env-injection tests.
    """
    content = ""
    home = _home_from_env(env)
    settings_home_dir = _settings_home_dir_from_env(env)

    if settings_home_dir:
        registry_value = _registry_key(settings_home_dir, CONTENT_ROOT_KEY)
        if registry_value:
            content = registry_value

    for pointer_name in (POINTER_NAME, _LEGACY_POINTER):
        if not content and settings_home_dir:
            durable = os.path.join(settings_home_dir, "machine-local", pointer_name)
            try:
                with open(durable, "r", encoding="utf-8") as f:
                    content = f.read()
            except OSError:
                content = ""
        if not content and home:
            sentinel = os.path.join(home, ".claude", pointer_name)
            try:
                with open(sentinel, "r", encoding="utf-8") as f:
                    content = f.read()
            except OSError:
                content = ""
    content = content.rstrip("\n")
    if content.endswith("/"):
        content = content[:-1]
    return content


def _norm(p: str) -> str:
    """Normalize a path for TEXTUAL prefix comparison on Windows only.

    On Windows the same location is spelled inconsistently across the anchors
    this guard compares: the content-root pointer is written with forward slashes
    (``C:/coordinator-content-repo``) while ``CLAUDE_PLUGIN_ROOT`` arrives with backslashes
    (``C:\\coordinator-content-repo\\coordinator``), and the filesystem is case-insensitive.
    Without normalization the DoE-clone anchor can never match and the guard
    false-rejects a legitimately-trusted dev clone — and, worse, the ``/..``
    traversal check silently misses ``\\..``.

    POSIX is returned unchanged, so the bash-oracle parity contract documented
    in this module's header is preserved byte-for-byte on that platform. This
    is still a purely textual transform — no realpath, per DR-148.
    """
    if os.name != "nt":
        return p
    return p.replace("\\", "/").lower()


def _content_root_rungs(env: dict) -> list[tuple[str, str]]:
    home = _home_from_env(env)
    settings_home_dir = _settings_home_dir_from_env(env)
    rungs: list[tuple[str, str]] = []

    if settings_home_dir:
        rungs.append((f"registry {CONTENT_ROOT_KEY}", _registry_key(settings_home_dir, CONTENT_ROOT_KEY) or "<absent>"))
    else:
        rungs.append((f"registry {CONTENT_ROOT_KEY}", "<skipped: settings-home dir resolved empty>"))

    for pointer_name in (POINTER_NAME, _LEGACY_POINTER):
        if settings_home_dir:
            durable = os.path.join(settings_home_dir, "machine-local", pointer_name)
            try:
                with open(durable, "r", encoding="utf-8") as f:
                    rungs.append((f"file {durable}", f.read().rstrip("\n") or "<absent>"))
            except OSError:
                rungs.append((f"file {durable}", "<absent>"))
        else:
            rungs.append((f"<settings-home>/machine-local/{pointer_name}", "<skipped: settings-home dir resolved empty>"))

        if home:
            sentinel = os.path.join(home, ".claude", pointer_name)
            try:
                with open(sentinel, "r", encoding="utf-8") as f:
                    rungs.append((f"legacy file {sentinel}", f.read().rstrip("\n") or "<absent>"))
            except OSError:
                rungs.append((f"legacy file {sentinel}", "<absent>"))
        else:
            rungs.append((f"legacy ${{CLAUDE_HOME:-$HOME}}/.claude/{pointer_name}", "<skipped: home resolved empty>"))

    return rungs


def _agent_klabauter_root_rungs(env: dict) -> list[tuple[str, str]]:
    settings_home_dir = _settings_home_dir_from_env(env)
    rungs: list[tuple[str, str]] = []

    if settings_home_dir:
        rungs.append(("registry repos.agent_klabauter", _registry_key(settings_home_dir, AGENT_KLABAUTER_KEY) or "<absent>"))
    else:
        rungs.append(("registry repos.agent_klabauter", "<skipped: settings-home dir resolved empty>"))

    return rungs


def _diagnose_untrusted(root: str, env: dict) -> str:
    home = _home_from_env(env)
    settings_home_dir = _settings_home_dir_from_env(env)
    trusted_prefix = _norm(os.path.join(home, ".claude") + os.sep)
    content_root = _content_root(env)
    agent_klabauter_root = _agent_klabauter_root(env)

    def _flag(val: str, note: str) -> str:
        return f"  <-- EMPTY: {note}" if not val else ""

    lines = [
        f"  resolved root:           {root!r}  (normalized: {_norm(root)!r})",
        f"  home:                    {home!r}"
        + _flag(home, "no CLAUDE_HOME/HOME/USERPROFILE in env"),
        f"  settings-home dir:       {settings_home_dir!r}"
        + _flag(settings_home_dir, "skips every registry/durable-file rung below"),
        f"  marketplace anchor:      {trusted_prefix!r}",
        f"  content_root resolved to: {content_root!r}"
        + _flag(content_root, "every rung below returned nothing"),
    ]
    for label, val in _content_root_rungs(env):
        lines.append(f"      - {label}: {val!r}")
    lines.append(
        f"  agent_klabauter_root resolved to: {agent_klabauter_root!r}"
        + _flag(agent_klabauter_root, "every rung below returned nothing")
    )
    for label, val in _agent_klabauter_root_rungs(env):
        lines.append(f"      - {label}: {val!r}")
    lines.append(f"  published engine anchor: {_published_engine_root(env)!r}")
    for label, val in _published_engine_root_rungs(env):
        lines.append(f"      - {label}: {val!r}")
    lines.append(f"  plugin mirror anchor:    {_plugin_mirror_root(env)!r}")
    lines.append(
        f"      - registry {PLUGIN_MIRROR_LIVE_PATH_KEY}: "
        f"{(_registry_key(settings_home_dir, PLUGIN_MIRROR_LIVE_PATH_KEY) if settings_home_dir else None) or '<absent>'!r}"
    )

    if not home or not settings_home_dir or not content_root or not agent_klabauter_root:
        lines.append(
            "  NOTE: at least one anchor above resolved EMPTY. That is very likely the "
            "actual defect (upstream misresolution), not a genuinely untrusted root. Fix "
            "the empty anchor first -- COORDINATOR_PLUGIN_ROOT_TRUSTED=1 would mask it and "
            "leave this machine on a permanent env-var workaround."
        )

    return "\n".join(lines)


def _at_or_under(root_cmp: str, anchor: str) -> bool:
    """Whether ``root_cmp`` IS ``anchor`` or sits strictly beneath it.

    The registry-resolved anchors (``repos.content_root``, ``repos.agent_klabauter``,
    ``plugin.mirrors.agent-coordinator.live_path``)
    name a content root that is itself a legitimate ``CLAUDE_PLUGIN_ROOT``, not
    merely the parent of one. A strict-descendant-only match trusted
    ``<clone>/coordinator`` while rejecting ``<clone>`` — which is the exact
    spelling a FLAT checkout uses, where the repo root IS the plugin root: the
    published mirror a cloud container registers as a ``directory`` marketplace,
    and every engine bin script invoked with the engine root as its own plugin
    root. Both false-rejected their own operator-registered clone and aborted
    the installer mid-phase with a message that named no empty anchor, because
    none was empty.

    Deliberate divergence from the bash oracle's ``case "$_root" in "$_cc_doe"/*)``
    glob, which is descendant-only. The oracle predates the flat-checkout install
    shape and never had to serve it; reproducing the off-by-one faithfully leaves
    the anchor unable to trust the very directory it names.

    Still purely textual and still narrow: equality only, never the anchor's
    PARENT, and a sibling sharing a name prefix (``<clone>-evil``) matches
    neither arm. The traversal reset in ``is_trusted`` applies unchanged.
    Rejected alternative, recorded so it is not re-proposed as an oversight:
    compare against ``content_root_for(anchor)`` and keep descendants-only.
    Strictly narrower, but it puts a filesystem stat inside a predicate whose
    documented character is purely textual, on the hook hot path. Textual won;
    the widening is one path spelling, and every descendant of these anchors was
    already trusted, so trusting the anchor node itself grants no reachable file
    that was not already reachable.
    """
    return root_cmp == anchor or root_cmp.startswith(anchor + "/")


def _norm_anchor(raw: str) -> str:
    """Normalize one registry/pointer-resolved anchor for TEXTUAL comparison.

    The resolvers strip exactly one trailing "/" from a raw sentinel value. A
    Windows sentinel ending in a BACKSLASH only becomes a trailing slash after
    `_norm`, so it survives that strip and would cause a "//" false-reject.
    Re-strip on Windows only: on POSIX the single-strip behavior is a deliberate
    bash-oracle parity quirk (see test_content_root_only_single_trailing_slash_
    stripped) and must not be broadened.

    Was a third copy of the same
    `os.name == "nt"` re-strip inline in `is_trusted`.
    """
    anchor = _norm(raw)
    if os.name == "nt" and anchor.endswith("/"):
        anchor = anchor[:-1]
    return anchor


def is_trusted(root: str, *, env: dict | None = None) -> bool:
    env = os.environ if env is None else env
    claude_home = _home_from_env(env)
    trusted_prefix = _norm(os.path.join(claude_home, ".claude") + os.sep)
    root_cmp = _norm(root)

    trusted = False
    # `claude_home and` is load-bearing, not defensive noise: with home fully
    # unresolved, `trusted_prefix` degrades to the RELATIVE ".claude/" and a
    # bare "CLAUDE_PLUGIN_ROOT=.claude/x" would be trusted. This repo already
    # treats that relative-join class as a defect elsewhere
    # (test_settings_home_never_relative_when_home_fully_absent), and "anchor 1
    # stays descendants-only" is only as strong as this guard.
    if claude_home and root_cmp.startswith(trusted_prefix):
        trusted = True

    for anchor in (
        _content_root(env),
        _agent_klabauter_root(env),
        _plugin_mirror_root(env),
        _published_engine_root(env),
    ):
        anchor_cmp = _norm_anchor(anchor)
        if anchor_cmp and _at_or_under(root_cmp, anchor_cmp):
            trusted = True

    if "/.." in root_cmp:
        trusted = False

    if env.get("COORDINATOR_PLUGIN_ROOT_TRUSTED", "") == "1":
        trusted = True

    return trusted


def _version_key(name: str) -> tuple:
    return tuple(int(t) if t.isdigit() else -1 for t in name.replace("-", ".").split("."))


def installed_cache_plugin_root(env: dict | None = None) -> str:
    """Newest marketplace-cache install of the plugin, or "" when none exists."""
    env = os.environ if env is None else env
    home = _home_from_env(env)
    if not home:
        return ""
    best_path = ""
    best_key: tuple | None = None
    base = os.path.join(home, ".claude", "plugins", "cache", "agent-coordinator", "coordinator")
    try:
        versions = [d for d in os.listdir(base) if os.path.isdir(os.path.join(base, d))]
    except OSError:
        return ""
    for d in versions:
        key = _version_key(d)
        if best_key is None or key > best_key:
            best_key, best_path = key, os.path.join(base, d)
    return best_path


def resolve_plugin_root(own_root: str, *, env: dict | None = None) -> str:
    """Plugin root for a script that knows only its own location.

    ``CLAUDE_PLUGIN_ROOT`` wins; the Bash tool never exports it. Otherwise the
    root derived from ``__file__`` is used when it is itself an installed cache
    tree, and the newest installed cache is preferred over a source clone.
    """
    env = os.environ if env is None else env
    explicit = env.get("CLAUDE_PLUGIN_ROOT")
    if explicit:
        return explicit
    home = _home_from_env(env)
    cache_prefix = _norm(os.path.join(home, ".claude", "plugins", "cache") + os.sep) if home else ""
    if cache_prefix and _norm(own_root).startswith(cache_prefix):
        return own_root
    return installed_cache_plugin_root(env) or own_root


def coordinator_trusted_root_guard(
    *, mode: str, root: str, site: str = "coordinator root", env: dict | None = None
) -> bool:
    env = os.environ if env is None else env

    if mode not in ("fail-loud", "fail-open"):
        if mode == "":
            raise ValueError(
                "coordinator_trusted_root_guard: mode is REQUIRED "
                "(fail-loud|fail-open) — no default is provided on purpose; "
                "see coordinator/snippets/cc-root-source-guard.md"
            )
        raise ValueError(
            f"coordinator_trusted_root_guard: unrecognized mode={mode!r} "
            "(expected fail-loud|fail-open)"
        )

    if is_trusted(root, env=env):
        return True

    if mode == "fail-loud":
        diagnostics = _diagnose_untrusted(root, env)
        print(
            f"ERROR: {site} '{root}' outside trusted prefix — refusing to source; "
            "re-run python3 <agent-klabauter>/scripts/setup.py -- an anchor below "
            "resolving EMPTY is the defect, and COORDINATOR_PLUGIN_ROOT_TRUSTED=1 "
            "masks it rather than fixing it\n"
            f"{diagnostics}",
            file=sys.stderr,
        )
        raise UntrustedRootError(f"{site} '{root}' outside trusted prefix")

    if root and os.path.isdir(root):
        print(
            f"[coordinator] WARNING: '{root}' outside trusted prefix — "
            f"hook degraded\n{_diagnose_untrusted(root, env)}",
            file=sys.stderr,
        )
    return False


def coordinator_trusted_root_guard_or_exit(
    *, mode: str, root: str, site: str = "coordinator root", env: dict | None = None
) -> bool:
    try:
        return coordinator_trusted_root_guard(mode=mode, root=root, site=site, env=env)
    except UntrustedRootError:
        sys.exit(1)
