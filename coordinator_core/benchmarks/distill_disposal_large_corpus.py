"""Large-corpus bench for distill.assemble_disposal_manifest and distill.apply_disposal.

Generates a git repo of >=5k files with >=200 disposal candidates, drives each op
through the real `python -m coordinator_core.invoke` entry point at default args,
and reports engine process time (root plus descendants) and spawn count per op.
The apply row also reports whether the call beat the dispatch limit, whether the
shared index matches the op's commits, whether an unrelated staged file stayed
staged, and how many consumed warp run records were removed.
Wall clock is context only. Exit 0 always: this measures, it does not gate.

Usage: python coordinator_core/benchmarks/distill_disposal_large_corpus.py [--files N] [--candidates N] [--keep]
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from coordinator_core import ipc
from coordinator_core.benchmarks.process_time import single_invocation_tree_process_time
from coordinator_core.git.run import run_git

DEFAULT_FILES = 5000
DEFAULT_CANDIDATES = 200
DEFAULT_CITED = 40
RUN_ID = "bench-large-corpus"
HARVEST_LOG = "state/distillation-log.md"
WARP_RUNS = ("bench-consumed-0", "bench-consumed-1", "bench-consumed-2")
FOREIGN_STAGE = "bench-foreign-stage.txt"
_GIT_WAIT_S = 600.0

_HANDOFF = (
    "---\nshipped_in: 68b27420\nstatus: consumed\ndeployment_state: shipped\n"
    "realized_by: inline\n---\nbody {i}\n"
)


def _git(root: Path, *args: str) -> str:
    # bulk: at 160k files one `add` or `commit` outlasts the local-plumbing ceiling.
    result = run_git(list(args), cwd=str(root), bulk=True)
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed rc={result.returncode}: {result.stderr.strip()}")
    return result.stdout.strip()


def build_corpus(root: Path, files: int = DEFAULT_FILES, candidates: int = DEFAULT_CANDIDATES,
                 cited: int = DEFAULT_CITED) -> dict:
    """Builds the corpus repo under `root`; returns candidate paths and the harvest sha.

    `candidates` handoffs are eligible; `cited` further handoffs are each cited by
    several filler docs, so the reference guard has real matched files to read.
    The `WARP_RUNS` records are terminal and named by committed log rows, so the
    apply's clean-up removes them. Every commit the bench makes is made here.
    """
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "bench@example.com")
    _git(root, "config", "user.name", "Bench")
    # A detached auto-gc would outlive the call and race the measurement and the cleanup.
    _git(root, "config", "gc.auto", "0")
    _git(root, "config", "maintenance.auto", "false")
    (root / "README.md").write_text("root\n", encoding="utf-8")
    edit = {"path": "README.md", "kind": "write", "old": "", "new": "root\n"}
    for name in WARP_RUNS:
        warp_run = root / "state" / "warp" / name
        warp_run.mkdir(parents=True, exist_ok=True)
        (warp_run / "own-edits.jsonl").write_text(json.dumps(edit) + "\n", encoding="utf-8")
        (warp_run / "spine.md").write_text("spine\n", encoding="utf-8")
        (warp_run / "run-outcome.json").write_text("{}", encoding="utf-8")
        (warp_run / "run-stage.json").write_text('{"stage": "landed"}', encoding="utf-8")
    log = root / HARVEST_LOG
    log.parent.mkdir(parents=True, exist_ok=True)
    warp_rows = "".join(f"- state/warp/{name}/ -> EPHEMERAL, fate (run: seed)\n" for name in WARP_RUNS)
    log.write_text(f"## Run seed\n- seed -> EPHEMERAL, seed (run: seed)\n{warp_rows}", encoding="utf-8")
    (root / "state" / "cross-repo-commitments").mkdir(parents=True, exist_ok=True)
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "harvest")
    harvest = _git(root, "rev-parse", "HEAD")

    handoffs = root / "archive" / "handoffs"
    handoffs.mkdir(parents=True, exist_ok=True)
    eligible = [f"archive/handoffs/eligible-{i:04d}.md" for i in range(candidates)]
    cited_paths = [f"archive/handoffs/cited-{i:04d}.md" for i in range(cited)]
    for i, rel in enumerate(eligible + cited_paths):
        (root / rel).write_text(_HANDOFF.format(i=i), encoding="utf-8")

    docs = root / "docs" / "filler"
    docs.mkdir(parents=True, exist_ok=True)
    filler_n = max(0, files - len(eligible) - len(cited_paths))
    for i in range(filler_n):
        body = "\n".join(f"filler line {i}-{j} lorem ipsum dolor sit amet" for j in range(20))
        if cited_paths and i % 25 == 0:
            body += f"\nsee {cited_paths[(i // 25) % len(cited_paths)]}\n"
        (docs / f"doc-{i:05d}.md").write_text(body, encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "corpus")
    return {"candidates": eligible + cited_paths, "eligible": eligible, "harvest": harvest}


def _wait_for_git(corpus: Path) -> None:
    """Blocks until no git process is working under `corpus`: a cut-off op leaves its child running."""
    import psutil

    home = corpus.resolve()
    deadline = time.monotonic() + _GIT_WAIT_S
    while time.monotonic() < deadline:
        live = []
        for proc in psutil.process_iter(["name", "cwd"]):
            name, cwd = proc.info["name"] or "", proc.info["cwd"]
            if name.startswith("git") and cwd and Path(cwd).resolve().is_relative_to(home):
                live.append(proc)
        if not live:
            return
        psutil.wait_procs(live, timeout=max(0.0, deadline - time.monotonic()))
    raise RuntimeError(f"git still running under {corpus} after {_GIT_WAIT_S:.0f}s")


def _index_entries(corpus: Path, paths: list[str]) -> dict[str, tuple[str, ...]]:
    out: dict[str, tuple[str, ...]] = {}
    for record in _git(corpus, "ls-files", "-s", "-z", "--", *paths).split("\0"):
        if record:
            meta, path = record.split("\t", 1)
            mode, sha, stage = meta.split()
            out[path] = (mode, sha) if stage == "0" else (mode, sha, stage)
    return out


def _head_entries(corpus: Path, paths: list[str]) -> dict[str, tuple[str, ...]]:
    out: dict[str, tuple[str, ...]] = {}
    for record in _git(corpus, "ls-tree", "-r", "-z", "HEAD", "--", *paths).split("\0"):
        if record:
            meta, path = record.split("\t", 1)
            mode, _type, sha = meta.split()
            out[path] = (mode, sha)
    return out


def _index_state(corpus: Path, before: str) -> dict:
    """Index facts for the commits made since `before`.

    `index_matches_head` is None when no commit was made, else whether every committed
    path reads the same in the shared index and HEAD (a deleted one in neither).
    `foreign_stage_kept` is whether `FOREIGN_STAGE` is still staged and in no commit.
    """
    log = _git(corpus, "log", "--no-renames", "--name-only", "--pretty=format:", "-z", f"{before}..HEAD")
    paths = sorted({p.strip("\n") for p in log.split("\0") if p.strip("\n")})
    matches = _index_entries(corpus, paths) == _head_entries(corpus, paths) if paths else None
    foreign_kept = (
        FOREIGN_STAGE not in paths
        and bool(_index_entries(corpus, [FOREIGN_STAGE]))
        and not _head_entries(corpus, [FOREIGN_STAGE])
    )
    return {"index_matches_head": matches, "foreign_stage_kept": foreign_kept}


def _apply_row(params: dict, corpus: Path, work: Path) -> dict:
    (corpus / FOREIGN_STAGE).write_text("unrelated\n", encoding="utf-8")
    _git(corpus, "add", "--", FOREIGN_STAGE)
    before = _git(corpus, "rev-parse", "HEAD")
    row = _measure("distill.apply_disposal", params, corpus, work)
    _wait_for_git(corpus)
    row["within_limit"] = row["wall_ms"] < ipc.DISPATCH_TIMEOUT_SECS * 1000
    row.update(_index_state(corpus, before))
    left = _git(corpus, "ls-tree", "-r", "--name-only", "HEAD", "--", "state/warp").splitlines()
    row["cleanup_removed"] = sum(
        not any(p.startswith(f"state/warp/{name}/") for p in left) for name in WARP_RUNS
    )
    return row


def _write_params(path: Path, params: dict) -> None:
    path.write_text(json.dumps(params), encoding="utf-8")


def _measure(op: str, params: dict, corpus: Path, work: Path) -> dict:
    pfile = work / f"{op}.params.json"
    out = work / f"{op}.stdout"
    err = work / f"{op}.stderr"
    _write_params(pfile, params)
    m = single_invocation_tree_process_time(
        [sys.executable, "-m", "coordinator_core.invoke", op, "--params-file", str(pfile),
         "--repo", str(corpus), "--allow-unstamped-dispatch"],
        cwd=str(Path(__file__).resolve().parents[2]),
        stdout_path=str(out), stderr_path=str(err),
    )
    error_code: Optional[int] = None
    try:
        envelope = json.loads(out.read_text(encoding="utf-8"))
        if isinstance(envelope, dict) and "error" in envelope:
            error_code = envelope["error"].get("code")
    except (OSError, ValueError):
        error_code = None
    return {
        "op": op,
        "process_ms": round(m["process_time_ms"], 1),
        "spawns": max(0, m["procs"] - 1),
        "wall_ms": round(m["wall_ms"], 1),
        "rc": m["rc"],
        "error_code": error_code,
        "ok": m["rc"] == 0 and error_code is None,
    }


def run(files: int = DEFAULT_FILES, candidates: int = DEFAULT_CANDIDATES,
        base_dir: Optional[Path] = None, keep: bool = False) -> list[dict]:
    """Runs assemble then stamp (unmeasured) then apply; returns the two measured rows."""
    if base_dir is None:
        from coordinator_core.benchmarks.isolated_clone import mkdtemp_for_clone

        top = mkdtemp_for_clone(Path(__file__).resolve().parents[2], prefix="distill-bench-")
    else:
        from coordinator_core.temp_layout import mkdtemp_in

        base_dir.mkdir(parents=True, exist_ok=True)
        top = mkdtemp_in("distill-bench-", base_dir)
    try:
        corpus = top / "corpus"
        work = top / "work"
        work.mkdir()
        built = build_corpus(corpus, files, candidates)
        rows = [_measure("distill.assemble_disposal_manifest",
                         {"run_id": RUN_ID, "candidates": built["candidates"]}, corpus, work)]
        stamp = _measure("distill.stamp_disposal",
                         {"run_id": RUN_ID, "by": "bench", "at": "2026-01-01T00:00:00Z",
                          "note": "bench mass-throttle-ack"}, corpus, work)
        if rows[0]["ok"] and stamp["ok"]:
            rows.append(_apply_row(
                {"run_id": RUN_ID, "harvest_committed_sha": built["harvest"]}, corpus, work))
        else:
            rows.append({"op": "distill.apply_disposal", "process_ms": None, "spawns": None,
                         "wall_ms": None, "rc": None, "error_code": None, "ok": False,
                         "skipped": "assemble or stamp failed"})
        return rows
    finally:
        if not keep:
            from coordinator_core.benchmarks.isolated_clone import rmtree_or_raise

            rmtree_or_raise(Path(top), label="distill-disposal")


def main(argv: Optional[list] = None) -> int:
    from coordinator_core.benchmarks import declare_benchmark_origin

    declare_benchmark_origin()
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--files", type=int, default=DEFAULT_FILES)
    ap.add_argument("--candidates", type=int, default=DEFAULT_CANDIDATES)
    ap.add_argument("--keep", action="store_true")
    ns = ap.parse_args(argv)
    for row in run(ns.files, ns.candidates, keep=ns.keep):
        print(json.dumps(row))
    return 0


if __name__ == "__main__":
    sys.exit(main())
