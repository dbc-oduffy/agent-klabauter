"""
coordinator_core.ops.reap_orphaned_agent_dirs — mechanical, rail-gated reaper
for orphaned per-agent bookkeeping dirs under
``.coordinator-local/coordinator-sessions/.agents/<canonical-agent-id>/``.

Purpose: named-teammate-shaped agent dirs (``<name>@session-<short>``) whose
owning EM session directory has been removed (SessionEnd archival/removal
takes the session's ``dispatched-agents.txt`` with it, but ``.agents/`` dirs
persist forever — this is survivorship, not a lost write; see
state/audits/2026-08-14-orphan-agent-dir-reap.md for the census that
established this). This module is the DURABLE, re-runnable answer: a
deterministic classifier + deleter, not a one-off manual pass.

Four safety rails — a dir is an archival CANDIDATE only if ALL hold (fail
closed on any ambiguity — unknown ownership is NOT candidate):
  R1 liveness  : the owning session id (``em-session-id.txt`` contents) is
                 NOT live, via ``coordinator_core.session.liveness.session_live``.
                 Absent/unreadable ``em-session-id.txt`` => NOT a candidate
                 (unknown ownership fails closed) — see ``_classify``: this
                 is unconditional. R2 cannot be evaluated without a readable
                 owner id in the first place (``session_dir_exists`` is only
                 ever set to non-``None`` inside the ``owner_id`` branch), so
                 there is no code path where R2 "independently clears" a
                 missing/unreadable owner id — the missing-owner-id case is
                 fully fail-closed, no exception.
  R2 sessiondir: ``.coordinator-local/coordinator-sessions/<owner-id>/`` does not exist.
  R3 clean     : no path named in ``touched.txt`` is currently dirty in the
                 calling repo's working tree (``git status --porcelain``) —
                 this agent-klabauter repo IS the working tree for this reaper's use
                 case (agent dirs under this repo's own coordinator-sessions
                 substrate); a touched path outside this repo cannot be dirty
                 here and does not block on that basis. Comparison is prefix-
                 aware (a touched.txt entry naming a directory also matches
                 file-level dirt reported beneath it) and case-insensitive
                 (this repo treats Windows, case-insensitive, as first-class).
  R4 age       : dir mtime is older than 24h.

A candidate of a kept run (``ops.kept_runs``) is reported skipped, never archived.

Negative-spec:
  - Does NOT touch the existing session.reap sub-reap (ii) (_reap_stale_agents
    in coordinator_core/ops/session/reap.py) as a call site — this module
    still archives its own, stricter, liveness-gated subset independently.
    C6 (state/bug-backlog/2026-08-27-session-reap-sub-reap-ii-archives-an-
    age-f0743291e7c9.yaml) DID reach into sub-reap (ii): it now reuses this
    module's R3/R3a rails (``_dirty_paths``/``_touched_path_is_dirty``/
    ``_has_unreadable_legacy_record``, via a deferred import) before
    archiving on mtime alone, closing the "genuinely dirty uncommitted work"
    gap the R3a scope note below used to name as still-reachable there.
    Sub-reap (ii) remains the LOOSER contract on liveness (R1/R2) — it still
    archives agent dirs with no live-owner check at all, and still reaps a
    dir carrying no ``em-session-id.txt`` owner, which this module never
    would (R1 fails closed on unknown ownership) — that liveness gap is
    unchanged and deliberately out of C6's scope (see reap.py's module
    docstring "Sub-reap (ii) dirty-touched-path refusal" for why). This
    module archives the stricter, liveness-gated subset,
    reusing the exact same ``.archive/_agents-<agent_id>-<YYYYMMDD>/`` shape
    (and its 14-day ``_prune_stale_agent_archive`` sweep) — EM decision
    2026-08-14: an archive-then-later-prune shape lowers the cost of a wrong
    classification (a rollback window), not just its probability, at near-zero
    additional cost; a plain ``rmtree`` here would be the only rail in this
    module's four-rail chain with no recovery path if any rail had a latent
    bug.
  - Does NOT wire itself into SessionEnd/session-archival by default — see
    ``main``'s --apply path and the module's audit-file "Durable fix" note
    for why (cross-repo wiring cost vs. this repo's own boundary).
  - Does NOT archive anything on a dir failing ANY rail — partial rail
    clearance is not clearance.
  - Does NOT guard against two concurrent invocations of this reaper itself
    (e.g. an operator re-running --apply twice, or a future SessionEnd-wired
    caller racing a manual run) double-archiving the same candidate set. This
    is benign today: the archive-collision path below (mirroring
    ``_reap_stale_agents``) treats an already-existing archive dest as
    idempotent-skip, and a genuine ``OSError`` is caught into ``failed[]``,
    never silent data loss — surfaced here for awareness, not fixed by a
    lock, since the current failure mode is a caught exception, not data loss.

Retired-record filename constant (2026-09-21, exempted in
``coordinator_core/tests/test_no_legacy_touch_record_literal.py`` as
``coordinator_core/ops/reap_orphaned_agent_dirs.py::<module>``)
=================================================================
``_LEGACY_TOUCH_RECORD_FILENAME`` names ``"touched.txt"`` at module scope
so R3a (``_has_unreadable_legacy_record``) can recognise a dir the current
``touch-record.jsonl`` seam cannot speak for. This is an existence-only
comparison (``Path.exists()`` / ``Path.stat()``), never a parse of the
retired dialect's content — there is no line to read through the
``session.scope`` union seam here, only a filename to test for presence.
The same reasoned-retention pattern the file's own module docstring already
documents for the other legacy-dialect-aware sites in this corpus.

CLI:
  python -m coordinator_core.ops.reap_orphaned_agent_dirs --dry-run [--audit PATH]
  python -m coordinator_core.ops.reap_orphaned_agent_dirs --apply [--audit PATH]

--dry-run (default if neither flag given): classifies every dir, writes the
full audit report (candidates + skip reasons + totals) to --audit (default
state/audits/2026-08-14-orphan-agent-dir-reap.md), archives nothing.
--apply: same classification, writes the audit, then archives exactly the
candidate set to ``.archive/_agents-<agent_id>-<YYYYMMDD>/`` (same shape as
session.reap sub-reap (ii); see ``_prune_stale_agent_archive`` for the 14-day
retention sweep that later prunes these). Idempotent — a second run against
an already-clean tree enumerates 0 candidates and is a no-op.

Audit-file overwrite safety: BOTH --dry-run and --apply write a
mode-and-UTC-timestamped audit file (``<stem>.<mode>-<stamp><suffix>``) when
--audit is left at its default — a truncated audit is the only record of
which dirs were touched, and the dirs themselves may already be gone, so
neither mode is allowed to silently overwrite another run's record. An
explicit --audit PATH is honoured verbatim (no timestamp inserted).
"""

from __future__ import annotations

import argparse
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

from coordinator_core.lifecycle import git_common_dir
from coordinator_core.ops.session.reap import _open_kept, _today_compact
from coordinator_core.session import output_tree_layout
from coordinator_core.session.liveness import session_live
from coordinator_core.session.scope import (
    _TOUCH_RECORD_FILENAME,
    _read_agent_touch_record_as_legacy_lines,
)
from coordinator_core.session_hub_path import hub_for_common

_AGE_THRESHOLD_SECONDS = 24 * 3600
_DEFAULT_AUDIT_PATH = "state/audits/2026-08-14-orphan-agent-dir-reap.md"


@dataclass
class Verdict:
    agent_dir: Path
    candidate: bool
    reason: str
    owner_id: Optional[str] = None
    touched_paths: List[str] = field(default_factory=list)


def _read_owner_id(agent_dir: Path) -> Optional[str]:
    owner_file = agent_dir / "em-session-id.txt"
    try:
        text = owner_file.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return text or None


#: The retired bare-path record. Read by nothing here -- named only so R3a can
#: recognise a dir the current seam cannot speak for.
_LEGACY_TOUCH_RECORD_FILENAME = "touched.txt"


def _read_touched_paths(agent_dir: Path) -> List[str]:
    """Return the bare repo-relative paths this agent dir's touch record names.

    C2 — reads through `session.scope._read_agent_touch_record_as_legacy_lines`,
    the C0 seam's agent-dir-dialect counterpart, rather than parsing a sibling
    `touched.txt` directly. That adapter read the `touch-record.jsonl` family
    UNIONED with a sibling `touched.txt` (legacy first) until the writers were
    repointed to the jsonl sink (pln-the-legacy-touched-txt-record-44ce48 C7);
    it now reads the jsonl family ALONE, and a legacy-only dir is refused by R3a
    rather than served by a second read path here. It renders every surviving line
    in the bare-path dialect this reader already expects — no verb/timestamp
    prefix to strip, unlike the session-keyed seam's dialect. A degraded read
    (an unreadable/malformed family member) is treated the same as the prior
    bare OSError catch: silence ([]), matching R3's own existing safe
    direction (an empty touched-paths list simply clears the "still dirty"
    rail, it never widens candidacy).
    """
    sink_path = agent_dir / _TOUCH_RECORD_FILENAME
    try:
        lines, degraded = _read_agent_touch_record_as_legacy_lines(sink_path)
    except Exception:
        return []
    if degraded:
        return []
    return [line.strip() for line in lines if line.strip()]


def _has_unreadable_legacy_record(agent_dir: Path) -> bool:
    """True when this agent dir carries ONLY the retired `touched.txt` record.

    The current seam reads `touch-record.jsonl` exclusively. A dir with the
    legacy file and no jsonl therefore reports zero touched paths while
    actually holding claims -- see R3a's comment for why that is a reap of
    uncommitted work rather than a cosmetic gap.

    Negative-spec: does NOT parse the legacy file or resurrect a second read
    path for it. The retirement stands; this only refuses to treat its
    absence-from-the-seam as evidence of an empty claim set.
    """
    try:
        legacy_present = (agent_dir / _LEGACY_TOUCH_RECORD_FILENAME).exists()
        jsonl_present = (agent_dir / _TOUCH_RECORD_FILENAME).exists()
    except OSError:
        # `Path.exists()` already swallows OSError and answers False, so this
        # catch is the belt to that brace, not the whole guard -- see the
        # `stat()` probe below for the case it cannot see.
        return True
    if legacy_present and not jsonl_present:
        return True
    if jsonl_present:
        return False
    # Neither `exists()` answered True. That is "absent" OR "present but
    # unstattable": `Path.exists()` returns False on ANY stat failure,
    # PermissionError included, so a legacy record we cannot read reports
    # identically to one that was never written -- reopening, by a different
    # route, exactly the hole R3a exists to close. Every other fail-closed
    # check in `_classify` (R1 liveness, R4 mtime) uses an explicit
    # try/except OSError with a stated verdict; this one silently failed open.
    # Re-probe with `stat()`, which RAISES instead of swallowing.
    try:
        (agent_dir / _LEGACY_TOUCH_RECORD_FILENAME).stat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def _dirty_paths(repo_root: Path) -> set:
    """Return the set of paths (repo-relative, forward-slash) with any
    working-tree dirt (`git status --porcelain`), or a sentinel treated as
    "everything dirty" (fail-closed) on any git-invocation failure.

    Converted (P014-C3) onto `session_facts._dirty_paths`, whole-tree scoped
    (`pathspecs=None`), `keep_rename_source=True` so a rename's both halves
    still land in the set. Posture unchanged: a degraded read still returns
    the `{"*"}` sentinel (fail-closed, "treat every touched path as dirty").
    """
    from coordinator_core.session.session_facts import _dirty_paths as _producer_dirty_paths

    result = _producer_dirty_paths(repo_root, keep_rename_source=True)
    if result["degraded"]:
        return {"*"}  # fail-closed: treat every touched path as dirty
    return result["value"]["paths"]


def _touched_path_is_dirty(touched_paths: List[str], dirty: set) -> Optional[str]:
    # Exact string
    # equality failed open on two shapes: (a) a touched.txt entry naming a
    # directory while git reports dirt at file-level paths beneath it, and
    # (b) a case difference between the two sources on this repo's
    # first-class-Windows, case-insensitive filesystem. Comparison is now
    # prefix-aware (a touched dir also matches any dirty entry beneath it)
    # and case-insensitive.
    if "*" in dirty:
        return "git status --porcelain failed — fail-closed, treating as dirty"
    dirty_lower = {d.lower() for d in dirty}
    for p in touched_paths:
        norm = p.replace("\\", "/")
        norm_lower = norm.lower()
        if norm_lower in dirty_lower:
            return f"touched path still dirty in working tree: {p}"
        prefix = norm_lower.rstrip("/") + "/"
        if any(d.startswith(prefix) for d in dirty_lower):
            return f"touched path still dirty in working tree (directory prefix match): {p}"
    return None


def _classify(
    agent_dir: Path,
    sessions_dir: Path,
    dirty: set,
    now: float,
    repo_root: Path,
) -> Verdict:
    owner_id = _read_owner_id(agent_dir)
    touched_paths = _read_touched_paths(agent_dir)

    session_dir_exists: Optional[bool] = None
    if owner_id:
        session_dir_exists = (sessions_dir / owner_id).exists()

    # R1: liveness. Unknown ownership fails closed, unconditionally — R2 can
    # only be evaluated when owner_id is known (session_dir_exists is set
    # below only inside `if owner_id:`), so there is no branch here for R2 to
    # "independently clear" a missing/unreadable owner id.
    if not owner_id:
        if session_dir_exists is None:
            # No owner id at all — not a candidate (unknown ownership, R1
            # fails, nothing clears it).
            return Verdict(agent_dir, False, "em-session-id.txt missing/unreadable — unknown ownership, R1 fails", owner_id, touched_paths)

    if owner_id:
        try:
            is_live = session_live(owner_id, cwd=str(repo_root))
        except Exception as exc:  # fail-closed on any liveness-check error
            return Verdict(agent_dir, False, f"session_live raised for owner {owner_id!r} — fail-closed: {exc}", owner_id, touched_paths)
        if is_live:
            return Verdict(agent_dir, False, f"owning session {owner_id} is LIVE — R1 fails", owner_id, touched_paths)

    # R2: owning session directory must not exist.
    if owner_id:
        if session_dir_exists:
            return Verdict(agent_dir, False, f"owning session dir still exists: {sessions_dir / owner_id}", owner_id, touched_paths)
    else:
        # Unreachable: the `if not owner_id: return ...` above already
        # returns whenever owner_id is falsy, so this arm never executes.
        # Kept only as a defensive fallback matching the R1 branch's verdict.
        return Verdict(agent_dir, False, "em-session-id.txt missing/unreadable — unknown ownership", owner_id, touched_paths)

    # R3a: a legacy-only touch record is UNREADABLE by the current seam, not
    # empty. `_read_agent_touch_record_as_legacy_lines` stopped unioning a
    # sibling `touched.txt` when the writers were repointed to
    # `touch-record.jsonl` (pln-the-legacy-touched-txt-record-44ce48 C7), so a
    # dir carrying only the legacy file yields `[]` here -- indistinguishable,
    # at R3, from a dir that touched nothing. R3 would clear, R4 would clear on
    # age (and a pre-migration dir is old BY CONSTRUCTION), and the dir would be
    # archived with its uncommitted work unexamined. Measured 2026-08-27 on this
    # box: 0 such dirs, and 0 live TOUCH claims absent from the jsonl across the
    # 123 dirs carrying both -- the migration is complete. This rail is not for
    # today's corpus; it is so that a legacy-only dir arriving from an older
    # checkout, a restored backup, or an un-migrated peer is refused rather than
    # silently reaped. Fail-closed, because this module archives and deletes.
    #
    # SCOPE, updated by C6 (state/bug-backlog/2026-08-27-session-reap-sub-
    # reap-ii-archives-an-age-f0743291e7c9.yaml): this refusal used to bind
    # THIS module only, with `ops/session/reap.py` sub-reap (ii) reaching the
    # SAME dirs on `touched.txt` mtime alone -- no dirty check at all -- and
    # sub-reap (iv) deleting what (ii) archived after 14 days, so a
    # legacy-only dir with genuinely dirty work was refused here and still
    # reachable there. C6 closed that gap by porting this exact rail (and R3)
    # into sub-reap (ii) via a deferred import -- see reap.py's module
    # docstring "Sub-reap (ii) dirty-touched-path refusal". Sub-reap (ii)
    # still does NOT check liveness (R1/R2) -- that gap is unchanged and
    # deliberately out of C6's scope, not this one. Original finding: code-
    # reviewer Finding 3 (informational).
    if _has_unreadable_legacy_record(agent_dir):
        return Verdict(
            agent_dir,
            False,
            "legacy-only touched.txt with no touch-record.jsonl -- claims "
            "unreadable by the current seam, fail-closed",
            owner_id,
            touched_paths,
        )

    # R3: nothing in touched.txt currently dirty.
    dirty_reason = _touched_path_is_dirty(touched_paths, dirty)
    if dirty_reason:
        return Verdict(agent_dir, False, dirty_reason, owner_id, touched_paths)

    # R4: mtime older than 24h.
    try:
        mtime = agent_dir.stat().st_mtime
    except OSError as exc:
        return Verdict(agent_dir, False, f"stat failed — fail-closed: {exc}", owner_id, touched_paths)
    age = now - mtime
    if age < 0:
        age = 0.0
    if age <= _AGE_THRESHOLD_SECONDS:
        return Verdict(agent_dir, False, f"mtime within 24h (age={age:.0f}s) — R4 fails", owner_id, touched_paths)

    return Verdict(
        agent_dir,
        True,
        f"cleared all 4 rails: owner {owner_id} not live, session dir absent, "
        f"no dirty touched paths, age={age:.0f}s",
        owner_id,
        touched_paths,
    )


def _classify_all(repo_root: Path) -> List[Verdict]:
    sessions_dir = hub_for_common(git_common_dir(repo_root))
    agents_base = sessions_dir / ".agents"
    if not agents_base.is_dir():
        return []

    dirty = _dirty_paths(repo_root)
    now = time.time()

    kept = _open_kept(repo_root, "reap_orphaned_agent_dirs")
    verdicts: List[Verdict] = []
    for adir in sorted(agents_base.iterdir()):
        if not adir.is_dir() or adir.name.startswith("."):
            continue
        verdict = _classify(adir, sessions_dir, dirty, now, repo_root)
        if verdict.candidate and kept.holds(adir):
            verdict = Verdict(adir, False, "kept run", verdict.owner_id, verdict.touched_paths)
        verdicts.append(verdict)
    kept.report()
    return verdicts


def _archive_candidate(agent_dir: Path, sessions_dir: Path) -> Optional[str]:
    """Archive one candidate to ``.archive/_agents-<agent_id>-<YYYYMMDD>/`` —
    same shape and collision handling as session.reap sub-reap (ii)'s
    ``_reap_stale_agents`` (coordinator_core/ops/session/reap.py), reused
    rather than reinvented so the two archival paths stay one shape. Returns
    None on success, or an error string on failure.
    """
    archive_root = sessions_dir / ".archive"
    archive_dest = archive_root / f"_agents-{agent_dir.name}-{_today_compact()}"

    if archive_dest.exists():
        # Already archived (idempotent — mirrors _reap_stale_agents).
        return None

    try:
        archive_root.mkdir(parents=True, exist_ok=True)
        agent_dir.rename(archive_dest)
        return None
    except OSError as exc:
        if archive_dest.exists():
            # Concurrent reap already moved it — idempotent.
            return None
        return str(exc)


def _write_audit(audit_path: Path, verdicts: List[Verdict], applied: bool) -> None:
    total = len(verdicts)
    candidates = [v for v in verdicts if v.candidate]
    skipped = [v for v in verdicts if not v.candidate]

    lines: List[str] = []
    lines.append("# Orphaned agent-dir reap — audit\n")
    lines.append(f"Mode: {'APPLY (archived)' if applied else 'DRY-RUN (no changes)'}\n")
    lines.append("")
    lines.append(f"- Total `.agents/` dirs scanned: {total}")
    lines.append(f"- Candidates (cleared all 4 rails): {len(candidates)}")
    lines.append(f"- Skipped (failed at least one rail): {len(skipped)}")
    lines.append("")
    lines.append("## Candidates")
    lines.append("")
    if candidates:
        for v in candidates:
            lines.append(f"- `{v.agent_dir.name}` — {v.reason}")
    else:
        lines.append("(none)")
    lines.append("")
    lines.append("## Skipped")
    lines.append("")
    if skipped:
        for v in skipped:
            lines.append(f"- `{v.agent_dir.name}` — {v.reason}")
    else:
        lines.append("(none)")
    lines.append("")
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    audit_path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(argv) if argv is not None else sys.argv[1:]
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="classify + write audit only (default)")
    mode.add_argument("--apply", action="store_true", help="classify, write audit, then archive candidates to .archive/_agents-<agent_id>-<YYYYMMDD>/")
    parser.add_argument("--repo-root", default=".", help="repo root (default: cwd)")
    parser.add_argument("--audit", default=_DEFAULT_AUDIT_PATH, help="audit file path (repo-relative or absolute)")
    args = parser.parse_args(argv)

    repo_root = Path(args.repo_root).resolve()
    audit_path = Path(args.audit)
    if not audit_path.is_absolute():
        audit_path = repo_root / audit_path

    # An apply run's audit is the only record of WHICH dirs were archived, and
    # a dry-run's is the only record of what it WOULD have touched -- either
    # mode truncating the other's (or its own prior run's) record at the
    # stable default path destroys unrecoverable evidence (observed once,
    # 2026-08-14, on the apply branch; the dry-run branch had the identical
    # gap open). Both modes therefore get their own mode-and-UTC-timestamped
    # file when --audit is left at its default; an explicit --audit PATH is
    # honoured verbatim (no timestamp inserted).
    if args.audit == _DEFAULT_AUDIT_PATH:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        mode_tag = "apply" if args.apply else "dry-run"
        stamped = f"{audit_path.stem}.{mode_tag}-{stamp}{audit_path.suffix}"
        audit_path = repo_root / output_tree_layout.locate(str(repo_root), f"state/audits/{stamped}")

    verdicts = _classify_all(repo_root)
    candidates = [v for v in verdicts if v.candidate]

    applied = bool(args.apply)
    archived: List[str] = []
    failed: List[str] = []
    if applied:
        sessions_dir = hub_for_common(git_common_dir(repo_root))
        for v in candidates:
            err = _archive_candidate(v.agent_dir, sessions_dir)
            if err is None:
                archived.append(v.agent_dir.name)
            else:
                failed.append(f"{v.agent_dir.name}: {err}")

    _write_audit(audit_path, verdicts, applied)

    total = len(verdicts)
    print(f"scanned={total} candidates={len(candidates)} skipped={total - len(candidates)}")
    if applied:
        print(f"archived={len(archived)} failed={len(failed)}")
        for f in failed:
            print(f"  FAILED: {f}", file=sys.stderr)
    print(f"audit written to {audit_path}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
