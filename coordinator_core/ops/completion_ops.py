"""
coordinator_core.ops.completion_ops — plan session appending and the
completion-entry day-coverage sweep.

Purpose: hosts ``plan.append_session`` (a byte-parity port of
``append-plan-session.sh``, DoE 2737ca3d, 2026-07-19) and ``day_coverage_sweep`` —
plus the ``commits:`` YAML-list parsing shared with the post-commit tail. Release
indexing lives in ``ops/release_index`` (``release.write_index``).
``completion.reconcile_commits`` (the module's original third op) was
killed and rebuilt from scratch per PM ruling, 2026-08-23; do not resurrect its
handler, ``resolve_chain_commits``, or the chain-widening helpers it alone used.

``plan.append_session`` appends a session-tracking entry to the plan's
``agent_sessions:`` YAML list (idempotent: same session_id → no-op). Confined to
``docs/plans/<plan>.md``.

Content-additive in-place ONLY (DR-216 D2(iii)): NEVER rewrites, reorders, or deletes
existing plan content. Read-modify-write to a temp file + atomic ``os.replace`` (DR-216 D3).

Byte-parity target: ``append-plan-session.sh`` (DoE 2737ca3d, 2026-07-19,
mapfile/printf write pass).

MUTATING ops (DR-208 §2): write coordinator substrate directly — ``docs/plans/*.md``
completion sections (``plan.append_session``). NEVER writes ``state/handoffs/``, ``archive/handoffs/``,
``state/`` queue subdirs, rag's relational store, or any path outside the
caller-supplied plan/entry file (DR-216 D2(iv)/D4 noun confinement). No git commit
from handlers (DR-216 D2(v)). Blocking FS I/O wrapped via ``asyncio.to_thread``
(DR-216 D3).

Caller ``repo_root`` threading: handler third arg receives ``git_common_dir(caller_worktree)``
via ``_OP_KEY_SCOPE: common_dir`` (ipc.py). Plan path is always a caller-supplied absolute
path parameter — the op does NOT derive it from ``repo_root`` (``plan_path`` is DR-216's noun,
not ``state/``). The handler enforces the empty-path guard (DR-216 D2(iv) minimum) AND a
containment guard (op-family path-containment sweep, 2026-07-08): the resolved ``plan_path``
must be under ``main_worktree_root(repo_root) / "docs" / "plans"``. ``repo_root is None`` is
rejected up front (same shape as ``handoff.transition``/``handoff.stamp``) since containment
requires a derivable worktree root.

Negative-spec (plan.append_session):
  - Does NOT acquire a file lock (in-process command-type, serial-by-construction, DR-215).
  - Session_id MUST be passed by caller; the op does not resolve from env/sentinel.
  - ``created_at`` is accepted as a parameter or generated at call time; NOT the oracle's
    ``_cs_now_iso`` side-channel.

Registered as ``plan.append_session`` in
``ops/__init__.py`` (C3). Classified ``OpClass.MUTATING`` in ``authz/classification.py`` (C3).

Spec backlink: pln-strang-10-residual-writer-clus-b67ff8 § C2
DR authority: docs/decisions/DR-216-changelog-completion-reviewtrail-write-carveout.md § D2
"""

from __future__ import annotations

# Generator-provenance declaration: plan.append_session mutates a
# caller-supplied plan in place under docs/plans/*.md -- a data-dependent set of
# already-tracked files matching a predicate, not a fixed artifact.
MUTATES = ["docs/plans/*.md"]

import asyncio
import datetime
import logging
import os
import re
import tempfile
from pathlib import Path
from typing import List, Optional, Sequence, Set, Tuple

from coordinator_core.claim_state import resolve_claim_state
from coordinator_core.git.run import run_git
from coordinator_core.ipc import register_op
from coordinator_core.machine_resolver import load_flat_registry_file, registry_dir
from coordinator_core.ops._path_guard import contained_path
from coordinator_core.ops.fleet._common import main_worktree_root
from coordinator_core.ops.session_context import resolve_current_session_id
from coordinator_core.session.machinery_paths import (
    machinery_root as _machinery_root,
    share_roots as _share_roots,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# commits: YAML-list parsing — shared by the post-commit tail and
# day_coverage_sweep below (byte-parity oracle: reconcile-completion-commits.sh's
# stored-SHA extraction awk).
# ---------------------------------------------------------------------------


#: Inline (flow-style) ``commits:`` value — ``commits: []``, ``commits: ["a", "b"]``,
#: ``commits: [a, b]``, with an optional trailing ``#`` comment. Group 1 is the raw
#: interior; ``_split_flow_items`` turns it into bare SHA strings.
_COMMITS_FLOW_RE = re.compile(r"^commits:\s*\[(.*)\]\s*(#.*)?$")

#: Block-style ``commits:`` key — the value is empty, items follow as ``  - "<sha>"``
#: lines. A trailing comment is permitted. Deliberately NOT ``^commits:``: that looser
#: form also matches a populated flow list, which is what corrupted entries fleet-wide
#: (example-market-data-repo, 2026-07-22) by appending block items under a flow line.
_COMMITS_BLOCK_RE = re.compile(r"^commits:\s*(#.*)?$")

#: Any ``commits:`` key at all — used only to detect a shape matching neither of the
#: two above, so it can fail loud rather than be silently mis-handled.
_COMMITS_ANY_RE = re.compile(r"^commits:")


def _split_flow_items(interior: str) -> list[str]:
    """Split the interior of a flow-style YAML list into bare, de-quoted item strings.

    ``'"a", "b"'`` → ``["a", "b"]``; ``'a, b'`` → ``["a", "b"]``; ``''`` → ``[]``.
    Order is preserved (load-bearing: the flow→block normalization must not reorder).
    """
    items: list[str] = []
    for raw in interior.split(","):
        val = raw.strip().strip('"').strip("'").strip()
        if val:
            items.append(val)
    return items


def _parse_existing_commits(content: str) -> set[str]:
    """Extract the set of SHA strings already present in the ``commits:`` YAML list.

    Matches the oracle's stored-SHA extraction awk (Step 5):
      - List item detection: ``^[[:space:]]+-[[:space:]]`` (one or more spaces, then ``-``, then space)
      - Value extraction: strip leading ``^[[:space:]]*-[[:space:]]*`` then strip surrounding quotes.
      - Block exit: next top-level alpha key (``^[[:alpha:]]``).

    Returns a set of bare SHA strings (quotes stripped, whitespace stripped).
    """
    shas: set[str] = set()
    fm_n = 0
    in_commits = False

    for line in content.splitlines():
        if line == "---":
            fm_n += 1
            if fm_n == 2:
                break
            continue

        if fm_n != 1:
            continue

        # Inside frontmatter: track commits: block.
        flow = _COMMITS_FLOW_RE.match(line)
        if flow:
            # Flow-style list carries its items on the key line itself; there is no
            # block to enter. Collecting them here is what makes dedup correct against
            # a flow-style entry — without it every stored SHA reads as missing and
            # gets re-appended as a duplicate.
            shas.update(_split_flow_items(flow.group(1)))
            continue

        if _COMMITS_BLOCK_RE.match(line):
            in_commits = True
            continue

        if _COMMITS_ANY_RE.match(line):
            raise ValueError(
                f"unrecognized commits: shape in frontmatter — refusing to parse: {line!r}"
            )

        if in_commits:
            # List item: ^[[:space:]]+-[[:space:]]
            if re.match(r"^\s+-\s", line):
                val = re.sub(r"^\s*-\s*", "", line)
                val = re.sub(r"\s*#.*$", "", val)  # strip trailing inline comment
                val = val.strip().strip('"').strip("'")
                if val:
                    shas.add(val)
            # Next top-level alpha key → exit commits block (^[[:alpha:]])
            elif re.match(r"^[a-zA-Z]", line):
                in_commits = False

    return shas


def _read_frontmatter_field(content: str, key: str) -> Optional[str]:
    """Read a single top-level frontmatter field's value (first block only).

    Byte-parity port of the oracle's awk field-extraction idiom (used for
    ``chain:``, ``authored_by:``, ``claimed_by:``, ``consumed_by:``, ``workstream:``):
      - Scans only the first ``---``…``---`` frontmatter block.
      - Strips the ``key:`` prefix, trailing inline ``# comment``, and
        surrounding single/double quotes.
      - Returns None when the key is absent or the block is malformed.
    """
    fm_n = 0
    prefix_re = re.compile(rf"^{re.escape(key)}:\s*")
    for line in content.splitlines():
        if line == "---":
            fm_n += 1
            if fm_n == 2:
                return None
            continue
        if fm_n != 1:
            continue
        if prefix_re.match(line):
            val = prefix_re.sub("", line, count=1)
            val = re.sub(r"\s*#.*$", "", val)  # strip trailing inline comment
            val = val.strip().strip('"').strip("'")
            return val
    return None


def _iter_files(root: Path) -> List[Path]:
    """Recursively enumerate ``*.md`` files under ``root`` (oracle's ``grep -rl`` scope).

    Returns [] when root doesn't exist — mirrors the oracle's ``[[ -d ]]`` guard.
    """
    if not root.is_dir():
        return []
    return sorted(p for p in root.rglob("*.md") if p.is_file())


def _resolve_handoff_dirs(worktree_root: Path) -> Tuple[List[Path], Optional[str]]:
    """Resolve the two handoff-search roots (state/handoffs/ + archive/handoffs/).

    Mirrors the oracle's ``$(coordinator_state_root)/handoffs`` + ``archive/handoffs``
    dual-root scan, but derives the state root directly from the already-known
    ``worktree_root`` (socket-authoritative, supplied by the IPC engine) rather than
    the oracle's cwd-based ``git rev-parse`` — this is strictly more robust for an
    op invocation, which has no guaranteed cwd binding to the target repo.

    Returns ``(dirs, warning)`` — ``warning`` is a diagnostic string, non-None only
    when ``worktree_root`` genuinely IS the meta-repo (``is_meta_repo`` truthy) but
    resolving the central agent-klabauter root then raised, so the caller falls back to the
    per-repo ``state/handoffs`` dir instead of the real central location — meaning
    ``claimed_by:`` (or legacy ``consumed_by:``) handoffs living there are invisible to
    Axis-1 widening. Surfaced
    both via ``logger.warning`` and the returned string (threaded into the caller's
    ``warnings`` list) so the miss has a diagnostic trail like every other skip reason
    in this module. (Review: code-reviewer — Finding 1, P1: this except branch
    previously swallowed the exception with zero diagnostic.)
    """
    state_root = worktree_root / "state"
    warning: Optional[str] = None
    try:
        from coordinator_core.meta_repo_identity import is_meta_repo

        if is_meta_repo(str(worktree_root)):
            from coordinator_core.engine_root import coordinator_engine_root

            state_root = Path(coordinator_engine_root()) / "state"
    except Exception as exc:  # noqa: BLE001 — best-effort central-root resolution
        logger.warning(
            "completion.reconcile_commits: meta-repo central-root resolution "
            "failed, falling back to per-repo state dir: %s",
            exc,
        )
        warning = (
            f"meta-repo central-root resolution failed ({exc}) — falling back to "
            "per-repo state dir; claimed_by (or legacy consumed_by) handoffs in the real central location "
            "may be invisible to chain-widening"
        )
    return [state_root / "handoffs", worktree_root / "archive" / "handoffs"], warning


def _canonicalize_stored_shas(
    worktree_root: Path, stored_shas: Sequence[str]
) -> Tuple[Set[str], List[str]]:
    """Canonicalize stored (possibly short) SHAs to full SHAs via ``git cat-file --batch-check``.

    BATCHED (2026-08 spawn-amplification fix, chunk C9): one ``git cat-file
    --batch-check``, stdin-fed with every ``<sha>^{commit}`` candidate, replaces
    one ``git rev-parse --verify`` spawn per stored sha — this loop resolves
    independent OBJECT questions (each stdin line answered independently of
    every other), the batchable shape (§ Anti-scope 1/2/4 governing
    discrimination) — not a range walk, so no
    ``reachable(positives) \\ reachable(negatives)`` collapse risk applies.
    Mirrors ``coordinator_core.ops.emit.resolvers.classify_shas_on_origin_main``'s
    batch-check idiom: ``--batch-check`` emits exactly one output line per input
    line, in input order, even for objects that don't resolve (printed as
    ``<input> missing``) — line-for-line zip against the input list recovers
    per-sha canonicalization without depending on ``%(objectname)`` prefix-matching
    an abbreviated input string (§ Anti-scope 25: the returned-set-vs-requested-set
    reconciliation this needs — unlike ``--ignore-missing`` batched ``git log``,
    ``--batch-check`` never silently drops a line, so no separate reconciliation
    pass is required here).

    This composes ``coordinator_core.git.run.run_git`` directly, feeding the batch-check
    candidates via its bytes-only ``input=`` parameter — the same shape
    ``classify_shas_on_origin_main`` itself uses for its own ``--batch-check`` call.

    A rev-parse-equivalent failure (ambiguous/unknown ref, or a genuine
    subprocess failure) still WARNs, never crashes — the SHA is simply treated
    as unmatched (never false-folded), same contract as the original per-sha loop.
    """
    full_set: Set[str] = set()
    warnings: List[str] = []
    candidates = [sha for sha in stored_shas if sha]
    if not candidates:
        return full_set, warnings

    def _warn_all() -> Tuple[Set[str], List[str]]:
        return full_set, [f"rev-parse failed for {sha} — treating as unmatched" for sha in candidates]

    stdin_payload = ("\n".join(f"{sha}^{{commit}}" for sha in candidates) + "\n").encode("utf-8")
    result = run_git(
        ["cat-file", "--batch-check=%(objectname) %(objecttype)"],
        cwd=str(worktree_root),
        input=stdin_payload,
    )

    if result.returncode != 0:
        return _warn_all()

    lines = result.stdout.splitlines()
    if len(lines) != len(candidates):
        # Malformed/unexpected batch-check output shape — degrade every entry
        # rather than risk misaligning a line to the wrong sha.
        return _warn_all()

    for sha, line in zip(candidates, lines):
        parts = line.split()
        if len(parts) == 2 and parts[1] == "commit":
            full_set.add(parts[0])
        else:
            warnings.append(f"rev-parse failed for {sha} — treating as unmatched")

    return full_set, warnings


# ---------------------------------------------------------------------------
# plan.append_session — append session-tracking entry to agent_sessions: list
# ---------------------------------------------------------------------------
# Byte-parity oracle: append-plan-session.sh (mapfile/printf write pass).
# ---------------------------------------------------------------------------


def _now_iso_utc() -> str:
    """Return the current UTC time in ISO-8601 format matching ``_cs_now_iso()``.

    Oracle: ``date -u +"%Y-%m-%dT%H:%M:%SZ"`` → e.g., ``2026-07-06T12:00:00Z``.
    """
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _apply_session_append(
    content: str,
    session_id: str,
    status: str,
    created_at: str,
) -> tuple[str, bool]:
    """Append a session-tracking entry to the ``agent_sessions:`` YAML list.

    Byte-parity port of ``append-plan-session.sh`` (mapfile/printf write pass).

    Entry format (oracle encoding contract):
        ``  - "<session_id>|<status>|<created_at>"``

    Idempotency (Layer 3 / oracle dedup): if a list item already contains ``session_id``
    as its first ``|``-delimited field, returns ``(content, False)`` without modification.

    Insert position (mirrors oracle Bash logic):
        - Key exists + entries present: insert after the last existing entry (last_entry_idx).
        - Key exists + no entries: insert after the key line (agent_sessions_key_idx).
        - Key absent: insert ``agent_sessions:`` block + entry immediately before the closing
          ``---`` fence (close_idx).

    Write format (mirrors ``printf '%s\\n' "${new_lines[@]}"``:
        Lines stored without trailing newline; output joined with ``\\n`` + trailing ``\\n``.

    Returns:
        (modified_content, True) on success; (content, False) on idempotent no-op.

    Raises:
        ValueError: malformed frontmatter (no leading or closing ``---`` fence).
    """
    new_entry = f"{session_id}|{status}|{created_at}"
    new_line = f'  - "{new_entry}"'

    # Oracle: mapfile -t lines < "${plan_file}" → strips trailing newlines per element.
    lines = content.splitlines(keepends=False)
    total_lines = len(lines)

    if total_lines == 0 or lines[0] != "---":
        raise ValueError("malformed frontmatter: no leading --- fence")

    # Find closing --- fence (oracle: for (( i=1; i<total_lines; i++ )) ... if [[ "${lines[$i]}" == "---" ]])
    close_idx = -1
    for i in range(1, total_lines):
        if lines[i] == "---":
            close_idx = i
            break

    if close_idx < 0:
        raise ValueError("malformed frontmatter: no closing --- fence")

    # Parse agent_sessions: block within frontmatter.
    in_agent_sessions = False
    agent_sessions_key_idx = -1
    last_entry_idx = -1

    for i in range(1, close_idx):
        line = lines[i]
        if line == "agent_sessions:":
            in_agent_sessions = True
            agent_sessions_key_idx = i
            continue

        if in_agent_sessions:
            # List item: re.match(r'^\s+-\s', line) mirrors oracle [[ "${line}" =~ ^[[:space:]]*-[[:space:]] ]]
            if re.match(r"^\s+-\s", line):
                last_entry_idx = i
                # Idempotency check: strip leading '  - ' and surrounding quotes, take first |field.
                entry_raw = re.sub(r"^\s*-\s*", "", line).strip('"').strip("'")
                existing_sid = entry_raw.split("|")[0]
                if existing_sid == session_id:
                    return content, False  # Already present — Layer 3 dedup.
            elif line and not re.match(r"^\s", line):
                # Non-blank, non-indented line → next frontmatter key; exit block.
                in_agent_sessions = False

    # Build modified lines (oracle: new_lines=(); for i: new_lines+=("${lines[$i]}") ... ).
    if agent_sessions_key_idx >= 0:
        # Key exists: insert after last entry or after key if no entries yet.
        insert_after = last_entry_idx if last_entry_idx >= 0 else agent_sessions_key_idx
        new_lines: list[str] = []
        for i in range(total_lines):
            new_lines.append(lines[i])
            if i == insert_after:
                new_lines.append(new_line)
    else:
        # Key absent: insert agent_sessions: block immediately before the closing --- fence.
        # Oracle: if (( i == close_idx )): push "agent_sessions:" + new_line, then push lines[i].
        new_lines = []
        for i in range(total_lines):
            if i == close_idx:
                new_lines.append("agent_sessions:")
                new_lines.append(new_line)
            new_lines.append(lines[i])

    # Reconstruct: mirrors printf '%s\n' "${new_lines[@]}" (newline after each element).
    modified = "\n".join(new_lines) + "\n"
    return modified, True


def append_plan_session(
    plan_path: str,
    session_id: str,
    status: str = "working",
    created_at: Optional[str] = None,
) -> dict:
    """Append a session-tracking record to the plan's ``agent_sessions:`` YAML list.

    Byte-parity port of ``append-plan-session.sh`` (mapfile/printf write pass).

    Entry encoding contract (oracle): ``"<session_id>|<status>|<created_at>"``
    where ``created_at`` is an ISO-8601 UTC timestamp (``YYYY-MM-DDThh:mm:ssZ``).

    Idempotency: if ``session_id`` is already present as the first ``|``-field of any
    existing entry, returns without writing (matches oracle Layer-3 dedup).

    DR-216 bounds (D2):
      (i)  Per-record idempotent: same session_id → no-op.
      (ii) Git-reversible: only appends a new list entry; never rewrites/reorders/deletes.
      (iii) Content-additive in-place only.
      (iv)  Confined to the caller-supplied ``plan_path`` (the ``docs/plans/*.md`` noun).
      (v)   No git commit.

    Parameters:
        plan_path:   Absolute path to the plan file.
        session_id:  Session ID to record (caller-resolved; not derived from env/sentinel here).
        status:      Entry status field (default ``"working"``).
        created_at:  ISO-8601 UTC timestamp; generated via ``_now_iso_utc()`` when absent.

    Returns:
        dict with keys: ``plan_path``, ``appended`` (bool), ``session_id``, ``created_at``.

    Locking (DR-216 § D2 criterion (vi), AMENDED 2026-08-06): the read-modify-write
    of ``plan_path`` runs under ``coordinator_core.locked_write.locked_rmw``, keyed
    to ``plan_path``, whenever a git repo root is resolvable for it — this function
    takes no ``worktree_root`` parameter, so the repo root is derived directly from
    ``plan_path`` itself (idiom: ``plan_status_transition._stamp_implemented``'s own
    ``_resolve_repo_root_for(plan_path)`` call). The transform between read and
    write is pure in-memory (no git subprocess), so the whole mutate closure is the
    critical section — there is no "expensive work to keep outside the lock" split
    here, unlike ``reconcile_completion_commits``.
    """
    if not created_at:
        created_at = _now_iso_utc()

    path = Path(plan_path)

    _state: dict = {"appended": False}

    def mutate(old_text: str) -> str:
        modified, was_appended = _apply_session_append(old_text, session_id, status, created_at)
        _state["appended"] = was_appended
        return modified if was_appended else old_text

    from coordinator_core.archive_stamp import _resolve_repo_root_for
    from coordinator_core.locked_write import locked_rmw

    _derived_worktree, lock_repo_root = _resolve_repo_root_for(path)

    if lock_repo_root is not None:
        locked_rmw(path, mutate, repo_root=lock_repo_root)
    else:
        # No resolvable git repo root for `plan_path` — same fallback shape as
        # `plan_status_transition._stamp_implemented`'s no-repo branch (see
        # `reconcile_completion_commits`'s identical fallback for the full
        # rationale): a path outside any git worktree has no lock-sidecar
        # namespace and no concurrent-writer hazard to serialise against.
        if not path.exists():
            raise FileNotFoundError(str(path))
        old_text = path.read_text(encoding="utf-8")
        new_text = mutate(old_text)
        if new_text != old_text:
            dir_path = path.parent
            fd, tmp_path = tempfile.mkstemp(dir=str(dir_path), suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
                    fh.write(new_text)
                os.replace(tmp_path, str(path))
            except Exception:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    # Best-effort tmp-file cleanup on the error path; the
                    # original exception is re-raised below regardless.
                    pass
                raise

    if not _state["appended"]:
        return {
            "plan_path": plan_path,
            "appended": False,
            "session_id": session_id,
            "created_at": created_at,
            "no_op": True,
        }

    return {
        "plan_path": plan_path,
        "appended": True,
        "session_id": session_id,
        "created_at": created_at,
        "no_op": False,
    }


# ---------------------------------------------------------------------------
# JSON-RPC handlers
# ---------------------------------------------------------------------------


@register_op("plan.append_session")
async def _append_session_handler(
    params: dict, repo_root: Optional[Path] = None
) -> dict:
    """JSON-RPC ``plan.append_session`` handler.

    MUTATING (DR-216): appends a session-tracking entry to the caller-supplied plan
    file's ``agent_sessions:`` YAML list. Blocking FS I/O runs via ``asyncio.to_thread``
    (DR-216 D3).

    Required params:
        plan_path  (str): absolute path to the plan file.
        session_id (str): session ID to record; falls back to CLAUDE_CODE_SESSION_ID env var.

    Optional params:
        status     (str): entry status (default ``"working"``).
        created_at (str): ISO-8601 UTC timestamp; generated if absent.

    Returns:
        {plan_path, appended, session_id, created_at, no_op}

    DR authority: docs/decisions/DR-216-changelog-completion-reviewtrail-write-carveout.md § D2
    """
    plan_path: str = params.get("plan_path", "")
    # Caller-supplied session_id still wins (this op's documented contract).
    # The FALLBACK, however, must not be a raw os.environ read: under warm
    # serving this handler runs inside a long-lived server whose environment
    # names whoever spawned it, so the row was stamped with a stranger's
    # authorship. `resolve_current_session_id` reads the per-request identity
    # `warm.entry_seam.per_request_state` binds, and falls through to the same
    # env ladder on the cold path.
    session_id: str = params.get("session_id") or (
        resolve_current_session_id() or ""
    ).strip()
    status: str = params.get("status", "working")
    created_at: Optional[str] = params.get("created_at") or None

    # DR-216 D2(iv) noun confinement: empty-path guard (mandatory).
    if not plan_path:
        return {"error": "plan.append_session: 'plan_path' param is required", "no_op": True}

    # Op-family path-containment sweep, 2026-07-08: repo_root is required to derive the
    # worktree root (common_dir scope keying guarantees the command-type invoker always
    # supplies --repo; see ipc.py's _OP_KEY_SCOPE["plan.append_session"] = "common_dir").
    # Mirrors handoff.transition/handoff.stamp's repo_root-required gate — containment is not
    # optional, so the worktree root must always be derivable.
    if repo_root is None:
        return {
            "error": (
                "plan.append_session: repo_root is required "
                "(no founding root available — handler called without socket-authoritative common_dir)"
            ),
            "no_op": True,
        }

    worktree = main_worktree_root(repo_root)

    # Containment: resolved plan_path MUST be under <worktree>/docs/plans/ (the DR-216 noun).
    # docs/problems/2026-07-08-op-family-path-containment-investigation.md § 4.
    p = Path(plan_path)
    if not p.is_absolute():
        p = worktree / p
    contained = contained_path(p, [worktree / "docs" / "plans"])
    if contained is None:
        return {
            "error": f"plan.append_session: plan_path escapes docs/plans/: {plan_path!r}",
            "no_op": True,
        }
    plan_path = str(contained)

    return await asyncio.to_thread(
        append_plan_session,
        plan_path=plan_path,
        session_id=session_id,
        status=status,
        created_at=created_at,
    )


# ---------------------------------------------------------------------------
# completion.day_coverage_sweep — reverse (commit -> entry) membership sweep
# ---------------------------------------------------------------------------
# Purpose: every existing writer in this module (resolve_chain_commits /
# _collect_chain_session_ids) is PULL-side — it starts from an entry that
# already exists and walks outward for commits to fold in. Nothing here ever
# starts from a commit and asks which entry (if any) should own it. This is
# the missing REVERSE direction: a flat, read-only membership test of "does
# any archive/completed/**/*.md commits: list already claim this SHA",
# day-bounded rather than merge_base..HEAD-bounded (the latter is
# branch-divergence-scoped and silently shrinks as origin/main advances —
# see day_coverage_sweep's own docstring). READ-ONLY: writes no commits:
# field, mutates nothing on disk.
#
# NOT wired through @register_op / the JSON-RPC op-classification quad
# (op_scopes.py / authz/classification.py / ops/_registry_map.py /
# authz/registration_quad.py) — those four files are outside this chunk's
# write-scope. Precedent for a read-only op living outside that machinery:
# coordinator_core.ops.query_completions.main, invoked directly from its CLI
# trampoline (coordinator/bin/query-completions.py) rather than via
# cc_invoke.route()/route_mutation(). day-coverage-sweep.py follows the same
# shape — direct import, no IPC dispatch.
# ---------------------------------------------------------------------------

#: A Session-Id trailer line within a commit body (git trailer convention —
#: same key this module's chain-widening already greps for via
#: ``git log --grep=^Session-Id: <sid>$``, see ``_collect_session_log``).
_SESSION_ID_TRAILER_RE = re.compile(r"^Session-Id:\s*(\S+)", re.MULTILINE)

#: Calendar-day argument shape for ``day_coverage_sweep`` (``YYYY-MM-DD``).
_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

#: Commit subject emitted by the cross-repo memo DELIVERY path — literally
#: ``f"cross-repo: deliver {title} memo from {sender}"`` in
#: ``coordinator_core.ops.fleet.memo_send._commit_delivered_memo``. A commit
#: carrying this subject IN THIS TREE was produced by a SIBLING repo's engine
#: committing across the tree boundary: agent-klabauter's own sends land in the
#: receiver's tree, never here, so the sender slug is by construction foreign
#: (empirically: claude-central-em, coordinator-content-repo-em, example-cockpit-repo-em,
#: example-retrieval-repo-em, example-market-data-repo-em, example-retrieval-repo-ue-addon-em,
#: example-game-repo-em, example-store-repo-em — never a agent-klabauter slug across all 602
#: delivery commits in history).
_FOREIGN_DELIVERY_SUBJECT_RE = re.compile(r"^cross-repo: deliver .+ memo from \S+$")

#: The only tree the delivery path writes: ``_commit_delivered_memo`` runs a
#: pathspec-scoped ``git commit -- <memo_relpath>`` where ``memo_relpath`` is
#: the inbox file it just created. Used as the STRUCTURAL half of the
#: foreign-authored predicate, so a subject string alone can never classify.
_FOREIGN_DELIVERY_PATH_PREFIX = ("state/cross-repo/inbox/", "cross-repo/inbox/")

#: Registry key prefix under which the machine-local registry declares every
#: fleet repo root it knows (``"repos.content_root" = '/Users/…/coordinator-content-repo'``).
#: Read through ``machine_resolver`` — the sanctioned cross-repo path-resolution
#: substrate — never a hardcoded sibling path or a ``__file__``-relative walk.
_REGISTRY_REPO_KEY_PREFIX = "repos."

#: Session-scoped artifact directory a coordinator session leaves in the repo it
#: is HOMED in: one subdirectory per session, named with the session's FULL id
#: (``state/subagent-share/<session-id>/``, the DR-091 reviewer-sidecar home).
#: `machinery_paths.machinery_root` owns the parent; the bucket leaf is
#: joined here since this reads across every registry-declared repo root,
#: not one session's own `share_dir`.
_MACHINERY_SHARE_LEAF = "subagent-share"

#: Ceremony records, whose filenames are ``<session-id-prefix>-<UTC-stamp>.json``
#: under a per-ceremony subdirectory (``state/ceremony/wsc/<prefix>-<stamp>.json``).
_SESSION_CEREMONY_REL = ("state", "ceremony")

#: Length of the session-id prefix a ceremony filename carries — the first 12
#: characters of the UUID, i.e. through the end of its second group
#: (``468b3c12-ad00-…`` -> ``468b3c12-ad0``). 48 bits of the id, so a
#: cross-session prefix collision is not a practical concern; ambiguous
#: prefixes are dropped rather than guessed (see ``_sibling_homed_session_ids``).
_CEREMONY_SID_PREFIX_LEN = 12


def _registry_repo_roots() -> List[Path]:
    """Every repo root the machine-local registry declares under ``repos.*``.

    File precedence mirrors ``machine_resolver.registry_get``
    (``registry.local.toml`` shadows ``registry.toml``); enumeration is by key
    prefix rather than a per-key ``registry_get`` call because the caller wants
    the whole fleet, not one named sibling. Returns [] when the registry is
    absent or unreadable — ``load_flat_registry_file`` already degrades a
    missing or malformed TOML to an empty dict, so no repo-resolution failure
    can raise out of a read-only diagnostic.
    """
    reg_dir = registry_dir()
    roots: dict = {}
    for fname in ("registry.local.toml", "registry.toml"):
        for key, value in load_flat_registry_file(reg_dir / fname).items():
            if not key.startswith(_REGISTRY_REPO_KEY_PREFIX):
                continue
            if key in roots or not isinstance(value, str) or not value:
                continue
            roots[key] = Path(value)
    return list(roots.values())


def _sibling_homed_session_ids(
    worktree_root: Path, session_ids: Set[str]
) -> Set[str]:
    """Identify which of ``session_ids`` are homed in a SIBLING fleet repo.

    A coordinator session leaves session-scoped artifacts — a
    ``state/subagent-share/<session-id>/`` directory, a
    ``state/ceremony/<kind>/<session-id-prefix>-<stamp>.json`` record — in the
    repo it is homed in, i.e. the tree it was launched against. A session homed
    in coordinator-content-repo that commits into agent-klabauter's tree therefore leaves those
    artifacts in DoE's tree, not here. Since completion entries are single-repo
    by construction (``completion.reconcile_commits`` enumerates a session's
    commits via ``git log --grep`` against ``main_worktree_root(repo_root)``
    only, and an entry is written at the session's own workstream-complete in
    its own home repo), agent-klabauter owes no completion entry for such a session and
    none will ever exist.

    PREDICATE — positive evidence in a sibling tree, and nothing else:
    a session id is classified sibling-homed only when a registry-declared repo
    OTHER than this one carries one of the two session-scoped artifacts above
    for that exact id. Presence of the same session's artifacts in THIS tree is
    deliberately NOT disqualifying: a sibling-homed session that dispatches a
    subagent while working in agent-klabauter's tree provisions a share directory here
    too (4 of 95 sibling-homed ids over 2026-07-26..29 did exactly that), so
    treating a local footprint as proof of local homing would misclassify them.

    Why NOT the inverse test, "absent from this repo's own ``state/`` tree":
    it is the tempting cheap predicate and it fails OPEN. 36 of 85 agent-klabauter-homed
    orphan session ids over 2026-07-26..29 left no ``state/`` footprint at all
    (a session that dispatches no subagent and runs no ceremony leaves none),
    so absence-of-local-footprint would relabel 36 genuine orphans as somebody
    else's problem — the exact failure this partition exists to avoid, and
    strictly worse than the honest over-count it replaces.

    Why NOT the commit trailers: they carry no home-repo marker. Across the
    same window the trailer key sets of the two populations differ only in
    incidental content (``Deliverable-Id`` appears on 75 of 94 sibling-homed
    orphan commits and 6 of 87 agent-klabauter-homed ones — a baton marker, not a home
    marker). Nothing in the trailer block names the authoring session's tree.
    Making this classifiable from the commit alone needs a new trailer, which
    is a fleet-wide contract change, not a local one.

    Why NOT ``~/.claude/projects/<mangled-repo-path>/<session-id>.jsonl``, the
    transcript directory that made the population visible in the first place:
    it is Claude Code's private machine-local layout, outside every repo, on a
    path a portable cross-platform engine must not assume exists. A
    registry-resolved sibling repo read is a coordinator-owned artifact shape
    on a coordinator-sanctioned resolution path, which this engine already
    depends on elsewhere.

    FAILS CLOSED at every rung: an unreadable registry, a sibling clone that
    is not present on this machine, or an unreadable ``state/`` tree all yield
    fewer classifications, leaving the affected commits in ``orphaned`` — an
    honest over-count, never a silent exoneration.

    Args:
        worktree_root: this repo's root — already a worktree root, not a git
            common dir, so it is resolved directly rather than through
            ``main_worktree_root`` (whose contract is ``common_dir.parent``).
            Excluded from the sibling scan by resolved-path identity, so this
            repo's own registry entry can never classify its own sessions.
        session_ids: the candidate ids to classify (the sweep passes only the
            ids that would otherwise be reported orphaned).

    Returns:
        The subset of ``session_ids`` with sibling-tree evidence. Empty set
        when there is none, or when nothing resolves.
    """
    if not session_ids:
        return set()

    self_root = worktree_root.resolve()

    # Ambiguous prefixes are dropped rather than guessed — a ceremony filename
    # cannot distinguish two ids sharing their first 12 characters.
    by_prefix: dict = {}
    for sid in session_ids:
        by_prefix.setdefault(sid[:_CEREMONY_SID_PREFIX_LEN], []).append(sid)
    unique_prefixes = {p: ids[0] for p, ids in by_prefix.items() if len(ids) == 1}

    sibling_homed: Set[str] = set()
    for repo_root in _registry_repo_roots():
        try:
            if repo_root.resolve() == self_root or not repo_root.is_dir():
                continue
        except OSError:
            # registry root unreadable/gone; treat as not a sibling repo
            continue

        # Both share roots -- see machinery_paths.share_roots.
        for share_dir in (Path(d) for d in _share_roots(str(repo_root))):
            try:
                for child in share_dir.iterdir():
                    if child.name in session_ids and child.is_dir():
                        sibling_homed.add(child.name)
            except OSError:
                # share dir unreadable/gone; no sibling to home under it
                continue

        ceremony_dir = repo_root.joinpath(*_SESSION_CEREMONY_REL)
        try:
            kinds = list(ceremony_dir.iterdir())
        except OSError:
            kinds = []
        for kind in kinds:
            try:
                records = list(kind.iterdir())
            except OSError:
                # ceremony kind dir unreadable/gone; no records to attribute
                continue
            for record in records:
                sid = unique_prefixes.get(record.name[:_CEREMONY_SID_PREFIX_LEN])
                if sid is not None and record.name[_CEREMONY_SID_PREFIX_LEN:].startswith("-"):
                    sibling_homed.add(sid)

    return sibling_homed


def _day_commit_log(worktree_root: Path, day: str) -> List[Tuple[str, Optional[str]]]:
    """Enumerate (full_sha, session_id_or_None) for every HEAD commit whose
    COMMIT date (not author date) falls within the UTC calendar day ``day``.

    DAY-BOUNDED against ``day``'s UTC midnight-to-midnight window —
    deliberately NOT ``merge_base..HEAD``-bounded the way
    ``resolve_chain_commits`` scopes its own git-log calls. That bound is
    branch-divergence-scoped: it silently narrows every time ``origin/main``
    advances, which is exactly the blind spot this sweep exists to avoid.

    ``--since``/``--until`` is NOT used to
    bound the walk: git's revision walk assumes roughly-monotonic commit
    dates and can terminate early (or skip) once it believes it has passed
    the ``--since`` threshold, which silently drops commits on a branch with
    non-monotonic dates — a merge pulling in commits from a diverged branch,
    or clock skew across the ~8 concurrently-committing peer sessions this
    repo runs under. That's exactly the "silently shrinking bound" failure
    class this sweep exists to replace (see module header re:
    ``merge_base..HEAD``). ``--since-as-filter`` (git >= 2.13) is a pure
    output filter that never affects which commits are walked — it never
    early-terminates — so it is used here as a coarse pre-filter only. The
    Python-side ``day_start``/``day_end`` bound below is the actual
    correctness guarantee (never trusting ``--since``/``--until`` alone),
    applied to the parsed strict-ISO commit date (``%cI``) of every walked
    commit.

    Commit-date (not author-date) and UTC are the chosen axis/timezone —
    consistent with this module's other git-log consumers
    (``_collect_session_log``, ``resolve_chain_commits``), none of which
    reference author-date anywhere. Returns [] (never raises) when the day
    has zero commits or the underlying ``git log`` call fails — mirrors this
    module's git-command WARN-not-raise posture throughout
    (``_canonicalize_stored_shas``, ``resolve_chain_commits``'s merge-base
    probe).
    """
    day_start = datetime.datetime.strptime(day, "%Y-%m-%d").replace(
        tzinfo=datetime.timezone.utc
    )
    day_end = day_start + datetime.timedelta(days=1)

    result = run_git(
        [
            "log",
            "HEAD",
            f"--since-as-filter={day} 00:00:00 +0000",
            f"--until={day} 23:59:59 +0000",
            "--pretty=format:%H%x1f%cI%x00%B%x03",
        ],
        cwd=str(worktree_root),
    )
    if result.returncode != 0 or not result.stdout:
        return []

    pairs: List[Tuple[str, Optional[str]]] = []
    for record in result.stdout.split("\x03"):
        record = record.strip("\n")
        if not record:
            continue
        head, _, body = record.partition("\x00")
        sha, _, commit_date_iso = head.partition("\x1f")
        sha = sha.strip()
        if not sha:
            continue
        try:
            commit_dt = datetime.datetime.fromisoformat(commit_date_iso.strip())
        except ValueError:
            # Unparseable commit date: don't silently drop a commit whose
            # SHA git *did* return — fail open (include it) rather than
            # trusting an unbounded string comparison.
            commit_dt = None
        if commit_dt is not None:
            commit_dt = commit_dt.astimezone(datetime.timezone.utc)
            if not (day_start <= commit_dt < day_end):
                continue
        match = _SESSION_ID_TRAILER_RE.search(body)
        pairs.append((sha, match.group(1) if match else None))
    return pairs


def _foreign_delivery_commits(
    worktree_root: Path, day: str, day_shas: Set[str]
) -> Set[str]:
    """Identify the commits on ``day`` a sibling repo's engine authored.

    PREDICATE — conjunction of two facts, both required:
      1. the subject is the delivery subject agent-klabauter's own memo-send engine
         generates (``_FOREIGN_DELIVERY_SUBJECT_RE``), and
      2. every path the commit touches is under ``cross-repo/inbox/``
         (``_FOREIGN_DELIVERY_PATH_PREFIX``) — the pathspec
         ``_commit_delivered_memo`` scopes its commit to.

    Why NOT "has no ``Session-Id:`` trailer", the tempting structural fact:
    it is a strictly WIDER set and using it would hide real orphans. Over
    2026-07-26..29, 208 commits carry no trailer, but only 171 are
    deliveries; the other 37 are agent-klabauter's own commits that simply lost the
    trailer (subjects like ``install:``, ``dogfood:``, ``fleet:``, ``F7b:``).
    Those 37 are exactly the genuine orphans the sweep exists to surface, so
    absence-of-trailer is corroborating evidence, never the test.

    Why NOT the subject regex alone: a subject is free text any session can
    write, and the memo title inside it is caller-supplied. Pairing it with
    the touched-path set makes the predicate structural — a commit is
    classified foreign only if it looks like a delivery AND touched nothing
    but the inbox, which is what the delivery path can physically produce.

    Presence of a trailer is deliberately NOT disqualifying. Before the
    all-hooks-off delivery mechanism landed, the receiver's own
    ``prepare-commit-msg`` hook injected a FALSE ``Session-Id`` onto foreign
    deliveries (see ``memo_send``'s module docstring); 172 historical
    delivery commits carry one. Those commits are still foreign-authored and
    still have no agent-klabauter session behind them.

    Merge commits are excluded by construction — ``--name-only`` emits no
    paths for them, and an empty path set is never treated as satisfying
    condition 2.

    Args:
        worktree_root: repo root (git worktree).
        day: ``YYYY-MM-DD`` — the same UTC calendar day ``_day_commit_log``
            walked.
        day_shas: the in-day SHA set ``_day_commit_log`` already resolved.
            That helper stays the sole authority on day membership (it
            applies the Python-side ``%cI`` bound this call does not); this
            function only annotates SHAs it already returned.

    Returns:
        The subset of ``day_shas`` that is foreign-authored. Returns an
        empty set (never raises) when the git call fails — mirrors this
        module's WARN-not-raise posture, and failing to the empty set keeps
        those commits in the orphaned bucket rather than silently hiding
        them.
    """
    if not day_shas:
        return set()

    result = run_git(
        [
            "log",
            "HEAD",
            f"--since-as-filter={day} 00:00:00 +0000",
            f"--until={day} 23:59:59 +0000",
            "--name-only",
            "--pretty=format:%x03%H%x1f%s",
        ],
        cwd=str(worktree_root),
    )
    if result.returncode != 0 or not result.stdout:
        return set()

    foreign: Set[str] = set()
    for chunk in result.stdout.split("\x03"):
        if not chunk.strip():
            continue
        lines = chunk.split("\n")
        sha, _, subject = lines[0].partition("\x1f")
        sha = sha.strip()
        if sha not in day_shas:
            continue
        if not _FOREIGN_DELIVERY_SUBJECT_RE.match(subject.strip()):
            continue
        paths = [line for line in lines[1:] if line.strip()]
        if not paths:
            continue
        if all(path.startswith(_FOREIGN_DELIVERY_PATH_PREFIX) for path in paths):
            foreign.add(sha)
    return foreign


def day_coverage_sweep(worktree_root: Path, day: str) -> dict:
    """Flat reverse (commit -> entry) membership sweep for one calendar day.

    For every commit landing on ``day`` (UTC, commit-date — see
    ``_day_commit_log``), tests flat membership against every ``commits:``
    list under ``archive/completed/**/*.md`` — the missing reverse direction
    this module never had (every existing writer pulls commits toward an
    entry that already exists; nothing here previously started from a commit
    and asked which entry should own it). This is a flat set-membership test,
    NOT a per-entry chain derivation (``resolve_chain_commits`` /
    ``_collect_chain_session_ids`` already own that pull-side shape).

    Unclaimed commits are partitioned four ways:
      - FOREIGN-AUTHORED: a sibling repo's engine committed the commit
        directly into this tree while delivering a cross-repo memo. No
        agent-klabauter session authored it, so no completion entry can ever claim
        it and none is expected — see ``_foreign_delivery_commits`` for the
        predicate and why absence of a ``Session-Id:`` trailer is NOT it.
        Tested BEFORE the trailer-driven buckets below, because the
        pre-hooks-off delivery mechanism injected false trailers onto some
        foreign commits; tested AFTER ``claimed``, because an entry that
        literally lists the SHA is ground truth either way.
      - RECOVERABLE: the commit carries a ``Session-Id:`` trailer matching
        a known entry's ``authored_by`` or ``chain`` frontmatter value —
        i.e. an entry that could plausibly claim it already exists.
      - IN-FLIGHT: the commit's ``Session-Id:`` matches an *open* handoff's
        ``claimed_by`` (or legacy ``consumed_by``) field — work is still
        underway, no completion entry is expected yet.
      - SIBLING-HOMED: the commit's ``Session-Id:`` belongs to a session homed
        in another fleet repo, which committed into this tree. Completion
        entries are single-repo by construction, so this repo owes no entry —
        see ``_sibling_homed_session_ids`` for the predicate and for why the
        commit trailers, the local-footprint inverse, and Claude Code's
        transcript directory were each rejected as the signal. Tested LAST of
        the four, after ``recoverable`` and ``in_flight``: a trailer matching
        one of THIS repo's own entries or open handoffs is local positive
        evidence of local ownership and outranks sibling-tree evidence, so this
        partition only ever reclassifies what would otherwise be orphaned.
      - GENUINELY ORPHANED: none of the above — no trailer, or a trailer
        matching nothing known, on a commit some agent-klabauter session did author.

    READ-ONLY: performs zero writes. Does not fold anything into any
    entry's ``commits:`` list, mutate any handoff, or run any mutating git
    verb — a pure diagnostic composing this module's existing read-only
    ``run_git`` calls and file-scan helpers (``_iter_files``,
    ``_parse_existing_commits``, ``_read_frontmatter_field``,
    ``_canonicalize_stored_shas``, ``_resolve_handoff_dirs``).

    Args:
        worktree_root: repo root (git worktree), same noun as every other
            git-resolution entry point in this module.
        day: ``YYYY-MM-DD`` (UTC calendar day to sweep).

    Returns:
        {
          "day": str,
          "total_commits": int,
          "claimed_count": int,
          "unclaimed_count": int,
          "foreign": [full_sha, ...],
          "recoverable": [full_sha, ...],
          "in_flight": [full_sha, ...],
          "sibling_homed": [full_sha, ...],
          "orphaned": [full_sha, ...],
          "foreign_count": int,
          "recoverable_count": int,
          "in_flight_count": int,
          "sibling_homed_count": int,
          "orphaned_count": int,
        }

        ``claimed_count`` plus the five partition counts reconcile exactly
        against ``total_commits``, which stays the true day total.

    Raises:
        ValueError: ``day`` does not match ``YYYY-MM-DD``.
    """
    if not _DAY_RE.match(day):
        raise ValueError(f"day_coverage_sweep: day must be YYYY-MM-DD: {day!r}")

    day_commits = _day_commit_log(worktree_root, day)

    completed_root = worktree_root / "archive" / "completed"
    all_stored_shas: Set[str] = set()
    known_session_ids: Set[str] = set()
    for entry_path in _iter_files(completed_root):
        try:
            text = entry_path.read_text(encoding="utf-8")
        except OSError:
            # unreadable completed-record file; skip it
            continue
        all_stored_shas.update(_parse_existing_commits(text))
        authored_by = _read_frontmatter_field(text, "authored_by")
        if authored_by and authored_by != "null":
            known_session_ids.add(authored_by)
        chain = _read_frontmatter_field(text, "chain")
        if chain and chain != "null":
            known_session_ids.add(chain)

    claimed_full, _canon_warnings = _canonicalize_stored_shas(
        worktree_root, sorted(all_stored_shas)
    )

    # Ledger-first (coordinator_core.claim_state.resolve_claim_state): a
    # branch-switch-reverted frontmatter mirror (the incident that module's
    # docstring names) must not make an actively-claimed baton look
    # unclaimed here — that is the false GENUINELY-ORPHANED alarm this read
    # exists to close. Only widens what counts as claimed (never narrows):
    # a live ledger holder is added to ``open_claimed_by`` in addition to
    # whatever the raw mirror already contributed, so a commit that would
    # otherwise land in ``orphaned`` can be reclassified ``in_flight``, but
    # nothing already claimed/foreign/recoverable/sibling-homed loses that
    # status and no commit gains ``orphaned`` status it didn't already have.
    open_claimed_by: Set[str] = set()
    handoff_dirs, _handoff_dirs_warning = _resolve_handoff_dirs(worktree_root)
    open_handoff_dir = handoff_dirs[0]  # state/handoffs (or meta-repo central root)
    for hf_path in _iter_files(open_handoff_dir):
        try:
            text = hf_path.read_text(encoding="utf-8")
        except OSError:
            # unreadable handoff file; skip it
            continue
        claimed_by = _read_frontmatter_field(text, "claimed_by") or _read_frontmatter_field(
            text, "consumed_by"
        )
        if claimed_by and claimed_by != "null":
            open_claimed_by.add(claimed_by)
        try:
            claim_state = resolve_claim_state(hf_path, repo_root=worktree_root)
        except Exception:
            # Fail-closed-to-mirror: an unreadable/errored ledger resolution
            # is not evidence of a live claim — the raw mirror read above
            # (already folded in) stays the only signal for this handoff.
            claim_state = None
        if claim_state is not None and claim_state.holder:
            open_claimed_by.add(claim_state.holder)

    foreign_shas = _foreign_delivery_commits(
        worktree_root, day, {sha for sha, _sid in day_commits}
    )

    # Only the ids that would otherwise be reported orphaned are candidates —
    # the sibling scan never gets a chance to override local positive evidence.
    orphan_candidate_ids = {
        session_id
        for sha, session_id in day_commits
        if session_id
        and sha not in claimed_full
        and sha not in foreign_shas
        and session_id not in known_session_ids
        and session_id not in open_claimed_by
    }
    sibling_homed_ids = _sibling_homed_session_ids(worktree_root, orphan_candidate_ids)

    claimed_count = 0
    foreign: List[str] = []
    recoverable: List[str] = []
    in_flight: List[str] = []
    sibling_homed: List[str] = []
    orphaned: List[str] = []

    for sha, session_id in day_commits:
        if sha in claimed_full:
            claimed_count += 1
            continue
        if sha in foreign_shas:
            foreign.append(sha)
        elif session_id and session_id in known_session_ids:
            recoverable.append(sha)
        elif session_id and session_id in open_claimed_by:
            in_flight.append(sha)
        elif session_id and session_id in sibling_homed_ids:
            sibling_homed.append(sha)
        else:
            orphaned.append(sha)

    return {
        "day": day,
        "total_commits": len(day_commits),
        "claimed_count": claimed_count,
        "unclaimed_count": (
            len(foreign)
            + len(recoverable)
            + len(in_flight)
            + len(sibling_homed)
            + len(orphaned)
        ),
        "foreign": foreign,
        "recoverable": recoverable,
        "in_flight": in_flight,
        "sibling_homed": sibling_homed,
        "orphaned": orphaned,
        "foreign_count": len(foreign),
        "recoverable_count": len(recoverable),
        "in_flight_count": len(in_flight),
        "sibling_homed_count": len(sibling_homed),
        "orphaned_count": len(orphaned),
    }
