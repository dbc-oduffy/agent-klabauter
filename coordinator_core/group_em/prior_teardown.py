"""Reconcile a repo's earlier runs whose START has no END and whose pids are all dead.

The slot service owns prior-teardown verification per repo, so a caller carries no list of earlier
slots. A dead earlier run gets the END its owner never posted (freeing its reservation) and is
reported as a flag on the admission reply; nothing here refuses admission.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable, Optional

from coordinator_core.group_em import admission_post, session_registry

MAX_FLAGS = 32


def resolve_repo(session_id: str, repo: object = None) -> Optional[str]:
    """``repo`` when a non-empty str, else the repo root name of the session's registry cwd, else None."""
    if isinstance(repo, str) and repo.strip():
        return repo.strip()
    try:
        row = session_registry.find_registry_row(session_id)
    except Exception:  # noqa: BLE001 -- degrade-never-raise
        return None
    return admission_post.repo_name(row.cwd) if row is not None and row.cwd else None


def _all_dead(pids: object, alive_fn: Callable[[int], bool]) -> Optional[str]:
    """None when every pid is dead; else the reason the run cannot be reconciled."""
    if not isinstance(pids, list) or not pids:
        return "no_pids_recorded"
    for raw in pids:
        if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
            return "undecidable_pid"
        if alive_fn(raw):
            return "pid_alive"
    return None


def reconcile_prior_teardowns(
    repo: Optional[str],
    run: str,
    *,
    admission_path: Optional[Path] = None,
    host: Any = None,
    alive_fn: Optional[Callable[[int], bool]] = None,
) -> list[dict]:
    """One ``{run, reconciled, reason}`` flag per earlier START of ``repo`` (other than ``run``) with no END.

    A run whose recorded pids are all dead gets an END appended under the admission lock
    (``reconciled`` True, reason ``pids_dead``); its reservation then frees, and a grant it held
    stops counting once its grantee is not live. Any other run stays open with ``reconciled`` False
    and the reason. A START with no ``repo`` field never matches. Never raises, never refuses.
    """
    if not isinstance(repo, str) or not repo:
        return []
    alive = alive_fn or session_registry.pid_alive
    try:
        if host is None:
            from coordinator_core.bash_guards import _heavy_command_class as hcc

            host = hcc._load_box_memory_host()
        path = Path(admission_path) if admission_path is not None else host.admission_file()
        if not path.is_file():
            return []
        flags: list[dict] = []
        with host.admission_lock(path):
            starts, _covered = host._ledger_starts(path)
            for (sid, other), line in starts.items():
                if line.get("repo") != repo or other == run or not isinstance(other, str):
                    continue
                if len(flags) >= MAX_FLAGS:
                    break
                reason = _all_dead(line.get("pids"), alive)
                if reason is not None:
                    flags.append({"run": other, "reconciled": False, "reason": reason})
                    continue
                try:
                    host._append_admission(path, {
                        "ts": time.time(), "phase": "END", "session_id": sid, "run": other, "pids": [],
                        "repo": repo, "note": "reconciled by slot service: pids dead",
                    })
                except OSError as exc:
                    flags.append({"run": other, "reconciled": False, "reason": f"end_write_failed:{type(exc).__name__}"})
                    continue
                flags.append({"run": other, "reconciled": True, "reason": "pids_dead"})
        return flags
    except Exception:  # noqa: BLE001 -- degrade-never-raise
        return []
