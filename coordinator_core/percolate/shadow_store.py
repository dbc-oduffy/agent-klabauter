"""Cross-process store of materialized committed-tree shadows, keyed on what shaped them.

A shadow is served only from an entry whose ``.complete`` marker exists and records the full
key, so an interrupted adoption is never read. The marker is written last. Entries are read by
other live publish processes, so retention never deletes the current entry nor one inside its
lease, and never deletes at all: it renames aside to ``.deleting-<pid>`` and ``reap_doomed`` removes.
"""

from __future__ import annotations

import contextlib
import hashlib
import errno
import json
import os
import shutil
import time
import uuid
from pathlib import Path
from typing import Iterable, Iterator

from coordinator_core.temp_layout import _coordinator_root, coordinator_temp_root

STORE_DIRNAME = "publish-shadow-store"
COMPLETE_MARKER = ".complete"
# How long one publish pass can still be reading a tree it looked up (observed pass ~70 min).
LEASE_S = 4 * 3600
# How long an entry without a marker may live before it is an abandoned adoption.
INCOMPLETE_MAX_AGE_S = 3600
# How long an unmarked entry is presumed to be a concurrent adopter between its rename and marker write.
_IN_FLIGHT_S = 60
# How old a claim may be before its holder is presumed overrun and a waiter takes it over: how long
# can one extraction legitimately run under heavy peer load (observed ~350s). Not `_IN_FLIGHT_S`, which
# bounds adopt's rename window and would take over live extractions.
CLAIM_BOUND_S = 1800
_CLAIM_SUFFIX = ".claim"
_CLAIM_POLL_S = 0.5
_ENTRY_NAME_LEN = 16
_DELETING_INFIX = ".deleting-"
_STAGING_PREFIX = ".adopt-copy-"
# Windows ERROR_NOT_SAME_DEVICE.
_WIN_NOT_SAME_DEVICE = 17
# Test seam: when set, a ShadowStore built without an explicit `root` uses this directory.
ROOT_OVERRIDE: Path | None = None


class ShadowStoreError(RuntimeError):
    """An extracted tree could not be adopted; the caller still owns (and removes) it."""


def is_cross_volume_error(exc: BaseException | None) -> bool:
    """True for the OSError a rename across volumes raises (EXDEV, Windows ERROR_NOT_SAME_DEVICE)."""
    return isinstance(exc, OSError) and (
        exc.errno == errno.EXDEV or getattr(exc, "winerror", None) == _WIN_NOT_SAME_DEVICE
    )


class ShadowStore:
    """Completed-adoption store under ``coordinator_temp_root(toplevel)/publish-shadow-store``.

    ``root`` overrides the location, then the module-level ``ROOT_OVERRIDE`` (tests). Every
    method tolerates a missing root.
    """

    def __init__(self, toplevel: Path | str, root: Path | None = None) -> None:
        root = root if root is not None else ROOT_OVERRIDE
        self.root = Path(root) if root is not None else coordinator_temp_root(toplevel) / STORE_DIRNAME

    @staticmethod
    def key(toplevel: Path | str, sha: str, pathspec: Iterable[str], withheld_digest: str = "") -> str:
        """sha256 over (toplevel, sha, sorted pathspec, withheld digest); a differing part never shares a key."""
        parts = [str(toplevel), sha, sorted(pathspec), withheld_digest or ""]
        return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode("utf-8")).hexdigest()

    def entry_path(self, key: str) -> Path:
        return self.root / key[:_ENTRY_NAME_LEN]

    @staticmethod
    def _marker_records(entry: Path, key: str | None = None) -> str | None:
        """The key a complete entry's marker records, or None when absent, unreadable or not `key`."""
        try:
            recorded = (entry / COMPLETE_MARKER).read_text(encoding="utf-8").strip()
        except OSError:
            return None
        return recorded if recorded and (key is None or recorded == key) else None

    def lookup(self, key: str) -> Path | None:
        """The entry for `key` when its marker exists and records `key`; touches the marker (extends the lease)."""
        entry = self.entry_path(key)
        if self._marker_records(entry, key) is None:
            return None
        try:
            os.utime(entry / COMPLETE_MARKER)
        except OSError:
            pass
        return entry

    def claim_path(self, key: str) -> Path:
        return self.root / (self.entry_path(key).name + _CLAIM_SUFFIX)

    @staticmethod
    def _read_claim(path: Path) -> dict | None:
        """The claim record, or None when the file is absent, empty or unparseable."""
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return record if isinstance(record, dict) else None

    def _claim_is_live(self, path: Path, record: dict | None, bound_s: float) -> bool:
        """True while the holder's pid is alive and its claim is younger than `bound_s`."""
        from coordinator_core.group_em.session_registry import pid_alive

        if record is None:
            return self._age_s(path) < _IN_FLIGHT_S
        try:
            age = time.time() - float(record.get("start", 0))
        except (TypeError, ValueError):
            return False
        return pid_alive(record.get("pid")) and age <= bound_s

    @staticmethod
    def _create_claim(path: Path, token: str) -> bool:
        """O_EXCL-create the claim file; False when one exists. Raises OSError on any other failure."""
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            return False
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"pid": os.getpid(), "start": time.time(), "token": token}))
        return True

    def _acquire_claim(self, path: Path, token: str, bound_s: float) -> bool:
        """True when this process now holds the claim, False when a live peer does.

        A dead-pid or over-bound claim is taken over under an O_EXCL ``.takeover`` guard file: the
        holder of the guard re-checks the claim is still the stale one, renames it aside, and
        creates a fresh one, so two waiters cannot both take it over.
        """
        self.root.mkdir(parents=True, exist_ok=True)
        guard = path.with_name(path.name + ".takeover")
        for _attempt in range(4):
            if self._create_claim(path, token):
                return True
            if not path.exists():
                continue
            if self._claim_is_live(path, self._read_claim(path), bound_s):
                return False
            if not self._create_claim(guard, token):
                if self._age_s(guard) > _IN_FLIGHT_S:
                    self._unlink(guard)
                    continue
                return False
            try:
                record = self._read_claim(path)
                if path.exists() and self._claim_is_live(path, record, bound_s):
                    return False
                aside = self.root / f"{path.name}.stale-{os.getpid()}-{uuid.uuid4().hex[:8]}"
                try:
                    os.replace(path, aside)
                except FileNotFoundError:
                    pass
                else:
                    self._unlink(aside)
                if self._create_claim(path, token):
                    return True
            finally:
                self._unlink(guard)
        return False

    @staticmethod
    def _unlink(path: Path) -> None:
        try:
            path.unlink()
        except OSError:
            pass

    def _release_claim(self, path: Path, token: str) -> None:
        record = self._read_claim(path)
        if record is not None and record.get("token") == token:
            self._unlink(path)

    @contextlib.contextmanager
    def claim(self, key: str, bound_s: float = CLAIM_BOUND_S) -> Iterator[bool]:
        """Single-flight claim on `key`'s extraction; yields True when the caller should extract.

        Yields False only when a live peer (alive pid, claim younger than `bound_s`) holds it. Any
        OSError taking the claim yields True with nothing to release, so a claim error never blocks
        the caller. A held claim is released on exit, exceptions included.
        """
        path = self.claim_path(key)
        token = uuid.uuid4().hex
        held: bool | None
        try:
            held = self._acquire_claim(path, token, bound_s)
        except OSError:
            held = None
        try:
            yield held is not False
        finally:
            if held:
                self._release_claim(path, token)

    def wait_for(self, key: str, bound_s: float = CLAIM_BOUND_S, poll_s: float = _CLAIM_POLL_S) -> Path | None:
        """Poll `lookup` until the entry exists (returned), or the claim is gone, dead or over `bound_s` old (None)."""
        path = self.claim_path(key)
        while True:
            stored = self.lookup(key)
            if stored is not None:
                return stored
            if not path.exists() or not self._claim_is_live(path, self._read_claim(path), bound_s):
                return self.lookup(key)
            time.sleep(poll_s)

    def adopt(self, key: str, extracted: Path) -> Path:
        """Move `extracted` into the store under `key` and return the entry.

        `extracted` may sit on another volume than the store: a rename refused as cross-volume
        (EXDEV, Windows ERROR_NOT_SAME_DEVICE) makes the store copy the tree to a temp dir under
        its own root and rename that into place, then remove `extracted`. A concurrent adopter
        that won the rename leaves `extracted` removed here and its entry returned. Raises
        ShadowStoreError, leaving `extracted` untouched, when the tree cannot be adopted.
        """
        entry = self.entry_path(key)
        try:
            self.root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ShadowStoreError(f"cannot create shadow store root {self.root}: {exc}") from exc
        source = extracted
        try:
            for _attempt in range(3):
                try:
                    os.replace(source, entry)
                except OSError as exc:
                    if source == extracted and is_cross_volume_error(exc):
                        source = self._stage_copy(extracted)
                        continue
                    if not entry.exists():
                        raise ShadowStoreError(f"cannot adopt {extracted} as {entry}: {exc}") from exc
                    if self._marker_records(entry, key) is not None:
                        if source != extracted:
                            self._remove_tree(source)
                        if not self._discard(extracted):
                            self._remove_tree(extracted)
                        return entry
                    if (entry / COMPLETE_MARKER).exists():
                        raise ShadowStoreError(f"{entry} is complete for a different key") from exc
                    if self._age_s(entry) < _IN_FLIGHT_S:
                        raise ShadowStoreError(f"{entry} is being adopted by another process") from exc
                    self._discard(entry)
                    continue
                try:
                    self._write_marker(entry, key)
                except OSError as exc:
                    self._discard(entry)
                    raise ShadowStoreError(f"cannot mark {entry} complete: {exc}") from exc
                if source != extracted:
                    source = extracted
                    self._remove_tree(extracted)
                return entry
            raise ShadowStoreError(f"cannot adopt {extracted} as {entry}")
        finally:
            if source != extracted:
                self._remove_tree(source)

    def _stage_copy(self, extracted: Path) -> Path:
        """Copy `extracted` to a fresh temp dir under the store root (same volume as every entry)."""
        staged = self.root / f"{_STAGING_PREFIX}{os.getpid()}-{uuid.uuid4().hex[:8]}"
        try:
            shutil.copytree(extracted, staged, symlinks=True)
        except (OSError, shutil.Error) as exc:
            self._remove_tree(staged)
            raise ShadowStoreError(f"cannot copy {extracted} into {self.root}: {exc}") from exc
        return staged

    def _remove_tree(self, path: Path) -> None:
        """Remove a tree no peer reads: a staging copy, or the caller's extracted tree."""
        from coordinator_core.owner_safe_rmtree import fast_rmtree

        fast_rmtree(path)

    @staticmethod
    def _write_marker(entry: Path, key: str) -> None:
        tmp = entry / f"{COMPLETE_MARKER}.{os.getpid()}.tmp"
        tmp.write_text(key, encoding="utf-8")
        os.replace(tmp, entry / COMPLETE_MARKER)

    @staticmethod
    def _age_s(path: Path, now: float | None = None) -> float:
        try:
            return (now if now is not None else time.time()) - path.stat().st_mtime
        except OSError:
            return 0.0

    def _doomed_name(self, name: str) -> Path:
        """A free ``<name>.deleting-<pid>[-n]`` path beside the entries."""
        base = f"{name}{_DELETING_INFIX}{os.getpid()}"
        doomed = self.root / base
        n = 0
        while doomed.exists():
            n += 1
            doomed = self.root / f"{base}-{n}"
        return doomed

    def _discard(self, entry: Path) -> bool:
        """Rename out of lookup's reach; never deletes (reap_doomed does). False when the rename failed
        and the entry stays."""
        try:
            os.replace(entry, self._doomed_name(entry.name))
        except OSError:
            return False
        return True

    @staticmethod
    def _doomed_pid(child: Path) -> int | None:
        tail = child.name.rpartition(_DELETING_INFIX)[2]
        digits = tail.split("-", 1)[0]
        return int(digits) if digits.isdigit() else None

    def reap_doomed(self, budget_s: float | None = None) -> int:
        """Delete ``.deleting-<pid>`` trees whose pid is this process or dead; returns the count removed.

        A live peer's tree is kept. Stops starting new deletions once `budget_s` has elapsed.
        """
        from coordinator_core.group_em.session_registry import pid_alive
        from coordinator_core.owner_safe_rmtree import fast_rmtree

        start = time.monotonic()
        try:
            children = [p for p in self.root.iterdir() if _DELETING_INFIX in p.name]
        except OSError:
            return 0
        removed = 0
        for child in children:
            if budget_s is not None and time.monotonic() - start >= budget_s:
                break
            pid = self._doomed_pid(child)
            if pid is None or (pid != os.getpid() and pid_alive(pid)):
                continue
            if fast_rmtree(child):
                removed += 1
        return removed

    @classmethod
    def store_roots(cls) -> list[Path]:
        """Every existing ``<coordinator temp>/<repo>/publish-shadow-store`` dir; ROOT_OVERRIDE wins."""
        if ROOT_OVERRIDE is not None:
            return [Path(ROOT_OVERRIDE)] if Path(ROOT_OVERRIDE).is_dir() else []
        roots: list[Path] = []
        try:
            with os.scandir(_coordinator_root()) as scan:
                for repo in scan:
                    candidate = Path(repo.path) / STORE_DIRNAME
                    if candidate.is_dir():
                        roots.append(candidate)
        except OSError:
            pass
        return roots

    def retain(self, current_key: str, keep: int = 2) -> None:
        """Rename complete entries beyond the newest `keep`, and unmarked entries older than an hour, aside.

        Never deletes (reap_doomed does), never touches the `current_key` entry nor a complete entry
        whose marker is younger than LEASE_S, and skips ``.deleting-`` trees.
        """
        now = time.time()
        current = self.entry_path(current_key).name
        complete: list[tuple[float, Path]] = []
        try:
            children = [p for p in self.root.iterdir() if _DELETING_INFIX not in p.name and p.is_dir()]
        except OSError:
            return
        for child in children:
            if self._marker_records(child) is None:
                if self._age_s(child, now) > INCOMPLETE_MAX_AGE_S:
                    self._discard(child)
                continue
            try:
                complete.append(((child / COMPLETE_MARKER).stat().st_mtime, child))
            except OSError:
                continue
        complete.sort(key=lambda item: item[0], reverse=True)
        for mtime, child in complete[max(keep, 0):]:
            if child.name == current or now - mtime < LEASE_S:
                continue
            self._discard(child)
