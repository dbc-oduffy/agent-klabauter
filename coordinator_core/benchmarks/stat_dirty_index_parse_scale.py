"""Index-size scaling of review_prep's stat scan and land_run's index parses, on a synthetic index.

Two axes per size N (tracked index entries; default 1k, 20k, 200k):

  review_prep  `review_prep.undeclared_edits_for_run` at default arguments after
               `stage_dirt_snapshot.write_snapshot`, and `review_prep._with_no_delta_bases` over the
               same declared paths: 3 declared files, 1 dirty file, every other tracked path absent
               from disk. Counts `os.stat` calls and directory listings under the repo.
  land_run     one `dispatch.land_run` of a clean landing in a fixture clone whose index is inflated
               to N entries. Counts full-index parses and names the `land_deadline` leg and the
               reader function that made each one.

A full-index parse is a call of `git_state._parse_index_bytes` or `git_index.parse_index_identity`.
Rows: `{axis, n, process_time_ms, stats, listings, full_index_parses, parse_sites, declared, dirty,
max_parses_per_index_state, index_states, racy_reparses}`. A parse is keyed by the `.git/index` stat
identity (st_mtime_ns, st_size, st_ino, st_ctime_ns) at the call: the land_run bar is at most one parse
per distinct settled key, so a reparse after the commit leg stages (a new key) is allowed and a second
parse of one key is not. The fixture index is aged past the racy window first; parses inside the commit
leg, whose index is racy by construction, are counted in `racy_reparses` apart from the bar.
Process time is this process (plus children on the land_run axis); wall clock is never recorded.

    OMP_NUM_THREADS=4 MKL_NUM_THREADS=4 OPENBLAS_NUM_THREADS=4 NUMEXPR_NUM_THREADS=4 \\
    VECLIB_MAXIMUM_THREADS=4 python coordinator_core/benchmarks/stat_dirty_index_parse_scale.py \\
        [--sizes 1000,20000,200000] [--axis review_prep|land_run] [--json]

Exits 1 when an axis is over `BAR_MS` at the largest size, or the review_prep stat count exceeds
declared plus dirty.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import struct
import sys
import time
import traceback
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

BAR_MS = 500.0
DEFAULT_SIZES = (1_000, 20_000, 200_000)
PER_DIR = 500
RUN_ID = "ask-20261201T000000-c0f001"
SESSION = "sess-own"
DECLARED = ("src/d0000/f001.py", "src/d0000/f002.py", "src/d0000/f003.py")
DIRTY = "src/d0000/f004.py"
NON_PRODUCT = ("scratch/", "state/", "archive/", "tasks/", "cross-repo/", ".coordinator-local/", ".git/")
SETTLED_AGE_NS = 60 * 1_000_000_000
COMMIT_LEG = "land_run.commit"
_SKIP_SITE_FILES = ("git/git_state.py", "git/git_index.py", "benchmarks/stat_dirty_index_parse_scale.py")


@dataclass
class Row:
    axis: str
    n: int
    process_time_ms: float
    stats: int = 0
    listings: int = 0
    full_index_parses: int = 0
    parse_sites: List[str] = field(default_factory=list)
    declared: int = 0
    dirty: int = 0
    max_parses_per_index_state: int = 0
    index_states: int = 0
    racy_reparses: int = 0


def synthetic_names(count: int) -> List[str]:
    """``count`` sorted repo-relative product paths, ``PER_DIR`` to a directory."""
    return sorted(f"src/d{i // PER_DIR:04d}/f{i % PER_DIR:03d}.py" for i in range(count))


def index_bytes(entries: Dict[str, tuple]) -> bytes:
    """A v2 index for ``{name: (mode, sha_hex, size, mtime_s, mtime_ns)}``: entries sorted by name,
    the checksum trailer correct so `git` reads it too. Writes no extension."""
    out = [b"DIRC", struct.pack(">II", 2, len(entries))]
    for name in sorted(entries, key=lambda n: n.encode()):
        mode, sha, size, mtime, nsec = entries[name]
        raw = name.encode()
        fixed = struct.pack(">IIIIIIIII", mtime, nsec, mtime, nsec, 0, 0, mode, 0, 0) + struct.pack(">I", size)
        fixed += bytes.fromhex(sha) + struct.pack(">H", min(len(raw), 0xFFF))
        body = fixed + raw + b"\x00"
        out.append(body + b"\x00" * ((8 - len(body) % 8) % 8))
    data = b"".join(out)
    return data + hashlib.sha1(data).digest()


def write_index(repo: Path, entries: Dict[str, tuple]) -> None:
    (repo / ".git" / "index").write_bytes(index_bytes(entries))


def build_review_fixture(repo: Path, count: int, run_id: str = RUN_ID) -> Path:
    """``repo`` as an N-entry synthetic index: ``DECLARED`` files on disk and stat-clean against it,
    ``DIRTY`` on disk with a size the index does not record, every other tracked path absent. The run's
    stage dirt snapshot is written. Returns the record directory."""
    from coordinator_core.ops.dispatch_emit import stage_dirt_snapshot
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    (repo / ".git").mkdir(exist_ok=True)
    entries = {name: (0o100644, "11" * 20, 2, 1_700_000_000, 0) for name in synthetic_names(count)}
    for rel in (*DECLARED, DIRTY):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("x\n", encoding="utf-8")
        entries[rel] = (0o100644, "11" * 20, 2, 1_700_000_000, 0)
    for rel in DECLARED:
        st = os.stat(repo / rel)
        entries[rel] = (0o100644, "11" * 20, st.st_size, int(st.st_mtime), st.st_mtime_ns % 1_000_000_000)
    (repo / DIRTY).write_text("changed after the index recorded it\n", encoding="utf-8")
    write_index(repo, entries)
    record = record_dir(repo, run_id)
    stage_dirt_snapshot.write_snapshot(repo, record)
    return record


class Counters:
    """Stat calls and directory listings under ``root``, and full-index parses with their site."""

    def __init__(self, root: Path) -> None:
        self.root = str(root)
        self.stats = 0
        self.listings = 0
        self.parses: List[tuple] = []
        self.leg = ""

    def state(self) -> tuple:
        """The `.git/index` stat identity now: (st_mtime_ns, st_size, st_ino, st_ctime_ns), or () when unreadable."""
        try:
            st = os.stat(os.path.join(self.root, ".git", "index"))
        except OSError:
            return ()
        return (st.st_mtime_ns, st.st_size, st.st_ino, st.st_ctime_ns)

    @property
    def max_per_state(self) -> int:
        """trap: commit-leg parses are left out, the index it writes being racy by construction; they count in `racy_reparses`."""
        seen: Dict[tuple, int] = {}
        for leg, _site, key in self.parses:
            if not leg.startswith(COMMIT_LEG):
                seen[key] = seen.get(key, 0) + 1
        return max(seen.values(), default=0)

    @property
    def racy_reparses(self) -> int:
        return sum(1 for leg, _site, _key in self.parses if leg.startswith(COMMIT_LEG))

    @property
    def distinct_states(self) -> int:
        return len({key for _leg, _site, key in self.parses})

    def site(self) -> str:
        for frame in reversed(traceback.extract_stack()):
            name = frame.filename.replace("\\", "/")
            if "coordinator_core/" in name and not name.endswith(_SKIP_SITE_FILES):
                return f"{name.split('coordinator_core/', 1)[1]}:{frame.name}"
        return "?"

    @property
    def sites(self) -> List[str]:
        keys = {key: i for i, key in enumerate(dict.fromkeys(k for _l, _s, k in self.parses))}
        return [f"{leg or '-'} <- {site} (index state {keys[key]})" for leg, site, key in self.parses]


@contextmanager
def counting(root: Path, *, legs: bool = False) -> Iterator[Counters]:
    """Count `os.stat`/`os.scandir` under ``root`` and the two full-index parsers; ``legs`` also
    tracks the current `land_deadline` leg name."""
    from coordinator_core.git import git_index, git_state
    from coordinator_core.ops.dispatch_emit import land_deadline

    c = Counters(root)
    real_stat, real_scandir = os.stat, os.scandir
    real_state, real_ident = git_state._parse_index_bytes, git_index.parse_index_identity
    real_check, real_mark = land_deadline.check, land_deadline.mark

    def tracked_path(path: object) -> bool:
        text = str(path)
        if not text.startswith(c.root + os.sep):
            return False
        rel = text[len(c.root) + 1 :].replace(os.sep, "/")
        return rel != ".git" and not rel.startswith(NON_PRODUCT)

    def stat(path: Any, *a: Any, **k: Any) -> Any:
        if tracked_path(path):
            c.stats += 1
        return real_stat(path, *a, **k)

    def scandir(path: Any = ".", *a: Any, **k: Any) -> Any:
        if tracked_path(path):
            c.listings += 1
        return real_scandir(path, *a, **k)

    def state_parse(*a: Any, **k: Any) -> Any:
        c.parses.append((c.leg, c.site() + " [git_state._parse_index_bytes]", c.state()))
        return real_state(*a, **k)

    def ident_parse(*a: Any, **k: Any) -> Any:
        c.parses.append((c.leg, c.site() + " [git_index.parse_index_identity]", c.state()))
        return real_ident(*a, **k)

    def check(leg: Any) -> Any:
        c.leg = str(leg)
        return real_check(leg)

    def mark(leg: Any) -> Any:
        c.leg = str(leg)
        return real_mark(leg)

    os.stat, os.scandir = stat, scandir
    git_state._parse_index_bytes, git_index.parse_index_identity = state_parse, ident_parse
    if legs:
        land_deadline.check, land_deadline.mark = check, mark
    try:
        yield c
    finally:
        os.stat, os.scandir = real_stat, real_scandir
        git_state._parse_index_bytes, git_index.parse_index_identity = real_state, real_ident
        land_deadline.check, land_deadline.mark = real_check, real_mark


def measure_undeclared_edits(repo: Path, count: int) -> Row:
    """`review_prep.undeclared_edits_for_run` at default arguments over an N-entry index."""
    from coordinator_core.ops import review_prep
    from coordinator_core.ops.dispatch_emit import stage_dirt_snapshot

    # trap: `_view_cache` lands with run 6dcfe1; until then there is no cache to reset.
    getattr(stage_dirt_snapshot, "_view_cache", [])[:] = []
    build_review_fixture(repo, count)
    with counting(repo) as c:
        t0 = time.process_time()
        review_prep.undeclared_edits_for_run(repo, RUN_ID, list(DECLARED), SESSION)
        ms = (time.process_time() - t0) * 1000.0
    return Row("review_prep.undeclared_edits_for_run", count, round(ms, 3), c.stats, c.listings,
               len(c.parses), c.sites, len(DECLARED), 1)


def measure_no_delta_bases(repo: Path, count: int) -> Row:
    """`review_prep._with_no_delta_bases` over the declared paths of an N-entry index, no declared
    path having a `base..head` delta."""
    from coordinator_core.ops import review_named_base, review_prep, review_unreviewed_bases
    from coordinator_core.ops.dispatch_emit import stage_dirt_snapshot
    from coordinator_core.ops.review_peer_bases import PeerBases

    # trap: `_view_cache` lands with run 6dcfe1; until then there is no cache to reset.
    getattr(stage_dirt_snapshot, "_view_cache", [])[:] = []
    build_review_fixture(repo, count)
    real_intro, real_named = review_unreviewed_bases.unreviewed_introducer_bases, review_named_base.named_review_base
    review_unreviewed_bases.unreviewed_introducer_bases = lambda *a, **k: {}
    review_named_base.named_review_base = lambda *a, **k: {}
    found = PeerBases()
    found.changed = frozenset()
    found.degraded = None
    try:
        with counting(repo) as c:
            t0 = time.process_time()
            review_prep._with_no_delta_bases(repo, "0" * 40, "1" * 40, list(DECLARED), RUN_ID, found)
            ms = (time.process_time() - t0) * 1000.0
    finally:
        review_unreviewed_bases.unreviewed_introducer_bases, review_named_base.named_review_base = real_intro, real_named
    return Row("review_prep._with_no_delta_bases", count, round(ms, 3), c.stats, c.listings,
               len(c.parses), c.sites, len(DECLARED), 1)


def inflate_index(root: Path, total: int) -> int:
    """Grow ``root``'s real index to about ``total`` entries with synthetic product paths (absent from
    the worktree); the real entries keep their mode, sha, size and mtime. Returns the entry count."""
    from coordinator_core.git import git_index

    real = git_index.parse_index_identity(root)
    entries: Dict[str, tuple] = {
        name: (e.mode, e.sha, e.size, e.mtime, e.mtime_nsec) for name, e in real.items()
    }
    for name in synthetic_names(max(0, total - len(entries))):
        entries.setdefault(f"synth/{name}", (0o100644, "22" * 20, 2, 1_700_000_000, 0))
    write_index(root, entries)
    age_index(root)
    return len(entries)


def age_index(root: Path) -> None:
    """trap: a just-written index is inside the racy window and is reparsed on every read; back-dating its mtime keeps that guard from reading as a cache miss."""
    old = time.time_ns() - SETTLED_AGE_NS
    os.utime(root / ".git" / "index", ns=(old, old))


def measure_land_run(workdir: Path, count: int) -> Row:
    """One clean `dispatch.land_run` over a fixture clone whose index holds about ``count`` entries."""
    from coordinator_core.benchmarks import declare_benchmark_origin
    from coordinator_core.benchmarks.land_run_leg_budget_profile import profile_land
    from coordinator_core.benchmarks.land_run_slow_disk_profile import _bind_session, build_land_fixture

    declare_benchmark_origin()
    _bind_session()
    with ExitStack() as stack:
        root, base = build_land_fixture(workdir, mode="clean", tracked=50, chain=2, stack=stack)
        inflate_index(root, count)
        with counting(root, legs=True) as c:
            rows = profile_land(root, base, attribute=False)
    whole = next(r for r in rows if r.axis == "dispatch.land_run")
    return Row("dispatch.land_run", count, whole.process_time_ms, c.stats, c.listings, len(c.parses), c.sites,
               max_parses_per_index_state=c.max_per_state, index_states=c.distinct_states,
               racy_reparses=c.racy_reparses)


def run(sizes: Sequence[int], axes: Sequence[str]) -> List[Row]:
    from coordinator_core.benchmarks import fixture_settings_home
    from coordinator_core.benchmarks.isolated_clone import rmtree_or_raise
    from coordinator_core.benchmarks.isolated_clone import mkdtemp_for_clone

    rows: List[Row] = []
    workdir = mkdtemp_for_clone(Path(__file__).resolve().parents[2], prefix="sdips-")
    try:
        with fixture_settings_home(workdir):
            for n in sizes:
                for axis in axes:
                    sub = workdir / f"{axis}-{n}"
                    sub.mkdir()
                    if axis == "review_prep":
                        rows.append(measure_undeclared_edits(sub, n))
                        sub2 = workdir / f"{axis}-nd-{n}"
                        sub2.mkdir()
                        rows.append(measure_no_delta_bases(sub2, n))
                    else:
                        rows.append(measure_land_run(sub, n))
    finally:
        rmtree_or_raise(workdir, label="stat-dirty-index-parse-scale")
    return rows


def breached(rows: Sequence[Row]) -> Optional[str]:
    """The first reason a row misses the bar, or None: review_prep stats within declared plus dirty,
    and every axis under `BAR_MS` at the largest size."""
    biggest = max((r.n for r in rows), default=0)
    for r in rows:
        if r.axis.startswith("review_prep") and r.stats + r.listings > r.declared + r.dirty:
            return f"{r.axis} n={r.n}: {r.stats} stats + {r.listings} listings > declared {r.declared} + dirty {r.dirty}"
        if r.axis == "dispatch.land_run" and r.max_parses_per_index_state > 1:
            return f"{r.axis} n={r.n}: {r.max_parses_per_index_state} parses of one index state"
        if r.n == biggest and r.process_time_ms > BAR_MS:
            return f"{r.axis} n={r.n}: {r.process_time_ms}ms > {BAR_MS}ms"
    return None


def main(argv: List[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--sizes", default=",".join(str(n) for n in DEFAULT_SIZES))
    ap.add_argument("--axis", choices=("review_prep", "land_run"), default=None)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    sizes = [int(s) for s in args.sizes.split(",") if s]
    rows = run(sizes, [args.axis] if args.axis else ["review_prep", "land_run"])
    if args.json:
        print(json.dumps([asdict(r) for r in rows], indent=1))
    else:
        for r in rows:
            print(f"{r.axis:42s} n={r.n:7d} {r.process_time_ms:9.1f}ms stats={r.stats} listings={r.listings} parses={r.full_index_parses}")
            for site in r.parse_sites:
                print(f"    parse {site}")
    reason = breached(rows)
    if reason:
        print(f"BAR-MISSED: {reason}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
