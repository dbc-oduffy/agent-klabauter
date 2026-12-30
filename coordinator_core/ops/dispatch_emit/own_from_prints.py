"""Own bytes of a run decided from its recorded write prints: no object-store read, no git spawn.

`decide(root, run_id, paths)` answers, per path, whether the worktree holds the run's last printed blob and no
co-tenant run printed the path after it (`run_write_prints.print_log` `{path, sha, at}` lines, the run's resumed
chain through `own_delta_index.write_time_entries`). The worktree blob id is hashed in-process. A path that
fails the rule is withheld whole, never split into hunks; it is settled by its last writer.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

from coordinator_core.ops.dispatch_emit import kept_work, own_delta_index as odi, run_write_prints as rwp


@dataclass(frozen=True)
class Decision:
    """`own` maps each path the run owns to its worktree blob sha (None for a path the run deleted);
    `withheld` maps every other asked path to the sorted peer runs that printed it later (`[]` when the
    worktree drifted from the run's last print and no peer is known); `unread` is True when a prints source
    could not be read, in which case `own` is empty and every path is withheld."""

    own: dict = field(default_factory=dict)
    withheld: dict = field(default_factory=dict)
    unread: bool = False


def _peer_run_ids(root: Path, run_id: str) -> list:
    """Live co-tenant runs of `run_id`, its chain kin dropped. No liveness probe."""
    from coordinator_core.ops.dispatch_emit import run_lineage

    peers = odi._live_peer_ids(root, run_id)
    kin = run_lineage.chain_kin(root, run_id, peers) if peers else set()
    return sorted(p for p in peers if p not in kin)


def _log_unread(root: Path, run_id: str) -> bool:
    """True when the run's print ledger exists but cannot be read; an absent ledger is an empty one."""
    path = rwp._log_path(root, run_id)
    return path.exists() and rwp.stat_cached(path, lambda raw: True) is None


def _prints_unread(root: Path, unread_labels: list) -> bool:
    """True when a `write_prints.json` of the chain exists but did not read; an absent file is no record."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    for label in unread_labels:
        rid, _, name = label.partition(":")
        if name != rwp.PRINTS_FILE:
            continue
        try:
            if (record_dir(root, rid) / rwp.PRINTS_FILE).exists():
                return True
        except ValueError:
            return True
    return False


def _last_own_prints(entries: list) -> dict:
    """`{path: (kind, blob)}` of each path's latest write-time entry that is a print or whole-file write."""
    last: dict = {}
    for entry in entries:
        if entry.kind in ("written", "deleted"):
            last[rwp._norm(entry.path)] = (entry.kind, entry.blob)
    return last


def _own_print_at(root: Path, chain: list, path: str, sha: str) -> Optional[float]:
    """`at` of the latest undropped ledger print of `path` with `sha` across the chain; None when none."""
    found = None
    for rid in chain:
        for item in rwp.print_log(root, rid):
            if item["path"] == path and item["sha"] == sha and not item["dropped"] and item["at"] is not None:
                found = item["at"]
    return found


def _later_peers(root: Path, peers: list, path: str, after: Optional[float]) -> list:
    """Peers with an undropped ledger print of `path` later than `after` (any print when `after` is None)."""
    out = []
    for rid in peers:
        for item in rwp.print_log(root, rid):
            if item["path"] != path or item["dropped"]:
                continue
            if after is None or item["at"] is None or item["at"] > after:
                out.append(rid)
                break
    return out


def decide(root: Path, run_id: str, paths: Iterable[str]) -> Decision:
    """Own and withheld paths among `paths` for `run_id`, from write prints alone.

    A path is own when the run's last print of it (a deleted print for an absent file) equals the worktree
    blob id and no live co-tenant printed it later. Otherwise it is withheld, naming the later peers or `[]`.
    An unreadable prints source returns `Decision(unread=True)` with nothing own. Never reads a blob."""
    root = Path(root)
    wanted = list(dict.fromkeys(rwp._norm(p) for p in paths if isinstance(p, str) and p))
    try:
        entries, unread_labels = odi.write_time_entries(root, run_id)
        peers = _peer_run_ids(root, run_id)
        chain = odi._chain_run_ids(root, run_id)
        if _prints_unread(root, unread_labels) or any(_log_unread(root, rid) for rid in (*chain, *peers)):
            return Decision(withheld={p: [] for p in wanted}, unread=True)
        last = _last_own_prints(entries)
        own: dict = {}
        withheld: dict = {}
        for path in wanted:
            kind, blob = last.get(path, (None, None))
            current = kept_work.fingerprint(root, path)
            if kind == "deleted" and current is None:
                own[path] = None
            else:
                printed = kind == "written" and blob is not None
                after = _own_print_at(root, chain, path, blob) if printed else None
                later = _later_peers(root, peers, path, after)
                if printed and current == blob and not later:
                    own[path] = blob
                else:
                    withheld[path] = later
        return Decision(own=own, withheld=withheld)
    except Exception:  # noqa: BLE001 -- fail closed: nothing own on an unknown
        return Decision(withheld={p: [] for p in wanted}, unread=True)
