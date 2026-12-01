"""One engine refire budget per sizing: every automatic refire of a sizing draws on the same count.

`spool_refire` charges it before it spools and refunds a draw whose entry was not written, so the
pending-oracle, stranded-wait and unlanded-ask callers cannot each refire a sizing `MAX_AUTO_REFIRES` times.
The count lives in one JSON file per sizing stem under `.coordinator-local/refire-budget/` in the main worktree, written under an exclusive lock file.
"""

from __future__ import annotations

import contextlib
import json
import os
import time
from pathlib import Path
from typing import Iterator

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.lifecycle import main_worktree_root
from coordinator_core.ops.dispatch_emit import pending_oracle

BUDGET_DIR = ".coordinator-local/refire-budget"

_LOCK_WAIT_S = 1.0
_LOCK_STALE_S = 10.0


def _stem(sizing_rel: str) -> str:
    return Path(str(sizing_rel).replace("\\", "/")).stem


def _path(root: Path, sizing_rel: str) -> Path:
    return main_worktree_root(Path(root)) / BUDGET_DIR / f"{_stem(sizing_rel)}.json"


@contextlib.contextmanager
def _locked(path: Path) -> Iterator[None]:
    """Hold `<path>.lock` (exclusive create) for the block; a lock older than `_LOCK_STALE_S` is broken, and a
    lock that never frees lets the block run unlocked so a refire is never lost to lock trouble."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_name(path.name + ".lock")
    deadline = time.monotonic() + _LOCK_WAIT_S
    held = False
    while True:
        try:
            os.close(os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            held = True
            break
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > _LOCK_STALE_S:
                    lock.unlink()
                    continue
            except OSError:
                continue
            if time.monotonic() >= deadline:
                break
            time.sleep(0.005)
        except OSError:
            break
    try:
        yield
    finally:
        if held:
            with contextlib.suppress(OSError):
                lock.unlink()


def _count(path: Path, prior: int) -> int:
    """The stored count; a missing or corrupt file seeds from *prior*."""
    try:
        value = json.loads(path.read_text(encoding="utf-8")).get("count")
    except (OSError, ValueError, AttributeError):
        return max(int(prior), 0)
    return value if isinstance(value, int) and value >= 0 else max(int(prior), 0)


def _store(path: Path, count: int) -> None:
    atomic_write_bytes(path, (json.dumps({"count": count}) + "\n").encode("utf-8"))


def spent(root: Path, sizing_rel: str, prior: int = 0) -> bool:
    """True when the sizing's refires have reached `pending_oracle.MAX_AUTO_REFIRES`.

    *prior* seeds the count on first use with the sizing's earlier ended runs."""
    path = _path(root, sizing_rel)
    with _locked(path):
        if not path.exists() and prior > 0:
            _store(path, int(prior))
        return _count(path, prior) >= pending_oracle.MAX_AUTO_REFIRES


def charge(root: Path, sizing_rel: str, prior: int = 0) -> bool:
    """Draw one refire from the sizing's budget; False, charging nothing, when it is already spent.

    *prior* seeds the count on first use with the sizing's earlier ended runs."""
    path = _path(root, sizing_rel)
    with _locked(path):
        count = _count(path, prior)
        if count >= pending_oracle.MAX_AUTO_REFIRES:
            return False
        _store(path, count + 1)
        return True


def refund(root: Path, sizing_rel: str) -> None:
    """Give back one refire drawn by `charge` when the entry it paid for was not written."""
    path = _path(root, sizing_rel)
    with _locked(path):
        count = _count(path, 0)
        if count > 0:
            _store(path, count - 1)
