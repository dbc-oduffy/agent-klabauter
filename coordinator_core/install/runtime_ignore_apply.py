"""Apply the repo-setup template's runtime ignore set to a repo.

`apply_runtime_ignore` appends the template rules the root `.gitignore` does not cover and
untracks (in-process `index_write.splice_index` removal, index only, no git spawn) the tracked
runtime files they match. Paths under `UNTRACK_EXEMPT_PREFIXES` (memo-outbox, committed warp and
queue-grind records) are never untracked, except warp run prompts. A run's `prompts/` and
`withheld-blobs/` stay tracked unless `run_clearable` clears the run. `ENGINE_RULES` (engine-owned,
warp run prompts) and `ENGINE_RUNTIME_IGNORE_RULES` (machine receipts) apply in addition to the
template and even when the template is absent.
`STATE_WARP_BLOCK_RULES` (state/warp scratch ignored, run-record files re-included) is installed
in every repo as one marked block, re-synced in place and replacing a bare `state/warp/` line; the
tracked run-dir paths that block ignores are untracked with it (`state_warp_scratch_tracked`).
`UNREAL_ONLY_RULES` apply only to an Unreal repo (`is_ue_repo`). Never commits.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

from coordinator_core.git import index_write
from coordinator_core.ops.state_commit_policy import CROSS_BOX_RECORD_FILES
from coordinator_core.session import record_homes
from coordinator_core.install.write_surface import (
    ShapedClause,
    StaticClause,
    WriteSurfaceDeclaration,
    WriteSurfaceEntry,
)
from coordinator_core.workday_start.runtime_ignore_set import (
    ENGINE_RUNTIME_IGNORE_RULES,
    WARP_PROMPTS_RULE,
    load_template_rules,
    resolve_template_path,
    runtime_ignore_findings,
)
from coordinator_core.workday_start.runtime_ignore_set import _covered, _parse_rules, read_index_paths
from coordinator_core.ue_project_detection import is_ue_repo

HEADER = "# coordinator — runtime ignore set (applied from repo-setup template)"

WRITE_SURFACE = WriteSurfaceDeclaration(
    writer_id="runtime-ignore-apply",
    source_module="coordinator_core.install.runtime_ignore_apply",
    clauses=(
        StaticClause(
            entries=(
                WriteSurfaceEntry(
                    kind="file-path",
                    path="<repo-root>/.gitignore",
                    reason="_append_rules appends the template rules the root .gitignore lacks, under HEADER",
                ),
            ),
        ),
        ShapedClause(
            effect="delete",
            discovered_by="runtime_ignore_findings (tracked files matching the template rules, index entry removed)",
            entry_template=WriteSurfaceEntry(
                kind="file-path",
                path="<repo-root>/<tracked-runtime-path>",
                effect="delete",
                reason="index entry only (--cached); the working-tree file is kept and nothing is committed",
            ),
        ),
    ),
)


_UNTRACK_CLAUSE_INDEX = 1
"""Index of `WRITE_SURFACE`'s SHAPED clause (the tracked runtime files untracked from the index)."""


def _record_resolution(clause_index: int, entries) -> None:
    from coordinator_core.install import resolution_journal

    resolution_journal.record_resolution("runtime-ignore-apply", clause_index, entries)


@dataclass(frozen=True)
class ApplyResult:
    appended: tuple[str, ...]
    untracked: tuple[str, ...]
    skipped: str | None = None
    state_warp_block: str = ""
    held: tuple[str, ...] = ()
    """Matched run `prompts/` and `withheld-blobs/` paths left tracked because their run is not clearable."""


_HELD_DIRS = frozenset({"prompts", "withheld-blobs"})


def _held_paths(root: Path, tracked: tuple[str, ...]) -> tuple[str, ...]:
    """The paths of `tracked` under a run's `_HELD_DIRS` whose run is not clearable; all of them
    when the predicate fails."""
    by_run: dict[str, list[str]] = {}
    for path in tracked:
        if path.startswith(f"{_WARP}/"):
            parts = path[len(_WARP) + 1 :].replace("\\", "/").split("/")
            if len(parts) >= 3 and parts[1] in _HELD_DIRS:
                by_run.setdefault(parts[0], []).append(path)
    if not by_run:
        return ()
    try:
        from coordinator_core.ops.dispatch_emit.run_clearable import clearable_runs

        verdicts = clearable_runs(root, list(by_run))
        cleared = {run_id for run_id, verdict in verdicts.items() if verdict.clearable}
    except Exception:  # noqa: BLE001 -- an unanswered run stays tracked
        cleared = set()
    return tuple(sorted(p for run_id, paths in by_run.items() if run_id not in cleared for p in paths))


ENGINE_RULES: tuple[str, ...] = (WARP_PROMPTS_RULE,)
UNREAL_ONLY_RULES = frozenset({"Intermediate/"})

STATE_WARP_RECORD_FILES: tuple[str, ...] = tuple(sorted(CROSS_BOX_RECORD_FILES))
"""Top-level run-dir files the block re-includes: `state_commit_policy.CROSS_BOX_RECORD_FILES`."""
UNTRACK_EXEMPT_RUN_FILES = frozenset({"withheld-own-delta.json"})
"""Top-level run-dir names the block ignores but an already tracked copy of is never untracked."""

STATE_WARP_BLOCK_BEGIN = "# >>> state/warp run artifacts (managed by coordinator setup; synced in place)"
STATE_WARP_BLOCK_END = "# <<< state/warp run artifacts"
_WARP = record_homes.home_rel("warp")
STATE_WARP_BLOCK_RULES: tuple[str, ...] = (
    f"{_WARP}/*",
    f"!{_WARP}/*/",
    f"{_WARP}/*/*",
    *(f"!{_WARP}/*/{name}" for name in STATE_WARP_RECORD_FILES),
)
BARE_WARP_RULE = f"{_WARP}/"
"""The pre-block whole-home rule; it would defeat the block's record re-includes, so the sync drops it."""


def _state_warp_block_lines() -> list[str]:
    return [STATE_WARP_BLOCK_BEGIN, *STATE_WARP_BLOCK_RULES, STATE_WARP_BLOCK_END]


def _sync_state_warp_block(root: Path) -> str:
    """Install or re-sync the state/warp block in the root `.gitignore`; returns "appended", "synced" or "".

    A block already present is rewritten in place and a bare `state/warp/` line outside it is dropped;
    a current block is left byte-for-byte.
    """
    target = root / ".gitignore"
    try:
        text = target.read_bytes().decode("utf-8", errors="surrogateescape")
    except FileNotFoundError:
        text = ""
    eol = _detect_eol(text)
    lines = text.splitlines()
    block = _state_warp_block_lines()
    begin = next((i for i, ln in enumerate(lines) if ln.strip() == STATE_WARP_BLOCK_BEGIN), None)
    end = None
    if begin is not None:
        end = next((i for i in range(begin + 1, len(lines)) if lines[i].strip() == STATE_WARP_BLOCK_END), None)
    if begin is not None and end is not None:
        outside_before = [ln for ln in lines[:begin] if ln.strip() != BARE_WARP_RULE]
        outside_after = [ln for ln in lines[end + 1 :] if ln.strip() != BARE_WARP_RULE]
        new_lines = [*outside_before, *block, *outside_after]
        outcome = "synced"
    else:
        kept = [ln for ln in lines if ln.strip() != BARE_WARP_RULE]
        if kept and kept[-1].strip():
            kept.append("")
        new_lines = [*kept, *block]
        outcome = "appended"
    new_text = eol.join(new_lines) + eol
    if new_text == text:
        return ""
    target.write_bytes(new_text.encode("utf-8", errors="surrogateescape"))
    return outcome


def state_warp_scratch_tracked(root: Path) -> tuple[str, ...]:
    """Tracked paths below a run dir that the state/warp block ignores (scratch, not kept records).

    Top-level files directly under `state/warp/` (the bypass ledger) and a run dir's
    top-level `UNTRACK_EXEMPT_RUN_FILES` are never reported.
    """
    rules = _parse_rules("\n".join(STATE_WARP_BLOCK_RULES))
    return tuple(
        p
        for p in sorted(read_index_paths(root))
        if p.startswith(f"{_WARP}/")
        and p.count("/") >= 3
        and not (p.count("/") == 3 and p.replace("\\", "/").rsplit("/", 1)[1] in UNTRACK_EXEMPT_RUN_FILES)
        and _covered(rules, p)
    )


def _detect_eol(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def _append_rules(root: Path, rules: tuple[str, ...]) -> None:
    target = root / ".gitignore"
    try:
        text = target.read_bytes().decode("utf-8", errors="surrogateescape")
    except FileNotFoundError:
        text = ""
    eol = _detect_eol(text)
    if text and not text.endswith(("\n", "\r")):
        text += eol
    if text.strip():
        text += eol
    text += eol.join([HEADER, *rules]) + eol
    target.write_bytes(text.encode("utf-8", errors="surrogateescape"))


UNTRACK_BACKOFF_S = (0.05, 0.1, 0.15)


def _untrack(root: Path, paths: tuple[str, ...]) -> None:
    """Drop `paths` from the index in process; a held lock is retried over a 300ms worst-case backoff."""
    updates = {p: index_write.ABSENT for p in paths}
    for pause in (*UNTRACK_BACKOFF_S, None):
        try:
            index_write.splice_index(root, updates, shape_fallback=False)
            return
        except index_write.IndexWriteLockBusy as exc:
            if pause is None:
                raise RuntimeError(f"index untrack failed: {exc}") from exc
            time.sleep(pause)
        except index_write.IndexWriteError as exc:
            raise RuntimeError(f"index untrack failed: {exc}") from exc


def apply_runtime_ignore(repo_root: Path, template: Path | None = None) -> ApplyResult:
    """Raises `IndexParseError` on an unreadable index and `RuntimeError` on a failed untrack."""
    root = Path(repo_root)
    template = template or resolve_template_path()
    rules = load_template_rules(template) if template is not None else ()
    if not is_ue_repo(root):
        rules = tuple(r for r in rules if r not in UNREAL_ONLY_RULES)
    for extra in (ENGINE_RULES, ENGINE_RUNTIME_IGNORE_RULES):
        rules += tuple(r for r in extra if r not in rules)
    rules = tuple(r for r in rules if r != BARE_WARP_RULE)
    block_outcome = _sync_state_warp_block(root)
    findings = runtime_ignore_findings(root, rules)
    known = set(findings.tracked)
    scratch = tuple(p for p in state_warp_scratch_tracked(root) if p not in known)
    findings = type(findings)(findings.missing, (*findings.tracked, *scratch))
    held = _held_paths(root, findings.tracked)
    if held:
        kept = set(held)
        findings = type(findings)(findings.missing, tuple(p for p in findings.tracked if p not in kept))
    if findings.missing:
        _append_rules(root, findings.missing)
    if findings.tracked:
        _untrack(root, findings.tracked)
    _record_resolution(
        _UNTRACK_CLAUSE_INDEX,
        tuple(
            WriteSurfaceEntry(kind="file-path", path=str(root / p), effect="delete") for p in findings.tracked
        ),
    )
    skipped = "template not found" if template is None else None
    return ApplyResult(findings.missing, findings.tracked, skipped, block_outcome, held)
