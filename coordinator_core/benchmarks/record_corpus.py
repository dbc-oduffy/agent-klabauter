"""Record folders copied once per run and lent to each benchmark case by folder rename.

`attach` moves the copies into a case root; `detach` moves them out and restores only what the case touched.
"""

from __future__ import annotations

import atexit
import contextlib
import os
import shutil
from pathlib import Path
from typing import Iterator, Optional, Sequence

_copies = 0
_SHARED: dict = {}


def copy_count() -> int:
    """Corpus files this process has copied."""
    return _copies


def _copy_file(src: Path, dst: Path) -> None:
    global _copies
    shutil.copy2(src, dst)
    _copies += 1


def _move(src: Path, dst: Path) -> None:
    # A cross-device rename must raise: a copy fallback would restore the per-case cost.
    os.rename(src, dst)


def _scan(top: Path) -> tuple:
    """`(files, dirs)` under `top` as relative posix path -> stat result; `dirs` includes `""` for `top`.
    A symlink is listed as a file and never followed."""
    files: dict = {}
    dirs = {"": os.stat(top)}
    stack = [""]
    while stack:
        rel = stack.pop()
        with os.scandir(top / rel) as entries:
            for entry in entries:
                child = f"{rel}/{entry.name}" if rel else entry.name
                if entry.is_dir(follow_symlinks=False):
                    dirs[child] = os.stat(entry.path)
                    stack.append(child)
                else:
                    files[child] = os.lstat(entry.path)
    return files, dirs


class SharedCorpus:
    """One copy of `source_root`'s `rels` folders under `workdir`, attachable to one case root at a time.

    `names`, when set, limits each folder to its `<run>/<name>` files, and run folders keep the mtime the
    seed gives them. A folder absent from the source is not attached. `workdir` must be on the same volume
    as the case roots.
    """

    def __init__(
        self, source_root: Path, workdir: Path, rels: Sequence[str], names: Optional[Sequence[str]] = None
    ) -> None:
        self.source_root = Path(source_root)
        self.workdir = Path(workdir)
        self._held: dict = {}
        self._files: dict = {}
        self._dirs: dict = {}
        self._root: Optional[Path] = None
        for index, rel in enumerate(rels):
            src = self.source_root / rel
            if not src.is_dir():
                continue
            held = self.workdir / f"corpus-{index}"
            held.mkdir(parents=True)
            if names is None:
                self._seed_tree(src, held)
            else:
                self._seed_named(src, held, names)
            files, dirs = _scan(held)
            self._held[rel] = held
            self._files[rel] = {path: (st.st_size, st.st_mtime_ns) for path, st in files.items()}
            self._dirs[rel] = {path: st.st_mtime_ns for path, st in dirs.items()}

    @staticmethod
    def _seed_tree(src: Path, held: Path) -> None:
        for dirpath, subdirs, files in os.walk(src, followlinks=True):
            target = held / os.path.relpath(dirpath, src)
            for name in subdirs:
                (target / name).mkdir(exist_ok=True)
            for name in files:
                _copy_file(Path(dirpath) / name, target / name)
        for dirpath, _subdirs, _files in os.walk(src, topdown=False, followlinks=True):
            shutil.copystat(dirpath, held / os.path.relpath(dirpath, src))

    @staticmethod
    def _seed_named(src: Path, held: Path, names: Sequence[str]) -> None:
        with os.scandir(src) as entries:
            for entry in entries:
                if not entry.is_dir():
                    continue
                for name in names:
                    path = os.path.join(entry.path, name)
                    if os.path.isfile(path):
                        (held / entry.name).mkdir(exist_ok=True)
                        _copy_file(Path(path), held / entry.name / name)

    def attach(self, root: Path) -> None:
        """Move every held folder into `root`; raises, moving nothing, when a target already exists."""
        if self._root is not None:
            raise RuntimeError(f"corpus is already attached to {self._root}")
        root = Path(root)
        for rel in self._held:
            if os.path.lexists(root / rel):
                raise FileExistsError(f"corpus target already exists: {root / rel}")
        moved: list = []
        try:
            for rel, held in self._held.items():
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                _move(held, root / rel)
                moved.append(rel)
        except OSError:
            for rel in moved:
                _move(root / rel, self._held[rel])
            raise
        self._root = root

    def detach(self, root: Path) -> None:
        """Move the folders back out of `root` and restore them to the manifest."""
        root = Path(root)
        if self._root != root:
            raise RuntimeError(f"corpus is not attached to {root}")
        for rel, held in self._held.items():
            target = root / rel
            if target.is_dir() and not target.is_symlink():
                _move(target, held)
            self._restore(rel, held)
        self._root = None

    @contextlib.contextmanager
    def attached(self, root: Path) -> Iterator[Path]:
        """`attach(root)` for the block, detached on the way out, before the caller deletes `root`."""
        self.attach(root)
        try:
            yield Path(root)
        finally:
            self.detach(root)

    def _restore(self, rel: str, held: Path) -> None:
        manifest, folders = self._files[rel], self._dirs[rel]
        held.mkdir(exist_ok=True)
        files, dirs = _scan(held)
        for path in files:
            if path not in manifest:
                os.unlink(held / path)
        for path in sorted(dirs, key=len):
            if path not in folders and (held / path).is_dir():
                shutil.rmtree(held / path)
        for path in folders:
            (held / path).mkdir(parents=True, exist_ok=True)
        for path, seeded in list(manifest.items()):
            st = files.get(path)
            if st is not None and (st.st_size, st.st_mtime_ns) == seeded and not os.path.islink(held / path):
                continue
            target = held / path
            if os.path.lexists(target):
                os.unlink(target)
            source = self.source_root / rel / path
            try:
                if not source.is_file():
                    raise FileNotFoundError(source)
                _copy_file(source, target)
            except FileNotFoundError:  # the live source dropped it
                target.unlink(missing_ok=True)
                del manifest[path]
                continue
            fresh = os.stat(target)
            manifest[path] = (fresh.st_size, fresh.st_mtime_ns)
        # Last, deepest first: peers are picked by run-folder mtime, which the steps above move.
        for path in sorted(folders, key=len, reverse=True):
            os.utime(held / path, ns=(folders[path], folders[path]))


def shared_corpus(source_root: Path, rels: Sequence[str]) -> SharedCorpus:
    """The process's one `SharedCorpus` for `(source_root, rels)`, in `source_root`'s throwaway folder, removed at exit.

    It sits on the volume `record_fixture_repo` mints on, because `attach` renames into its case roots.
    """
    from coordinator_core.temp_layout import ensure_throwaway_dir, mkdtemp_in

    key = (str(Path(source_root).resolve()), tuple(rels))
    corpus = _SHARED.get(key)
    if corpus is None:
        store = mkdtemp_in("rc-", ensure_throwaway_dir(source_root))
        atexit.register(shutil.rmtree, store, ignore_errors=True)
        corpus = _SHARED[key] = SharedCorpus(source_root, store, rels)
    return corpus
