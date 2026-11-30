"""Apply the repo-setup template's runtime ignore set to a repo.

`apply_runtime_ignore` appends the template rules the root `.gitignore` does not cover and
untracks (in-process `index_write.splice_index` removal, index only, no git spawn) the tracked
runtime files they match. Paths under `UNTRACK_EXEMPT_PREFIXES` (memo-outbox, committed warp and
queue-grind records) are never untracked, except warp run prompts. `ENGINE_RULES` (engine-owned,
warp run prompts) and `ENGINE_RUNTIME_IGNORE_RULES` (machine receipts) apply in addition to the
template and even when the template is absent.
`UNREAL_ONLY_RULES` apply only to a repo root carrying a `.uproject`/`.uplugin`. Never commits.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

from coordinator_core.git import index_write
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


ENGINE_RULES: tuple[str, ...] = (WARP_PROMPTS_RULE,)
UNREAL_ONLY_RULES = frozenset({"Intermediate/"})
_UNREAL_SUFFIXES = frozenset({".uproject", ".uplugin"})


def _is_unreal_repo(root: Path) -> bool:
    try:
        return any(p.suffix.lower() in _UNREAL_SUFFIXES for p in root.iterdir())
    except OSError:
        return False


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
    if not _is_unreal_repo(root):
        rules = tuple(r for r in rules if r not in UNREAL_ONLY_RULES)
    for extra in (ENGINE_RULES, ENGINE_RUNTIME_IGNORE_RULES):
        rules += tuple(r for r in extra if r not in rules)
    findings = runtime_ignore_findings(root, rules)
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
    return ApplyResult(findings.missing, findings.tracked, skipped)
