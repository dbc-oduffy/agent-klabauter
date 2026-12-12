"""coordinator_core.write_guards.block_derived_global_doctrine_write — advisory
guard for a direct write to the DERIVED live global-doctrine copy
(``~/.claude/CLAUDE.md``).

Purpose (the failure this closes): of the four ``CLAUDE.md``-class surfaces,
global doctrine is AUTHORED at ``global-doctrine/AGENTS.md`` (legacy
``CLAUDE.md`` while AGENTS.md is absent) in the coordinator-content-repo repo; files directly
under ``<settings_home()>/global-doctrine/`` are the derived live copy; ``coordinator/hooks/scripts/derive-global-doctrine-live-copy.py`` (a
PostToolUse hook, coordinator-content-repo repo) re-derives ``~/.claude/CLAUDE.md`` from it
on every matching write to the authoring copy. There is no ``--plugin-dir``-
style live resolution for the derived copy the way there is for
``skills/``/``hooks/``/``bin/``/``lib/`` — it is a plain file, kept in sync
only by that one hook firing.

So an agent that edits ``~/.claude/CLAUDE.md`` directly gets NO error, sees
the edit land, and has it silently overwritten the next time the derivation
hook fires — the work vanishes with no signal at the moment of loss. This is
a distinct failure from authority (``block_unauthorized_claude_md_write``, a
DIFFERENT guard governing WHICH agent may write a CLAUDE.md-class surface)
and from size (``check_claude_md_size``): this guard is about SURFACE
ROUTING — which of the four copies is the authoring one — and fires
regardless of who is writing or how large the edit is.

Verdict: ``check`` builds a deny envelope, and ``machine_profile.apply_guard_level``
resolves it to a log-only advisory, because ``deny_registry.ADVISORY_BY_RULING`` lists
this guard. The registered deny on ``~/.claude/CLAUDE.md`` is
``guard_doctrine_surface_edits``.

Exact target set (do NOT widen): the derived surfaces
``<home>/.claude/CLAUDE.md`` and direct ``*.md`` children of
``<home>/.claude/rules/`` (authored at ``global-doctrine/rules/<file>``), for every plausible home root this host's
``Path.home()``/``~`` could resolve to (``HOME``, ``USERPROFILE``,
``os.path.expanduser("~")``), plus ``<claude_config_dir()>/CLAUDE.md``
(``CLAUDE_CONFIG_DIR``, else ``home_dir() / ".claude"``; ``CLAUDE_HOME`` names
the PARENT of ``.claude``, never ``.claude`` itself). Deliberately NOT
``coordinator_core.claude_md_budget.is_claude_md_class``/
``is_governed_claude_md`` — both of those predicates ALSO match
``global-doctrine/CLAUDE.md`` (the authoring surface, where writes are
correct), DoE's ``coordinator/CLAUDE.md`` (dev-repo-sentinel gated, also an
authoring surface), the two ``coordinator/snippets/*.md`` surfaces, and any
repo-root project ``CLAUDE.md`` — none of those are derived, and firing on
them would block legitimate authoring, which is worse than the defect this
guard closes. This module intentionally does NOT reuse either predicate;
widening it to do so would reopen exactly that over-fire.

Matching is pure STRING normalization (backslash -> forward-slash,
Unicode casefold), never ``Path.resolve()``: a ``Path(...).resolve()``
comparison interprets a Windows-separator string literally on a POSIX
interpreter (a single odd path segment relative to cwd, not a drive-rooted
path), which would make a Windows-shaped payload UNMATCHABLE on this
guard's own macOS/Linux CI. String normalization first — mirroring
``block_dev_side_mirror_wiki``'s own ``_expand_tilde``/backslash-normalize
discipline, not ``block_home_dir_memo_delivery``'s
``contained_path``/``Path.resolve()`` discipline — is what keeps a
Windows-separator-form payload testable from a POSIX interpreter (see this
module's own test file for a same-host Windows-separator assertion, no
``WindowsPath`` construction required).

No ``agent_id`` gate: unlike ``block_unauthorized_claude_md_write`` (an
authority question, scoped to the dispatched-subagent path DR-104's evidence
is about), this is a ROUTING question that applies identically whether the
EM or a dispatched subagent performs the write — an EM unaware of the
re-derivation hook loses the edit exactly the same way a subagent does.

Deny text: leads with the alternative (edit the authoring copy in the
Coordinator-content-repo repo, path resolved via ``coordinator_core.machine_resolver.
registry_get("repos.content_root")`` at message-render time, never a literal),
then states the consequence (silent overwrite, no error, no signal) without
overstating severity — this guard defends against an EAGER edit landing in
the wrong place, not a hostile one.

PRIORITY reasoning (all three CLAUDE.md-class guards can match
``~/.claude/CLAUDE.md``; in the hard-deny phase the first non-None ``check``
wins): this guard is PRIORITY 10, ahead of ``check_claude_md_size`` (15) and
``block_unauthorized_claude_md_write`` (45). The routing defect this guard
names is true unconditionally — regardless of the edit's size or the
writer's authorization — and is the MORE FUNDAMENTAL problem: an edit to the
wrong file is going to vanish whether or not it is oversized, and whether or
not its author holds a grant. Telling the agent "you are editing a copy that
gets silently overwritten" first is strictly more useful than either "this
edit is too big" or "you lack a grant" for an edit that is going to be lost
either way; those two guards' own conditions become moot once this one has
already redirected the agent to the authoring surface.

Override env var: ``COORDINATOR_OVERRIDE_DERIVED_GLOBAL_DOCTRINE_WRITE``,
following the same rare-use escape-hatch convention every sibling
write_guards module carries (see ``INTERFACE.md`` fidelity rule 3).

Spec backlink: coordinator-content-repo coordinator/hooks/scripts/
  derive-global-doctrine-live-copy.py (the derivation this guard protects);
  coordinator-content-repo CLAUDE.md "Four CLAUDE.md-class surfaces, one trap" (the failure
  this guard names).
Precedent (module shape — derived-vs-authoring routing, not authority):
  coordinator_core/write_guards/block_dev_side_mirror_wiki.py.
Distinct from (do not conflate): coordinator_core/write_guards/
  block_unauthorized_claude_md_write.py (authority, not routing).
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

from coordinator_core._settings_home import claude_config_dir
from coordinator_core.bash_guards._helpers import operator_override_note
from coordinator_core.machine_resolver import registry_get
from coordinator_core.machine_profile import apply_guard_level
from coordinator_core.write_guards._guard_level import doctrine_surface_risk

CLASS = "hard-deny"
MATCHERS = ["Write", "Edit", "MultiEdit", "NotebookEdit"]
PRIORITY = 10

_INTERCEPTED_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}

_OVERRIDE_ENV_VAR = "COORDINATOR_OVERRIDE_DERIVED_GLOBAL_DOCTRINE_WRITE"

#: NEGATIVE-SPEC: there is deliberately no literal fallback root here. A
#: message that fabricates a path for an unregistered root hands the reader
#: somewhere that does not exist — and a codename literal in that position
#: publishes as a redaction placeholder naming nothing at all. When the
#: registry lookup fails, `_deny_reason` names the registry key the operator
#: sets instead of inventing a location.


def _extract_file_path(payload: Dict[str, Any]) -> str:
    tool_input = payload.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        return ""
    return tool_input.get("file_path") or tool_input.get("notebook_path") or ""


def _normalize(p: str) -> str:
    return p.replace("\\", "/").casefold()


def _home_candidates() -> List[str]:
    """Every plausible operator-home root this host's ``Path.home()``/``~``
    could resolve to — union of ``HOME``, ``USERPROFILE``, and
    ``os.path.expanduser("~")`` — mirroring
    ``block_home_dir_memo_delivery._guarded_roots``'s own union discipline,
    since the derivation hook's own live-copy path
    (``derive-global-doctrine-live-copy.py``'s ``_live_path``,
    ``Path.home() / ".claude" / "CLAUDE.md"``) is itself ``Path.home()``-
    anchored, and ``Path.home()`` consults these same variables depending on
    platform."""
    homes: List[str] = []
    for env_key in ("HOME", "USERPROFILE"):
        val = os.environ.get(env_key, "")
        if val and val.strip():
            homes.append(val.strip())
    try:
        expanded = os.path.expanduser("~")
        if expanded and expanded != "~":
            homes.append(expanded)
    except Exception:
        pass

    seen = set()
    out: List[str] = []
    for h in homes:
        key = _normalize(h)
        if key not in seen:
            seen.add(key)
            out.append(h)
    return out


def _expand_tilde(file_path: str, home: str) -> str:
    if file_path in ("~", "~/", "~\\"):
        return home
    if file_path.startswith("~/") or file_path.startswith("~\\"):
        return home.rstrip("/\\") + "/" + file_path[2:]
    return file_path


def _derived_live_target_suffixes() -> List[str]:
    """Normalized candidate strings for the ONE derived surface this guard
    governs — ``<home>/.claude/CLAUDE.md`` for every home root
    ``_home_candidates`` resolves, plus ``<claude_config_dir()>/CLAUDE.md``
    (Convention A: ``CLAUDE_HOME`` is the parent of ``.claude``)."""
    targets: List[str] = []
    for home in _home_candidates():
        targets.append(_normalize(home.rstrip("/\\") + "/.claude/CLAUDE.md"))

    try:
        targets.append(_normalize(str(claude_config_dir()).rstrip("/\\") + "/CLAUDE.md"))
    except Exception:
        pass

    seen = set()
    out: List[str] = []
    for t in targets:
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out


def _derived_rules_dirs() -> List[str]:
    """Normalized ``rules/`` directory prefixes (trailing slash) of the derived
    live copy: ``<home>/.claude/rules/`` per home root, plus
    ``<claude_config_dir()>/rules/``."""
    dirs: List[str] = []
    for home in _home_candidates():
        dirs.append(_normalize(home.rstrip("/\\") + "/.claude/rules/"))
    try:
        dirs.append(_normalize(str(claude_config_dir()).rstrip("/\\") + "/rules/"))
    except Exception:
        pass
    return list(dict.fromkeys(dirs))


_LIVE_SURFACE_PREFIX = "live/"


def _live_copy_dir() -> Optional[str]:
    """Normalized ``<settings_home()>/global-doctrine/`` prefix (trailing slash), the
    refreshed live copy the host slots render from; None when the settings home is unresolvable."""
    try:
        from coordinator_core._settings_home import settings_home

        return _normalize(str(settings_home()).rstrip("/\\") + "/global-doctrine/")
    except Exception:
        return None


def _derived_surface(file_path: str) -> Optional[str]:
    """Name of the derived surface ``file_path`` is, else ``None``: ``CLAUDE.md``,
    ``rules/<file>.md`` (direct children of the live rules dir), or
    ``live/<file>.md`` (direct children of ``<settings_home()>/global-doctrine/``)."""
    if not file_path:
        return None

    expanded = file_path
    if file_path.startswith("~"):
        homes = _home_candidates()
        if homes:
            expanded = _expand_tilde(file_path, homes[0])

    normalized = _normalize(expanded)
    if normalized in _derived_live_target_suffixes():
        return "CLAUDE.md"
    live_dir = _live_copy_dir()
    if live_dir and normalized.startswith(live_dir):
        name = normalized[len(live_dir):]
        if name.endswith(".md") and "/" not in name and name != ".md":
            return _LIVE_SURFACE_PREFIX + expanded.replace("\\", "/").rsplit("/", 1)[-1]
    for prefix in _derived_rules_dirs():
        if normalized.startswith(prefix):
            name = normalized[len(prefix):]
            if name.endswith(".md") and "/" not in name and name != ".md":
                original = expanded.replace("\\", "/").rsplit("/", 1)[-1]
                return "rules/" + original
    return None


def _is_derived_live_copy(file_path: str) -> bool:
    """The derived ``CLAUDE.md`` or a file directly under the settings-home live copy;
    ``edit_admitted`` in ``guard_doctrine_surface_edits`` relies on live ``rules/`` files being
    admitted for its own gate."""
    surface = _derived_surface(file_path)
    return surface == "CLAUDE.md" or (surface is not None and surface.startswith(_LIVE_SURFACE_PREFIX))


def _authoring_name(root: Optional[str]) -> str:
    """The doctrine source file name under ``<root>/global-doctrine``: AGENTS.md first, legacy
    CLAUDE.md when only that exists, AGENTS.md when neither is readable."""
    if root:
        try:
            from pathlib import Path

            from coordinator_core.install.host_doctrine_slots import doctrine_source_file

            found = doctrine_source_file(Path(root) / "global-doctrine")
            if found is not None:
                return found.name
        except Exception:
            pass
    return "AGENTS.md"


def _authoring_path() -> Optional[str]:
    root = registry_get("repos.content_root")
    if not root:
        return None
    return root.replace("\\", "/").rstrip("/") + "/global-doctrine/" + _authoring_name(root)


def _is_dev_install() -> bool:
    """True only where a registered repo carries the ``.coordinator-dev-repo``
    sentinel; elsewhere the derived copy is the only copy and no re-derive occurs."""
    try:
        from coordinator_core._fleet_names import doctrine_repo_name

        return doctrine_repo_name() is not None
    except Exception:
        return False


def _deny_reason(payload: Optional[Dict[str, Any]] = None) -> str:
    _note = operator_override_note(_OVERRIDE_ENV_VAR, payload=payload)
    return (
        "BLOCKED: derived copy; edits are overwritten, no error.\n"
        f"Edit instead: `<repos.content_root>/global-doctrine/{_authoring_name(registry_get('repos.content_root'))}`"
        + ("\n\n" + _note if _note else "")
    )


def check(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if os.environ.get(_OVERRIDE_ENV_VAR, "0") == "1":
        return None

    tool_name = payload.get("tool_name") or ""
    if tool_name not in _INTERCEPTED_TOOLS:
        return None

    file_path = _extract_file_path(payload)
    if not file_path:
        return None

    surface = _derived_surface(file_path)
    if surface is None:
        return None

    if _authoring_path() is None or not _is_dev_install():
        return None

    what = "The derived global-doctrine copy is re-derived from its authoring copy, so this edit may be overwritten."
    if surface == "CLAUDE.md" or surface.startswith(_LIVE_SURFACE_PREFIX):
        what += f" Author it at global-doctrine/{_authoring_name(registry_get('repos.content_root'))}."
    else:
        what += f" Author it at global-doctrine/{surface}."

    denial = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": _deny_reason(payload),
        }
    }
    return apply_guard_level(
        "block-derived-global-doctrine-write",
        denial,
        risk=doctrine_surface_risk(what),
    )
