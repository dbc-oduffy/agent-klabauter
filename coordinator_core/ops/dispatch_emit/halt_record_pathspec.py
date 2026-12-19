"""The halt-record commit's allow-set: the run's own record dir plus the record files its record names, derived from the run id."""

from __future__ import annotations

from collections.abc import Iterable

from coordinator_core.ops.dispatch_emit import halt_tree_evict, stage_dirt_snapshot
from coordinator_core.session import record_homes

RUN_BLOB_STORES = (halt_tree_evict.BLOBS_DIR, stage_dirt_snapshot.PRE_STAGE_BLOB_DIR)


class RecordPathspecError(ValueError):
    """The run id or record dir does not name a single run dir under the warp home."""


def norm_rel(rel: str) -> str:
    """POSIX-separator form of a repo-relative path with leading ``./`` stripped."""
    out = rel.replace("\\", "/")
    while out.startswith("./"):
        out = out[2:]
    return out


class RunRecordPathspec:
    """Allow-set matcher: ``record_dir`` and everything under it, plus each exact ``named`` path."""

    def __init__(self, record_dir: str, named: frozenset[str]) -> None:
        self.record_dir = record_dir
        self.named = named

    def allows(self, path: str) -> bool:
        """True when ``path`` is inside the record dir or is exactly a named record file. Anything under a
        run-dir blob store (``RUN_BLOB_STORES``) is refused, a named path included."""
        norm = norm_rel(path)
        if ".." in norm.split("/"):
            return False
        prefix = self.record_dir + "/"
        if norm.startswith(prefix) and norm[len(prefix):].split("/")[0] in RUN_BLOB_STORES:
            return False
        return norm.startswith(prefix) or norm in self.named

    __call__ = allows


def run_record_pathspec(run_id: str, record_dir_rel: str, named: Iterable[str] = ()) -> RunRecordPathspec:
    """Build the allow-set for ``run_id``. ``record_dir_rel`` must be exactly ``<warp home>/<run_id>``;
    anything else (a ``..`` segment, another run's dir, a deeper or shallower path) raises
    ``RecordPathspecError``. ``named`` holds the record files the run's own record names (sizing, halted
    plan, outcome, baton record); a named path that escapes the repo is refused too."""
    if not run_id or run_id in {".", ".."} or "/" in run_id or "\\" in run_id:
        raise RecordPathspecError(f"unsafe run id: {run_id!r}")
    expected = f"{record_homes.home_rel('warp')}/{run_id}"
    record_dir = norm_rel(record_dir_rel).rstrip("/")
    if record_dir != expected:
        raise RecordPathspecError(f"record dir {record_dir_rel!r} is not {expected!r}")
    names = set()
    for rel in named:
        norm = norm_rel(rel)
        if not norm or norm.startswith("/") or ".." in norm.split("/") or (len(norm) > 1 and norm[1] == ":"):
            raise RecordPathspecError(f"named record path escapes the repo: {rel!r}")
        names.add(norm)
    return RunRecordPathspec(record_dir, frozenset(names))


def clamp(paths: Iterable[str], allowed: RunRecordPathspec) -> tuple[list[str], list[str]]:
    """Split ``paths`` into ``(kept, dropped)``: ``kept`` are inside ``allowed``, ``dropped`` are not.
    Input spelling and order are preserved."""
    kept: list[str] = []
    dropped: list[str] = []
    for path in paths:
        (kept if allowed.allows(path) else dropped).append(path)
    return kept, dropped
