"""
coordinator_core.install.clone_sibling_repo — JSON-RPC "install.clone_idempotent"
operation.

Purpose: idempotent native git-clone-a-sibling-repo primitive. Port of the
fence at coordinator-content-repo `commands/install.md:1142`
(``[[ ! -d "$DOE_CLONE/.git" ]] && git clone ...``): checks for an existing
`.git` directory at the target before invoking `git clone`, so a second
invocation against an already-cloned target is a true no-op rather than a
`git clone`-into-nonempty-dir failure. Pairs with
``coordinator_core.ops.repo_bootstrap`` (clone-and-register-sibling-repo,
built separately) — that module composes check -> clone -> register ->
confirm; this module owns only the check -> clone step, referenced by name,
not imported (disjoint write target, Wave 2 chunk w2-clone-sibling).

Op-key / contract (state/audits/2026-07-22-command-payload-inventory/
op-classification.tsv, row `git-clone-idempotent`):
    params:   {repo_url: str, target_dir: str}
    response: {cloned: bool, already_present: bool, path: str}
scope-verdict: none — `repo_url`/`target_dir` are explicit caller-supplied
install-time params (the sibling-repo clone location on the operator's own
machine), not the caller's own dispatching worktree; no `_origin_worktree`
scoping applies (same class as `ping` / `percolate.validate_store` in
`coordinator_core/op_scopes.py`).

DEC-7 idempotency note (oracle-rated idempotency-hazard: low, but recorded
per DEC-7 discipline since the oracle itself flags "tightened here" —
platform-hazard also low, but the caller-supplied `repo_url` is a wrong-repo
hazard, not a platform one): idempotency is achieved by checking
``(target_dir / ".git").is_dir()`` BEFORE invoking `git clone` — mirrors the
fence's own bash guard literally rather than re-deriving a new check. A
second call with identical inputs sees the `.git` directory already present
and returns ``{"cloned": False, "already_present": True, "path": ...}``
without touching git at all; it never re-clones, never fails on a
non-empty-directory `git clone` error, and never mutates an existing
checkout (no fetch/pull/reset is issued on the already-present branch — this
op is a clone primitive, not a sync primitive). The caller (this plan's
`repo_bootstrap` sibling, or any future consumer) is responsible for
resolving `repo_url` through a real registry key rather than a literal
string — this module does not resolve `repo_url` itself, since the oracle
notes DOE_REPO_URL is presently an unresolved placeholder in the fence and
wiring that resolution is the composing caller's concern, not this
primitive's (a hardcoded fallback here would be exactly the "silent
wrong-repo hazard" DEC-4's spirit warns against).

Adopted-clone identity check (chunk C10, `2026-09-01-the-dogfooded-install-
stops-lying-about`): a `.git` directory being present at `target_dir` is
NOT, by itself, proof it is a clone of `repo_url` — on a box with several
sibling checkouts (the layout the engine's own sibling-default assumes),
the already-present branch would otherwise silently adopt
whatever unrelated repo happens to sit at that path. Before short-circuiting,
this module now runs `git remote get-url origin` against the target and
compares it (after stripping a trailing `/` and `.git` suffix from both
sides) to the caller-supplied `repo_url`. A missing `origin` remote or a
mismatched URL raises `CloneSiblingRepoError` loudly rather than adopting —
this is a clone-identity check, not a network operation (`get-url` reads
local config only, no fetch/pull is issued).

Self-registration: importing this module calls
`register_op("install.clone_idempotent", ...)` as a side-effect (same
pattern as `ops/ping.py`). Already wired into
`coordinator_core/ops/__init__.py`'s `_EAGER_OP_MODULES` and
`coordinator_core/ops/_registry_map.py`'s `OP_MODULE_MAP` as of this
commit.

Spec backlink: pln-coordinator-ops-buildout-from--903224 § Wave 2
Oracle backlink: state/audits/2026-07-22-command-payload-inventory/{op-classification,distinct-ops-new}.tsv
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Optional

from coordinator_core._settings_home import normalize_native_path
from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.install.write_surface import (
    ShapedClause,
    WriteSurfaceDeclaration,
    WriteSurfaceEntry,
)
from coordinator_core.ipc import register_op
from coordinator_core.install.timeouts import REPO_CLONE_SECS

_CLONE_TIMEOUT_SECS = REPO_CLONE_SECS

_TARGET_CLAUSE_INDEX = 0
"""Index of `WRITE_SURFACE`'s sole SHAPED clause (the caller-supplied clone
target) — the only clause `clone_idempotent` journals against."""


def _record_resolution(clause_index: int, entries) -> None:
    from coordinator_core.install import resolution_journal

    resolution_journal.record_resolution("clone-sibling-repo", clause_index, entries)

WRITE_SURFACE = WriteSurfaceDeclaration(
    writer_id="clone-sibling-repo",
    source_module="coordinator_core.install.clone_sibling_repo",
    clauses=(
        ShapedClause(
            discovered_by="clone_idempotent (target_dir param)",
            entry_template=WriteSurfaceEntry(
                kind="file-path",
                path="<caller-supplied-target_dir>/",
                reason=(
                    "target.parent.mkdir(parents=True) + `git clone "
                    "repo_url target`, only when target_dir/.git is not "
                    "already present (idempotent no-op clause, see module "
                    "docstring's DEC-7 note)"
                ),
            ),
        ),
    ),
)


class CloneSiblingRepoError(RuntimeError):
    pass


def _normalize_repo_url(url: str) -> str:
    normalized = url.strip().rstrip("/")
    if normalized.endswith(".git"):
        normalized = normalized[: -len(".git")]
    return normalized


def _existing_origin_url(target: Path) -> Optional[str]:
    """Read `origin`'s remote URL from an already-present `target` via
    `git remote get-url origin` — a local-config read, no network fetch.
    Returns ``None`` when `origin` is unset, i.e. when git ran and answered.

    NEGATIVE SPEC — ``None`` means "git answered, and there is no origin",
    never "the question could not be asked". An unresolvable `git` and a
    timed-out read both raise `CloneSiblingRepoError` rather than returning
    ``None``: returning it would report "this clone has no origin" to
    `clone_idempotent`'s adopted-clone identity check, which would then
    refuse the target and name a mismatch that was never observed. The
    caller's single documented failure mode is that error class (see
    `CloneSiblingRepoError`, which already claims the git-missing case), so
    a bare `FileNotFoundError`/`TimeoutExpired` escaping here breaks the
    contract in the one direction the check exists to keep honest."""
    try:
        result = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=str(target),
            capture_output=True,
            text=True,
            timeout=_CLONE_TIMEOUT_SECS,
            check=False,
            **no_console_creationflags(),
        )
    except FileNotFoundError as exc:
        raise CloneSiblingRepoError(
            f"git is not resolvable on PATH, so {target}'s origin could not be "
            f"read. Install git, or remove the existing target to force a "
            f"fresh clone."
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise CloneSiblingRepoError(
            f"reading {target}'s origin timed out after {_CLONE_TIMEOUT_SECS}s. "
            f"Re-run once the repository is not locked by another process."
        ) from exc
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def clone_idempotent(repo_url: str, target_dir: str) -> dict:
    target = normalize_native_path(target_dir)

    if (target / ".git").is_dir():
        actual_url = _existing_origin_url(target)
        if actual_url is None:
            raise CloneSiblingRepoError(
                f"install.clone_idempotent: {target} already has a .git "
                f"directory but its 'origin' remote could not be determined "
                f"— refusing to adopt an unverified clone"
            )
        if _normalize_repo_url(actual_url) != _normalize_repo_url(repo_url):
            raise CloneSiblingRepoError(
                f"install.clone_idempotent: refusing to adopt {target} — its "
                f"'origin' remote is {actual_url!r}, not the expected "
                f"{repo_url!r}"
            )
        _record_resolution(
            _TARGET_CLAUSE_INDEX, (WriteSurfaceEntry(kind="file-path", path=str(target)),)
        )
        return {"cloned": False, "already_present": True, "path": str(target)}

    target.parent.mkdir(parents=True, exist_ok=True)

    try:
        result = subprocess.run(
            ["git", "clone", repo_url, str(target)],
            capture_output=True,
            text=True,
            timeout=_CLONE_TIMEOUT_SECS,
            check=False,
            **no_console_creationflags(),
        )
    except OSError as exc:
        raise CloneSiblingRepoError(
            f"install.clone_idempotent: could not invoke git (is it on PATH?): {exc}"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise CloneSiblingRepoError(
            f"install.clone_idempotent: git clone of {repo_url!r} into "
            f"{target!s} timed out after {_CLONE_TIMEOUT_SECS}s"
        ) from exc

    if result.returncode != 0:
        raise CloneSiblingRepoError(
            f"install.clone_idempotent: git clone of {repo_url!r} into {target!s} "
            f"failed (exit {result.returncode}): {result.stderr.strip()}"
        )

    _record_resolution(
        _TARGET_CLAUSE_INDEX, (WriteSurfaceEntry(kind="file-path", path=str(target)),)
    )
    return {"cloned": True, "already_present": False, "path": str(target)}


@register_op("install.clone_idempotent")
def _clone_idempotent(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "install.clone_idempotent" handler.

    Params:
        repo_url (str, required) — the source to clone.
        target_dir (str, required) — the destination directory.

    `repo_root` (injected by ipc.dispatch_message) is unused — this op's
    scope-verdict is "none" (see module docstring); the signature is kept
    for dispatch-shape consistency with scoped ops (same as `ping`).

    Plain sync `def`, not `async def`: the body calls a blocking
    `subprocess.run(..., timeout=_CLONE_TIMEOUT_SECS)` (git clone). ipc.py's own
    register_op contract (AC-3 Gap-3) requires blocking I/O in a handler
    to either be sync (auto-offloaded to asyncio.to_thread by the engine)
    or explicitly wrapped in asyncio.to_thread if kept async — sync is the
    simpler correct form here since the whole body is blocking.
    """
    repo_url = params.get("repo_url")
    target_dir = params.get("target_dir")
    if not repo_url or not target_dir:
        raise ValueError(
            "install.clone_idempotent requires both 'repo_url' and 'target_dir' params"
        )
    return clone_idempotent(repo_url, target_dir)
