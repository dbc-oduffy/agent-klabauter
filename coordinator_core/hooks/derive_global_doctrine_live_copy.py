"""coordinator_core.hooks.derive_global_doctrine_live_copy — PostToolUse
(Write|Edit|MultiEdit|Bash|PowerShell) AND SessionStart op: re-derive the live global
`~/.claude/CLAUDE.md` copy, the live `~/.claude/rules/*.md` mirror, AND the in-plugin
published copy under `coordinator/templates/global-doctrine/`, whenever
their TRACKED sources (in the coordinator-claude doctrine-plane repo) may
have changed. The tracked doctrine source is `global-doctrine/AGENTS.md`
(legacy `CLAUDE.md` only when AGENTS.md is absent); the published copy keeps
the source's own name and the retired templates `CLAUDE.md` is never written.

Arrival note (W4-C5, `docs/plans/2026-09-18-doe-holds-no-scripts.md`): ported
from coordinator-content-repo `coordinator/hooks/scripts/derive-global-doctrine-live-copy.py`
(itself coordinator-claude-repo-resident doctrine content, reached from this
engine the same command/native-door way every sibling hook in this row is).
Shape, per the W4-C1 verdict: command/native-door, `hooks.<name>` op,
payload-dict-in/response-out -- stdin JSON read and `_message_envelope.emit()`
are replaced with `register_op`'s contract and this package's own
`allow_advisory`/`no_advisory` builders. The CHANNEL_STOP-per-drifted-target
shape (up to four independent stderr writes, blank-line-separated, in one
invocation) folds into ONE advisory `Message` per call, its prose lines
joined with `"; "` -- there is no multi-emit channel in the `hooks.<name>`
contract, and unlike the source's own terminal-rendered stderr stream this
engine surfaces at most one advisory per payload.

Repo-root resolution -- REPLACED, not preserved verbatim. The source resolved
`_repo_root()` from `Path(__file__).resolve().parents[3]`: correct there
because that module lived four levels under the coordinator-claude repo root
(`coordinator/hooks/scripts/<file>.py`). This module now lives inside the
ENGINE (a different checkout entirely), so that walk has nothing to anchor
against. Replaced with `_resolve_doctrine_repo_root()` below, an adaptation
of `cater_subagent_start._resolve_role_append_snippet_path`'s /
`provision_report.resolve_plugin_root()`'s own multi-rung plugin-root probe
(CLAUDE_PLUGIN_ROOT env, `<claude_config_dir>/plugins/coordinator-claude` in
both known shapes, content-root pointer) -- ONE LEVEL UP from those probes'
own target (they resolve the coordinator-claude CONTENT root, i.e. the
`coordinator/` subdir; this hook needs the REPO ROOT one level above it,
where `global-doctrine/`, `coordinator/templates/global-doctrine/`, and the
`.coordinator-dev-repo` OSS-clobber sentinel actually live). Every rung
probes for this resolver's OWN artifact (`.coordinator-dev-repo`), never bare
directory existence, per that same precedent's own stated rationale. A
resolution miss at every rung means `_is_dev_repo()` returns False and the
hook no-ops silently -- the identical safe default the source's own gate
already guaranteed on any OSS/non-dev install, so a wrong-but-safe repo-root
guess on the flat/OSS layout (where no distinct "one level up" exists) is
harmless: the sentinel simply is not there either way.

Everything else is unchanged: the mirror direction (TRACKED -> LIVE, never
the reverse), the OSS-clobber gate (`.coordinator-dev-repo`, fail CLOSED on
any uncertainty), the rules-dir copy-in contract (it prunes only `RETIRED_RULE_NAMES`), and the
fail-loud-on-real-failure / silent-when-already-synced contract.

Spec backlink: docs/plans/2026-09-18-doe-holds-no-scripts.md § W4-C5
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Optional

from coordinator_core._settings_home import claude_config_dir
from coordinator_core._hook_envelope import payload_of
from coordinator_core.content_root import read_content_root
from coordinator_core.hooks._envelope import allow_advisory, no_advisory
from coordinator_core.hooks.support.message_envelope import Message, compose, render
from coordinator_core.ipc import register_op

_DEV_SENTINEL_NAME = ".coordinator-dev-repo"


def _artifact_at(root: Path) -> Optional[Path]:
    candidate = root / _DEV_SENTINEL_NAME
    return candidate if candidate.is_file() else None


def _resolve_doctrine_repo_root() -> Optional[Path]:
    import os

    env_root = os.environ.get("CLAUDE_PLUGIN_ROOT")
    if env_root:
        env_path = Path(env_root)
        for candidate_root in (env_path.parent, env_path):
            found = _artifact_at(candidate_root)
            if found is not None:
                return candidate_root

    plugin_base = claude_config_dir() / "plugins" / "coordinator-claude"
    found = _artifact_at(plugin_base)
    if found is not None:
        return plugin_base

    try:
        root_text = read_content_root()
    except OSError:
        root_text = ""
    if root_text:
        root_path = Path(root_text)
        for candidate_root in (root_path, root_path.parent):
            found = _artifact_at(candidate_root)
            if found is not None:
                return candidate_root

    return None


def _tracked_dir(repo_root: Path) -> Path:
    return repo_root / "global-doctrine"


def _tracked_path(repo_root: Path) -> Optional[Path]:
    """The tracked doctrine source file (AGENTS.md first, legacy CLAUDE.md), or None when neither exists."""
    from coordinator_core.install.host_doctrine_slots import doctrine_source_file

    return doctrine_source_file(_tracked_dir(repo_root))


def _is_tracked_source_name(path: Path, repo_root: Path) -> bool:
    """True when `path` is `global-doctrine/<a source name>`, whichever name exists on disk."""
    try:
        base = _tracked_dir(repo_root).resolve()
    except Exception:
        base = _tracked_dir(repo_root)
    if path.parent != base:
        return False
    from coordinator_core.install.host_doctrine_slots import SOURCE_NAMES

    return path.name in SOURCE_NAMES


def _live_path() -> Path:
    return Path.home() / ".claude" / "CLAUDE.md"


def _display_path(path: Path, repo_root: Optional[Path] = None) -> str:
    try:
        relative = path.relative_to(Path.home())
        return f"~/{relative.as_posix()}" if relative.parts else "~"
    except (ValueError, RuntimeError, OSError):
        pass
    if repo_root is not None:
        try:
            return path.relative_to(repo_root).as_posix()
        except (ValueError, RuntimeError, OSError):
            pass
    return str(path)


def _published_path(repo_root: Path, tracked: Path) -> Path:
    return repo_root / "coordinator" / "templates" / "global-doctrine" / tracked.name


def _published_rules_dir(repo_root: Path) -> Path:
    return repo_root / "coordinator" / "templates" / "global-doctrine" / "rules"


def _tracked_rules_dir(repo_root: Path) -> Path:
    return repo_root / "global-doctrine" / "rules"


def _live_rules_dir() -> Path:
    return Path.home() / ".claude" / "rules"


def _tracked_rules_files(repo_root: Path) -> "list[Path]":
    rules_dir = _tracked_rules_dir(repo_root)
    try:
        if not rules_dir.is_dir():
            return []
        return sorted(p for p in rules_dir.iterdir() if p.is_file() and p.suffix == ".md")
    except Exception:
        return []


#: Rule files the consolidated rules doc replaced; every global-doctrine
#: installer prunes them from `~/.claude/rules/` so no box double-loads them.
RETIRED_RULE_NAMES = (
    "context7.md",
    "fleet-friction-reporting.md",
    "workstation-install-verdict.md",
    "cloud-preboot-verdict.md",
)


def prune_retired_rules(
    rules_dir: Path, check_only: bool = False, failed: "Optional[list[str]]" = None
) -> "list[str]":
    """Delete each `RETIRED_RULE_NAMES` file present in `rules_dir`; return the
    names found. Under `check_only` nothing is deleted. A failed unlink is
    not raised; its name is appended to `failed` when given."""
    pruned: "list[str]" = []
    for name in RETIRED_RULE_NAMES:
        target = rules_dir / name
        if not target.is_file():
            continue
        if not check_only:
            try:
                target.unlink()
            except OSError:
                if failed is not None:
                    failed.append(name)
                continue
        pruned.append(name)
    return pruned


#: Superseded rules files removed by explicit name (never pattern) from the live
#: and published rules dirs, only while the tracked dir no longer holds the name.
#: Both names are also in `RETIRED_RULE_NAMES`, whose live-dir prune ignores the tracked gate.
_RETIRED_RULES_FILES = ("context7.md", "fleet-friction-reporting.md")


def _retire_superseded_rules(repo_root: Path, notes: "list[str]") -> None:
    tracked_names = {p.name for p in _tracked_rules_files(repo_root)}
    for name in _RETIRED_RULES_FILES:
        if name in tracked_names:
            continue
        for rules_dir in (_live_rules_dir(), _published_rules_dir(repo_root)):
            target = rules_dir / name
            try:
                if not target.is_file():
                    continue
                target.unlink()
            except Exception:
                notes.append(f"retired rules file not removed: {_display_path(target, repo_root)}")
                continue
            notes.append(f"retired superseded rules file: {_display_path(target, repo_root)}")


def _is_dev_repo(repo_root: Optional[Path]) -> bool:
    if repo_root is None:
        return False
    try:
        return (repo_root / _DEV_SENTINEL_NAME).is_file()
    except Exception:
        return False


def _derive_live_copy(tracked: Path, live: Path, notes: "list[str]", repo_root: Optional[Path] = None) -> bool:
    display = _display_path(live) if repo_root is None else _display_path(live, repo_root)
    try:
        source_bytes = tracked.read_bytes()
    except Exception as exc:
        notes.append(f"tracked unreadable, live unchanged ({exc})")
        return True

    try:
        live_bytes = live.read_bytes()
    except Exception:
        live_bytes = None

    if live_bytes == source_bytes:
        return False

    try:
        live.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(tracked, live)
    except Exception as exc:
        notes.append(f"write failed ({len(source_bytes)}B read OK): {display} ({exc})")
        return True

    notes.append(f"OK {display} ({len(source_bytes)}B)")
    return False


def _published_path_is_tracked(repo_root: Path, published: Path) -> bool:
    """True when the repo index tracks `published`; read from .git/index, no git spawn. Any
    uncertainty (unreadable index, path outside the repo) answers False so nothing is written."""
    try:
        from coordinator_core.git.git_index import locate_entries

        rel = published.relative_to(repo_root).as_posix()
        return rel in (locate_entries(repo_root, [rel]) or {})
    except Exception:
        return False


def _derive_published_copy(tracked: Path, published: Path, notes: "list[str]", repo_root: Path) -> bool:
    """Write the in-repo published copy only when the index tracks it; an untracked path is
    left alone so the hook never leaves dirt that blocks a merge."""
    if not _published_path_is_tracked(repo_root, published):
        return False
    return _derive_live_copy(tracked, published, notes, repo_root)


_COMMAND_TOOLS = frozenset({"Bash", "PowerShell"})
_AUTHORING_TREE_MARKER = "global-doctrine"


def _is_authoring_tree_shell_command(payload: dict) -> bool:
    """A Bash/PowerShell command naming the authoring tree: the shell may have
    written it with no ``file_path`` to key on, so the full derivation runs.
    Substring test only -- callers filter before any filesystem probe."""
    if payload.get("tool_name") not in _COMMAND_TOOLS:
        return False
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    return isinstance(command, str) and _AUTHORING_TREE_MARKER in command


def _source_differs_from_copies(repo_root: Path) -> bool:
    """True when a tracked source is not byte-equal to its `~/.claude` or settings-home copy, or cannot be compared."""
    try:
        from coordinator_core._settings_home import settings_home
        from coordinator_core.install import host_doctrine_slots as slots

        home = slots.live_dir(settings_home())
        tracked = _tracked_path(repo_root)
        pairs = [] if tracked is None else [(tracked, _live_path()), (tracked, home / "AGENTS.md")]
        for rule in _tracked_rules_files(repo_root):
            pairs.append((rule, _live_rules_dir() / rule.name))
            if rule.name == "rules.md":
                pairs.append((rule, home / "rules" / rule.name))
        return any(source.read_bytes() != copy.read_bytes() for source, copy in pairs)
    except Exception:
        return True


_SLOT_CHANGED = frozenset({"created", "added", "updated", "removed"})
_SLOT_QUIET = frozenset({"present", "covered", "absent"})


def _carrying_hosts(slots, live: Path) -> "list[str]":
    seed = slots._seed()
    carrying: "list[str]" = []
    for host in slots.HOSTS:
        try:
            path = slots.slot_path(host)
            if host == "grok":
                state, _ = slots._grok_state(path, live / slots.DOCTRINE_FILE)
                if state in ("link", "file"):
                    carrying.append(host)
            elif seed.DOCTRINE_BEGIN in path.read_bytes().decode("utf-8", errors="surrogateescape"):
                carrying.append(host)
        except (OSError, ValueError):
            continue
    return carrying


def _refresh_host_slots(repo_root: Path, notes: "list[str]") -> None:
    try:
        from coordinator_core._settings_home import settings_home
        from coordinator_core.install import host_doctrine_slots as slots

        source = slots.resolve_source(repo_root / "coordinator")
        if source is None:
            return
        home = settings_home()
        parts: "list[str]" = []
        failed: "list[str]" = []
        try:
            written = [name for name, status in slots.refresh_live_copy(source, home) if status == "written"]
        except (OSError, ValueError) as exc:
            notes.append(f"global doctrine not refreshed: {exc}")
            return
        if written:
            parts.append(f"live copy refreshed ({', '.join(written)})")
        live = slots.live_dir(home)
        carrying = _carrying_hosts(slots, live)
        changed: "list[str]" = []
        if carrying:
            for result in slots.apply_slots(carrying, home):
                if result.status in _SLOT_CHANGED:
                    changed.append(f"{result.host} {result.status}")
                elif result.status not in _SLOT_QUIET:
                    failed.append(f"{result.host} {result.status}" + (f" ({result.note})" if result.note else ""))
        if changed:
            parts.append(f"host slots: {', '.join(changed)}")
        if failed:
            parts.append(f"host slots not updated: {'; '.join(failed)}")
        if parts:
            notes.append("global doctrine " + "; ".join(parts))
    except Exception as exc:
        notes.append(f"global doctrine host slots not refreshed: {exc}")


def evaluate(payload: dict) -> "Optional[Message]":
    if not isinstance(payload, dict):
        return None

    shell_write = _is_authoring_tree_shell_command(payload)
    if payload.get("tool_name") in _COMMAND_TOOLS and not shell_write:
        return None

    repo_root = _resolve_doctrine_repo_root()
    if not _is_dev_repo(repo_root):
        return None
    assert repo_root is not None
    # trap: a command that only reads the tree names it too; rewriting copies on it changes files nobody edited.
    if shell_write and not _source_differs_from_copies(repo_root):
        return None

    hook_event_name = payload.get("hook_event_name")
    if not isinstance(hook_event_name, str):
        hook_event_name = ""

    tool_input = payload.get("tool_input")
    file_path = ""
    if isinstance(tool_input, dict):
        file_path = tool_input.get("file_path", "") or ""
    if not isinstance(file_path, str):
        file_path = ""

    session_start_mode = hook_event_name == "SessionStart" or shell_write

    notes: "list[str]" = []

    if session_start_mode:
        prune_failed: "list[str]" = []
        pruned = prune_retired_rules(_live_rules_dir(), failed=prune_failed)
        if pruned:
            notes.append(f"pruned retired rules {', '.join(pruned)}")
        if prune_failed:
            notes.append(f"could not delete retired rules {', '.join(prune_failed)}")
        tracked = _tracked_path(repo_root)
        if tracked is not None:
            _derive_live_copy(tracked, _live_path(), notes)
            _derive_published_copy(tracked, _published_path(repo_root, tracked), notes, repo_root)
        for rules_tracked in _tracked_rules_files(repo_root):
            rules_live = _live_rules_dir() / rules_tracked.name
            _derive_live_copy(rules_tracked, rules_live, notes)
            _derive_published_copy(
                rules_tracked, _published_rules_dir(repo_root) / rules_tracked.name, notes, repo_root
            )
        _retire_superseded_rules(repo_root, notes)
    else:
        if not file_path:
            return None

        try:
            resolved = Path(file_path).resolve()
        except Exception:
            return None

        if _is_tracked_source_name(resolved, repo_root):
            tracked = _tracked_path(repo_root)
            if tracked is not None:
                _derive_live_copy(tracked, _live_path(), notes)
                _derive_published_copy(tracked, _published_path(repo_root, tracked), notes, repo_root)
        else:
            rules_dir = _tracked_rules_dir(repo_root)
            try:
                rules_dir_resolved = rules_dir.resolve()
            except Exception:
                rules_dir_resolved = rules_dir

            try:
                resolved.relative_to(rules_dir_resolved)
                under_rules_dir = True
            except ValueError:
                under_rules_dir = False

            if under_rules_dir and resolved.suffix == ".md" and resolved.is_file():
                _derive_live_copy(resolved, _live_rules_dir() / resolved.name, notes)
                _derive_published_copy(
                    resolved, _published_rules_dir(repo_root) / resolved.name, notes, repo_root
                )
            else:
                return None

    _refresh_host_slots(repo_root, notes)

    if not notes:
        return None
    return compose("; ".join(notes))


@register_op("hooks.derive_global_doctrine_live_copy")
def _handler(params: dict, repo_root=None) -> dict:
    params = payload_of(params)
    message = evaluate(params)
    if message is None:
        return no_advisory()
    event_name = params.get("hook_event_name")
    return allow_advisory(event_name if isinstance(event_name, str) and event_name else "PostToolUse", render(message))
