"""worker_clone: one `clone --shared` of HEAD per bug-blitz run, where every worker stage edits and tests.

Bulk-transfer class (a throwaway clone, like `foreign_edits.head_tree`); never call it inside an engine op hot
path. A real `git clone`, never `git worktree`.
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable, Optional, Sequence

from coordinator_core import temp_layout
from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.git.run import GitResult, run_git, run_git_stream
from coordinator_core.ops._path_guard import safe_id

CLONES_DIRNAME = "bug-blitz-clones"
BASE_FILE = "blitz-base"
CONE_FILE = "blitz-cone.txt"
UNAVAILABLE_FILE = "blitz-unavailable"
# git's exit status for an unrecognised option: the only failure the plain-cone retry answers.
_GIT_USAGE_ERROR = 129
# A clone provisioned this recently is kept by the sibling sweep whatever the liveness predicate says: the
# run's stage record may not exist yet.
FRESH_S = 900.0
# An empty cone checks out the whole tree only when it is no larger than this; a larger tree gets root files only.
FULL_CHECKOUT_MAX_FILES = 3000
_TAIL = 400

#: How many commits back from HEAD `_mint_tree` looks for the run's mint; a commit-count bound, because a
#: `--grep` walks the whole history. A mint older than this reads as absent.
MINT_SEARCH_COMMITS = 5000


class WorkerCloneError(RuntimeError):
    """The clone could not be provisioned or read."""


class InvalidRunId(WorkerCloneError, ValueError):
    """`run_id` failed `_path_guard.safe_id`; nothing was created."""


def _checked(run_id: str) -> str:
    if not isinstance(run_id, str) or not safe_id(run_id):
        raise InvalidRunId(f"run_id {run_id!r} is not a safe path component")
    return run_id


def run_dir(repo_root: Path | str, run_id: str) -> Path:
    """The run's scratch directory under `repo_root`, where the submit hook writes `CONE_FILE`."""
    from coordinator_core.bug_blitz.contract import SCRATCH_ROOT

    return Path(repo_root) / SCRATCH_ROOT / run_id


def read_cone(run_dir: Path | str) -> tuple[str, ...]:
    """The run's sparse-cone directories (one repo-relative directory per line of `<run_dir>/CONE_FILE`), in file
    order without duplicates; empty when the file is absent or blank (full checkout). An absolute, climbing or
    option-shaped entry raises `WorkerCloneError`."""
    try:
        text = (Path(run_dir) / CONE_FILE).read_text(encoding="utf-8")
    except OSError:
        return ()
    out: list = []
    for line in text.splitlines():
        raw = line.strip().replace("\\", "/")
        entry = raw.strip("/")
        if not entry:
            continue
        rel = Path(entry)
        if raw.startswith("/") or rel.is_absolute() or ".." in rel.parts or entry.startswith("-") or ":" in entry:
            raise WorkerCloneError(f"cone entry {line.strip()!r} is not a repo-relative directory")
        if entry not in out:
            out.append(entry)
    return tuple(out)


def _clones_dir(repo_root: Path | str) -> Path:
    """`<scratch_root>/<repo>/bug-blitz-clones`: the machine-local scratch root, repo-scoped so two repos' sweeps
    never meet. The managed-Temp fallback is already repo-scoped."""
    from coordinator_core import machine_resolver

    configured = machine_resolver.registry_get("paths.scratch_root")
    if configured:
        return Path(configured) / Path(repo_root).name / CLONES_DIRNAME
    return temp_layout.coordinator_temp_root(repo_root) / CLONES_DIRNAME


def clone_root(repo_root: Path | str, run_id: str) -> Optional[Path]:
    """The run's provisioned clone, or None when it has none (or `run_id` is unsafe). Pure file stat."""
    if not isinstance(run_id, str) or not safe_id(run_id):
        return None
    dest = _clones_dir(repo_root) / run_id
    return dest if (dest / ".git" / BASE_FILE).is_file() else None


def _drop(path: Path) -> None:
    try:
        temp_layout._rmtree_strict(path)
    except FileNotFoundError:
        pass
    except OSError:
        import shutil

        shutil.rmtree(path, ignore_errors=True)


def _default_live(repo_root: Path, run_id: str) -> bool:
    """Keep the clone unless the run's stage record is readable and says it ended or its owner session is dead.
    An absent or unreadable record keeps it: a bug-blitz mint writes no `run-stage.json`."""
    from coordinator_core.session import record_homes
    from coordinator_core.warm import live_runs

    data = live_runs._read_stage(Path(record_homes.home_dir(str(Path(repo_root)), "warp")) / run_id / "run-stage.json")
    if data is None:
        return True
    stage = data.get("stage")
    if not isinstance(stage, str) or not stage or stage in live_runs._TERMINAL_STAGES:
        return False
    return live_runs._owner_live(data.get("session_id"))


def _reap_dead_siblings(
    repo_root: Path, keep: str, is_live: Callable[[Path, str], bool], fresh_s: float
) -> list:
    """Remove every `bug-blitz-clones/<id>` other than `keep` whose run is not live and whose clone is older than
    `fresh_s`: one directory listing, no git spawn. Returns the reaped ids."""
    parent = _clones_dir(repo_root)
    try:
        names = os.listdir(parent)
    except OSError:
        return []
    now = time.time()
    reaped = []
    for name in names:
        if name == keep or not safe_id(name):
            continue
        path = parent / name
        try:
            if not path.is_dir() or now - path.stat().st_mtime < fresh_s:
                continue
            if is_live(repo_root, name):
                continue
        except OSError:
            continue
        _drop(path)
        reaped.append(name)
    return reaped


def _bulk_git(args: Sequence[str], *, cwd: str) -> GitResult:
    """Run one bulk-transfer leg with no deadline; a git that cannot spawn is a non-zero result, never an exception.

    trap: never `communicate()`: a grandchild that inherits a pipe (a hook, fsmonitor) holds EOF open and an
    unbounded call never returns. stderr goes to a file read back lossily."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
    try:
        with tempfile.TemporaryFile("w+b") as err:
            with run_git_stream(list(args), cwd=cwd, timeout=None, stderr=err, env=env) as proc:
                proc.wait()
                code = proc.returncode
            err.seek(0)
            return GitResult(code, "", err.read().decode("utf-8", errors="replace"), False)
    except OSError as exc:
        return GitResult(127, "", str(exc), False)


def _tree_too_large(clone: Path, sha: str) -> bool:
    """True when `sha` lists more than `FULL_CHECKOUT_MAX_FILES` files, or the listing fails or times out: an
    unresolved cone then narrows to root files instead of a full-tree checkout."""
    listing = run_git(["ls-tree", "-r", "--name-only", sha], cwd=str(clone), remote=True)
    if listing.returncode or listing.timed_out:
        return True
    return listing.stdout.count("\n") > FULL_CHECKOUT_MAX_FILES


def _manifest_paths(directory: Path) -> dict[str, bool]:
    from coordinator_core.ops.dispatch_emit import minted_records
    from coordinator_core.ops.dispatch_emit.run_artifacts import _norm_rel

    paths: dict[str, bool] = {}
    for row in minted_records.read(directory):
        rel = _norm_rel(row["path"])
        if (rel and Path(rel).suffix == ".yaml" and not rel.startswith("-")
                and not any(ord(c) < 32 or c == ":" for c in rel)
                and ".git" not in rel.casefold().split("/")):
            paths[rel] = paths.get(rel, False) or row["created"]
    return paths


def _mint_tree(root: Path, sha: str, run_id: str) -> Optional[str]:
    subject = f"bug-blitz {run_id}: mint TF rows"
    log = run_git(["log", f"--max-count={MINT_SEARCH_COMMITS}", "--format=%T%x09%s", sha], cwd=str(root))
    if log.returncode or log.timed_out:
        raise WorkerCloneError("cannot resolve the run's mint revision")
    for line in log.stdout.splitlines():
        tree, _, title = line.partition("\t")
        if title == subject:
            return tree
    return None


def _row_objects(root: Path, tree: str, paths: Sequence[str]) -> dict[str, str]:
    from coordinator_core.git.git_state import read_tree_spine

    spine = read_tree_spine(root, paths, root_tree_sha=tree)
    objects = {}
    for rel in paths:
        parent, _, name = rel.rpartition("/")
        mode, oid = (spine or {}).get(parent, {}).get(name, (0, ""))
        if mode in (0o100644, 0o100755):
            objects[rel] = oid
    return objects


def _settled_images(root: Path, sha: str, tree: str, run_id: str, paths: dict[str, bool]) -> dict[str, str]:
    """`{row path: blob oid}` of the manifest rows whose image at HEAD still equals the run's mint revision."""
    try:
        mint = _mint_tree(root, sha, run_id)
    except WorkerCloneError:
        return {}
    current = _row_objects(root, tree, list(paths))
    if mint == tree:
        return current
    if mint is None:
        # invariant: a reused row can settle without a commit; a newly created row needs the run's mint.
        return {rel: oid for rel, oid in current.items() if not paths[rel]}
    minted = _row_objects(root, mint, list(paths))
    return {rel: oid for rel, oid in current.items() if minted.get(rel) == oid}


def _checkout_images(clone: Path, objects: dict[str, str]) -> dict[str, bytes]:
    from uuid import uuid4

    if not objects:
        return {}
    token = uuid4().hex
    request = "".join(f"{oid} {rel}\n{token}{i}\n" for i, (rel, oid) in enumerate(objects.items()))
    answer = run_git(["cat-file", "--batch", "--filters"], cwd=str(clone), input=request.encode("utf-8"), binary=True)
    if answer.returncode or answer.timed_out:
        return {}
    data = answer.stdout_bytes
    end = 0
    images = {}
    for i, (rel, oid) in enumerate(objects.items()):
        sentinel = f"{token}{i} missing\n".encode("ascii")
        marker = data.find(sentinel, end)
        if marker < 0:
            return {}
        header, _, body = data[end:marker].partition(b"\n")
        if header.startswith(f"{oid} blob ".encode("ascii")) and body.endswith(b"\n"):
            images[rel] = body[:-1]
        end = marker + len(sentinel)
    return images


def unavailable_rows(clone: Path | str) -> set[str]:
    """The row-file stems the last `provision` could not make match their mint image in `clone` (one per line of
    `<clone>/.git/blitz-unavailable`); empty when the file is absent."""
    try:
        return set((Path(clone) / ".git" / UNAVAILABLE_FILE).read_text(encoding="utf-8").splitlines())
    except (OSError, UnicodeDecodeError):
        return set()


def _ensure_image(clone: Path, rel: str, image: bytes, restore_absent: bool) -> bool:
    path = clone / rel
    try:
        if path.resolve().relative_to(clone.resolve()) != Path(rel):
            return False
        if path.is_symlink():
            return False
        if path.exists():
            return path.is_file() and path.read_bytes() == image
        if not restore_absent:
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as handle:
            handle.write(image)
        return True
    except (OSError, RuntimeError, ValueError):
        return False


def _verify_images(
    clone: Path, paths: dict[str, bool], objects: dict[str, str], changes: Optional[dict[str, bool]],
) -> None:
    # trap: matching bytes alone cannot rule out a staged conflict when `git status` failed (changes is None).
    images = _checkout_images(clone, objects) if changes is not None else {}
    index_conflicts = {rel for rel, conflict in (changes or {}).items() if conflict}
    missing = sorted({
        Path(rel).stem for rel in paths
        if rel in index_conflicts or rel not in images
        or not _ensure_image(clone, rel, images[rel], changes is not None and rel not in changes)
    })
    atomic_write_bytes(clone / ".git" / UNAVAILABLE_FILE, "".join(f"{row}\n" for row in missing).encode("utf-8"))
    if missing:
        print(f"bug-blitz {clone.name}: unavailable minted rows: {', '.join(missing)}", file=sys.stderr)


def _advance_checkout(clone: Path, sha: str) -> bool:
    return _bulk_git(["checkout", "-q", "--detach", "--no-overwrite-ignore", sha], cwd=str(clone)).returncode == 0


def _resume(clone: Path, sha: str) -> Optional[dict[str, bool]]:
    """Advance a clean clone whose HEAD is its base and an ancestor of `sha`; return the changed paths keyed to
    whether the index conflicts, None when `git status` failed."""
    from coordinator_core.git.git_state import head_sha

    status = run_git(
        ["status", "--porcelain=v1", "-z", "--untracked-files=normal", "--no-renames"], cwd=str(clone),
    )
    if status.returncode or status.timed_out:
        return None
    if status.stdout:
        changes: dict[str, bool] = {}
        for item in filter(None, status.stdout.split("\0")):
            xy, rel = item[:2], item[3:]
            conflict = xy[0] not in (" ", "?")
            # trap: a staged deletion can be followed by an untracked entry for the same path.
            changes[rel] = changes.get(rel, False) or conflict
        return changes
    base = base_sha(clone)
    if base and base != sha and head_sha(clone, fresh=True) == base:
        ancestor = run_git(["merge-base", "--is-ancestor", base, sha], cwd=str(clone))
        if ancestor.returncode == 0 and _advance_checkout(clone, sha):
            atomic_write_bytes(clone / ".git" / BASE_FILE, (sha + "\n").encode("ascii"))
    return {}


def provision(
    repo_root: Path | str,
    run_id: str,
    *,
    is_live: Optional[Callable[[Path, str], bool]] = None,
    fresh_s: float = FRESH_S,
) -> Path:
    """The run's clone: `clone --shared --no-checkout` of `repo_root`'s HEAD, checked out detached at that sha,
    its sha recorded in `<clone>/.git/blitz-base`. The run's cone list (`read_cone`) narrows the checkout to those
    top-level directories, the directories of the run's settled minted rows, and root files; an empty cone checks
    out the whole tree only when it holds at most `FULL_CHECKOUT_MAX_FILES` files, else root files only.
    Idempotent per `run_id`: a reused clone has each expected minted image verified against the run's mint
    revision, absent tracked images restored where safe, and a clean clone at its base advanced to the repo HEAD
    with its marker; pending edits and their base are kept. Rows that cannot match are listed by
    `unavailable_rows(clone)`.
    Also reaps sibling clones whose run
    is no longer live (`is_live(repo_root, id)`, default: the run's owner record). Raises `InvalidRunId` for an
    unsafe `run_id` before touching disk, `WorkerCloneError` when git fails."""
    _checked(run_id)
    root = Path(repo_root)
    directory = run_dir(root, run_id)
    dirs = read_cone(directory)
    paths = _manifest_paths(directory)
    existing = clone_root(root, run_id)
    _reap_dead_siblings(root, run_id, is_live or _default_live, fresh_s)
    if existing is not None and not paths:
        return existing
    refs = ["HEAD^{commit}", "HEAD^{tree}"] if paths else ["--verify", "-q", "HEAD^{commit}"]
    head = run_git(["rev-parse", *refs], cwd=str(root))
    sha, _, tree = head.stdout.strip().partition("\n")
    if head.returncode or not sha:
        raise WorkerCloneError(f"run {run_id}: cannot resolve HEAD of {root.name}: {head.stderr.strip()[-_TAIL:]}")
    objects = _settled_images(root, sha, tree, run_id, paths) if paths else {}
    if existing is not None:
        _verify_images(existing, paths, objects, _resume(existing, sha))
        return existing
    dest = _clones_dir(root) / run_id
    _drop(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        # trap: clone, sparse-checkout and checkout are bulk transfer (CLAUDE.md § The brightline) and carry no
        # deadline; run_git's remote ceiling cannot be raised (DR-349) and a whole-engine cone outruns it.
        clone = _bulk_git(["clone", "--shared", "--no-checkout", "-q", str(root), str(dest)], cwd=str(root))
        if clone.returncode:
            raise WorkerCloneError(f"run {run_id}: clone failed: {clone.stderr.strip()[-_TAIL:]}")
        if dirs or _tree_too_large(dest, sha):
            dirs = tuple(dict.fromkeys((*dirs, *(rel.rpartition("/")[0] for rel in objects if "/" in rel))))
            cone = _bulk_git(["sparse-checkout", "set", "--cone", "--sparse-index", *dirs], cwd=str(dest))
            if cone.returncode == _GIT_USAGE_ERROR:
                cone = _bulk_git(["sparse-checkout", "set", "--cone", *dirs], cwd=str(dest))
            if cone.returncode:
                raise WorkerCloneError(
                    f"run {run_id}: sparse-checkout of {', '.join(dirs) or 'root files'} failed: "
                    f"{cone.stderr.strip()[-_TAIL:]}"
                )
        out = _bulk_git(["checkout", "-q", "--detach", sha], cwd=str(dest))
        if out.returncode:
            raise WorkerCloneError(f"run {run_id}: checkout of {sha[:12]} failed: {out.stderr.strip()[-_TAIL:]}")
        if paths:
            _verify_images(dest, paths, objects, {})
        (dest / ".git" / BASE_FILE).write_text(sha + "\n", encoding="utf-8")
    except BaseException:
        _drop(dest)
        raise
    return dest


def base_sha(clone: Path | str) -> str:
    """The sha the clone was provisioned at; '' when it carries no record."""
    try:
        return (Path(clone) / ".git" / BASE_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def reap(repo_root: Path | str, run_id: str) -> bool:
    """Remove the run's clone; True when a directory was removed. Idempotent; an unsafe `run_id` raises
    `InvalidRunId`."""
    _checked(run_id)
    dest = _clones_dir(repo_root) / run_id
    if not dest.exists():
        return False
    _drop(dest)
    return not dest.exists()
