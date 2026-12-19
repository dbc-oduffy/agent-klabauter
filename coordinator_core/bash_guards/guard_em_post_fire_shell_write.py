"""Denies a Bash write to a product path a live Workflow run owns, for the EM session that fired it.

The Bash twin of the Edit/Write post-fire deny: both decide through `_em_post_fire`, whose
`GUARD_NAME` is in `deny_registry`, so the hit is a real deny envelope. One tmp read answers "has
this session fired" before any command parsing; an unfired session, a subagent or inside-engine
worker payload, an authorized terminal engine-failure recovery and an empty session id return at
once. No subprocess. Fail-open on a crash.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

_PREFILTER_TOKENS = (">", "tee", "<<", "-c", "sed", "cp", "mv", "git", "rm", "perl", "patch", "truncate", "dd", "rsync", "install")


def check(cmd: str, session_id: str, cwd: str, payload: Optional[Dict[str, Any]] = None) -> Any:
    """The deny envelope for a product write by `cmd` when this EM session has not fired an engine-ask
    (pre-fire), or for the first product write target a live run of the session owns (post-fire),
    else None. Fail-open on a crash."""
    from coordinator_core.session.engine_route_state import is_non_em_worker_payload

    payload = payload or {}
    if not cmd or is_non_em_worker_payload(payload) or not session_id:
        return None
    if not any(tok in cmd for tok in _PREFILTER_TOKENS):
        return None
    try:
        from coordinator_core.hooks import _em_post_fire
        from coordinator_core.warp_live import listing_scope

        # invariant: both checks ask for this session's live run; one scope answers it once per tool call.
        with listing_scope():
            prefire = _em_post_fire.deny_record(
                _em_post_fire.PREFIRE_GUARD_NAME, _prefire_check(cmd, session_id, cwd, payload)
            )
            if prefire is not None:
                return prefire
            return _em_post_fire.deny_record(_em_post_fire.GUARD_NAME, _check(cmd, session_id, cwd, payload))
    except Exception:  # noqa: BLE001 -- fail-open
        return None


_COMPOUND_MARKERS = ("&", ";", "|", "\n", "`", "$(", ">", "<")


def _is_plain_rm(cmd: str) -> bool:
    """True for one simple `rm` segment: no chaining, redirection or substitution, no recursive or
    directory flag."""
    import shlex

    from coordinator_core.bash_guards._command_tokenizer import exceeds_tokenizable_ceiling

    if any(m in cmd for m in _COMPOUND_MARKERS):
        return False
    if exceeds_tokenizable_ceiling(cmd):
        return False
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        return False
    if len(tokens) < 2 or tokens[0] != "rm":
        return False
    for tok in tokens[1:]:
        if tok == "--":
            break
        if tok in ("--recursive", "--dir"):
            return False
        if tok.startswith("-") and not tok.startswith("--") and any(c in tok for c in "rRd"):
            return False
    return True


def _is_git_stage_commit_only(cmd: str) -> bool:
    """True when every `&&`/`;`/newline segment of `cmd` is a `git add` or `git commit`: a commit of
    files already on disk, never a product write."""
    import re

    segments = [s.strip() for s in re.split(r"&&|;|\n", cmd) if s.strip()]
    return bool(segments) and all(re.match(r"git\s+(add|commit)\b", s) for s in segments) and not any(
        m in cmd for m in ("|", ">", "<", "`", "$(")
    )


def _plain_pathspec_revert_paths(cmd: str) -> list:
    """The pathspec tokens of one simple `git checkout -- <paths>` / `git restore <paths>` segment
    (backslashes read as separators), or [] when `cmd` is anything else: chaining, redirection,
    substitution, a flag other than `--`, a tree-ish or `--source`."""
    import shlex

    from coordinator_core.bash_guards._command_tokenizer import exceeds_tokenizable_ceiling

    if any(m in cmd for m in _COMPOUND_MARKERS):
        return []
    if exceeds_tokenizable_ceiling(cmd):
        return []
    try:
        tokens = shlex.split(cmd.replace("\\", "/"))
    except ValueError:
        return []
    if len(tokens) < 3 or tokens[0] != "git" or tokens[1] not in ("checkout", "restore"):
        return []
    rest = tokens[2:]
    if tokens[1] == "checkout":
        if rest[0] == "HEAD":
            rest = rest[1:]
        if not rest or rest[0] != "--":
            return []
        rest = rest[1:]
    else:
        while rest and rest[0] in ("--source=HEAD", "--worktree", "-W"):
            rest = rest[1:]
        if rest and rest[0] == "--":
            rest = rest[1:]
    return [] if any(t.startswith("-") for t in rest) else rest


def _session_written_rels(session_id: str, root: str) -> set:
    """Repo-relative paths the session's Edit/Write touch record holds a live TOUCH for; empty on
    any read failure."""
    from pathlib import Path

    try:
        from coordinator_core.lifecycle import git_common_dir
        from coordinator_core.session import touch_record
        from coordinator_core.session_hub_path import session_dir_for

        sink = touch_record.sink_path(session_dir_for(Path(git_common_dir(Path(root))), session_id))
        claims, _degraded, _reasons = touch_record._read_stream_claims(sink)
        return {p for p, ev in claims.items() if ev.verb == touch_record.VERB_TOUCH}
    except Exception:  # noqa: BLE001 -- unreadable record: the revert stays denied
        return set()


def _reverts_only_own_writes(cmd: str, cwd: str, root: str, session_id: str) -> bool:
    """True when `cmd` is a plain pathspec revert and every path is one this session wrote: the
    effect restores the session's own bytes, not a product write."""
    import os

    specs = _plain_pathspec_revert_paths(cmd)
    if not specs:
        return False
    written = _session_written_rels(session_id, root)
    if not written:
        return False
    base = os.path.abspath(root)
    where = cwd or base
    return all(
        os.path.relpath(os.path.normpath(s if os.path.isabs(s) else os.path.join(where, s)), base).replace(os.sep, "/")
        in written
        for s in specs
    )


def _reverts_only_eol_drift(cmd: str, cwd: str, root: str) -> bool:
    """True when `cmd` is a plain pathspec revert and every path's worktree bytes equal HEAD's blob
    once CRLF is read as LF: the restore moves the path to its HEAD content and discards no work.
    False on any unreadable path (invariant: an unprovable restore stays a product write)."""
    import os
    from pathlib import Path

    specs = _plain_pathspec_revert_paths(cmd)
    if not specs:
        return False
    try:
        from coordinator_core.git import git_objects
        from coordinator_core.git.git_dir import resolve_git_common_dir
        from coordinator_core.git.git_state import head_blobs

        base = os.path.abspath(root)
        where = cwd or base
        rels = [
            os.path.relpath(os.path.normpath(s if os.path.isabs(s) else os.path.join(where, s)), base).replace(os.sep, "/")
            for s in specs
        ]
        heads = head_blobs(Path(base), rels)
        common = resolve_git_common_dir(Path(base))
        for rel in rels:
            entry = heads.get(rel)
            obj = git_objects.read_object(common, entry[1]) if entry is not None else None
            if obj is None:
                return False
            work = (Path(base) / rel).read_bytes()
            if work.replace(b"\r\n", b"\n") != obj[1].replace(b"\r\n", b"\n"):
                return False
        return True
    except Exception:  # noqa: BLE001 -- unreadable evidence stays a product write
        return False


def _prefire_check(cmd: str, session_id: str, cwd: str, payload: Dict[str, Any]) -> Any:
    """The pre-fire deny envelope when `cmd` writes a repo product path and the EM session
    has not fired an engine-ask, else None. Read-only commands and `git add`/`git commit` pass."""
    from coordinator_core.bash_guards._shell_write_projection import shell_writes
    from coordinator_core.hooks import _em_post_fire
    from coordinator_core.hooks._repo_root_walk import repo_root as _repo_root

    if cwd and not payload.get("cwd"):
        payload = dict(payload, cwd=cwd)
    root = _repo_root(payload)
    if not root or _is_git_stage_commit_only(cmd):
        return None
    where = cwd or payload.get("cwd") or ""
    targets = [t for t in shell_writes(cmd, where, root, with_git=True) if _em_post_fire.prefire_product_path(t.abs_path, root)]
    if not targets or not _em_post_fire.prefire_active(payload, session_id, root, holder_exempt=False):
        return None
    return _em_post_fire.prefire_envelope(session_id, where or None)


def _check(cmd: str, session_id: str, cwd: str, payload: Dict[str, Any]) -> Any:
    from coordinator_core.bash_guards._shell_write_projection import shell_writes
    from coordinator_core.hooks import _em_post_fire
    from coordinator_core.hooks._repo_root_walk import repo_root as _repo_root

    if cwd and not payload.get("cwd"):
        payload = dict(payload, cwd=cwd)
    root = _repo_root(payload)
    if not root or not _em_post_fire.fired(session_id, root):
        return None
    if _em_post_fire.terminal_recovery_authorized(root, session_id):
        return None
    targets = shell_writes(cmd, cwd or payload.get("cwd") or "", root, with_git=True)
    if targets and _is_plain_rm(cmd) and all(
        _em_post_fire.is_empty_untracked(t.abs_path, root) for t in targets
    ):
        return None
    if _reverts_only_eol_drift(cmd, cwd or payload.get("cwd") or "", root):
        return None
    if _reverts_only_own_writes(cmd, cwd or payload.get("cwd") or "", root, session_id):
        return None
    if _is_git_stage_commit_only(cmd):
        return None
    for target in targets:
        if _em_post_fire.is_product_path(target.abs_path, root, session_id):
            return _em_post_fire.deny_envelope(session_id, cwd or payload.get("cwd"), (target.abs_path,))
    return None
