"""Standing gate: the lint-frontmatter default sweep under the 500ms bar, by tree process time.

The fixture is a `git init` repo holding the agent-klabauter tree's swept directories and file names (read at
test time) under synthetic contents, plus about 100 violating plans and one handoff whose dangling
ref rests on "never tracked in git history". The CLI is measured in four states: nothing changed, one record edited, ref tips moved by
a commit, and a validator and schema fingerprint that no longer matches.

A sweep saves its store, so the primed store is restored before every sample.

UNIT: process time and spawn count from `single_invocation_tree_process_time`, never wall clock. THRESHOLD:
500ms (DR-344) and procs_per_call < 3. STATISTIC: the median of the samples, not the min.
"""

from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.benchmarks.process_time import single_invocation_tree_process_time
from coordinator_core.testing import git_setup
from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

SAMPLES = 5
BUDGET_MS = 500.0
MAX_PROCS = 3
VIOLATING = 100
STATES = ("unchanged", "one-record-edited", "ref-tips-moved", "fingerprint-mismatch")

_AGENT_KLABAUTER_ROOT = Path(__file__).resolve().parents[3]
_SHIM = _AGENT_KLABAUTER_ROOT / "coordinator" / "bin" / "lint-frontmatter.py"

_DANGLING = "state/handoffs/dangling.md"
_EDITED = "docs/plans/2026-10-01-p0000.md"

# The swept trees, each with the (markdown files, other files, directories) used when the checkout lacks it.
_SWEPT = {
    "docs/plans": (7114, 3270, 6),
    "docs/research": (1580, 430, 260),
    "docs/decisions": (57, 0, 1),
    "docs/problems": (77, 5, 1),
    "docs/architecture": (30, 0, 3),
    "state/handoffs": (2905, 1, 4),
    "archive/handoffs": (1260, 0, 8),
    "state/completion-receipts": (205, 0, 2),
    "state/sizings": (2, 7258, 3),
    "state/roadmap": (177, 8, 25),
    "state/health": (1, 0, 1),
}
# Live records holding a path or id predecessor ref; the rest record no dependency.
_PATH_REFS = 24
_ID_REFS = 18
# Live records holding a finding total about 240KB, and every one is re-read after a validator edit.
_CHECKED_BYTES = 240_000


def _shape(root: Path, base: str) -> list[str]:
    """Repo-relative paths of every file under `base`; empty when the tree is absent."""
    return sorted(
        p.relative_to(root).as_posix() for p in (root / base).rglob("*") if p.is_file() and not p.is_symlink()
    )


def _fallback_shape(base: str) -> list[str]:
    md, other, dirs = _SWEPT[base]
    subs = [f"{base}/d{i:03d}" for i in range(dirs - 1)] + [base]
    names = [f"2026-10-01-f{i:05d}.md" for i in range(md)] + [f"n{i:05d}.yaml" for i in range(other)]
    return [f"{subs[i % len(subs)]}/{name}" for i, name in enumerate(names)]


def _counts(paths: list[str]) -> dict:
    md = sum(1 for p in paths if p.endswith(".md"))
    return {"md": md, "other": len(paths) - md, "dirs": len({p.rsplit("/", 1)[0] for p in paths})}


def _count_loose_refs() -> int:
    return sum(1 for p in (resolve_git_common_dir(_AGENT_KLABAUTER_ROOT) / "refs").rglob("*") if p.is_file())


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _git(root: Path, *args: str) -> None:
    done = git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", *args],
        cwd=root, capture_output=True, text=True, **no_console_creationflags(),
    )
    assert done.returncode == 0, f"git {args}: {done.stderr}"


def _handoff(title: str, hid: str, predecessor: str, extra: str = "") -> str:
    return (
        f'---\ntitle: "{title}"\ncreated: "2026-10-01"\nbranch: "work/x/2026-10-01"\n'
        f"status: open\npredecessor: {predecessor}\nhandoff_id: {hid}-abc123\nkind: session-handoff\n"
        f'category: infra\nsummary: "{title}"\n{extra}---\n\nbody\n'
    )


def _archived(title: str, hid: str) -> str:
    return (
        f'---\ntitle: "{title}"\ncreated: "2026-06-01"\nbranch: "work/x/2026-06-01"\n'
        f"status: claimed\npredecessor: none\nhandoff_id: {hid}-abc123\n---\n\nbody\n"
    )


def _plan(title: str, status: str) -> str:
    return f'---\ntitle: "{title}"\ncreated: "2026-10-01"\nauthor: t\nstatus: {status}\n---\n\n# plan\n'


def _record(base: str, rel: str, i: int) -> str:
    if base == "docs/plans":
        return _plan(f"plan {i}", "draft")
    if base == "docs/research" and "/spikes/" not in rel:
        return f'---\ntitle: "research {i}"\n---\n\nbody\n'
    if base == "docs/decisions":
        return f'---\ntitle: "decision {i}"\ncreated: "2026-10-01"\nstatus: accepted\ndeciders: [pm]\n---\n\nbody\n'
    # An unregistered kind is scanned and stored but judged by no schema.
    return "---\nkind: fixture-unjudged\n---\n\nbody\n"


def _violating_plan(i: int) -> str:
    notes = "".join(f"  - id: N{n}\n    text: 'a recorded note line number {n}'\n" for n in range(44))
    return _plan(f"bad {i}", "not-a-real-status").replace("author: t\n", f"author: t\nnotes:\n{notes}")


def _build_fixture(root: Path) -> dict:
    """Write a tree with the live tree's directories and file names, under synthetic contents."""
    shapes = {base: _shape(_AGENT_KLABAUTER_ROOT, base) or _fallback_shape(base) for base in _SWEPT}
    refs = _count_loose_refs() or 700

    archived = 0
    for rel in shapes["archive/handoffs"]:
        if rel.endswith(".md"):
            _write(root / rel, _archived(f"archived {archived}", f"hnd-arch-{archived:05d}"))
            archived += 1
        else:
            _write(root / rel, "{}\n")

    live = 0
    previous = ""
    for rel in shapes["state/handoffs"]:
        if not rel.endswith(".md"):
            _write(root / rel, "{}\n")
            continue
        pred, extra = "none", ""
        if 0 < live <= _PATH_REFS:
            pred = previous
        elif _PATH_REFS < live <= _PATH_REFS + _ID_REFS:
            extra = f"predecessor_id: hnd-arch-{live % archived:05d}-abc123\n"
        _write(root / rel, _handoff(f"live {live}", f"hnd-live-{live:05d}", pred, extra))
        previous = rel
        live += 1
    _write(root / _DANGLING, _handoff("dangling", "hnd-live-dangling", "state/handoffs/never-existed.md"))

    for base, paths in shapes.items():
        if base in ("archive/handoffs", "state/handoffs"):
            continue
        for i, rel in enumerate(paths):
            _write(root / rel, _record(base, rel, i) if rel.endswith(".md") else "{}\n")
    _write(root / _EDITED, _plan("plan 0", "draft"))
    for i in range(VIOLATING):
        _write(root / "docs" / "plans" / f"2026-10-01-bad{i:04d}.md", _violating_plan(i))

    _git(root, "init", "-q")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "fixture")
    head = (root / ".git" / "HEAD").read_text(encoding="utf-8").split()[-1]
    sha = (root / ".git" / head).read_text(encoding="utf-8").strip()
    for i in range(refs):
        _write(root / ".git" / "refs" / "heads" / "census" / f"b{i:04d}", f"{sha}\n")
    return {
        "live_tree": {base: _counts(paths) for base, paths in shapes.items()},
        "fixture_tree": {base: _counts(_shape(root, base)) for base in _SWEPT},
        "checked_bytes": sum(p.stat().st_size for p in (root / "docs" / "plans").glob("2026-10-01-bad*.md")),
        "violating": VIOLATING,
        "live_refs": refs,
        "fixture_refs": sum(1 for p in (root / ".git" / "refs").rglob("*") if p.is_file()),
    }


def _measure(root: Path, scale: dict) -> dict:
    argv = [sys.executable, str(_SHIM), "--root", str(root), "--json"]
    env = {**os.environ, "COORDINATOR_ENGINE_ROOT": str(_AGENT_KLABAUTER_ROOT)}
    store = root / ".git" / "agent-klabauter-lint-tree.json"
    history = root / ".git" / "agent-klabauter-history-paths.json"

    def run() -> subprocess.CompletedProcess:
        return subprocess.run(argv, env=env, capture_output=True, text=True, **no_console_creationflags())

    primed = run()
    assert primed.returncode == 1, f"prime run rc {primed.returncode}, expected 1: {primed.stderr[-500:]}"
    assert store.is_file(), f"no store from the tree under test: {primed.stderr[-500:]}"
    saved = {p: (p.read_bytes() if p.is_file() else None) for p in (store, history)}
    base = json.loads(saved[store])
    not_clean = [rel for rel, ent in base["files"].items() if {"e", "r", "w"} & set(ent)]
    assert len(not_clean) <= VIOLATING + 1, f"fixture records meant to be clean are not: {not_clean[:5]}"
    dangling = base["files"][_DANGLING]
    assert "w" in dangling and "h" in dangling, f"dangling ref does not rest on history: {dangling}"

    def restore(store_bytes: bytes) -> None:
        store.write_bytes(store_bytes)
        if saved[history] is None:
            history.unlink(missing_ok=True)
        else:
            history.write_bytes(saved[history])

    def measure(state: str, store_bytes: bytes) -> dict:
        samples = []
        for _ in range(SAMPLES):
            restore(store_bytes)
            try:
                sample = single_invocation_tree_process_time(argv, env=env, stdout_path=os.devnull, stderr_path=os.devnull)
            except NotImplementedError as exc:
                pytest.skip(f"process-time primitive unsupported here: {exc}")
            assert sample["rc"] == 1, f"{state}: sweep exited {sample['rc']}, expected 1: {sample!r}"
            samples.append(sample)
        restore(store_bytes)
        check = run()
        ms = round(statistics.median(s["process_time_ms"] for s in samples), 3)
        procs = statistics.median(s["procs"] for s in samples)
        detail = (
            f"lint-frontmatter {state}: median tree process time {ms}ms, procs_per_call {procs} "
            f"(k=1, median of {SAMPLES}; fixture md "
            f"{sum(c['md'] for c in scale['fixture_tree'].values())}, refs {scale['fixture_refs']})"
        )
        print(f"LINT-FRONTMATTER-BUDGET {detail}")
        return {"ms": ms, "procs": procs, "detail": detail, "stdout": check.stdout, "stderr": check.stderr,
                "store": json.loads(store.read_bytes())}

    results = {"unchanged": measure("unchanged", saved[store])}
    assert "replayed" not in results["unchanged"]["stderr"]

    edited = root / _EDITED
    original, stat = edited.read_bytes(), edited.stat()
    _write(edited, _plan("plan 0 edited", "not-a-real-status"))
    results["one-record-edited"] = measure("one-record-edited", saved[store])
    assert Path(_EDITED).name in results["one-record-edited"]["stdout"]
    edited.write_bytes(original)
    os.utime(edited, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    stale = json.loads(saved[store])
    stale["code"]["frontmatter/schema_validate.py"] = [0, 0, "0" * 40]
    stale["sfiles"][sorted(stale["sfiles"])[0]] = [0, 0, "0" * 40]
    results["fingerprint-mismatch"] = measure("fingerprint-mismatch", json.dumps(stale).encode("utf-8"))
    assert "clean verdict(s) from an older validator" in results["fingerprint-mismatch"]["stderr"]

    _write(root / "notes.txt", "not a record\n")
    _git(root, "add", "notes.txt")
    _git(root, "commit", "-q", "-m", "move the tips")
    results["ref-tips-moved"] = measure("ref-tips-moved", saved[store])
    assert results["ref-tips-moved"]["store"]["tips"] != base["tips"]
    return results


@pytest.fixture(scope="module")
def sweep_measurements(tmp_path_factory):
    root = tmp_path_factory.mktemp("lint_frontmatter_budget")
    scale = _build_fixture(root)
    return {"scale": scale, **_measure(root, scale)}


def test_lint_frontmatter_fixture_is_no_smaller_than_the_live_tree(sweep_measurements):
    scale = sweep_measurements["scale"]
    short = {
        f"{base} {key}": (scale["fixture_tree"][base][key], n)
        for base, counts in scale["live_tree"].items()
        for key, n in counts.items()
        if scale["fixture_tree"][base][key] < n
    }
    assert not short, f"fixture smaller than the live tree (fixture, live): {short}"
    assert scale["fixture_refs"] >= scale["live_refs"]
    assert scale["checked_bytes"] >= _CHECKED_BYTES, f"records re-checked are too small: {scale['checked_bytes']}"


@pytest.mark.parametrize("state", STATES)
def test_lint_frontmatter_sweep_is_under_the_500ms_bar(sweep_measurements, state):
    m = sweep_measurements[state]
    assert m["ms"] > 0, f"sweep cost not observed: {m['detail']}"
    assert m["ms"] <= BUDGET_MS, f"over the {BUDGET_MS}ms bar: {m['detail']}"


@pytest.mark.parametrize("state", STATES)
def test_lint_frontmatter_sweep_spawns_fewer_than_three_processes(sweep_measurements, state):
    m = sweep_measurements[state]
    assert m["procs"] < MAX_PROCS, f"procs_per_call not under {MAX_PROCS}: {m['detail']}"
