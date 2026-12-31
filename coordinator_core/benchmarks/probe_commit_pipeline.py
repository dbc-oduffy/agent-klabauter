import os, shutil, sys, time
from functools import partial
from pathlib import Path

SRC = Path(__file__).resolve().parents[2]

sys.path.insert(0, str(SRC))
from coordinator_core.benchmarks import declare_benchmark_origin
from coordinator_core.benchmarks.isolated_clone import mkdtemp_for_clone, rmtree_or_raise
from coordinator_core.benchmarks.process_time import LiveTreeAccountant
from coordinator_core.git.commit import CommitRefused, FilterUnsupported, commit_paths
from coordinator_core.git.commit import hash_worktree_blobs_via_spawn
from coordinator_core.git.run import run_git
from coordinator_core.ops.ceremony.commit_message import compose_message


WARMUP = 6


def _q(root: Path, *a):
    return run_git(list(a), cwd=str(root))


def build_repo(root: Path):
    root.mkdir(parents=True, exist_ok=True)
    q = lambda *a: _q(root, *a)
    q("init", "-q", "-b", "main")
    q("config", "user.name", "probe")
    q("config", "user.email", "probe@example.com")
    q("config", "core.autocrlf", "true")
    q("config", "core.fileMode", "false")
    shutil.copyfile(SRC / ".gitattributes", root / ".gitattributes")
    (root / "seed.md").write_text("seed\n", newline="\n")
    q("add", "-A")
    q("commit", "-q", "-m", "seed")
    return q


def main(n=40, reps=3):
    declare_benchmark_origin()
    for label, tracked in (("edit of a tracked file", True),
                           ("new file, new directory", False)):
        rows = []
        for rep in range(reps):
            rows.append(_one_window(label, tracked, n, rep))
        per_call = "  ".join(f"{ms:6.2f}ms/{procs:.2f}p" for ms, procs, _ in rows)
        landed = sum(l for _, _, l in rows)
        print(f"  {label:26s} {per_call}   landed={landed}/{n * reps}")


def _one_window(label, tracked, n, rep) -> tuple:
    tmp = mkdtemp_for_clone(Path(__file__).resolve().parents[2], prefix="pipeprobe-")
    try:
        return _window_in(tmp, label, tracked, n)
    finally:
        rmtree_or_raise(tmp, label=f"pipeprobe-{label}")


def _window_in(tmp: Path, label, tracked, n) -> tuple:
    repo = tmp / "r"
    build_repo(repo)
    names = [f"src/m{i:03d}.py" for i in range(n + WARMUP)]
    if tracked:
        for nm in names:
            f = repo / nm
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("v0" + chr(10), newline="\n")
        _q(repo, "add", "-A")
        _q(repo, "commit", "-q", "-m", "seed-tracked")

    def one(i) -> bool:
        nm = names[i] if tracked else f"docs/d{i:03d}/note.md"
        f = repo / nm
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(f"v{i}" + chr(10), newline="\n")
        try:
            commit_paths(
                repo,
                [nm],
                compose_message(subject=f"{label} {i}"),
                blob_fallback=partial(hash_worktree_blobs_via_spawn, cwd=repo),
            )
        except (CommitRefused, FilterUnsupported):
            return False
        return True

    for i in range(WARMUP):
        one(i)

    acc = LiveTreeAccountant(os.getpid())
    before = acc.snapshot()
    landed = sum(1 for i in range(WARMUP, WARMUP + n) if one(i))
    after = acc.snapshot()
    acc.close()

    ms = (after["process_time_ms"] - before["process_time_ms"]) / n
    procs = (after["procs"] - before["procs"]) / n
    st = _q(repo, "status", "--porcelain")
    fs = _q(repo, "fsck", "--strict")
    if st.stdout.strip() or fs.returncode != 0:
        raise SystemExit(
            f"{label}: repo not clean after the window -- status={st.stdout[:200]!r} "
            f"fsck rc={fs.returncode}"
        )
    return ms, procs, landed


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 40)
