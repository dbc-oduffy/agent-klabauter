"""coordinator_core.ops.research_promote_out -- JSON-RPC "research.promote_out" op.

Purpose: the only writer into a repo's declared ``permanent_root.<audience>``. Copies one closed run's
``synthesis.md`` and ``outputs/`` (never ``workdir/``) from ``docs/research/<topic>/<run dir>/``
to ``<permanent_root.audience>/<topic>/<run dir>/``, writes ``provenance.yaml`` there
(``source_run_id``, ``source_trail``, ``source_sha``, ``review_ref``, ``promoted_at``) and makes
one ``commit_paths`` call over the copies and the provenance record.

Params: ``run_id`` (safe single path segment), ``review_ref`` (repo-relative path of a file tracked
at HEAD whose frontmatter carries a ``review_receipt`` mapping naming ``run_id`` equal to the promoted run, and either a ``review_completion``
mapping, or ``verdict: yes`` on the receipt), ``session_id`` (optional, trailer attribution).

Refusals (``exit_code`` 1, ``committed`` false, nothing written): no ``review_ref`` or one that is
not a tracked receipt; ``.coordinator/research-roots.json:permanent_root.<audience>`` undeclared
for the trail's audience, or a trail with no audience; no trail for the run, a legacy-layout or local-only trail; a source file untracked or differing from HEAD,
so ``source_sha`` (``head_sha`` read before the copy) describes the promoted bytes; a target file
holding different bytes, or a target run dir already promoted from another run.

Idempotency: a re-run whose target already holds byte-equal copies, tracked at HEAD, and a
provenance record naming the same run returns ``already_promoted: true`` and writes nothing.
"""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import json
import re
from functools import partial
from pathlib import Path
from typing import Optional

from coordinator_core.git.commit import (
    CommitRefused,
    FilterUnsupported,
    NothingToCommit,
    commit_paths,
    hash_worktree_blobs_via_spawn,
)
from coordinator_core.git.commit_trailers import apply_missing_trailers
from coordinator_core.git.git_state import head_blobs, head_sha
from coordinator_core.git.index_write import IndexStaleAfterCommit, IndexWriteError
from coordinator_core.ipc import register_op
from coordinator_core.ops import _research_roots, _research_trail
from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.fleet._common import main_worktree_root
from coordinator_core.session.scope import release_committed_claims_in_process_or_retain

PROVENANCE_NAME = "provenance.yaml"


def _err(error: str, **extra) -> dict:
    out = {"exit_code": 1, "committed": False, "error": error}
    out.update(extra)
    return out


def _blob_sha(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\x00" % len(data) + data).hexdigest()


def _frontmatter(text: str) -> Optional[dict]:
    if not text.startswith("---"):
        return None
    parts = re.split(r"\n---[ \t]*\n", text, maxsplit=1)
    if len(parts) != 2:
        return None
    import yaml

    try:
        data = yaml.safe_load(parts[0][3:])
    except yaml.YAMLError:
        return None
    return data if isinstance(data, dict) else None


def _receipt_refusal(worktree: Path, review_ref: str, tracked: dict, run_id: str) -> Optional[str]:
    """Why ``review_ref`` is not an acceptable review receipt, or None."""
    try:
        _research_trail._check_rel(review_ref, "review_ref")
    except ValueError as exc:
        return str(exc)
    if review_ref not in tracked:
        return f"review_ref is not a file tracked at HEAD: {review_ref!r}"
    try:
        text = (worktree / review_ref).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return f"review_ref unreadable: {review_ref!r}: {exc}"
    fm = _frontmatter(text)
    receipt = fm.get("review_receipt") if fm else None
    if not isinstance(receipt, dict):
        return f"review_ref carries no review_receipt mapping in its frontmatter: {review_ref!r}"
    if str(receipt.get("run_id") or "") != run_id:
        return f"review_ref receipt does not name run_id {run_id!r} in review_receipt.run_id: {review_ref!r}"
    verdict = receipt.get("verdict")  # trap: yaml.safe_load turns a bare `yes` into True
    done = isinstance(fm.get("review_completion"), dict) or verdict is True or str(verdict).lower() == "yes"
    if not done:
        return f"review_ref receipt is not completed (no review_completion, no verdict: yes): {review_ref!r}"
    return None


def _sources(run_dir: Path) -> list[Path]:
    files: list[Path] = []
    synthesis = run_dir / "synthesis.md"
    if synthesis.is_file():
        files.append(synthesis)
    outputs = run_dir / "outputs"
    if outputs.is_dir():
        files.extend(sorted(p for p in outputs.rglob("*") if p.is_file()))
    return files


def _provenance(run_id: str, trail_rel: str, sha: str, review_ref: str, promoted_at: str) -> bytes:
    scalar = _research_trail._scalar
    lines = [
        f"source_run_id: {scalar(run_id)}",
        f"source_trail: {scalar(trail_rel)}",
        f"source_sha: {scalar(sha)}",
        f"review_ref: {scalar(review_ref)}",
        f"promoted_at: {scalar(promoted_at)}",
    ]
    return ("\n".join(lines) + "\n").encode("utf-8")


def _trail_audience(trail_text: str) -> Optional[str]:
    """The ``audience`` value of a rendered trail record, or None when it carries none."""
    for line in trail_text.splitlines():
        if line.startswith("audience: "):
            try:
                value = json.loads(line[len("audience: "):])
            except ValueError:
                return None
            return value if isinstance(value, str) else None
    return None


def _promote_sync(worktree: Path, run_id: str, review_ref: str, session_id: str) -> dict:
    if not review_ref:
        return _err("missing required param: review_ref (a tracked review receipt)")
    return promote_landed(worktree, run_id, review_ref, session_id, verify_receipt=True)


def promote_landed(
    worktree: Path, run_id: str, review_ref: str, session_id: str, *, verify_receipt: bool = False
) -> dict:
    """Copy a landed run's ``synthesis.md`` and ``outputs/`` into the trail audience's permanent root.

    Resolves the target through ``Roots.permanent_for(<trail audience>)`` before any write; a trail
    with no audience, or an undeclared root, returns ``_err`` naming the key. ``review_ref`` is
    recorded in ``provenance.yaml``; it is checked as a tracked review receipt only when
    ``verify_receipt`` is true (the ``research.promote_out`` op). One ``commit_paths`` call lands the
    copies and the provenance record; when the root equals the working root the copies are already
    tracked and only ``provenance.yaml`` is new. Returns the op's reply dict (``exit_code`` 0 with
    ``sha``, ``source_sha``, ``target``; ``exit_code`` 1 with ``error``).
    """
    trail_rel = _research_trail.locate_trail(worktree, run_id)
    if trail_rel is None:
        return _err(f"no trail record for run_id {run_id!r}; close the run first")
    if trail_rel.startswith(_research_trail.LEGACY_TRAIL_DIR.as_posix() + "/"):
        return _err(f"run {run_id!r} has a legacy trail with no run dir to promote: {trail_rel}")
    trail_text = (worktree / trail_rel).read_text(encoding="utf-8")
    if 'destination: "local-only"' in trail_text.splitlines():
        return _err(f"run {run_id!r} is local-only: its outputs are not in the repo: {trail_rel}")
    audience = _trail_audience(trail_text)
    if audience is None:
        return _err(f"run {run_id!r} trail carries no audience (client or internal): {trail_rel}")
    try:
        permanent = _research_roots.resolve(worktree).permanent_for(audience)
    except _research_roots.ResearchRootsError as exc:
        return _err(str(exc))
    run_dir = (worktree / trail_rel).parent
    sources = _sources(run_dir)
    if not sources:
        return _err(f"run {run_id!r} has no synthesis.md or outputs/ under {run_dir.relative_to(worktree).as_posix()}")

    head = head_sha(worktree, fresh=True)
    if head is None:
        return _err("repository has no HEAD commit")
    rel = {p: p.relative_to(worktree).as_posix() for p in sources}
    tracked = head_blobs(worktree, [*rel.values(), review_ref] if verify_receipt else list(rel.values()))
    if verify_receipt:
        refusal = _receipt_refusal(worktree, review_ref, tracked, run_id)
        if refusal:
            return _err(refusal, review_ref=review_ref)

    payload: dict[Path, bytes] = {}
    for src, src_rel in rel.items():
        data = src.read_bytes()
        entry = tracked.get(src_rel)
        if entry is None:
            return _err(f"source file is untracked: {src_rel}", path=src_rel)
        if entry[1] != _blob_sha(data):
            return _err(f"source file differs from HEAD: {src_rel}", path=src_rel)
        payload[src] = data

    target_rel = f"{permanent}/{run_dir.parent.name}/{run_dir.name}"
    try:
        _research_trail._check_rel(target_rel, "promote target")
    except ValueError as exc:
        return _err(str(exc))
    target = worktree / target_rel
    dests = {target / src.relative_to(run_dir): data for src, data in payload.items()}
    prov_path = target / PROVENANCE_NAME
    for dst, data in dests.items():
        if dst.is_file() and dst.read_bytes() != data:
            return _err(
                f"destination exists with different content, refusing to overwrite: "
                f"{dst.relative_to(worktree).as_posix()}", path=dst.relative_to(worktree).as_posix(),
            )
    if prov_path.is_file():
        if f"source_run_id: {_research_trail._scalar(run_id)}" not in prov_path.read_text(encoding="utf-8").splitlines():
            return _err(f"target run dir already promoted from another run: {target_rel}")
        landed = head_blobs(worktree, [d.relative_to(worktree).as_posix() for d in (*dests, prov_path)])
        if len(landed) == len(dests) + 1 and all(d.is_file() for d in dests):
            return {"exit_code": 0, "committed": False, "already_promoted": True, "sha": head,
                    "target": target_rel, "provenance": f"{target_rel}/{PROVENANCE_NAME}"}

    promoted_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    prov = _provenance(run_id, trail_rel, head, review_ref, promoted_at)
    created: list[Path] = []
    try:
        for dst, data in dests.items():
            if not dst.is_file():
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(data)
                created.append(dst)
        prov_path.parent.mkdir(parents=True, exist_ok=True)
        if not prov_path.is_file():
            created.append(prov_path)
        prov_path.write_bytes(prov)
    except OSError as exc:
        for p in created:
            p.unlink(missing_ok=True)
        return _err(f"cannot write the promoted outputs: {exc}")

    commit_rel = [*(d.relative_to(worktree).as_posix() for d in dests), f"{target_rel}/{PROVENANCE_NAME}"]
    message = apply_missing_trailers(
        f"research.promote_out: {run_id} -> {target_rel}\n", worktree, commit_rel,
        session_id_override=session_id or None,
    )
    try:
        outcome = commit_paths(
            worktree, commit_rel, message,
            blob_fallback=partial(hash_worktree_blobs_via_spawn, cwd=worktree),
        )
        sha = outcome.sha
    except IndexStaleAfterCommit as exc:
        sha = getattr(getattr(exc, "outcome", None), "sha", None)
    except NothingToCommit:
        return {
            "exit_code": 0, "committed": False, "already_promoted": True, "sha": head_sha(worktree) or "",
            "source_sha": head, "source_run_id": run_id, "target": target_rel,
            "provenance": f"{target_rel}/{PROVENANCE_NAME}", "paths": commit_rel,
        }
    except (CommitRefused, FilterUnsupported, IndexWriteError) as exc:
        for p in created:
            p.unlink(missing_ok=True)
        return _err(f"commit refused: {exc}", paths=commit_rel)
    release_committed_claims_in_process_or_retain(worktree, commit_rel, session_id, "research.promote_out")
    return {
        "exit_code": 0, "committed": True, "already_promoted": False, "sha": sha or "",
        "source_sha": head, "source_run_id": run_id, "target": target_rel,
        "provenance": f"{target_rel}/{PROVENANCE_NAME}", "paths": commit_rel,
    }


@register_op("research.promote_out")
async def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "research.promote_out" handler.

    Params: ``run_id`` (required), ``review_ref`` (required, repo-relative tracked review receipt),
    ``session_id`` (optional). Returns (exit_code 0): ``{committed, already_promoted, sha,
    source_sha, source_run_id, target, provenance, paths}``; (exit_code 1): ``{committed: false,
    error}`` naming the refused key or path.
    """
    if repo_root is None:
        return _err("repo_root (engine common_dir) is required for research.promote_out")
    run_id = str(params.get("run_id") or "")
    if not run_id or not safe_id(run_id):
        return _err(f"run_id is missing or not a safe path segment: {run_id!r}")
    review_ref = params.get("review_ref")
    if not isinstance(review_ref, str):
        return _err("missing required param: review_ref (a tracked review receipt)")
    worktree = main_worktree_root(repo_root)
    return await asyncio.to_thread(
        _promote_sync, worktree, run_id, review_ref, str(params.get("session_id") or "")
    )
