"""One pointer file of held runs by sizing, session and ask hash, beside the token records under `engine_record_dir`.

A pointer is a hint; the token file stays the truth. Legal reader states: a pointer whose token is not there yet or is
gone (the reader skips it), or a pointer with its token. Never a token with no pointer: a writer puts the pointer before
it publishes the token and drops it after the unlink.

Interface: `put(root, run_id, state, fields)`, `drop(root, run_id, state)`, `held(root, states)`, `reconcile(root, lister)`.
States: `live`, `claimed`, `spent`. Fields: `sizing_rel`, `session_id`, `ask_sha256`, `minted_at`.

Negative-spec: a failed pointer write never raises into the mint, claim, release or consume; it leaves a `dirty` marker and
the next read reconciles. No git, no spawn. Reads never list once a root is reconciled in this process.
"""

from __future__ import annotations

import contextlib
import json
import threading
import time
from pathlib import Path
from typing import Callable, Iterable, Iterator, Mapping, Optional, Sequence, Union

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.ops.dispatch_emit.engine_record_home import engine_record_dir

POINTER_FILE = "coordinator-warp-run-pointers.json"
DIRTY_FILE = "coordinator-warp-run-pointers.dirty"
SCHEMA = "run-pointers/1"
STATES = ("live", "claimed", "spent")
FIELDS = ("sizing_rel", "session_id", "ask_sha256", "minted_at")
KNOWN_FIELDS_DEADLINE_MS = 50.0
LOCK_SECONDS = 2.0

#: `lister(root)` yields `(state, run_id, fields)` for every token record on disk; run_token registers its own.
Lister = Callable[[Path], Iterable[tuple]]

_write_lock = threading.RLock()
_reconciled: set = set()
#: Roots last reconciled to no pointer file at all: nothing held, so nothing was written.
_absent: set = set()
_cache: dict = {}
default_lister: Optional[Lister] = None


def pointer_path(root: Union[str, Path]) -> Optional[Path]:
    """The pointer file of `root`'s engine record dir; None when `root` has no record dir."""
    home = engine_record_dir(Path(root))
    return None if home is None else home / POINTER_FILE


def _dirty_path(path: Path) -> Path:
    return path.with_name(DIRTY_FILE)


def _clean_fields(fields: Optional[Mapping]) -> dict:
    return {k: fields[k] for k in FIELDS if fields and fields.get(k) is not None}


def _check_state(state: str) -> None:
    if state not in STATES:
        raise ValueError(f"run_pointers: state must be one of {STATES}, got {state!r}")


@contextlib.contextmanager
def _locked(path: Path) -> Iterator[None]:
    from coordinator_core import locked_write

    with _write_lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Trap: the lock key is realpath(target), and Windows realpath of a file being replaced varies, so two
        # writers lock different sidecars. Key on a name that is never created.
        with locked_write.held_lock(path.with_name(path.name + ".guard"), timeout=LOCK_SECONDS):
            yield


def _read_file(path: Path) -> Optional[dict]:
    """The parsed `entries` of the pointer file; None when it is missing, corrupt or another schema."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    entries = data.get("entries") if isinstance(data, dict) and data.get("schema") == SCHEMA else None
    if not isinstance(entries, dict) or any(not isinstance(entries.get(s), dict) for s in STATES):
        return None
    return {s: {k: dict(v) for k, v in entries[s].items() if isinstance(v, dict)} for s in STATES}


def _write_file(path: Path, entries: dict) -> None:
    # A plain os.replace loses the write on Windows while anything holds the target open.
    atomic_write_bytes(path, json.dumps({"schema": SCHEMA, "entries": entries}, sort_keys=True).encode("utf-8"), sweep=False)
    _cache.pop(str(path), None)
    _absent.discard(str(path))


def _prune(entries: dict, now: float) -> None:
    """Drop live entries past the token TTL and spent entries past the receipt retention; claimed entries are not aged."""
    from coordinator_core.ops.dispatch_emit import run_token

    for state, limit in (("live", run_token.TTL_SECONDS), ("spent", run_token.RETENTION_SECONDS)):
        for run_id in [r for r, f in entries[state].items() if isinstance(f.get("minted_at"), (int, float)) and now - f["minted_at"] > limit]:
            del entries[state][run_id]


def _empty() -> dict:
    return {s: {} for s in STATES}


def _mark_dirty(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        _dirty_path(path).write_text("", encoding="utf-8")


def _mutate(root: Union[str, Path], change: Callable[[dict], None]) -> bool:
    """Apply `change(entries)` under the cross-process lock; False, with the dirty marker left, when it could not be made."""
    path = pointer_path(root)
    if path is None:
        return False
    try:
        with _locked(path):
            entries = _read_file(path) or _empty()
            change(entries)
            _prune(entries, time.time())
            _write_file(path, entries)
        return True
    except Exception:  # noqa: BLE001 - a pointer is a hint; the mint, claim, release and consume go on
        _mark_dirty(path)
        return False


def put(root: Union[str, Path], run_id: str, state: str, fields: Optional[Mapping] = None) -> bool:
    """Record `run_id` as `state` with `fields`; call before the token is published. False when the write failed (marker left)."""
    _check_state(state)
    clean = _clean_fields(fields)

    def change(entries: dict) -> None:
        entries[state][run_id] = clean

    return _mutate(root, change)


def drop(root: Union[str, Path], run_id: str, state: str) -> bool:
    """Remove `run_id` from `state`; call after the token is unlinked. False when the write failed (marker left)."""
    _check_state(state)
    return _mutate(root, lambda entries: entries[state].pop(run_id, None) and None)


def _merged(entries: dict, listed: list) -> dict:
    """A pruned copy of `entries` with each listed token it lacks. A token past its age limit is pruned again, so it
    alone never counts as a change."""
    out = {s: dict(entries[s]) for s in STATES}
    for state, run_id, fields in listed:
        out[state].setdefault(run_id, fields)
    _prune(out, time.time())
    return out


def pointed(root: Union[str, Path]) -> set:
    """`{(state, run_id)}` the pointer file holds now, unlocked and without reconciling; empty when it cannot be read.
    A lister may leave these out: `reconcile` never overwrites them."""
    path = pointer_path(root)
    entries = None if path is None else _read_file(path)
    return set() if entries is None else {(s, r) for s in STATES for r in entries[s]}


def reconcile(root: Union[str, Path], lister: Lister) -> bool:
    """Rebuild from one listing: add each listed token the file lacks, never overwriting an entry a put already wrote.

    Takes no lock and writes nothing when there is no dirty marker and either the file reads and holds every listed
    token, or there is no file and nothing to put in one."""
    path = pointer_path(root)
    if path is None:
        return False

    def listing() -> list:
        return [(s, r, _clean_fields(f)) for s, r, f in lister(Path(root)) if s in STATES]

    try:
        _absent.discard(str(path))
        named = pointed(root)
        listed = listing()
        current = _read_file(path)
        if current is not None and not _dirty_path(path).exists() and _merged(current, listed) == current:
            _reconciled.add(str(path))
            return True
        if not named and not path.exists() and not _dirty_path(path).exists() and _merged(_empty(), listed) == _empty():
            _reconciled.add(str(path))
            _absent.add(str(path))
            return True
        with _locked(path):
            entries = _read_file(path)
            if entries is None and named:
                # The lister left out what the lost file named, so list again.
                listed = listing()
            entries = _merged(entries or _empty(), listed)
            _write_file(path, entries)
            with contextlib.suppress(OSError):
                _dirty_path(path).unlink()
        _reconciled.add(str(path))
        return True
    except Exception:  # noqa: BLE001
        _mark_dirty(path)
        return False


def known_fields(root: Union[str, Path], run_id: str, state: str) -> dict:
    """The fields the pointer file holds for `run_id` in `state`, {} when it names none or cannot be read in time.
    Never reconciles: it answers for a run whose own record could not be read."""
    from coordinator_core.ops.dispatch_emit.halt_resume_record import bounded_json_object

    path = pointer_path(root)
    if path is None:
        return {}
    cached = _cache.get(str(path))
    if cached is not None:
        entries = cached[1]
    else:
        data = bounded_json_object(path, KNOWN_FIELDS_DEADLINE_MS)
        entries = data.get("entries") if data is not None and data.get("schema") == SCHEMA else None
    row = (entries.get(state) or {}).get(run_id) if isinstance(entries, dict) else None
    return _clean_fields(row) if isinstance(row, dict) else {}


def held(root: Union[str, Path], states: Sequence[str] = STATES, *, lister: Optional[Lister] = None) -> list[dict]:
    """`[{run_id, state, **fields}]` of the pointers in `states`, sorted by run id.

    One stat, then the parsed copy while (mtime_ns, size) holds. The first read of a root in this process, a missing,
    corrupt or other-schema file, or a dirty marker reconciles from one listing by `lister` (else `default_lister`).
    A file missing because the last reconcile held nothing is not listed again."""
    for state in states:
        _check_state(state)
    path = pointer_path(root)
    if path is None:
        return []
    key = str(path)
    use = lister if lister is not None else default_lister
    needs = key not in _reconciled or _dirty_path(path).exists()
    try:
        st = path.stat()
        sig: Optional[tuple] = (st.st_mtime_ns, st.st_size)
        _absent.discard(key)
    except OSError:
        sig = None
        needs = needs or key not in _absent
    if needs and use is not None:
        reconcile(root, use)
        try:
            st = path.stat()
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            sig = None
    cached = _cache.get(key)
    if cached is not None and sig is not None and cached[0] == sig:
        entries = cached[1]
    else:
        entries = _read_file(path) if sig is not None else None
        if entries is None:
            if use is not None and not (sig is None and key in _absent):
                reconcile(root, use)
                entries = _read_file(path)
            entries = entries or _empty()
        if sig is not None:
            _cache[key] = (sig, entries)
    return [{"run_id": r, "state": s, **dict(f)} for s in states for r, f in sorted(entries[s].items())]
