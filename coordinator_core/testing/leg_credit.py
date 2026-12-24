"""Credit for a test file that passed whole in an earlier fire of the same run, on an identical tree.

Identity is one content digest of the repo tree (index blobs, overlaid with the bytes of every path the
worktree changes or adds), the engine's own tree when it is another checkout, the caller's `extra` tokens, `PYTEST_ADDOPTS` and the subproject directory.
Anything unprovable (git failure, hidden index entry, unreadable file, a read the digest does not cover,
a child process inside the repo) means no credit: the file is run again.
"""
from __future__ import annotations

import hashlib
import json
import os
import posixpath
import stat
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Sequence

from coordinator_core.git.run import run_git
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.test_result_reuse import blob_sha
from coordinator_core.session.machinery_paths import LEGACY_SHARE_RELDIR
from coordinator_core.testing.leg_batch import file_of
from coordinator_core.testing.leg_reporter import engine_root

STORE_FILE = "test-leg-file-passes.json"
#: Paths the engine writes during every fire: outside the digest, so a read of one is uncovered.
RECORD_PREFIXES = ("state/warp/", "state/test-runs/", LEGACY_SHARE_RELDIR + "/", ".coordinator-local/")
SNAPSHOT_TIMEOUT_S = 30.0


@dataclass(frozen=True)
class Snapshot:
    """The tree's content digest, with the repo-relative POSIX files and directories it covers."""

    digest: str
    files: frozenset
    dirs: frozenset

    def covers(self, rel: str) -> bool:
        """True when a read of `rel` is held by the digest; an engine-only path is named absolute."""
        if (rel + "/").startswith(RECORD_PREFIXES):
            return False
        return rel in self.files or rel in self.dirs


class _Unproven(Exception):
    pass


def _excluded(path: str) -> bool:
    return path.startswith(RECORD_PREFIXES) or "__pycache__" in path.split("/")


def _git(root: Path, args: Sequence[str], deadline: float) -> list[str]:
    """NUL-separated records of a read-only git command at `root`; raises `_Unproven` on any failure."""
    left = deadline - time.monotonic()
    if left <= 0:
        raise _Unproven
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    proc = run_git(args, cwd=str(root), wall_cap=left, env=env, bulk=True, binary=True)
    if proc.returncode != 0:
        raise _Unproven
    return [r.decode("utf-8", "surrogateescape") for r in proc.stdout_bytes.split(b"\0") if r]


def _index_entries(root: Path, deadline: float) -> dict[str, str]:
    """`{path: "<mode> <sha>"}` of the index. A skip-worktree (`S`) or assume-unchanged (lower-case tag) entry
    hides its worktree from git, so it is unprovable."""
    entries: dict[str, str] = {}
    for record in _git(root, ["ls-files", "-s", "-v", "-z"], deadline):
        head, _, path = record.partition("\t")
        tag, mode, sha, stage = head.split(" ")
        if tag == "S" or tag.islower():
            raise _Unproven
        if _excluded(path):
            continue
        entries[path] = f"{mode} {sha}" if stage == "0" else f"{entries.get(path, '')}|{mode} {sha}"
    return entries


def _worktree_entry(root: Path, path: str, mode: Optional[str]) -> Optional[str]:
    """`"<mode> <sha>"` of `path` as it is on disk (a symlink by its link text); None when it is absent."""
    full = os.path.join(root, path)
    try:
        info = os.lstat(full)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode):
        return f"120000 {blob_sha(os.readlink(full).replace(os.sep, '/').encode('utf-8', 'surrogateescape'))}"
    if not stat.S_ISREG(info.st_mode):
        raise _Unproven
    if mode is None:
        mode = "100755" if os.name != "nt" and info.st_mode & 0o111 else "100644"
    with open(full, "rb") as fh:
        return f"{mode} {blob_sha(fh.read())}"


def _overlay_worktree(root: Path, entries: dict[str, str], deadline: float) -> None:
    """Replace every index entry the worktree differs from, and add every untracked path."""
    args = ["status", "--porcelain=v2", "-z", "--untracked-files=all", "--no-renames", "--", "."]
    args += [f":(exclude){p.rstrip('/')}" for p in RECORD_PREFIXES]
    for record in _git(root, args, deadline):
        kind = record[0]
        if kind == "?":
            path, mode = record[2:], None
        elif kind in ("1", "u"):
            fields = record.split(" ", 8 if kind == "1" else 10)
            xy, sub, path = fields[1], fields[2], fields[-1]
            if sub.startswith("S"):
                raise _Unproven
            if kind == "1" and xy[1] == ".":
                continue
            mode = fields[5] if kind == "1" else fields[6]
            if mode == "000000":
                mode = None
        else:
            raise _Unproven
        if _excluded(path):
            continue
        if time.monotonic() > deadline:
            raise _Unproven
        entry = _worktree_entry(root, path, mode)
        if entry is None:
            entries.pop(path, None)
        else:
            entries[path] = entry


def _add_package_metadata(root: Path, folder: str, entries: dict[str, str]) -> None:
    """Add the files of each `*.egg-info` directly under `folder`: git-ignored, yet every pytest start reads them."""
    base = os.path.join(root, folder)
    for name in os.listdir(base):
        if not name.endswith(".egg-info") or not os.path.isdir(os.path.join(base, name)):
            continue
        for leaf in os.listdir(os.path.join(base, name)):
            path = posixpath.join(folder, name, leaf)
            entry = _worktree_entry(root, path, None)
            if entry is not None:
                entries[path] = entry


def _tree(root: Path, folders: Sequence[str], deadline: float) -> dict[str, str]:
    """`{path: "<mode> <sha>"}` of the checkout at `root`, with the package metadata directly under `folders`."""
    if not os.path.exists(os.path.join(root, ".git")):
        raise _Unproven
    entries = _index_entries(root, deadline)
    _overlay_worktree(root, entries, deadline)
    for folder in sorted(set(folders)):
        _add_package_metadata(root, folder, entries)
    return entries


def _folders(paths, top: str) -> set[str]:
    """`top` and every directory between it and `paths`."""
    dirs = {top}
    for path in paths:
        parent = posixpath.dirname(path)
        while parent not in dirs:
            dirs.add(parent)
            parent = posixpath.dirname(parent)
    return dirs


def _read_store(path: Path) -> dict:
    """`{"fire": int, "entries": {key: entry}}`; anything unreadable or misshapen is empty."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        fire, entries = int(data["fire"]), data["entries"]
        if not isinstance(entries, dict):
            raise ValueError
    except (OSError, ValueError, TypeError, KeyError):
        return {"fire": 0, "entries": {}}
    return {"fire": fire, "entries": entries}


def _write_store(path: Path, data: dict) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, path)
        return True
    except (OSError, TypeError, ValueError):
        return False


def _store_path(root, run_id: str) -> Optional[Path]:
    try:
        return record_dir(Path(root), run_id) / STORE_FILE
    except (ValueError, OSError):
        return None


class LegCredit:
    """One fire's view of the run's pass store. `file` arguments are relative to `cwd`; the store is keyed,
    and each entry's `file` named, relative to `root`."""

    def __init__(self, root: Path, cwd_rel: str, store: Path, fire: str, extra: Sequence[str]) -> None:
        self._root = root
        self._cwd_rel = cwd_rel
        self._store = store
        self._fire = fire
        self._extra = [str(x) for x in extra]

    def _key(self, file: str) -> str:
        return posixpath.normpath(posixpath.join(self._cwd_rel, file.replace("\\", "/")))

    def snapshot(self) -> Optional[Snapshot]:
        """The tree as it is now; None when it cannot be proven within `SNAPSHOT_TIMEOUT_S`."""
        deadline = time.monotonic() + SNAPSHOT_TIMEOUT_S
        try:
            entries = _tree(self._root, ["", self._cwd_rel], deadline)
            dirs = _folders(entries, "")
            engine = Path(engine_root())
            if engine != self._root:
                base = engine.as_posix()
                own = {f"{base}/{path}": entry for path, entry in _tree(engine, [""], deadline).items()}
                dirs |= _folders(own, base)
                entries.update(own)
            identity = [sorted(entries.items()), self._extra, os.environ.get("PYTEST_ADDOPTS", ""), self._cwd_rel]
            digest = hashlib.sha256(json.dumps(identity).encode("utf-8")).hexdigest()
        except (_Unproven, OSError, ValueError):
            return None
        return Snapshot(digest, frozenset(entries), frozenset(dirs))

    def credited(self, files: Sequence[str], snap: Optional[Snapshot]) -> dict[str, dict]:
        """`{file: {"file", "fire", "at", "passed"}}` for the files recorded under `snap`'s digest."""
        if snap is None:
            return {}
        entries = _read_store(self._store)["entries"]
        out: dict[str, dict] = {}
        for file in files:
            entry = entries.get(self._key(file))
            if not isinstance(entry, dict) or entry.get("digest") != snap.digest:
                continue
            if all(k in entry for k in ("file", "fire", "at", "passed")):
                out[file] = {k: entry[k] for k in ("file", "fire", "at", "passed")}
        return out

    def record(self, targets: Sequence[str], events: Sequence[dict], rc: int, timed_out: bool,
               before: Optional[Snapshot], after: Optional[Snapshot]) -> list[str]:
        """Store the bare-file targets of one leg that passed whole on an unchanged, fully covered tree;
        the files recorded. `events` are the leg's `leg_reporter` lines."""
        if before is None or after is None or before.digest != after.digest:
            return []
        failed = any(e.get("k") == "done" and e.get("outcome") == "failed" for e in events)
        if not (timed_out or rc == 0 or (rc == 1 and failed)):
            return []

        barred: set[str] = set()
        barred_from: Optional[int] = None
        for at, event in enumerate(events):
            if event.get("k") != "touched":
                continue
            if not event.get("child") and all(after.covers(p) for p in event.get("paths", [])):
                continue
            if event.get("phase") != "run":
                return []
            barred.add(file_of(str(event.get("file"))))
            barred_from = at if barred_from is None else barred_from
        if barred_from is not None:
            barred.update(file_of(e["id"]) for e in events[barred_from:] if e.get("k") == "start")

        collected: dict[str, set] = {}
        outcomes: dict[str, set] = {}
        for event in events:
            if event.get("k") == "collected":
                for node in event.get("ids", []):
                    collected.setdefault(file_of(node), set()).add(node)
            elif event.get("k") == "done":
                outcomes.setdefault(event["id"], set()).add(event.get("outcome"))

        nodes_of: dict[str, list[str]] = {}
        for target in targets:
            nodes_of.setdefault(file_of(target), []).append(target.replace("\\", "/"))

        passes: dict[str, dict] = {}
        recorded: list[str] = []
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for file, nodes in nodes_of.items():
            ids = collected.get(posixpath.normpath(file), set())
            key = self._key(file)
            if (any(n != file for n in nodes) or posixpath.normpath(file) in barred or not ids
                    or key not in after.files or any(outcomes.get(i) != {"passed"} for i in ids)):
                continue
            passes[key] = {"file": key, "fire": self._fire, "at": now, "passed": len(ids), "digest": after.digest}
            recorded.append(file)
        if not passes:
            return []
        data = _read_store(self._store)
        data["entries"].update(passes)
        return recorded if _write_store(self._store, data) else []


def for_run(root: Path, cwd: Path, run_id: Optional[str], fire: Optional[str],
            extra: Sequence[str]) -> Optional[LegCredit]:
    """The credit view for a leg run from `cwd` under repo `root`; `extra` carries the interpreter path and
    pytest flags. None (no credit) without a run id and fire id, or when `cwd` is outside `root`."""
    if not run_id or not fire:
        return None
    store = _store_path(root, run_id)
    if store is None:
        return None
    try:
        real = Path(root).resolve()
        cwd_rel = Path(cwd).resolve().relative_to(real).as_posix()
    except (OSError, ValueError):
        return None
    return LegCredit(real, "" if cwd_rel == "." else cwd_rel, store, fire, extra)


def next_fire(root: Path, run_id: str) -> Optional[str]:
    """Take the run's next fire id, `<run_id>#<n>`; None when the counter cannot be stored."""
    store = _store_path(root, run_id)
    if store is None:
        return None
    data = _read_store(store)
    data["fire"] += 1
    return f"{run_id}#{data['fire']}" if _write_store(store, data) else None
