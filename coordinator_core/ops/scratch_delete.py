"""coordinator_core.ops.scratch_delete -- op "scratch.delete": perform a chunk's declared
delete under the repo's gitignored ``scratch/`` without a shell remove.

A path is admitted only when the run's staged manifest row lists it in ``writes``. Each admitted
path is moved with one ``os.rename`` into ``scratch/.deleted/``; the detached prune pass reclaims
the bytes. No process is spawned and no tree is walked.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Sequence

from coordinator_core.ipc import register_op

TOMBSTONE_DIRNAME = ".deleted"
OP_KEY = "scratch.delete"

_SCRATCH = "scratch"
_RECORD_SEGMENT = "warp"
_INDEX_VERSIONS_SAFE = (2, 3)


def _manifest_writes(repo_root: Path, run_id: str, chunk_id: str) -> tuple[str, ...] | str:
    """The chunk row's `writes`, or a refusal reason string."""
    from coordinator_core.ops.dispatch_emit import ask_contract

    try:
        manifest_path = ask_contract.record_dir(repo_root, run_id) / "manifest.json"
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest = ask_contract.StageManifest.from_json(data)
    except (ValueError, OSError, KeyError, TypeError) as exc:
        return f"run manifest unreadable: {exc}"
    for row in manifest.rows:
        if row.id == chunk_id:
            return tuple(row.writes)
    return f"chunk {chunk_id!r} is not a row of run {run_id!r}"


def _static_refusal(rel: str, writes: Sequence[str]) -> str:
    """Refusal reason from the path text alone, before any filesystem call; '' when clean."""
    if not isinstance(rel, str) or not rel:
        return "path is not a non-empty string"
    norm = rel.replace("\\", "/")
    if norm.startswith("/") or (len(norm) > 1 and norm[1] == ":"):
        return "path is absolute"
    parts = norm.split("/")
    if ".." in parts:
        return "path has a '..' segment"
    if norm not in writes and rel not in writes:
        return "path is not in the chunk's declared writes"
    parts = [p for p in parts if p not in ("", ".")]
    if not parts or parts[0] != _SCRATCH:
        return "path is outside scratch/"
    if len(parts) == 1:
        return "path is scratch/ itself"
    if parts[1] == _RECORD_SEGMENT:
        return "path is under scratch/warp/ (run records)"
    if parts[1] == TOMBSTONE_DIRNAME:
        return f"path is under scratch/{TOMBSTONE_DIRNAME}/ (tombstones)"
    return ""


def _index_refusal(repo_root: Path, rels: Sequence[str]) -> dict[str, str]:
    """Per-path refusal from the git index; the substring test is sound only for index v2/v3."""
    from coordinator_core.ops import prune_claude_temp as _p

    index = _p._read_index(str(repo_root))
    if index is None:
        return {r: "git index is unreadable" for r in rels}
    version = int.from_bytes(index[4:8], "big") if index[:4] == b"DIRC" else -1
    if version not in _INDEX_VERSIONS_SAFE:
        return {r: f"git index version {version} is not 2 or 3" for r in rels}
    return {
        r: "path holds a file in the git index"
        for r in rels
        if r.encode("utf-8", "surrogateescape") in index
    }


def admit(
    repo_root: Path, run_id: str, chunk_id: str, paths: Sequence[str]
) -> tuple[list[str], list[dict]]:
    """Split `paths` into (admitted repo-relative posix paths, refusals `{path, reason}`)."""
    from coordinator_core.ops import prune_claude_temp as _p

    root = Path(repo_root)
    refused: list[dict] = []
    writes = _manifest_writes(root, run_id, chunk_id)
    if isinstance(writes, str):
        return [], [{"path": p, "reason": writes} for p in paths]

    candidates: list[str] = []
    for p in paths:
        reason = _static_refusal(p, writes)
        if reason:
            refused.append({"path": p, "reason": reason})
        else:
            candidates.append("/".join(x for x in p.replace("\\", "/").split("/") if x not in ("", ".")))
    if not candidates:
        return [], refused

    if not _p._gitignored(str(root), _SCRATCH):
        return [], refused + [{"path": c, "reason": "scratch/ is not gitignored"} for c in candidates]

    index_refusals = _index_refusal(root, candidates)
    admitted: list[str] = []
    for c in candidates:
        if c in index_refusals:
            refused.append({"path": c, "reason": index_refusals[c]})
            continue
        cur = root
        linked = False
        for seg in c.split("/"):
            cur = cur / seg
            if os.path.lexists(cur) and _p._is_link(str(cur)):
                linked = True
                break
        if linked:
            refused.append({"path": c, "reason": "path has a link or junction component"})
        else:
            admitted.append(c)
    return admitted, refused


def delete_declared(repo_root, run_id: str, chunk_id: str, paths: Sequence[str]) -> dict:
    """Move each admitted path into the tombstone dir. Absent paths are reported, not refused."""
    root = Path(repo_root)
    admitted, refused = admit(root, run_id, chunk_id, paths)
    deleted: list[str] = []
    absent: list[str] = []
    tomb = root / _SCRATCH / TOMBSTONE_DIRNAME
    for rel in admitted:
        target = root / rel
        if not os.path.lexists(target):
            absent.append(rel)
            continue
        try:
            os.makedirs(tomb, exist_ok=True)
            os.rename(target, tomb / f"{target.name}-{time.time_ns()}")
        except OSError as exc:
            refused.append({"path": rel, "reason": f"rename failed: {exc}"})
            continue
        deleted.append(rel)
    return {"deleted": deleted, "absent": absent, "refused": refused}


def _norm(p: str) -> str:
    return os.path.normcase(os.path.normpath(p))


def _strictly_under(path: str, root: str) -> bool:
    return _norm(path) != _norm(root) and _norm(path).startswith(_norm(root).rstrip(os.sep) + os.sep)


def _live_repo_paths(extra_roots: Sequence) -> set[str]:
    """Realpaths of every registered `repos.*` root, the caller's roots, and each linked
    worktree those repos list under `.git/worktrees/*/gitdir`. Reads only; no spawn."""
    from coordinator_core import machine_resolver

    roots: list[str] = [str(r) for r in extra_roots if r]
    try:
        flat = machine_resolver.merged_flat_registry()
        roots += [str(v).strip() for k, v in flat.items() if k.startswith("repos.") and v and str(v).strip()]
    except Exception:  # noqa: BLE001 -- an unreadable registry leaves only the caller's roots
        pass
    live: set[str] = set()
    for r in roots:
        try:
            live.add(os.path.realpath(r))
            wt_dir = os.path.join(r, ".git", "worktrees")
            for name in os.listdir(wt_dir) if os.path.isdir(wt_dir) else ():
                with open(os.path.join(wt_dir, name, "gitdir"), encoding="utf-8") as fh:
                    gitdir = fh.read().strip()
                if gitdir:
                    live.add(os.path.realpath(os.path.dirname(gitdir)))
        except OSError:
            continue
    return live


def _scratch_root_refusal(path: str, root_real: str, live: set[str]) -> tuple[str, str]:
    """(resolved target, refusal reason or '') for one absolute path against `root_real`."""
    if not path or not os.path.isabs(path):
        return path, "path is not an absolute path"
    try:
        target = os.path.join(os.path.realpath(os.path.dirname(os.path.abspath(path))), os.path.basename(os.path.abspath(path)))
    except (OSError, ValueError):
        return path, "path is unresolvable"
    if _norm(target) == _norm(root_real):
        return target, "path is paths.scratch_root itself"
    if not _strictly_under(target, root_real):
        return target, "path is not strictly inside paths.scratch_root"
    if os.path.lexists(target):
        from coordinator_core.ops import prune_claude_temp as _p

        if _p._is_link(target):
            return target, "path is a link or junction"
    for lp in live:
        if _norm(lp) == _norm(target) or _strictly_under(target, lp) or _strictly_under(lp, target):
            return target, "path is, holds or lies inside a live registered repo"
    return target, ""


def _rmtree_onexc(func, p, exc) -> None:
    """Clear the read-only bit (git pack files on Windows) and retry the failed call once."""
    import stat

    os.chmod(p, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
    func(p)


def delete_under_scratch_root(paths: Sequence[str], live_roots: Sequence = ()) -> dict:
    """Delete each absolute path strictly inside the configured `paths.scratch_root`, a clone
    root included. The tree is renamed to a sibling tombstone (one atomic call) and then removed
    in-process; no process is spawned. Returns the `delete_declared` result shape."""
    import shutil

    from coordinator_core import machine_resolver

    deleted: list[str] = []
    absent: list[str] = []
    refused: list[dict] = []
    raw = machine_resolver.registry_get("paths.scratch_root")
    root_real = os.path.realpath(raw) if raw else ""
    if not root_real or os.path.dirname(root_real) == root_real:
        reason = "paths.scratch_root is unset" if not root_real else "paths.scratch_root is a drive root"
        return {"deleted": [], "absent": [], "refused": [{"path": p, "reason": reason} for p in paths]}
    live = _live_repo_paths(live_roots)
    for p in paths:
        target, reason = _scratch_root_refusal(p, root_real, live)
        if reason:
            refused.append({"path": p, "reason": reason})
            continue
        if not os.path.lexists(target):
            absent.append(p)
            continue
        doomed = os.path.join(os.path.dirname(target), f".deleting-{os.path.basename(target)}-{time.time_ns()}")
        try:
            os.rename(target, doomed)
        except OSError as exc:
            refused.append({"path": p, "reason": f"rename failed: {exc}"})
            continue
        try:
            if os.path.isdir(doomed):
                shutil.rmtree(doomed, onexc=_rmtree_onexc)
            else:
                os.unlink(doomed)
        except OSError as exc:
            refused.append({"path": p, "reason": f"removal incomplete, remnant at {doomed}: {exc}"})
            continue
        deleted.append(p)
    return {"deleted": deleted, "absent": absent, "refused": refused}


def brief_clause(run_id: str, chunk_id: str, writes: Sequence[str]) -> str:
    """The brief line naming the op call for a row's scratch/ writes; '' when it has none."""
    if not isinstance(writes, (list, tuple)):
        return ""
    scratch = [
        w for w in writes
        if isinstance(w, str) and w.replace("\\", "/").split("/", 1)[0] == _SCRATCH
    ]
    if not scratch:
        return ""
    payload = json.dumps({"run_id": run_id, "chunk_id": chunk_id, "paths": scratch})
    return (
        "To delete a declared scratch/ path, a shell remove is denied; run "
        f"`coordinator-invoke {OP_KEY} '{payload}'`."
    )


@register_op(OP_KEY)
def _handler(params: dict, repo_root=None) -> dict:
    """JSON-RPC "scratch.delete": params `run_id`, `chunk_id`, `paths` (list of str)."""
    if "scratch_root_paths" in params:
        sr_paths = params.get("scratch_root_paths")
        if not isinstance(sr_paths, list) or not all(isinstance(p, str) for p in sr_paths):
            return {"error": "scratch.delete: scratch_root_paths must be a list of strings"}
        live = [r for r in (params.get("repo_root"), repo_root) if r]
        return delete_under_scratch_root(sr_paths, live_roots=live)
    run_id = params.get("run_id")
    chunk_id = params.get("chunk_id")
    paths = params.get("paths")
    if not isinstance(run_id, str) or not run_id:
        return {"error": "scratch.delete: run_id must be a non-empty string"}
    if not isinstance(chunk_id, str) or not chunk_id:
        return {"error": "scratch.delete: chunk_id must be a non-empty string"}
    if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
        return {"error": "scratch.delete: paths must be a list of strings"}
    root = _resolve_root(params.get("repo_root"), repo_root, run_id)
    if not root:
        return {"error": "scratch.delete: no repo root"}
    return delete_declared(Path(root), run_id, chunk_id, paths)


def _resolve_root(param_root, dispatcher_root, run_id: str):
    """The first candidate root holding the run's record: the explicit param, the dispatcher's
    root, then the caller's cwd repo. None of them holding it falls back to the first candidate
    so the refusal names that root."""
    from coordinator_core.ops import prune_claude_temp as _p
    from coordinator_core.ops.dispatch_emit import ask_contract

    candidates = [c for c in (param_root, dispatcher_root) if c]
    cwd_root = _p.find_repo_root(os.getcwd())
    if cwd_root:
        candidates.append(cwd_root)
    for cand in candidates:
        try:
            if (ask_contract.record_dir(Path(cand), run_id) / "manifest.json").is_file():
                return cand
        except (ValueError, OSError):
            break
    return candidates[0] if candidates else None
