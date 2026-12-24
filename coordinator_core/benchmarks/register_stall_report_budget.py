"""Budget driver for `requirement_register.stall_report` over the live records of the cwd's repo.

No flag: time one call (500ms process-time bar) and require every sizing on disk to be covered.
`--cold`: time the call that rebuilds the stall index (5000ms bar). `--verify`: compare the live
report with buckets derived by full YAML parses; never timed. The last stdout line is JSON.
Spawns nothing.
"""

from __future__ import annotations

import argparse
import builtins
import json
import os
import sys
import time
from datetime import date, datetime
from pathlib import Path
from typing import IO, Callable

from coordinator_core.ops import requirement_register as rr
from coordinator_core.session.output_tree_layout import iter_entries

WARM_BAR_MS = 500
COLD_BAR_MS = 5000
INDEX_REL = ".coordinator-local/register-stall-index.json"
_BUCKETS = ("stale_rows", "stuck_plans", "unclaimed_rows")

# The reference copy of the bucket rules: kept literal here so a change in the module under
# test cannot move both sides of the comparison.
_STALL_DAYS = 7
_STALLED = ("open", "partial")
_STUCK = ("approved", "executing")
_CLOSED = ("shipped", "declined", "superseded")


def _repo_root() -> Path:
    here = Path.cwd().resolve()
    for candidate in (here, *here.parents):
        if (candidate / ".git").exists():
            return candidate
    raise SystemExit(f"no repo root at or above {here}")


def _sizings(root: Path) -> list[str]:
    return sorted(iter_entries(str(root), "state/sizings", ".yaml"))


def _sizes(report) -> dict[str, int]:
    return {b: len(getattr(report, b)) for b in _BUCKETS}


def _covered(root: Path, today: date, on_disk: list[str]) -> set[str]:
    """Sizings that an untimed `stall_report` call stats or opens."""
    wanted = {os.path.normpath(os.path.join(root, rel)): rel for rel in on_disk}
    seen: set[str] = set()

    def note(target) -> None:
        if isinstance(target, int):
            return
        rel = wanted.get(os.path.abspath(os.fsdecode(target)))
        if rel is not None:
            seen.add(rel)

    real_stat, real_open, real_read_bytes = os.stat, builtins.open, Path.read_bytes

    def stat(path, *args, **kwargs) -> os.stat_result:
        note(path)
        return real_stat(path, *args, **kwargs)

    def open_(file, *args, **kwargs) -> IO:
        note(file)
        return real_open(file, *args, **kwargs)

    def read_bytes(self) -> bytes:
        note(self)
        return real_read_bytes(self)

    os.stat, builtins.open, Path.read_bytes = stat, open_, read_bytes
    try:
        rr.stall_report(root, today)
    finally:
        os.stat, builtins.open, Path.read_bytes = real_stat, real_open, real_read_bytes
    return seen


def _measure(root: Path, today: date, cold: bool) -> int:
    index = root / INDEX_REL
    aside = index.with_name(f"{index.name}.aside-{os.getpid()}")
    moved = cold and index.exists()
    if moved:
        os.replace(index, aside)
    try:
        wall0 = time.perf_counter()
        cpu0 = time.process_time()
        report = rr.stall_report(root, today)
        cpu1 = time.process_time()
        wall1 = time.perf_counter()
    except BaseException:
        if moved:
            os.replace(aside, index)
        raise
    if moved:
        aside.unlink(missing_ok=True)

    on_disk = _sizings(root)
    covered = _covered(root, today, on_disk)
    # A sizing a peer removed or moved during the run is not a coverage gap.
    missing = [rel for rel in on_disk if rel not in covered and (root / rel).exists()]
    process_ms = (cpu1 - cpu0) * 1000
    print(json.dumps({
        "process_ms": round(process_ms, 1),
        "process_total_ms": round(cpu1 * 1000, 1),
        "wall_ms": round((wall1 - wall0) * 1000, 1),
        "sizings_on_disk": len(on_disk),
        "sizings_covered": len(covered),
        "sharded_covered": sum(1 for rel in covered if rel.count("/") > 2),
        "buckets": _sizes(report),
    }))
    if cold:
        return 0 if process_ms < COLD_BAR_MS else 1
    return 0 if process_ms < WARM_BAR_MS and not missing else 1


def _parse_day(value) -> date | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date()
    except ValueError:
        try:
            return date.fromisoformat(str(value)[:10])
        except ValueError:
            return None


class _Reference:
    """Full-parse facts for every record, re-read per record when its stat changes."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.sizings: dict[str, tuple] = {}
        self.plans: dict[str, tuple] = {}

    def refresh(self, force: frozenset[str] = frozenset()) -> None:
        self._refresh(self.sizings, "state/sizings", ".yaml", self._read_sizing, force)
        self._refresh(self.plans, "docs/plans", ".md", self._read_plan, force)

    def _refresh(
        self, cache: dict, tree: str, suffix: str, read: Callable, force: frozenset[str]
    ) -> None:
        live = set()
        for rel in iter_entries(str(self.root), tree, suffix):
            path = os.path.join(self.root, rel)
            try:
                st = os.stat(path)
                key = (st.st_mtime_ns, st.st_size)
                if rel in force or rel not in cache or cache[rel][0] != key:
                    cache[rel] = (key, st.st_mtime, read(path))
            except OSError:
                continue
            live.add(rel)
        for rel in set(cache) - live:
            del cache[rel]

    @staticmethod
    def _read_sizing(path: str) -> tuple | None:
        with open(path, "rb") as fh:
            text = fh.read().decode("utf-8", "replace")
        register = rr.read_register(text)
        if register is None:
            return None
        return register.rows, rr._fm_scalar(text, "status") in _CLOSED

    @staticmethod
    def _read_plan(path: str) -> tuple | None:
        fm = rr._plan_frontmatter(path)
        if fm is None:
            return None
        claim_sizing, claim_ids = rr.plan_claims(fm)
        return (
            rr._fm_scalar(fm, "status"),
            rr._fm_scalar(fm, "created"),
            (rr._fm_scalar(fm, "sizing_object") or "").replace("\\", "/"),
            claim_sizing,
            claim_ids,
        )

    def _resolve(self, cite, by_name: dict[str, str]) -> str | None:
        """A flat sizing path that no longer exists names its month-folder sizing."""
        if not cite or cite in self.sizings or cite.rsplit("/", 1)[0] != "state/sizings":
            return cite
        return by_name.get(cite.rsplit("/", 1)[1], cite)

    def buckets(self, today: date) -> dict[str, set[str]]:
        bearing = {rel: facts for rel, (_, _, facts) in self.sizings.items() if facts}
        by_name = {
            rel.rsplit("/", 1)[1]: rel for rel in sorted(self.sizings) if rel.count("/") > 2
        }
        out: dict[str, set[str]] = {b: set() for b in _BUCKETS}
        if not bearing:
            return out

        plan_claimed: dict[str, set[str]] = {}
        plan_created: dict[str, str | None] = {}
        for plan_rel, (_, mtime, facts) in self.plans.items():
            if facts is None:
                continue
            status, created, sizing, claim_sizing, claim_ids = facts
            plan_created[plan_rel] = created
            claim_sizing = self._resolve(claim_sizing, by_name)
            if claim_sizing in bearing:
                plan_claimed.setdefault(claim_sizing, set()).update(claim_ids)
            sizing = self._resolve(sizing, by_name)
            if status in _STUCK and sizing in bearing:
                age = (today - datetime.fromtimestamp(mtime).date()).days
                if age >= _STALL_DAYS:
                    out["stuck_plans"].add(f"{plan_rel} ({status}, untouched {age}d, sizing {sizing})")

        for sizing_rel, (rows, closed) in bearing.items():
            for row in rows:
                status, claimed = row.get("status"), rr.claimants(row)
                if status == "open" and not claimed:
                    if closed or str(row.get("id")) in plan_claimed.get(sizing_rel, ()):
                        continue
                    out["unclaimed_rows"].add(
                        f"{sizing_rel} row {row.get('id')} ({row.get('surface')})"
                    )
                elif claimed and status in _STALLED:
                    since = _parse_day(row.get("last_progress_at")) or _parse_day(
                        plan_created.get(claimed[0])
                    )
                    if since is not None and (today - since).days >= _STALL_DAYS:
                        out["stale_rows"].add(
                            f"{sizing_rel} row {row.get('id')} ({status}, claimed by "
                            f"{', '.join(claimed)}, no progress since {since.isoformat()})"
                        )
        return out


def _record_of(bucket: str, line: str) -> str:
    return line.split(" (" if bucket == "stuck_plans" else " row ", 1)[0]


def _differences(reference: _Reference, report, today: date) -> set[tuple[str, str, str]]:
    expected = reference.buckets(today)
    out: set[tuple[str, str, str]] = set()
    for bucket in _BUCKETS:
        live = set(getattr(report, bucket))
        out.update((bucket, "only in live report", line) for line in live - expected[bucket])
        out.update((bucket, "only in full parse", line) for line in expected[bucket] - live)
    return out


def _unsorted_buckets(report) -> list[str]:
    out = []
    for bucket in _BUCKETS:
        paths = [_record_of(bucket, line) for line in getattr(report, bucket)]
        if paths != sorted(paths):
            out.append(bucket)
    return out


def _verify(root: Path, today: date) -> int:
    reference = _Reference(root)
    reference.refresh()
    report = rr.stall_report(root, today)
    differences = _differences(reference, report, today)
    if differences:
        behind = frozenset(_record_of(bucket, line) for bucket, _, line in differences)
        reference.refresh(force=behind)
        report = rr.stall_report(root, today)
        differences &= _differences(reference, report, today)
    for bucket, side, line in sorted(differences):
        print(f"{bucket}: {side}: {line}")
    unsorted = _unsorted_buckets(report)
    print(json.dumps({
        "verify_differences": len(differences),
        "unsorted_buckets": unsorted,
        "buckets": _sizes(report),
    }))
    return 1 if differences or unsorted else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--cold", action="store_true")
    mode.add_argument("--verify", action="store_true")
    args = parser.parse_args(argv)
    root = _repo_root()
    if args.verify:
        return _verify(root, date.today())
    return _measure(root, date.today(), args.cold)


if __name__ == "__main__":
    sys.exit(main())
