"""coordinator_core.write_guards.guard_memory_store_cap — hard-deny guard.

Discharges AC14 of coordinator-content-repo's
``docs/plans/2026-07-30-boot-doctrine-cut-and-refill-gate.md`` (chunk C12).
``MEMORY.md`` is the one always-on boot surface previously governed by pure
prose (``coordinator/commands/update-docs.md``'s "a pointer index, not a
state mirror" hygiene note) with no enforcing artifact — the discharge test
failing in the open. This guard is that artifact.

Scope: ``<home>/.claude/projects/<any-slug>/memory/**`` — Claude Code's
native per-project auto-memory store. ``<any-slug>`` is a wildcard segment
(one auto-memory directory per project the harness has ever rooted a session
in), which is why this guard cannot reuse
``coordinator_core.ops._path_guard.contained_path`` against a fixed root list
the way its nearest twin does; containment is checked against the coarser
``<home>/.claude/projects`` root and the wildcard segment is then matched by
relative-path shape (exactly three parts: ``<slug>/memory/<filename>``) —
this bounds the guard to direct children of a project's ``memory/`` dir,
never a deeper nesting, matching AC14's two-file-shape universe (the index
file and its sibling body files).

Four limits (AC14 owns the numbers; restated here because this module
implements against them): ``MEMORY.md`` <= 1,000 B; <= 5 index rows (lines
starting ``"- "``); <= 100 chars per index row; each sibling ``<slug>.md``
body file <= 800 B. Row-count and byte-count are both needed — a byte cap
alone admits 20 bloated rows, a row cap alone admits 51 terse ones.

Home resolution: copied from
``coordinator_core.write_guards.block_home_dir_memo_delivery`` (fidelity
rule 8 / the C12 body's explicit instruction to reuse that guard's idiom
rather than inventing one) — union of ``USERPROFILE``, ``HOME``,
``Path.home()``, plus ``claude_config_dir()`` (CLAUDE_HOME names the parent
of ``.claude``), never a first-wins chain (a Git-Bash ``HOME``/``USERPROFILE`` divergence on
Windows must never open a hole). Also copies that guard's case-fold fix:
``os.path.normcase`` is a no-op on POSIX (macOS included), so the roots and
candidate are additionally casefolded via the shared
``coordinator_core.write_guards._case_fold_path.casefold_path`` helper
before ``contained_path``'s (case-sensitive) ``relative_to`` comparison —
without it, a case-varied write (e.g. ``Memory/MEMORY.md`` instead of
``memory/MEMORY.md``) lands inside the same real guarded directory on
case-insensitive-but-case-preserving APFS while the string match misses it.
(Review: code-reviewer — case bypass in this guard, 2026-07-31.)

Byte measurement: copied from
``coordinator_core.write_guards.check_claude_md_size`` — simulate the FULL
post-edit content (Write -> content; Edit/MultiEdit -> read-then-replace)
and measure ``len(content.encode("utf-8"))`` on the simulated result, never
the diff. A simulation failure (unreadable existing file, decode error, any
exception while reconstructing content) ALLOWs, matching that guard's own
documented fail-open choice on this leg.

Eviction, not refusal, at the count caps. A write that lands at a cap lands
as written and the OLDEST body file (by mtime, any memory type) is evicted
into a ``state/lessons/`` record with every ``MEMORY.md`` row linking it, one
``memory-evictions.jsonl`` line per eviction (``_memory_evict.evict_oldest``);
it runs before the oversize-body verdict, since a leveled deny lets the body
land. Every allowed save carries ``RAM_WARNING``. A new body file at
``MAX_MEMORY_FILES`` evicts one; an ``Edit``/``MultiEdit`` of ``MEMORY.md``
that breaches the row or byte cap evicts until the re-simulated edit fits.
Stays a plain deny: a ``Write`` of ``MEMORY.md`` over cap, a row over
``MAX_ROW_CHARS``, an oversize body file, and any eviction ``OSError``.

Shrink-toward-compliance carve-out: an edit that makes the target file
STRICTLY SMALLER (in bytes) than its current on-disk size is always
PERMITTED, regardless of which cap the resulting content still violates.
Without this, a file already over any cap (e.g. seeded before this guard
armed, or by another writer) would be permanently un-editable by any tool
this guard sees — trapping the very over-cap state the guard exists to walk
back. This is deliberately a single flat byte-based signal (not a
per-limit one) — the simplest rule that provably cannot trap the file, and
the one both the C12 spec's own worked example (the boot-payload plan's C8
survivor rewrite landing before this guard arms) and its own body ask for
by name ("a shrinking edit to an over-cap file is PERMITTED").

CLASS is "hard-deny", leveled at the policy point
(``machine_profile.apply_guard_level``): strict on an author box, a warn on a
consumer box. ``MEMORY.md`` auto-loads into every session's boot context, so a
cap breach denies rather than advises. The deny envelope is
``permissionDecision: "deny"`` / ``permissionDecisionReason``.

Fifth limit (DR-345): ``MAX_MEMORY_FILES = 5`` body
files (excluding ``MEMORY.md`` itself) per project ``memory/`` dir, 1:1 with
``MAX_MEMORY_MD_ROWS`` so the index and the store cannot disagree about how
many memories exist. It fires ONLY on creation of a NEW body file (the
resolved target does not yet exist on disk) when the directory already
holds ``>= MAX_MEMORY_FILES`` such files — an edit/rewrite of an EXISTING
body file always passes this cap, even at or over the limit, or a full store
becomes permanently uneditable and the shrink-toward-compliance carve-out
below can no longer walk it back.

Spec backlink: coordinator-content-repo
  docs/plans/2026-07-30-boot-doctrine-cut-and-refill-gate.md § C12, AC14.
  agent-klabauter ``state/tasks/2026-08-21-memory-cap-hard-deny-and-count-cap.md``,
  ``docs/decisions/DR-345-memory-cap-is-hard-deny-with-a-file-count-cap.md``.
Sibling guards this module's idiom is copied from (coordinator-content-repo repo, no
  ``.sh``/``.py`` reference hook of its own — C12 is a net-new guard, not a
  port):
  ``coordinator_core/write_guards/block_home_dir_memo_delivery.py`` (home
  resolution + containment, and now the deny-envelope shape too),
  ``coordinator_core/write_guards/check_claude_md_size.py`` (post-edit
  content simulation + byte measurement).

Negative-spec:
  - Does NOT extend ``guard_doctrine_surface_edits.py``'s protected-path
    list. Memory is not a doctrine surface and is not subject to the PM
    sentinel (explicit instruction, C12 body).
  - Does NOT attempt semantic classification of which memory is weakest:
    eviction is by mtime alone, for every memory type.
  - Does NOT govern anything below ``<slug>/memory/`` at more than one path
    segment of depth, and does NOT govern the ``memory/`` directory entry
    itself (mkdir is not a ``Write``/``Edit``/``MultiEdit`` concern).
  - Never raises: any unexpected input shape or internal error is treated as
    ALLOW (fail-open), matching every guard this idiom is copied from.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from coordinator_core._settings_home import claude_config_dir
from coordinator_core.ops._path_guard import contained_path
from coordinator_core.write_guards._case_fold_path import (
    casefold_path,
    strip_extended_length_prefix,
)
from coordinator_core.write_guards._memory_evict import (
    TwoSavesPreserved,
    _row_links,
    eligible_bodies,
    evict_body,
    evict_oldest,
)

GUARD_NAME = "guard-memory-store-cap"

CLASS = "hard-deny"
MATCHERS = ["Write", "Edit", "MultiEdit"]
PRIORITY = 136

MAX_MEMORY_MD_BYTES = 1000
MAX_MEMORY_MD_ROWS = 5
MAX_ROW_CHARS = 100
MAX_BODY_FILE_BYTES = 800

#: DR-345 — 1:1 with MAX_MEMORY_MD_ROWS so index and store cannot disagree
#: about how many memories exist. Fires only on NEW body-file creation.
MAX_MEMORY_FILES = 5

_CLAUDE_DIRNAME = ".claude"
_PROJECTS_DIRNAME = "projects"
_MEMORY_DIRNAME = "memory"
_MEMORY_MD_FILENAME = "MEMORY.md"

_PATH_KEYS = ("file_path",)

_INTERCEPTED_TOOLS = {"Write", "Edit", "MultiEdit"}


def _guarded_project_roots() -> "List[Path]":
    """``<home>/.claude/projects`` roots to guard, union of USERPROFILE /
    HOME / Path.home(), plus ``claude_config_dir() / "projects"``
    (CLAUDE_CONFIG_DIR, else ``<CLAUDE_HOME or home>/.claude``). Idiom copied verbatim in shape from
    ``block_home_dir_memo_delivery._guarded_roots`` -- only the trailing
    path segment differs (``projects``, not ``cross-repo``).

    Returns PLAIN (non-casefolded) roots -- unlike
    ``block_home_dir_memo_delivery._guarded_roots``, this guard's caller
    (``_memory_target``) needs the ORIGINAL casing to resolve real
    filesystem paths for content simulation (``_simulate``/
    ``os.path.getsize``); casefolding lives only in the containment
    DECISION inside ``_memory_target``, not baked into the roots
    themselves.
    """
    homes: "List[str]" = []
    for env_key in ("USERPROFILE", "HOME"):
        val = os.environ.get(env_key, "")
        if val and val.strip():
            homes.append(val.strip())
    try:
        homes.append(str(Path.home()))
    except Exception:
        pass

    roots: "List[Path]" = []
    for home in homes:
        try:
            roots.append(Path(home) / _CLAUDE_DIRNAME / _PROJECTS_DIRNAME)
        except Exception:
            continue

    try:
        roots.append(claude_config_dir() / _PROJECTS_DIRNAME)
    except Exception:
        # a bad CLAUDE_HOME/CLAUDE_CONFIG_DIR cannot become a Path; other roots still apply
        pass

    seen: "set[Path]" = set()
    out: "List[Path]" = []
    for r in roots:
        if r not in seen:
            seen.add(r)
            out.append(r)
    return out


def _memory_target(target_raw: str) -> "Optional[Tuple[Path, str, str]]":
    """If ``target_raw`` resolves under
    ``<home>/.claude/projects/<slug>/memory/<filename>`` for some project
    slug, return ``(resolved_path, filename, display)`` where ``display`` is
    the ``<slug>/memory/<filename>`` relative form (Review:
    coordinatorcode-reviewer-54284751 Finding 4 -- the guard's scope is a
    wildcard per-project directory, so a bare ``filename`` alone cannot
    disambiguate which project's store tripped the cap when multiple slugs
    each hold a same-named ``MEMORY.md``/body file). Otherwise ``None``.
    Only DIRECT children of a project's ``memory/`` dir are governed -- not
    the dir itself, not anything nested deeper.

    Containment is decided on RESOLVED-then-CASEFOLDED copies of the
    candidate and every guarded root -- ``resolve()`` runs first on the raw
    path, THEN ``casefold_path`` (closing both the case-insensitive-but-
    case-preserving APFS gap, ``os.path.normcase`` being a no-op on POSIX,
    and the Windows extended-length-prefix desync a resolve-before-casefold
    ordering closes -- see ``coordinator_core.write_guards._case_fold_path``
    module docstring for both). Casefolding a raw string BEFORE resolving it
    (the inverse order) was the guard's earlier defect: a candidate that
    reaches ``.resolve()`` picks up a form (e.g. Windows' extended-length
    prefix) that casefolding-then-resolving never captures, desyncing the
    two operands of the SAME comparison from one another
    (``state/handoffs/2026-08-03-windows-extended-length-prefix-
    desync.md``). Resolving both operands once, then casefolding the
    resolved strings, is the order used for the coarse containment gate.

    Everything AFTER the containment decision -- the relative-parts
    extraction and the returned ``filename`` -- uses the ORIGINAL
    (non-casefolded) resolved path, but with the extended-length prefix
    separately stripped via ``strip_extended_length_prefix`` (NOT
    casefolded) before the length-based suffix slice: the two operands of
    that slice (``resolved`` and ``root_resolved``) must come from the same
    prefix-stripped space, or a candidate whose ``.resolve()`` grows the
    prefix while the root's does not desyncs the slice by exactly the
    prefix's width (Review: code-reviewer -- coordinatorcode-reviewer-
    d278904f Finding 1, 2026-08-03). Case must NOT be folded on this leg: a
    case-sensitive filesystem (Linux) has no bypass to guard against here,
    and casefolding this leg would break the real file I/O the caller
    performs against ``resolved`` (``_simulate``/``os.path.getsize``) on
    such a filesystem. The dir-name (``memory``) and returned filename are
    matched/consumed case-insensitively downstream (see ``check()``'s
    ``.casefold()`` comparison against ``_MEMORY_MD_FILENAME``) so a
    case-varied write is still recognized as governed.
    """
    roots = _guarded_project_roots()
    if not roots:
        return None

    try:
        resolved = Path(target_raw).resolve()
    except OSError:
        return None
    resolved_cf = casefold_path(str(resolved))

    roots_resolved: "List[Tuple[Path, Path]]" = []
    for root in roots:
        try:
            roots_resolved.append((root, root.resolve()))
        except OSError:
            continue
    if not roots_resolved:
        return None

    candidate_cf = Path(resolved_cf)
    roots_cf = [Path(casefold_path(str(rr))) for (_r, rr) in roots_resolved]
    if contained_path(candidate_cf, roots_cf) is None:
        return None

    resolved_stripped = strip_extended_length_prefix(str(resolved))
    for _root, root_resolved in roots_resolved:
        root_cf = casefold_path(str(root_resolved))
        if resolved_cf != root_cf and not resolved_cf.startswith(root_cf.rstrip("/") + "/"):
            continue
        root_stripped = strip_extended_length_prefix(str(root_resolved))
        suffix = resolved_stripped[len(root_stripped):].strip("/\\")
        parts = suffix.replace("\\", "/").split("/") if suffix else []
        if len(parts) == 3 and parts[1].casefold() == _MEMORY_DIRNAME.casefold():
            display = f"{parts[0]}/{parts[1]}/{parts[2]}"
            return resolved, parts[2], display
    return None


def _apply_edits(
    tool_name: str, tool_input: Dict[str, Any], buf: str, strict: bool = False
) -> Optional[str]:
    """``buf`` with the ``Edit``/``MultiEdit`` applied. ``strict``: ``None`` when
    an ``old_string`` is absent from the buffer it applies to."""
    if tool_name == "Edit":
        edits = [tool_input]
    elif tool_name == "MultiEdit":
        edits = tool_input.get("edits", []) or []
    else:
        return None
    for edit in edits:
        old_s = edit.get("old_string", "")
        new_s = edit.get("new_string", "")
        if strict and old_s not in buf:
            return None
        if edit.get("replace_all"):
            buf = buf.replace(old_s, new_s)
        else:
            buf = buf.replace(old_s, new_s, 1)
    return buf


def _simulate(tool_name: str, tool_input: Dict[str, Any], abs_file_path: str) -> Optional[str]:
    if tool_name == "Write":
        return tool_input.get("content", "") or ""
    if tool_name not in ("Edit", "MultiEdit"):
        return None
    try:
        with open(abs_file_path, "r", encoding="utf-8") as f:
            cur = f.read()
    except FileNotFoundError:
        cur = ""
    return _apply_edits(tool_name, tool_input, cur)


def _index_rows(content: str) -> "List[str]":
    return [line for line in content.splitlines() if line.startswith("- ")]


def _deny(reason: str) -> Dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def _advisory(display: str, new_size: int, cap: int) -> Dict[str, Any]:
    """Allow with context: an over-cap file that this edit did not grow."""
    over = max(new_size - cap, 0)
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "additionalContext": (
                f"[memory cap] {display}: {new_size}B, cap {cap}B, {over}B over. "
                "Edit landed (file not grown). Edit down toward the cap; growth denies."
            ),
        }
    }


_EVICT_ORDER ="stale fact, then doctrine dup, then oldest"

_PREAMBLE_SHARE_WORTH_NAMING = 0.25


def _deny_reason_bytes(display: str, new_size: int, rows: "List[str]") -> str:
    row_bytes = sum(len((row + "\n").encode("utf-8")) for row in rows)
    other = max(new_size - row_bytes, 0)
    if new_size and other >= new_size * _PREAMBLE_SHARE_WORTH_NAMING:
        return (
            f"[memory cap] {display}: {new_size}B > {MAX_MEMORY_MD_BYTES}B cap "
            f"({len(rows)} rows, {other}B of it NOT rows). Trim the prose first, "
            f"or evict a row ({_EVICT_ORDER})."
        )
    return (
        f"[memory cap] {display}: {new_size}B > {MAX_MEMORY_MD_BYTES}B cap "
        f"({len(rows)} rows). Evict a row yourself ({_EVICT_ORDER}), "
        "then retry."
    )


def _deny_reason_rows(display: str, rows: "List[str]") -> str:
    return (
        f"[memory cap] {display}: {len(rows)} rows > {MAX_MEMORY_MD_ROWS} cap. "
        f"Evict a row ({_EVICT_ORDER}), then retry."
    )


_ROW_EXCERPT_CHARS = 44


def _deny_reason_row_length(display: str, overlong_rows: "List[str]") -> str:
    first = overlong_rows[0].strip()
    if len(first) > _ROW_EXCERPT_CHARS:
        first = first[:_ROW_EXCERPT_CHARS].rstrip() + "..."
    return (
        f"[memory cap] {display}: {len(overlong_rows)} row(s) over "
        f"{MAX_ROW_CHARS} chars, pre-existing ones included -- every row must "
        f"fit before any write lands. First: {first} Shorten, then retry."
    )


def _deny_reason_body(display: str, new_size: int) -> str:
    return (
        f"[memory cap] {display}: {new_size}B > {MAX_BODY_FILE_BYTES}B cap "
        "(body file). Shorten it, then retry."
    )


def _overlong_rows(content: str) -> "List[str]":
    return [r for r in _index_rows(content) if len(r) > MAX_ROW_CHARS]


def _check_memory_md(new_content: str, new_size: int, display: str) -> "Optional[str]":
    """Deny reason for ``new_content`` as a ``MEMORY.md`` breaching any cap, else ``None``."""
    rows = _index_rows(new_content)
    if new_size > MAX_MEMORY_MD_BYTES:
        return _deny_reason_bytes(display, new_size, rows)
    if len(rows) > MAX_MEMORY_MD_ROWS:
        return _deny_reason_rows(display, rows)
    overlong = _overlong_rows(new_content)
    if overlong:
        return _deny_reason_row_length(display, overlong)
    return None


def _check_body_file(new_size: int, display: str) -> "Optional[str]":
    if new_size > MAX_BODY_FILE_BYTES:
        return _deny_reason_body(display, new_size)
    return None


def _body_file_count_and_oldest(mem_dir: Path) -> "Tuple[int, Optional[Path]]":
    try:
        files = [
            p
            for p in mem_dir.iterdir()
            if p.is_file() and p.name.casefold() != _MEMORY_MD_FILENAME.casefold()
        ]
    except OSError:
        return 0, None
    if not files:
        return 0, None
    oldest = min(files, key=lambda p: (p.stat().st_mtime_ns, p.name))
    return len(files), oldest


def _deny_reason_file_count(dir_display: str, count: int, oldest_name: str) -> str:
    return (
        f"[memory cap] {dir_display}: {count}/{MAX_MEMORY_FILES} memories, eviction failed. "
        f"Evict oldest, then retry: {oldest_name}."
    )


def _check_new_body_file_count(resolved: Path, display: str) -> "Optional[str]":
    """DR-345's fifth limit. Fires ONLY when the write would CREATE a new
    body file -- an edit/rewrite of an EXISTING body file must always pass,
    even at or over the cap, or a full store becomes permanently
    uneditable and the shrink-toward-compliance carve-out can no longer
    walk it back."""
    if resolved.exists():
        return None
    count, oldest = _body_file_count_and_oldest(resolved.parent)
    if count < MAX_MEMORY_FILES:
        return None
    dir_display = display.rsplit("/", 1)[0] + "/"
    oldest_name = oldest.name if oldest is not None else "?"
    return _deny_reason_file_count(dir_display, count, oldest_name)


def _two_save_notice(failure: TwoSavesPreserved) -> str:
    from coordinator_core.machine_profile import _NUDGE_MAX

    original, held = failure.original, failure.held
    label = "[memory cap] Both saves preserved"
    full = f"{label}: {original} and {held}."
    # The advisory may end with an ellipsis after clipping the following cap reason.
    if len(full) <= _NUDGE_MAX - 3:
        return full
    relative = f"{label} in memory: {original.name} and {held.relative_to(original.parent)}."
    if len(relative) <= _NUDGE_MAX - 3:
        return relative
    return f"{label}: {original.name} in memory and its {held.parent.name} subfolder."


def _evict_for_new_file(
    resolved: Path, refusal: str, who: "Dict[str, Any]"
) -> str | TwoSavesPreserved | None:
    """Evict the oldest memory, returning any collision or ordinary failure."""
    try:
        evict_oldest(resolved.parent, **who)
    except TwoSavesPreserved as collision:
        return collision
    except OSError:
        return refusal
    return None


def memory_cap_verdict(
    store_dir: Path, filename: str, *, cwd: "Optional[str]" = None, session_id: str = ""
) -> "Optional[str]":
    """Evict the oldest memory when creating ``filename`` in the project
    ``memory/`` dir ``store_dir`` breaches the file-count cap and return
    ``None``; return the deny reason only when the eviction fails. A Bash
    write carries no measurable content, so only the count limit applies; a
    write to an existing file or to ``MEMORY.md`` passes."""
    if filename.casefold() == _MEMORY_MD_FILENAME.casefold():
        return None
    display = f"{store_dir.parent.name}/{store_dir.name}/{filename}"
    refusal = _check_new_body_file_count(store_dir / filename, display)
    who = {"cwd": cwd, "session_id": session_id}
    if not refusal:
        return None
    result = _evict_for_new_file(store_dir / filename, refusal, who)
    return _two_save_notice(result) if isinstance(result, TwoSavesPreserved) else result


def bash_write_verdict(target: str) -> "Optional[str]":
    """``memory_cap_verdict`` for a Bash write target path; ``None`` unless
    ``target`` is a direct child of a project ``memory/`` dir. Never raises.
    Carries no payload ``cwd``/``session_id``: an eviction here writes its lesson
    under the hook process's cwd repo and claims it for no session."""
    try:
        match = _memory_target(os.path.abspath(target))
        if match is None:
            return None
        resolved, filename, _display = match
        return memory_cap_verdict(resolved.parent, filename)
    except Exception:
        return None


def _evict_index_until_fits(
    tool_name: str,
    tool_input: Dict[str, Any],
    resolved: Path,
    display: str,
    who: "Dict[str, Any]",
) -> bool:
    """Pick victims oldest-first against an in-memory copy of ``MEMORY.md`` until
    the ``Edit``/``MultiEdit`` re-simulated against it passes
    ``_check_memory_md``, then evict exactly them. False, with nothing evicted,
    when no victim set makes the edit fit (including an ``old_string`` that sat
    in a victim's row) or an eviction fails."""
    try:
        mem_dir = resolved.parent
        victims = []
        text = resolved.read_text(encoding="utf-8")
        for victim, body in eligible_bodies(mem_dir):
            victims.append((victim, body))
            text = "".join(
                ln
                for ln in text.splitlines(keepends=True)
                if not (ln.startswith("- ") and _row_links(ln, victim.name))
            )
            content = _apply_edits(tool_name, tool_input, text, strict=True)
            if content is None:
                return False
            if _check_memory_md(content, len(content.encode("utf-8")), display) is None:
                for path, body in victims:
                    evict_body(path, body, **who)
                return True
            if len(victims) == MAX_MEMORY_MD_ROWS:
                break
    except Exception:
        return False
    return False


RAM_WARNING = (
    "[memory cap] Memory is RAM, not durable: past "
    f"{MAX_MEMORY_FILES} files the oldest is evicted to a lesson. "
    "Saving this to memory is likely misplaced; durable facts belong in a lesson or the wiki."
)


def _with_ram_warning(result: "Optional[Dict[str, Any]]") -> "Optional[Dict[str, Any]]":
    """``result`` carrying ``RAM_WARNING`` in ``additionalContext`` (merged after any
    advisory already there); a deny passes through unchanged."""
    if result is None:
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "additionalContext": RAM_WARNING,
            }
        }
    hso = result.get("hookSpecificOutput")
    if not isinstance(hso, dict) or hso.get("permissionDecision") == "deny":
        return result
    prior = hso.get("additionalContext")
    hso["additionalContext"] = f"{prior} {RAM_WARNING}" if prior else RAM_WARNING
    return result


def check(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    try:
        tool_name = payload.get("tool_name") or ""
        if tool_name not in _INTERCEPTED_TOOLS:
            return None

        tool_input = payload.get("tool_input")
        if not isinstance(tool_input, dict):
            return None

        target_raw = ""
        for key in _PATH_KEYS:
            val = tool_input.get(key, "")
            if isinstance(val, str) and val.strip():
                target_raw = val.strip()
                break
        if not target_raw:
            return None

        abs_file_path = os.path.abspath(target_raw)
        match = _memory_target(abs_file_path)
        if match is None:
            return None
        cwd = payload.get("cwd")
        who = {
            "cwd": cwd if isinstance(cwd, str) and cwd else None,
            "session_id": str(payload.get("session_id") or ""),
        }
        return _with_ram_warning(_decide(tool_name, tool_input, match, who))
    except Exception:
        return None


def _decide(
    tool_name: str,
    tool_input: Dict[str, Any],
    match: "Tuple[Path, str, str]",
    who: "Dict[str, Any]",
) -> Optional[Dict[str, Any]]:
    """The cap verdict for a write already matched to a project memory path."""
    try:
        resolved, filename, display = match

        is_index = filename.casefold() == _MEMORY_MD_FILENAME.casefold()
        count_refusal = None if is_index else _check_new_body_file_count(resolved, display)

        try:
            new_content = _simulate(tool_name, tool_input, str(resolved))
        except Exception:
            new_content = None
        new_size = len(new_content.encode("utf-8")) if new_content is not None else 0

        if count_refusal is not None:
            # Evict before the size verdict: a deny at the log level lets the
            # oversize body land, and a store that never evicts grows unbounded.
            failure = _evict_for_new_file(resolved, count_refusal, who)
            body_refusal = _check_body_file(new_size, display)
            if isinstance(failure, TwoSavesPreserved):
                return _deny(
                    f"{_two_save_notice(failure)}\n"
                    f"{body_refusal or count_refusal}"
                )
            reason = body_refusal or failure
            return _deny(reason) if reason else None

        if new_content is None:
            return None

        try:
            old_size = os.path.getsize(resolved) if resolved.exists() else 0
        except OSError:
            old_size = 0

        if new_size < old_size:
            return None

        cap = MAX_MEMORY_MD_BYTES if is_index else MAX_BODY_FILE_BYTES
        try:
            with open(resolved, "r", encoding="utf-8") as f:
                current = f.read()
        except OSError:
            current = ""
        if is_index:
            refusal = _check_memory_md(new_content, new_size, display)
        else:
            refusal = _check_body_file(new_size, display)
        if refusal is None:
            return None
        if new_size == old_size and current:
            was_over = (
                _check_memory_md(current, old_size, display)
                if is_index
                else _check_body_file(old_size, display)
            )
            if was_over is not None:
                return _advisory(display, new_size, cap)
        if (
            is_index
            and tool_name != "Write"
            and not _overlong_rows(new_content)
            and _evict_index_until_fits(tool_name, tool_input, resolved, display, who)
        ):
            return None
        return _deny(refusal)
    except Exception:
        return None
