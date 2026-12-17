"""coordinator_core.ops.provenance_verify -- JSON-RPC "provenance.verify" operation.

The only place a derived artifact is rebuilt: for each selected artifact it runs the durable-resolution
check, rebuilds from HEAD blobs in a scratch temp directory, and writes the reproduction receipt the
commit gates read. Bulk work outside the DR-344 op bar; launch it in the background. Gates never call it.
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Optional

from coordinator_core.git.git_state import head_blobs
from coordinator_core.ipc import register_op
from coordinator_core.lifecycle import main_worktree_root
from coordinator_core.provenance.contract import (
    MANIFEST_SUFFIX, RECEIPT_SUFFIX, ContractError, load_config,
)
from coordinator_core.provenance.edges import consumes_edge_findings, edges_index
from coordinator_core.provenance.reproduce import reproduce_artifact
from coordinator_core.win_portability import no_console_creationflags

GIT_TIMEOUT_S = 60


def _err(msg: str) -> dict:
    return {"exit_code": 1, "applied": False, "error": msg}


def _git_lines(worktree: Path, *args: str) -> list[str]:
    proc = subprocess.run(
        ["git", "-C", str(worktree), *args], capture_output=True, text=True, timeout=GIT_TIMEOUT_S,
        stdin=subprocess.DEVNULL, **no_console_creationflags(),
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return [ln.strip().replace("\\", "/") for ln in proc.stdout.splitlines() if ln.strip()]


def _changed_paths(worktree: Path, rng: str) -> list[str]:
    """Paths changed in ``rng`` (a git revision range), else uncommitted worktree changes against HEAD."""
    if rng:
        return _git_lines(worktree, "diff", "--name-only", rng, "--")
    return _git_lines(worktree, "diff", "--name-only", "HEAD", "--") + _git_lines(
        worktree, "ls-files", "--others", "--exclude-standard",
    )


def _artifact_of(path: str) -> str:
    for suffix in (RECEIPT_SUFFIX, MANIFEST_SUFFIX):
        if path.endswith(suffix):
            return path[: -len(suffix)]
    return path


def _selected(worktree: Path, cfg, artifacts: list, rng: str) -> list[str]:
    if artifacts:
        return [str(a).replace("\\", "/") for a in artifacts]
    found = {_artifact_of(p) for p in _changed_paths(worktree, rng)}
    return sorted(a for a in found if cfg.is_artifact(a) and (worktree / (a + MANIFEST_SUFFIX)).is_file())


@register_op("provenance.verify")
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """Params: ``repo_root`` (used only when the dispatcher supplies none), ``artifacts`` (optional list of
    repo-relative artifact paths), ``range`` (optional git revision range, used when ``artifacts`` is empty).

    With neither ``artifacts`` nor ``range``, verifies every manifest whose artifact changed in the
    worktree against HEAD. Result: ``results`` (one row per artifact: ``artifact``, ``status``,
    ``reasons``, ``receipt``), ``edges`` (every recorded consumes edge) and ``edge_findings``.

    exit_code 0 -- every selected artifact ok, or the repo has no derived-artifacts config (``inert``).
    exit_code 1 -- bad params, a refused artifact, an edge finding, or an unset scratch-root key.
    """
    raw_root = str(repo_root) if repo_root is not None else (params.get("repo_root") or "").strip()
    if not raw_root:
        return _err("provenance.verify: repo_root is required")
    artifacts = params.get("artifacts") or []
    if not isinstance(artifacts, list) or not all(isinstance(a, str) and a for a in artifacts):
        return _err("provenance.verify: artifacts must be a list of repo-relative paths")
    rng = (params.get("range") or "").strip()
    if rng.startswith("-"):
        return _err(f"provenance.verify: range must be a git revision range, got {rng!r}")
    try:
        worktree = Path(main_worktree_root(Path(raw_root)))
    except ValueError as exc:
        return _err(f"provenance.verify: {exc}")
    try:
        cfg = load_config(worktree)
    except ContractError as exc:
        return {"exit_code": 1, "applied": False, "error": exc.to_verdict().render()}
    if cfg.inert:
        return {"exit_code": 0, "applied": False, "inert": True, "message": cfg.note, "results": [], "edges": [], "edge_findings": []}
    try:
        selected = _selected(worktree, cfg, artifacts, rng)
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        return _err(f"provenance.verify: could not list changed artifacts: {exc}")

    results: list[dict] = []
    for artifact in selected:
        try:
            res = reproduce_artifact(worktree, artifact, cfg=cfg)
        except ContractError as exc:
            return {"exit_code": 1, "applied": False, "error": exc.to_verdict().render(), "results": results}
        results.append({
            "artifact": artifact, "status": res.verdict.status.value,
            "reasons": [r.render() for r in res.verdict.reasons], "receipt": res.receipt_path,
        })
    roster_blobs = head_blobs(worktree, list(cfg.rosters)) if cfg.rosters else {}
    findings = consumes_edge_findings(worktree, roster_blobs) if roster_blobs else []
    refused = any(r["status"] == "refused" for r in results)
    return {
        "exit_code": 1 if refused or findings else 0,
        "applied": any(r["receipt"] and r["status"] == "ok" for r in results),
        "results": results, "edges": edges_index(worktree), "edge_findings": findings,
    }
