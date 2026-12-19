"""coordinator_core.write_guards.guard_doctrine_surface_edits — sentinel-gated deny
on CLAUDE.md, AGENTS.md (`DOCTRINE_BASENAMES`), rules and global-doctrine-copy edits (every target `_doctrine_surface_paths.doctrine_deny_label` labels), advisory on the remaining protected surfaces and privileged configuration.

An edit to any other protected surface lands. The guard returns `additionalContext`
naming the review checks the run answers for itself (always-loaded byte
budget; no unprompted rewrite). Any CLAUDE.md edit by the EM also carries the
strongest-terms "enforce the rule in code or a tripwire, not doctrine prose"
warning, louder for a changelog-shaped addition (dated heading, quoted block).
An EM edit of an existing protected CLAUDE.md, or any edit of a rules file
(`_doctrine_edit_sentinel.is_rules_path`), is denied with `DENY_REASON` unless a fresh
`.coordinator-doctrine-edit-approved` is in the git dir (`sentinel_present`); the
admitted edit still carries the advisory. A dispatched agent's edit of an existing
CLAUDE.md is denied regardless of the sentinel (PM ruling). Both denies are registered
in `deny_registry`. Every other protected surface stays advisory.

Two classes of file are protected, for two distinct reasons; the advisory
text is per-class because a class-1 reason attached to coordinator.local.md
reads as false to anyone who has looked at the file.

CLASS 1 — always-loaded instruction prose. The global CLAUDE.md, the
EM-only operating-doctrine channel, and the repo-root project CLAUDE.md are
injected into every session and every dispatched agent's context. An edit
here changes everyone's instructions, fleet-wide.

CLASS 2 — privileged configuration. coordinator.local.md is NOT
always-loaded prose. Its frontmatter is the repo's privileged-execution and
authority surface:
  - `fast_test_cmd` / `full_test_cmd` and the `*_post_command` keys are
    command strings the ceremony machinery EXECUTES.
  - `fast_tier_unscoped_reason` / `fast_tier_shape` DISCHARGE the Tier-U
    caller-authority check for this repo's literal resolved `fast_test_cmd`.
An edit that narrows the gate command while keeping the declaration that
authorizes it is the one the review looks for.

Negative spec — do NOT "split" this guard by advising on coordinator.local.md's
prose body while skipping its frontmatter keys: the frontmatter is the
executed/authority half.

Shared predicate: `_doctrine_surface_paths.doctrine_deny_label` (also called by the
Bash-write guard) labels CLAUDE.md / AGENTS.md at any depth by exact case-folded
basename (never a substring, so `coordinator-content-repo.md` is not one), every rules root and
the `global-doctrine` / `coordinator/templates/global-doctrine` trees; a labelled
target takes the sentinel-or-deny path below.

Protected surfaces (resolved, symlink-free, absolute real paths; matched
exactly, in addition to the shared predicate):
  - <content-root>/global-doctrine/CLAUDE.md              (class 1)
  - $HOME/.claude/CLAUDE.md              (class 1, the derived live copy)
  - <content-root>/coordinator/snippets/em-operating-doctrine.md  (class 1)
  - <repo-root>/CLAUDE.md          (class 1, repo-root project instructions)
  - <repo-root>/coordinator.local.md                      (class 2)

PLUS, generically (`_foreign_repo_root_surface`): ANY other repo's own
`<its-root>/CLAUDE.md` or `<its-root>/coordinator.local.md`, when the edit
targets it directly regardless of the session's own repo_root; and a DoE
doctrine path edited from a session anchored outside DoE.

Gate
----
`check()` returns None as its first step only after `machine-local set
coordinator.feature.doctrine_edit_gate off` has been run
(`machine_profile.feature_enabled("doctrine_edit_gate")`).

Weakening writes
----------------
A Write/Edit to a machine-local registry file or a Claude settings file that
turns the gate off, lowers a guard level, or turns a coordinator feature off
lands with an advisory naming what it weakens.

A main session `gem_admitted` reports as the verified live holder edits the
`_gem_doctrine_carve_out` surfaces with only the rot-token advisory.
`edit_admitted` is the pure verdict for the bash guard's Edit route: an Edit
is offered for every target except the derived live copy.

Unparseable payload (missing tool_input, no path key, tool not in the guarded
set, or a path outside the protected surfaces) allows silently.

Repo-identity recording
-----------------------
`check()` also calls `coordinator_core.pickup_assemble.compute_repo_identity_gate`
and logs its verdict (MATCH/MISMATCH/UNRESOLVED) via
`_write_repo_identity_advisory_log`, best-effort, to
`<repo-root>/.coordinator-local/coordinator-sessions/<session_id>/repo-identity-gate.log`.
**READ-ONLY and ADVISORY ONLY — see DR-277
(`docs/decisions/DR-277-guards-are-advisory-by-default-two-named.md`).** The
verdict is never consulted by the decision below.

Spec backlink: coordinator-content-repo
  coordinator/hooks/scripts/guard-doctrine-surface-edits.py
Spec backlink (repo identity): pln-a-ceremony-must-not-be-able-to-5e9421
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from coordinator_core import machine_profile, machine_resolver
from coordinator_core._settings_home import LEGACY_SETTINGS_DIR_NAME, SETTINGS_DIR_NAME
from coordinator_core.bounded_io import run_bounded
from coordinator_core.content_root import read_content_root
from coordinator_core.machine_profile import feature_enabled
from coordinator_core.repo_identity_gate import compute_repo_identity_gate
from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.session_hub_path import session_dir_for
from coordinator_core.bash_guards import _write_bump_applicability
from coordinator_core.write_guards._case_fold_path import casefold_path
from coordinator_core.write_guards._gem_doctrine_carve_out import (
    doctrine_root_of,
    gem_admitted,
)
from coordinator_core.write_guards._doctrine_edit_sentinel import (
    DOCTRINE_BASENAMES,
    admit_advisory,
    deny_reason,
    is_rules_path,
    sentinel_present,
)
from coordinator_core.write_guards._doctrine_surface_paths import doctrine_deny_label
from coordinator_core.write_guards._repo_root import resolve_repo_root
from coordinator_core.write_guards._sentinel_write_guard import extract_target_path

CLASS = "hard-deny"
MATCHERS = ["Write", "Edit", "MultiEdit", "NotebookEdit"]
PRIORITY = 127

GENERATES = []

_GUARDED_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")

_GATE_FEATURE = "doctrine_edit_gate"

# Rot-token advisory (B06) -- fires on an edit that ADDS one of three token
# shapes the old text lacked. Shapes and rationale: see plan
# docs/plans/2026-09-26-inbox-blitz-part-b-engine-defects.md, B06 body and
# "Design decisions". A bare numeral ("count-shaped") is deliberately NOT a
# shape here -- it cannot be told apart from ordinary prose numbers at write
# time. Return shape mirrors `wiki_changelog_prose_advisory` (additionalContext
# only; never denies).
_ROT_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_ROT_VERSION_RE = re.compile(r"\bv?\d+\.\d+\.\d+\b")
_ROT_SHA_RE = re.compile(r"\b[0-9a-f]{7,40}\b")


def _rot_sha_candidate_ok(token: str) -> bool:
    has_digit = any(ch.isdigit() for ch in token)
    has_letter = any(ch in "abcdef" for ch in token)
    return has_digit and has_letter


def _rot_tokens(text: str) -> "set[str]":
    if not text:
        return set()
    tokens: "set[str]" = set()
    tokens.update(_ROT_DATE_RE.findall(text))
    tokens.update(_ROT_VERSION_RE.findall(text))
    for match in _ROT_SHA_RE.findall(text):
        if _rot_sha_candidate_ok(match):
            tokens.add(match)
    return tokens


def _rot_old_text(tool_name: str, tool_input: Dict[str, Any], target: str) -> str:
    """The "old side" for the B06 advisory diff.

    Edit -> `old_string`. MultiEdit -> concatenation of each edit's
    `old_string`. Write -> the file's CURRENT on-disk bytes (one read;
    absent/unreadable file treated as empty old text -- the whole `content`
    is then "net-added", which is the correct read for a brand-new file).
    """
    if tool_name == "Edit":
        old_s = tool_input.get("old_string")
        return old_s if isinstance(old_s, str) else ""
    if tool_name == "MultiEdit":
        edits = tool_input.get("edits")
        if not isinstance(edits, list):
            return ""
        parts = []
        for edit in edits:
            if isinstance(edit, dict):
                old_s = edit.get("old_string")
                if isinstance(old_s, str):
                    parts.append(old_s)
        return "\n".join(parts)
    if tool_name == "Write":
        try:
            with open(target, "r", encoding="utf-8") as fh:
                return fh.read()
        except OSError:
            return ""
        except Exception:
            return ""
    return ""


def _rot_new_text(tool_name: str, tool_input: Dict[str, Any]) -> str:
    if tool_name == "Write":
        content = tool_input.get("content")
        return content if isinstance(content, str) else ""
    if tool_name == "Edit":
        new_s = tool_input.get("new_string")
        return new_s if isinstance(new_s, str) else ""
    if tool_name == "MultiEdit":
        edits = tool_input.get("edits")
        if not isinstance(edits, list):
            return ""
        parts = []
        for edit in edits:
            if isinstance(edit, dict):
                new_s = edit.get("new_string")
                if isinstance(new_s, str):
                    parts.append(new_s)
        return "\n".join(parts)
    return ""


def _rot_token_advisory(
    tool_name: str, tool_input: Dict[str, Any], target: str
) -> "Optional[Dict[str, Any]]":
    try:
        new_text = _rot_new_text(tool_name, tool_input)
        if not new_text:
            return None
        old_text = _rot_old_text(tool_name, tool_input, target)
        added = _rot_tokens(new_text) - _rot_tokens(old_text)
        if not added:
            return None
        names = ", ".join(sorted(added))
        reason = (
            "[doctrine-surface guard] advisory: this edit adds a date-, "
            f"version-, or SHA-shaped token ({names}) to a protected "
            "doctrine surface. A pointer to the file that holds the value "
            "does not go stale -- consider linking to it instead of "
            "restating it here."
        )
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "additionalContext": reason,
            }
        }
    except Exception:
        return None


def _norm(path: str) -> str:
    return os.path.realpath(os.path.abspath(path))


def _git_root() -> "str | None":
    try:
        return resolve_repo_root() or None
    except Exception:
        return None


def _home_doctrine_file(name: str) -> "str | None":
    try:
        home = os.path.expanduser("~")
        if not home or home == "~":
            return None
        return _norm(os.path.join(home, ".claude", name))
    except Exception:
        return None


def _home_claude_md() -> "str | None":
    return _home_doctrine_file("CLAUDE.md")


def _home_doctrine_files() -> "list[str]":
    found = (_home_claude_md(), *(_home_doctrine_file(name) for name in DOCTRINE_BASENAMES[1:]))
    return [path for path in found if path]


_CONTENT_ONLY_SURFACES: "tuple[tuple[str, ...], ...]" = (
    *(("global-doctrine", name) for name in DOCTRINE_BASENAMES),
    ("coordinator", "snippets", "em-operating-doctrine.md"),
)

_PER_REPO_SURFACES: "tuple[tuple[str, ...], ...]" = (
    *((name,) for name in DOCTRINE_BASENAMES),
    ("coordinator.local.md",),
)

_content_root_memo: "list[str | None]" = []


def _content_root() -> "str | None":
    if not _content_root_memo:
        try:
            resolved = read_content_root() or None
        except Exception:
            resolved = None
        _content_root_memo.append(_norm(resolved) if resolved else None)
    return _content_root_memo[0]


def _protected_entries(repo_root: "str | None") -> "list[tuple[str, str | None]]":
    """Protected paths paired with the root that owns each (None = the session's repo root).

    TWO SURFACE FAMILIES, AND THEY ANCHOR DIFFERENTLY. `global-doctrine/CLAUDE.md`
    and `coordinator/snippets/em-operating-doctrine.md` exist ONLY in
    coordinator-content-repo, so composing them against the session's own repo root resolves
    to nonexistent paths while the real DoE files sit outside the protected set
    (measured 2026-09-17 from a agent-klabauter session).

      - DoE-ONLY surfaces anchor on `_content_root()`, never on the session's
        repo. One clone of coordinator-content-repo serves the whole box.
      - PER-REPO surfaces (`CLAUDE.md`, `coordinator.local.md`) stay
        anchored on the session's own repo root: every repo has its own copy,
        each governing that repo's sessions.

    An unresolvable content-root pointer drops the DoE-anchored entries and
    lands on the per-repo set rather than on an error.
    """
    entries: "list[tuple[str, str | None]]" = []
    seen: "set[str]" = set()

    def _add(path: str, owning_root: "str | None") -> None:
        if path not in seen:
            seen.add(path)
            entries.append((path, owning_root))

    for home_doctrine in _home_doctrine_files():
        _add(home_doctrine, None)

    content_root = _content_root()
    if content_root:
        for parts in _CONTENT_ONLY_SURFACES:
            try:
                _add(_norm(os.path.join(content_root, *parts)), content_root)
            except Exception:
                pass

    if repo_root:
        for parts in _CONTENT_ONLY_SURFACES + _PER_REPO_SURFACES:
            try:
                _add(_norm(os.path.join(repo_root, *parts)), None)
            except Exception:
                pass

    return entries


def _protected_paths(repo_root: "str | None") -> "list[str]":
    return [path for path, _ in _protected_entries(repo_root)]


_FOREIGN_ROOT_BASENAMES = (*DOCTRINE_BASENAMES, "coordinator.local.md")


def _foreign_repo_root_surface(target: str) -> "str | None":
    basename = os.path.basename(target)
    if basename not in _FOREIGN_ROOT_BASENAMES:
        return None
    try:
        target_root = resolve_repo_root(cwd=os.path.dirname(target)) or None
    except Exception:
        return None
    if not target_root:
        return None
    try:
        if target != _norm(os.path.join(target_root, basename)):
            return None
    except Exception:
        return None
    return _norm(target_root)


def _local_config_path(repo_root: "str | None") -> "str | None":
    if not repo_root:
        return None
    try:
        return _norm(os.path.join(repo_root, "coordinator.local.md"))
    except Exception:
        return None


def _why_protected(is_local_config: bool) -> str:
    if is_local_config:
        return (
            "is this repo's privileged configuration: its frontmatter holds "
            "the command strings the ceremony machinery executes "
            "(fast_test_cmd, full_test_cmd, *_post_command) and the "
            "declarations that discharge the Tier-U authority check for them "
            "(fast_tier_unscoped_reason, fast_tier_shape)"
        )
    return "is always-loaded doctrine"


_REVIEW_CHECKS_DOCTRINE = "Review check: byte budget; no unprompted rewrite."
_REVIEW_CHECKS_CONFIG = (
    "Review check: a narrowed gate command is not paired with the declaration "
    "that authorizes it."
)


def _surface_advisory(target: str, is_local_config: bool) -> str:
    checks = _REVIEW_CHECKS_CONFIG if is_local_config else _REVIEW_CHECKS_DOCTRINE
    return (
        f"{target} "
        f"{_why_protected(is_local_config)}. {checks}"
    )


_STRONGEST_CLAUDE_MD_WARNING = (
    "[doctrine-surface guard] STOP: enforce the rule in code or a tripwire, "
    "not doctrine prose. Instead: a guard or test."
)
_CHANGELOG_SHAPE_WARNING = (
    "[doctrine-surface guard] STOP. This addition is changelog-shaped (a "
    "dated heading or a quoted verbatim block): enforce the rule in code or a "
    "tripwire, not doctrine prose. Alternative: put the rule in a guard or "
    "test and the verbatim in the plan or decision record."
)
_SUBAGENT_DENY_REASON = (
    "[doctrine-surface guard] a dispatched agent may not edit CLAUDE.md or AGENTS.md (PM "
    "ruling). Alternative: report the needed change to the EM."
)
_HEADING_RE = re.compile(r"^\s*#{1,6}\s")
_QUOTE_RE = re.compile(r"^\s*>")


def _changelog_shaped(old: str, new: str) -> bool:
    """Whether the edit ADDS a heading carrying a date/version/SHA token or a blockquote line."""
    old_lines = set(old.splitlines())
    for line in new.splitlines():
        if line in old_lines:
            continue
        if _QUOTE_RE.match(line):
            return True
        if _HEADING_RE.match(line) and _rot_tokens(line):
            return True
    return False


def _caller_is_subagent(payload: Dict[str, Any]) -> bool:
    if payload.get("agent_id"):
        return True
    transcript = payload.get("transcript_path")
    return isinstance(transcript, str) and "subagents" in re.split(r"[\\/]", transcript)


def _subagent_deny(payload: Dict[str, Any]) -> "Optional[Dict[str, Any]]":
    from coordinator_core._hook_envelope import deny
    from coordinator_core.machine_profile import apply_guard_level

    return apply_guard_level(
        "guard-doctrine-surface-edits",
        deny("PreToolUse", _SUBAGENT_DENY_REASON),
        subagent=True,
        session_id=payload.get("session_id") or "",
        cwd=payload.get("cwd"),
    )


_GROWTH_BASELINE = ("tests", "baselines", "always-loaded-surface-bytes.json")


def _surface_bytes(rel: str, text: str) -> int:
    """Byte count the always-loaded ratchet uses: CRLF-normalised UTF-8; a `.py` surface
    counts non-docstring string literals only (falls back to the raw text if unparseable)."""
    text = text.replace("\r\n", "\n")
    if rel.endswith(".py"):
        try:
            import ast

            tree = ast.parse(text)
            docs = set()
            for node in ast.walk(tree):
                if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    first = node.body[0] if node.body else None
                    if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                        docs.add(id(first.value))
            return sum(
                len(n.value.encode("utf-8"))
                for n in ast.walk(tree)
                if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs
            )
        except (SyntaxError, ValueError):
            pass
    return len(text.encode("utf-8"))


def _text_after_edit(tool_name: str, tool_input: Dict[str, Any], before: str) -> "str | None":
    if tool_name == "Write":
        content = tool_input.get("content")
        return content if isinstance(content, str) else None
    if tool_name == "Edit":
        edits = [tool_input]
    elif tool_name == "MultiEdit":
        edits = tool_input.get("edits")
        if not isinstance(edits, list):
            return None
    else:
        return None
    text = before
    for edit in edits:
        if not isinstance(edit, dict):
            return None
        old_s, new_s = edit.get("old_string"), edit.get("new_string")
        if not isinstance(old_s, str) or not isinstance(new_s, str) or old_s not in text:
            return None
        text = text.replace(old_s, new_s) if edit.get("replace_all") else text.replace(old_s, new_s, 1)
    return text


_CEILINGS_CACHE: Dict[str, Any] = {}


def _baseline_ceilings(baseline: Path) -> Any:
    """Parsed `ceilings` of the byte baseline, cached by (path, mtime_ns)."""
    key = (str(baseline), baseline.stat().st_mtime_ns)
    hit = _CEILINGS_CACHE.get("k")
    if hit and hit[0] == key:
        return hit[1]
    ceilings = json.loads(baseline.read_text(encoding="utf-8")).get("ceilings")
    _CEILINGS_CACHE["k"] = (key, ceilings)
    return ceilings


def _growth_advisory(
    tool_name: str, tool_input: Dict[str, Any], target: str, repo_root: "str | None"
) -> "Optional[str]":
    """Advisory text when the edit grows an always-loaded surface listed in the content
    root's byte baseline; None for an equal-size or shrinking edit, a missing baseline, or
    any unreadable input. Never denies."""
    try:
        if not repo_root:
            return None
        from coordinator_core._content_root_primitive import content_root_for

        content = content_root_for(repo_root)
        if content is None:
            return None
        baseline = content.joinpath(*_GROWTH_BASELINE)
        if not baseline.is_file():
            return None
        ceilings = _baseline_ceilings(baseline)
        if not isinstance(ceilings, dict):
            return None
        rel = None
        for base in (Path(repo_root), content.parent):
            try:
                cand = Path(target).relative_to(_norm(str(base))).as_posix()
            except ValueError:
                continue
            if cand in ceilings:
                rel = cand
                break
        if rel is None:
            return None
        with open(target, "r", encoding="utf-8") as fh:
            before = fh.read()
        after = _text_after_edit(tool_name, tool_input, before)
        if after is None:
            return None
        old_n, new_n = _surface_bytes(rel, before), _surface_bytes(rel, after)
        if new_n <= old_n:
            return None
        return (
            f"[doctrine-surface guard] advisory: this edit grows always-loaded surface "
            f"{rel} ({old_n} -> {new_n} bytes). Put the content in a repo-gated hook, "
            "skill or wiki page."
        )
    except Exception:
        return None


def _advisory_envelope(*texts: "Optional[str]") -> Dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "additionalContext": "\n".join(t for t in texts if t),
        }
    }


def _rot_text(advisory: "Optional[Dict[str, Any]]") -> "Optional[str]":
    return advisory["hookSpecificOutput"]["additionalContext"] if advisory else None


def _write_repo_identity_advisory_log(
    repo_root: "str | None", session_id: str, gate_result: Dict[str, Any]
) -> None:
    """Best-effort, non-blocking record of the repo-identity gate verdict
    (plan `docs/plans/2026-08-11-ceremony-closes-against-a-foreign-repo.md`
    § C4).

    **DR-277 (`docs/decisions/DR-277-guards-are-advisory-by-default-two-named.md`):
    the verdict computed here is recorded ONLY — it is NEVER consulted by
    `check()`, on MISMATCH or on any other verdict.** A hard block on repo
    identity needs its own named DR-277 carve-out, not a quiet upgrade of this
    log call.

    Wrapped so any failure (including no resolvable repo root or session id)
    can NEVER change the decision.
    """
    if not repo_root or not session_id:
        return
    log_dir = session_dir_for(resolve_git_common_dir(repo_root), session_id)

    def _write() -> None:
        # NEVER mkdir here: an advisory log line minting a session directory
        # for whatever `session_id` it is handed manufactured phantom sessions
        # into the corpus `liveness.live_session_ids` reads (nine such dirs by
        # 2026-08-19). A real session's directory is created by `core.init`;
        # absent it, there is no session to annotate. Pinned by
        # `test_advisory_log_never_creates_a_session_dir`.
        if not log_dir.is_dir():
            return
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with open(log_dir / "repo-identity-gate.log", "a", encoding="utf-8", newline="\n") as fh:
            fh.write(
                f"{ts} | gates.repo_identity | verdict={gate_result['verdict']} | "
                f"{gate_result['message']}\n"
            )

    try:
        # A kernel-blocked stat/open drops the log line; the hook is never held.
        run_bounded(f"repo-identity-log:{log_dir}", _write, deadline=0.4, default=None)
    except OSError as exc:
        print(
            "guard_doctrine_surface_edits: repo-identity advisory-log write "
            f"failed (decision unaffected): {exc}",
            file=sys.stderr,
        )

_IDENTITY_LOG_INTERVAL_S = 60.0
_identity_logged_at: "Dict[tuple, float]" = {}


def _record_repo_identity(repo_root: "str | None", session_id: str) -> None:
    """Log the repo-identity verdict at most once per interval per (repo, session), and only
    when the session directory exists. The gate scans the whole harness registry (hundreds of
    ms), so it runs only when a line would actually be written."""
    if not repo_root or not session_id:
        return
    try:
        log_dir = session_dir_for(resolve_git_common_dir(repo_root), session_id)
        if not log_dir.is_dir():
            return
        key = (repo_root, session_id)
        now = time.monotonic()
        last = _identity_logged_at.get(key)
        if last is not None and now - last < _IDENTITY_LOG_INTERVAL_S:
            return
        _identity_logged_at[key] = now
    except Exception:
        return
    gate = compute_repo_identity_gate(Path(repo_root), session_id)
    _write_repo_identity_advisory_log(repo_root, session_id, gate)


_PRIVILEGED_KEY_RE = re.compile(
    r"^[ \t]*[\w-]*(?:_cmd|_reason|_post_command|_shape)[ \t]*:", re.MULTILINE
)


def _edit_texts(tool_name: str, tool_input: Dict[str, Any], target: str) -> "tuple[str, str]":
    return (
        _rot_old_text(tool_name, tool_input, target),
        _rot_new_text(tool_name, tool_input),
    )


def _is_unprivileged_config_edit(
    tool_name: str, tool_input: Dict[str, Any], target: str
) -> bool:
    """`coordinator.local.md` edit that writes `project_type` and neither
    reads nor writes a `*_cmd`, `*_reason`, `*_post_command`, or `*_shape`
    key: no execution or authority surface moves."""
    old, new = _edit_texts(tool_name, tool_input, target)
    if "project_type" not in new:
        return False
    return not (_PRIVILEGED_KEY_RE.search(old) or _PRIVILEGED_KEY_RE.search(new))


def _is_first_time_create(tool_name: str, tool_input: Dict[str, Any], target: str) -> bool:
    """A Write that creates a missing CLAUDE.md, or a missing
    `coordinator.local.md` with no privileged keys (onboarding renders)."""
    if tool_name != "Write" or os.path.lexists(target):
        return False
    base = os.path.basename(target)
    if base in DOCTRINE_BASENAMES:
        return True
    return base == "coordinator.local.md" and _is_unprivileged_config_edit(
        tool_name, tool_input, target
    )


_GATE_KEY = "coordinator.feature." + _GATE_FEATURE


def _gate_value(text: str) -> "str | None":
    parsed = machine_resolver._parse_toml_text(text)
    value = machine_resolver._flatten(parsed).get(_GATE_KEY)
    if value is None:
        return None
    return str(value).strip().lower()


def _registry_text_after(tool_name: str, tool_input: Dict[str, Any], before: str) -> str:
    if tool_name == "Write":
        content = tool_input.get("content")
        return content if isinstance(content, str) else before
    edits = [tool_input] if tool_name == "Edit" else (tool_input.get("edits") or [])
    text = before
    for edit in edits:
        if not isinstance(edit, dict):
            continue
        old, new = edit.get("old_string"), edit.get("new_string")
        if not isinstance(old, str) or not isinstance(new, str) or old not in text:
            continue
        text = text.replace(old, new) if edit.get("replace_all") else text.replace(old, new, 1)
    return text


_OFF_WORDS = frozenset({"off", "false", "0", "no"})
_LEVEL_RANK = {name: len(machine_profile.LEVELS) - i for i, name in enumerate(machine_profile.LEVELS)}
_SETTINGS_NAMES = frozenset({"settings.json", "settings.local.json"})
_ENV_FEATURE_PREFIX = "MACHINE_LOCAL_COORDINATOR_FEATURE_"
_ENV_LEVEL_PREFIX = "MACHINE_LOCAL_COORDINATOR_GUARD_LEVEL"


def _level_of(flat: Dict[str, Any], name: str) -> str:
    """Effective level of guard `name` ('' = global) in a flattened registry."""
    def valid(key: str) -> "str | None":
        value = str(flat.get(key, "")).strip().lower()
        return value if value in _LEVEL_RANK else None

    glob = valid(machine_profile.LEVEL_KEY) or "warn"
    if not name:
        return glob
    return (
        valid(machine_profile.LEVEL_KEY + "." + name)
        or machine_profile.GUARD_DEFAULT_LEVEL.get(name)
        or glob
    )


def _registry_weakening(before: str, after: str) -> "str | None":
    flat_b = machine_resolver._flatten(machine_resolver._parse_toml_text(before))
    flat_a = machine_resolver._flatten(machine_resolver._parse_toml_text(after))
    if _gate_value(after) == "off" and _gate_value(before) != "off":
        return "turns off the doctrine-edit gate"
    prefix = machine_profile.LEVEL_KEY + "."
    names = {""} | {
        k[len(prefix):] for k in (*flat_a, *flat_b) if k.startswith(prefix)
    }
    for name in names:
        if _LEVEL_RANK[_level_of(flat_a, name)] < _LEVEL_RANK[_level_of(flat_b, name)]:
            return "lowers the guard level"
    return None


def _settings_dirs() -> "set[str]":
    home = os.path.expanduser("~")
    dirs = {
        os.path.join(home, ".claude"),
        os.path.join(home, SETTINGS_DIR_NAME),
        os.path.join(home, LEGACY_SETTINGS_DIR_NAME),
    }
    for var in ("COORDINATOR_SETTINGS_HOME", "CLAUDE_HOME", "CLAUDE_CONFIG_DIR"):
        if os.environ.get(var):
            dirs.add(os.environ[var])
    return {_norm(d) for d in dirs}


def _is_settings_file(target: str) -> bool:
    if os.path.basename(target).lower() not in _SETTINGS_NAMES:
        return False
    parent = os.path.dirname(target)
    return os.path.basename(parent).lower() == ".claude" or parent in _settings_dirs()


def _env_block(text: str) -> Dict[str, Any]:
    try:
        env = json.loads(text).get("env")
    except (ValueError, AttributeError):
        return {}
    return env if isinstance(env, dict) else {}


def _settings_weakening(before: str, after: str) -> "str | None":
    env_b, env_a = _env_block(before), _env_block(after)
    for key, value in env_a.items():
        key_u = str(key).upper()
        new = str(value).strip().lower()
        old = str(env_b.get(key, "")).strip().lower()
        if key_u.startswith(_ENV_FEATURE_PREFIX) and new in _OFF_WORDS and old not in _OFF_WORDS:
            return "turns off a coordinator feature"
        if key_u.startswith(_ENV_LEVEL_PREFIX) and new in _LEVEL_RANK:
            suffix = str(key)[len(_ENV_LEVEL_PREFIX):].lstrip("_").lower().replace("_", "-")
            base = old if old in _LEVEL_RANK else machine_profile.guard_level(suffix) if suffix else (
                machine_profile._explicit(machine_profile.LEVEL_KEY, machine_profile.LEVELS) or "warn"
            )
            if _LEVEL_RANK[new] < _LEVEL_RANK[base]:
                return "lowers the guard level"
    return None


def _weakening_write(tool_name: str, tool_input: Dict[str, Any], target: str) -> "str | None":
    """What a Write/Edit/MultiEdit to a machine-local registry file or a Claude
    settings file newly weakens (gate off, guard level lowered, feature env
    off), else None. Judged on the simulated result against the file as it is."""
    try:
        reg_dir = machine_resolver.registry_dir()
        is_registry = target in {_norm(str(reg_dir / n)) for n in ("registry.local.toml", "registry.toml")}
    except Exception:
        is_registry = False
    if not is_registry and not _is_settings_file(target):
        return None
    try:
        with open(target, "r", encoding="utf-8") as fh:
            before = fh.read()
    except OSError:
        before = ""
    after = _registry_text_after(tool_name, tool_input, before)
    try:
        if is_registry:
            return _registry_weakening(before, after)
        return _settings_weakening(before, after)
    except Exception:
        return None


def _weakening_advisory(what: str) -> str:
    return (
        f"[doctrine-surface guard] advisory: this edit {what}. "
        "Review check: the change was asked for."
    )


def _anchor_inside(payload: Dict[str, Any], root: str) -> "bool | None":
    """Whether the session's launch anchor is at or under ``root``; None when no anchor resolves."""
    anchor = _write_bump_applicability.resolve_launch_anchor(
        payload.get("session_id") or "", cwd=payload.get("cwd")
    )
    if not anchor:
        return None
    folded = casefold_path(os.path.realpath(anchor)).rstrip("/")
    folded_root = casefold_path(os.path.realpath(root)).rstrip("/")
    return folded == folded_root or folded.startswith(folded_root + "/")


def _match_protected(
    target: str, repo_root: "str | None", payload: Dict[str, Any]
) -> "tuple[bool, str | None]":
    """(matched, owning root): a protected entry, a foreign repo-root surface,
    or a DoE doctrine path edited from a session anchored outside DoE."""
    for path, entry_root in _protected_entries(repo_root):
        if target == path:
            return True, entry_root
    foreign_root = _foreign_repo_root_surface(target)
    if foreign_root is not None:
        return True, foreign_root
    try:
        doc_root = doctrine_root_of(target)
        if doc_root and _anchor_inside(payload, doc_root) is False:
            return True, _norm(doc_root)
    except Exception:
        pass
    return False, None


def _admit_advisory(payload: Dict[str, Any], target: str = "") -> str:
    return admit_advisory(payload.get("cwd") or "", (target,) if target else ())


def _doctrine_deny(payload: Dict[str, Any], target: str = "") -> "Optional[Dict[str, Any]]":
    from coordinator_core._hook_envelope import deny
    from coordinator_core.machine_profile import apply_guard_level

    return apply_guard_level(
        "guard-doctrine-surface-edits",
        deny("PreToolUse", deny_reason(payload.get("cwd") or "", (target,) if target else ())),
        session_id=payload.get("session_id") or "",
        cwd=payload.get("cwd"),
    )


def edit_admitted(payload: Dict[str, Any], target: str) -> bool:
    """Whether an Edit on ``target`` is open to this caller: every path except the derived live copy.

    Pure: reads nothing but the derived-copy check; writes and unlinks nothing.
    """
    try:
        from coordinator_core.write_guards import block_derived_global_doctrine_write as derived

        return not derived._is_derived_live_copy(target)
    except Exception:
        return False


def check(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not feature_enabled(_GATE_FEATURE):
        return None

    tool_name = payload.get("tool_name", "")
    if tool_name not in _GUARDED_TOOLS:
        return None

    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None

    target_raw = extract_target_path(tool_input)
    if not target_raw:
        return None

    try:
        target = _norm(target_raw)
    except Exception:
        return None

    repo_root = _git_root()

    # Advisory `gates.repo_identity` fact; the verdict never reaches the decision (DR-277).
    session_id = payload.get("session_id") or ""
    _record_repo_identity(repo_root, session_id)

    weakened = _weakening_write(tool_name, tool_input, target)
    if weakened:
        return _advisory_envelope(_weakening_advisory(weakened))

    growth = _growth_advisory(tool_name, tool_input, target, repo_root)

    if gem_admitted(payload, target):
        rot = _rot_token_advisory(tool_name, tool_input, target)
        return _advisory_envelope(_rot_text(rot), growth) if growth else rot

    matched, _owning_root = _match_protected(target, repo_root, payload)
    rules = is_rules_path(target)
    shared_label = doctrine_deny_label(target)
    if not matched and not rules and shared_label is None:
        return _advisory_envelope(growth) if growth else None

    rot = _rot_token_advisory(tool_name, tool_input, target)

    basename = os.path.basename(target)
    if rules:
        if _caller_is_subagent(payload):
            return _subagent_deny(payload)
        if sentinel_present(payload.get("cwd") or "", (target,)):
            return _advisory_envelope(
                _admit_advisory(payload, target), _surface_advisory(target_raw, False), _rot_text(rot), growth
            )
        return _doctrine_deny(payload, target)
    is_local_config = basename == "coordinator.local.md"
    if _is_first_time_create(tool_name, tool_input, target):
        return None
    if is_local_config and _is_unprivileged_config_edit(tool_name, tool_input, target):
        return _advisory_envelope(growth) if growth else None

    is_doctrine_file = basename in DOCTRINE_BASENAMES or shared_label is not None
    if is_doctrine_file and _caller_is_subagent(payload):
        return _subagent_deny(payload)

    if is_doctrine_file and not sentinel_present(payload.get("cwd") or "", (target,)):
        return _doctrine_deny(payload, target)

    strong = None
    if not is_local_config:
        old, new = _edit_texts(tool_name, tool_input, target)
        if _changelog_shaped(old, new):
            strong = _CHANGELOG_SHAPE_WARNING
        elif is_doctrine_file:
            strong = _STRONGEST_CLAUDE_MD_WARNING

    return _advisory_envelope(
        _admit_advisory(payload, target) if is_doctrine_file else None,
        strong,
        _surface_advisory(target_raw, is_local_config),
        _rot_text(rot),
        growth,
    )
